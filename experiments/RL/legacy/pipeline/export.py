"""Export independent reference edits from retained run evidence without model calls."""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections import Counter
from pathlib import Path

from experiments.RL.common.runtime import ROOT

from .edits import prepare_input


def _load(path):
    return json.loads(path.read_text())


def _assign(families, family, split):
    if not isinstance(family, str) or not family or split not in {"development", "train", "validation"}:
        raise ValueError("Each source requires a registered family and an explicit split")
    if families.setdefault(family, split) != split:
        raise ValueError(f"Task family {family!r} belongs to more than one split")


def _sources(manifest):
    smoke = manifest["profile"] == "smoke"
    seen = {manifest["holdout"]["task_id"]}
    families = {}
    sources = []
    for task in manifest["sources"]:
        task_id = task["task_id"]
        if not isinstance(task_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", task_id):
            raise ValueError("Invalid source task ID")
        if task_id in seen:
            raise ValueError(f"Source/holdout task identity reused: {task_id}")
        seen.add(task_id)
        split = "development" if smoke else task["split"]
        _assign(families, task["task_family_id"], split)
        sources.append((task, split))
    return sources, families


def _collect(evidence):
    manifest = _load(evidence / "tasks.json")
    sources, families = _sources(manifest)
    rows = _load(evidence / "edits.json")
    if not isinstance(rows, list):
        raise ValueError("edits.json must be a list of single-source edit records")
    edits = {row["task_id"]: row for row in rows}
    if len(edits) != len(rows) or edits.keys() - {t["task_id"] for t, _ in sources}:
        raise ValueError("Duplicate or unregistered source edit")
    prompt = (evidence / "prompts/factual-local-edit.txt").read_text()
    outputs = {split: [] for split in ("train", "validation", "development")}
    skipped = Counter()
    for task, split in sources:
        task_id = task["task_id"]
        row = edits.get(task_id)
        if row is None:
            skipped["missing edit record"] += 1
            continue
        if any(row[key] != task[key] for key in ("task_id", "task_family_id", "split")):
            raise ValueError(f"Edit registration differs from task manifest: {task_id}")
        execution = _load(evidence / "sources" / task_id / "execution.json")
        try:
            messages, _, _, _, reference = prepare_input(manifest["skill"], task, execution, prompt)
        except ValueError as error:
            messages, reference = [], {"status": "unknown", "reason": str(error)}
        if row["messages"] != messages or row["reference"] != reference:
            raise ValueError(f"Stored editing input or reference differs from source evidence: {task_id}")
        if reference["status"] != "approved":
            skipped[reference["reason"]] += 1
            continue
        example = {"task_id": task_id, "task_family_id": task["task_family_id"],
                   "messages": [*messages, {"role": "assistant", "content": reference["target"]}],
                   "source_execution": f"sources/{task_id}/execution.json",
                   "reference_evidence": reference["evidence"]}
        outputs[split].append(example)
    info = {"schema": "rl-factual-sft-v1", "run_id": evidence.name,
            "evidence_root": os.path.relpath(evidence.resolve(), ROOT),
            "counts": {k: len(v) for k, v in outputs.items()}, "families": families,
            "skipped": dict(skipped)}
    files = {"dataset.json": json.dumps(info, indent=2, ensure_ascii=False) + "\n"}
    formal = manifest["profile"] != "smoke" and any(s != "development" for _, s in sources)
    for split, rows in outputs.items():
        if split == "development":
            if formal and not rows:
                continue
            name = "preview.jsonl"
        elif formal:
            name = f"{split}.jsonl"
        else:
            continue
        files[name] = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    return info, files


def export_run(evidence_dir, output_dir):
    """Publish a run atomically; independent validation batches cannot reuse train families."""
    evidence = Path(evidence_dir)
    destination = Path(output_dir)
    info, files = _collect(evidence)
    registry = dict(info["families"])
    for sibling in evidence.parent.glob("*/tasks.json"):
        if sibling.parent == evidence:
            continue
        manifest = _load(sibling)
        if isinstance(manifest, dict) and {"profile", "sources", "holdout"} <= manifest.keys():
            _, families = _sources(manifest)
            for family in registry.keys() & families.keys():
                _assign(registry, family, families[family])
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Keep the cross-batch split check and publication inside one filesystem lock.
    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        for dataset in destination.parent.glob("*/dataset.json"):
            if dataset.parent == destination:
                continue
            previous = _load(dataset)
            if previous.get("schema") == info["schema"]:
                for family in registry.keys() & previous["families"].keys():
                    _assign(registry, family, previous["families"][family])
        if destination.exists():
            if (destination.is_symlink() or not destination.is_dir()
                    or {p.name for p in destination.iterdir()} != files.keys()
                    or any((destination / k).is_symlink() or (destination / k).read_text() != v
                           for k, v in files.items())):
                raise ValueError("Existing export differs from the retained evidence")
            return info
        with tempfile.TemporaryDirectory(prefix=".rl-factual-", dir=destination.parent) as temp:
            staging = Path(temp) / "dataset"
            staging.mkdir()
            for name, content in files.items():
                (staging / name).write_text(content)
            staging.rename(destination)
        return info
    finally:
        os.close(fd)
