"""Reattach immutable source records to DS edits before downstream scoring.

The raw DS response remains in its candidate evidence. Only messages and tool
blocks already present in the source are restored; missing or reordered source
evidence stays invalid. New edited messages are never synthesized here.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import shutil
from copy import deepcopy
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .fidelity_v3 import check_candidate_v3, published_formats
from .reward import score_completion


def _calls(rows: list[dict]) -> dict[str, dict] | None:
    calls = {}
    for row in rows:
        message = row.get("message", {})
        content = message.get("content") if isinstance(message, dict) else None
        if message.get("role") != "assistant" or not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "toolCall":
                continue
            ident = block.get("id")
            if not isinstance(ident, str) or ident in calls:
                return None
            calls[ident] = block
    return calls


def _results(rows: list[dict]) -> dict[str, dict] | None:
    results = {}
    for row in rows:
        message = row.get("message", {})
        if not isinstance(message, dict) or message.get("role") not in {"tool", "toolResult"}:
            continue
        ident = message.get("toolCallId", message.get("tool_call_id"))
        if not isinstance(ident, str) or ident in results:
            return None
        results[ident] = message
    return results


def restore_immutable_source(prompt: list[dict], completion: str) -> tuple[str, dict]:
    """Return a valid exact-source assembly, or leave an unrepairable draft intact."""
    if check_candidate_v3(prompt, completion)["passed"]:
        return completion, {"status": "unchanged", "restored_source_messages": []}
    failure = {"status": "unrepairable", "restored_source_messages": []}
    try:
        source = json.loads(prompt[1]["content"])["recorded_trajectory"]
        edited = json.loads(completion)
    except (IndexError, KeyError, TypeError, ValueError):
        return completion, failure
    if not isinstance(source, list) or not isinstance(edited, list) or not all(
        isinstance(row, dict) and isinstance(row.get("message"), dict) for row in edited
    ):
        return completion, failure
    source_instructions = [row["message"] for row in source
                           if row["message"]["role"] in {"system", "developer", "user"}]
    edited_instructions = [row["message"] for row in edited
                           if row["message"].get("role") in {"system", "developer", "user"}]
    if [message["role"] for message in edited_instructions] != [
        message["role"] for message in source_instructions
    ]:
        return completion, failure
    source_calls, edited_calls = _calls(source), _calls(edited)
    source_results, edited_results = _results(source), _results(edited)
    if any(value is None for value in (source_calls, edited_calls, source_results, edited_results)):
        return completion, failure
    if not set(source_calls) <= set(edited_calls) or not set(source_results) <= set(edited_results):
        return completion, failure

    repaired, restored, instruction = deepcopy(edited), [], 0
    for position, row in enumerate(repaired):
        message = row["message"]
        role = message["role"]
        if role in {"system", "developer", "user"}:
            original = source_instructions[instruction]
            instruction += 1
            if message != original:
                row["message"] = deepcopy(original)
                restored.append(position)
        elif role in {"tool", "toolResult"}:
            ident = message.get("toolCallId", message.get("tool_call_id"))
            if ident in source_results and message != source_results[ident]:
                row["message"] = deepcopy(source_results[ident])
                restored.append(position)
        elif role == "assistant" and isinstance(message.get("content"), list):
            for index, block in enumerate(message["content"]):
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                ident = block.get("id")
                if ident in source_calls and block != source_calls[ident]:
                    message["content"][index] = deepcopy(source_calls[ident])
                    restored.append(position)
    if not restored:
        return completion, failure
    assembled = json.dumps(repaired, ensure_ascii=False)
    if not check_candidate_v3(prompt, assembled)["passed"]:
        return completion, failure
    return assembled, {"status": "restored", "restored_source_messages": sorted(set(restored))}


def unwrap_editor_input(prompt: list[dict], completion: str) -> tuple[str, dict]:
    """Accept only a matching three-field wrapper around an otherwise valid edit."""
    failure = {"status": "unrepairable", "restored_source_messages": []}
    try:
        expected = json.loads(prompt[1]["content"])
        wrapped = json.loads(completion)
        if (not isinstance(wrapped, dict)
                or set(wrapped) != {"task_requirement", "required_behavior", "recorded_trajectory"}
                or wrapped["task_requirement"] != expected["task_requirement"]
                or wrapped["required_behavior"] != expected["required_behavior"]
                or not isinstance(wrapped["recorded_trajectory"], list)):
            return completion, failure
        inner = json.dumps(wrapped["recorded_trajectory"], ensure_ascii=False)
        if (check_candidate_v3(prompt, inner)["passed"] is not True
                or score_completion(prompt, inner)["all_passed"] is not True):
            return completion, failure
    except (IndexError, KeyError, TypeError, ValueError):
        return completion, failure
    return inner, {"status": "unwrapped", "restored_source_messages": []}


def assemble_published(dataset: Path) -> dict:
    """Serialize review updates for a complete or still growing v3 publication."""
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Edit assembly requires a synthetic dataset")
    manifest = json.loads((dataset / "dataset.json").read_text())
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or Path(run_id).name != run_id:
        raise ValueError("Invalid edit run ID")
    with (ROOT / "evidence/RL" / run_id / ".assembly.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _assemble_published_locked(dataset)


def _assemble_published_locked(dataset: Path) -> dict:
    """Update derived records while preserving the teacher response and prior audit."""
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Edit assembly requires a synthetic dataset")
    manifest = json.loads((dataset / "dataset.json").read_text())
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or Path(run_id).name != run_id:
        raise ValueError("Invalid edit run ID")
    artifacts = ROOT / "artifacts/RL" / run_id
    evidence = ROOT / "evidence/RL" / run_id
    summary = json.loads((artifacts / "summary.json").read_text())
    rows = [json.loads(line) for line in (dataset / "candidates.jsonl").read_text().splitlines()]
    state = manifest.get("status")
    audit = evidence / "assembly-v3.jsonl"
    if (manifest.get("schema") != "ds-editor-candidates-v3"
            or state not in {"generation_completed", "incomplete"}
            or summary.get("status") != state
            or not rows or len(rows) > 60
            or state == "generation_completed" and len(rows) != 60
            or summary.get("cases") != rows
            or len({row.get("id") for row in rows}) != len(rows)
            or state == "generation_completed" and audit.exists()):
        raise ValueError("Edit publication is incomplete, changed, or already assembled")
    previous = [json.loads(line) for line in audit.read_text().splitlines()] if audit.exists() else []
    latest = {}
    for item in previous:
        ident = item.get("candidate_id")
        prior = latest.get(ident)
        if prior and (prior.get("status") != "unrepairable"
                      or item.get("amends_status") != "unrepairable"):
            raise ValueError("Edit assembly audit has an invalid correction")
        latest[ident] = item
    if not set(latest) <= {row["id"] for row in rows}:
        raise ValueError("Existing edit assembly audit differs from publication")
    updated, decisions = [], []
    for row in rows:
        item = dict(row)
        prior = latest.get(item["id"])
        if (item.get("format_valid") is False and isinstance(item.get("completion"), str)
                and (prior is None or prior["status"] == "unrepairable")):
            raw_path = ROOT / item["evidence_path"] / "candidate.json"
            raw_row = json.loads(raw_path.read_text())
            if raw_row.get("completion") != item["completion"]:
                raise ValueError(f"Raw DS completion differs from publication: {item['id']}")
            assembled, info = restore_immutable_source(item["prompt"], item["completion"])
            if info["status"] != "restored":
                assembled, info = unwrap_editor_input(item["prompt"], item["completion"])
            if info["status"] in {"restored", "unwrapped"}:
                item.setdefault("raw_completion", item["completion"])
                item["completion"] = assembled
                key = "editor_wrapper" if info["status"] == "unwrapped" else "immutable_source"
                item["assembly"] = {**item.get("assembly", {}), key: info}
                item["structure"] = check_candidate_v3(item, assembled)
                item["source_fidelity"] = item["structure"]["source_fidelity"]
                item["format_valid"] = True
                item["reward"] = None
            if prior is None or info["status"] != "unrepairable":
                decisions.append({"candidate_id": item["id"], "status": info["status"],
                                  "restored_source_messages": info["restored_source_messages"],
                                  "raw_candidate_path": str(raw_path.relative_to(ROOT)),
                                  **({"amends_status": "unrepairable"} if prior else {})})
        updated.append(item)
    summary["cases"] = updated
    summary.update(published_formats(updated))
    latest.update({item["candidate_id"]: item for item in decisions})
    summary["assembly_restored"] = sum(item["status"] == "restored" for item in latest.values())
    summary["assembly_unwrapped"] = sum(item["status"] == "unwrapped" for item in latest.values())
    copy = evidence / "source/assemble_edits_v3.py"
    source_bytes = Path(__file__).read_bytes()
    if copy.exists():
        if copy.read_bytes() != source_bytes:
            revision = 2
            while True:
                candidate = copy.with_name(f"assemble_edits_v3-revision-{revision:02d}.py")
                if not candidate.exists() or candidate.read_bytes() == source_bytes:
                    copy = candidate
                    break
                revision += 1
            if not copy.exists():
                shutil.copy2(Path(__file__), copy)
    else:
        shutil.copy2(Path(__file__), copy)
    for item in decisions:
        item["assembler_source_path"] = str(copy.relative_to(ROOT))
    if decisions or not audit.exists():
        with audit.open("a") as stream:
            stream.write("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in decisions))
    temporary = dataset / "candidates.jsonl.tmp"
    temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in updated))
    temporary.replace(dataset / "candidates.jsonl")
    save(artifacts / "summary.json", summary)
    save(dataset / "dataset.json", {**{key: value for key, value in summary.items() if key != "cases"},
                                    "schema": "ds-editor-candidates-v3"})
    return {"restored": summary["assembly_restored"], "unwrapped": summary["assembly_unwrapped"],
            "format_valid": summary["format_valid"],
            "format_invalid": summary["format_invalid"]}


def publish_reused_candidates_v3(
    source_dataset: Path, old_datasets: Path | list[Path], new_dataset: Path,
) -> dict:
    """Finish a partial edit run using unchanged edits from reviewed source pools."""
    source_dataset, new_dataset = (Path(path).resolve() for path in (source_dataset, new_dataset))
    old_datasets = ([old_datasets] if isinstance(old_datasets, Path) else old_datasets)
    old_datasets = [Path(path).resolve() for path in old_datasets]
    if (not old_datasets or len(set(old_datasets)) != len(old_datasets)
            or any(not path.is_relative_to(ROOT / "datasets/synthetic")
                   for path in (source_dataset, new_dataset, *old_datasets))
            or new_dataset in old_datasets):
        raise ValueError("Edit reuse requires separate published synthetic pools")
    new_manifest = json.loads((new_dataset / "dataset.json").read_text())
    if (new_manifest.get("schema") != "ds-editor-candidates-v3"
            or new_manifest.get("status") != "incomplete"
            or new_manifest.get("planned") != 60):
        raise ValueError("New edit pool must be incomplete")
    new_run = new_manifest["run_id"]
    if Path(new_run).name != new_run:
        raise ValueError("Invalid new edit run ID")
    new_evidence = ROOT / "evidence/RL" / new_run
    new_artifacts = ROOT / "artifacts/RL" / new_run
    new_config = json.loads((new_evidence / "config.json").read_text())
    if (ROOT / new_config["source_dataset"]).resolve() != source_dataset:
        raise ValueError("Partial edit run belongs to another source pool")
    if (new_evidence / "writer-prompt.txt").read_bytes() != WRITER_PROMPT.read_bytes():
        raise ValueError("Writer prompt changed before publication")
    new_rows = [json.loads(line) for line in (new_dataset / "candidates.jsonl").read_text().splitlines()]
    new_summary = json.loads((new_artifacts / "summary.json").read_text())
    if (new_summary.get("status") != "incomplete" or new_summary.get("cases") != new_rows
            or new_summary.get("run_id") != new_run):
        raise ValueError("New edit rows differ from their publication")
    predecessors = {}
    for old_dataset in old_datasets:
        old_manifest = json.loads((old_dataset / "dataset.json").read_text())
        old_run = old_manifest.get("run_id")
        old_state = old_manifest.get("status")
        if (old_manifest.get("schema") != "ds-editor-candidates-v3"
                or old_manifest.get("planned") != 60
                or old_state not in {"generation_completed", "incomplete"}
                or not isinstance(old_run, str) or Path(old_run).name != old_run
                or old_run == new_run):
            raise ValueError("Predecessor edit pool has invalid state")
        old_evidence = ROOT / "evidence/RL" / old_run
        old_artifacts = ROOT / "artifacts/RL" / old_run
        old_config = json.loads((old_evidence / "config.json").read_text())
        old_source = (ROOT / old_config["source_dataset"]).resolve()
        old_rows = [json.loads(line) for line in (old_dataset / "candidates.jsonl").read_text().splitlines()]
        old_summary = json.loads((old_artifacts / "summary.json").read_text())
        old_candidates = {row["task_id"]: row for row in old_rows}
        if (old_source in predecessors or old_summary.get("status") != old_state
                or old_summary.get("cases") != old_rows or old_summary.get("run_id") != old_run
                or not old_rows or len(old_candidates) != len(old_rows)
                or old_state == "generation_completed" and len(old_rows) != 60):
            raise ValueError("Predecessor edit rows differ from their publication")
        selected = ([row["task_id"] for row in old_rows]
                    if old_state == "incomplete" else None)
        reviewed = (source_records(old_source, selected_task_ids=selected)
                    if selected is not None else source_records(old_source))
        old_sources = {row["task_id"]: (row, task, execution)
                       for row, task, execution in reviewed}
        if set(old_candidates) != set(old_sources):
            raise ValueError("Predecessor source differs from reviewed edits")
        predecessors[old_source] = {
            "dataset": old_dataset, "evidence": old_evidence,
            "sources": old_sources, "candidates": old_candidates,
            "partial": old_state == "incomplete", "used": set(),
        }
    current_sources = {row["task_id"]: (row, task, execution)
                       for row, task, execution in source_records(source_dataset)}
    if len(current_sources) != 60:
        raise ValueError("Source pool does not cover all task slots")
    fresh_candidates = {row["task_id"]: row for row in new_rows}
    if len(fresh_candidates) != len(new_rows):
        raise ValueError("Edit publication has duplicate task IDs")
    prompt_text = WRITER_PROMPT.read_text()
    reused, fresh = [], []
    for task_id, (source, task, execution) in current_sources.items():
        inherited = source.get("reused_from")
        if inherited is not None:
            predecessor = predecessors.get((ROOT / inherited).resolve())
            if predecessor is None or task_id not in predecessor["sources"]:
                raise ValueError(f"Reused source has no reviewed predecessor: {task_id}")
            original_source, original_task, original_execution = predecessor["sources"][task_id]
            if ({key: value for key, value in source.items() if key != "reused_from"} != original_source
                    or task != original_task or execution != original_execution
                    or task_id in fresh_candidates):
                raise ValueError(f"Reused source differs from original evidence: {task_id}")
            candidate = predecessor["candidates"][task_id]
            predecessor["used"].add(task_id)
            reused.append(candidate)
            evidence_root = predecessor["evidence"]
        else:
            candidate = fresh_candidates.get(task_id)
            if candidate is None:
                raise ValueError(f"New source has no newly generated edit: {task_id}")
            fresh.append(candidate)
            evidence_root = new_evidence
        if (candidate.get("id") != f"{task_id}-candidate-01"
                or any(candidate.get(field) != source[field]
                       for field in ("task_id", "skill_id", "task_family_id", "split"))
                or candidate.get("source_split") != source["split"]
                or candidate.get("source_execution") != source["execution_path"]
                or candidate.get("source_task_path") != source["task_path"]
                or candidate.get("prompt") != editor_input(task, execution, prompt_text)
                or candidate.get("format_valid") is not True
                or not isinstance(candidate.get("completion"), str)
                or not check_candidate_v3(candidate, candidate["completion"])["passed"]):
            raise ValueError(f"Edit differs from reviewed source: {task_id}")
        evidence_path = (ROOT / candidate["evidence_path"]).resolve()
        if not evidence_path.is_relative_to(evidence_root):
            raise ValueError(f"Edit evidence belongs to another run: {task_id}")
        response = json.loads((evidence_path / "attempt-0.response.bin").read_bytes())
        raw = response["choices"][0]["message"]["content"]
        stored = json.loads((evidence_path / "candidate.json").read_text())
        if (raw != candidate.get("raw_completion", candidate["completion"])
                or stored.get("prompt") != candidate["prompt"]
                or stored.get("raw_completion", stored.get("completion")) != raw
                or stored.get("id") != candidate["id"]):
            raise ValueError(f"Edit differs from its raw response: {task_id}")
    if (not fresh or len(reused) + len(fresh) != 60
            or {row["task_id"] for row in fresh} != set(fresh_candidates)
            or any(info["partial"] and info["used"] != set(info["candidates"])
                   for info in predecessors.values())):
        raise ValueError("Edit reuse needs both inherited and newly generated rows")
    merged = sorted(reused + fresh, key=lambda row: row["task_id"])
    counts = {split: sum(row["split"] == split for row in merged)
              for split in ("train", "validation", "test")}
    if counts != {"train": 48, "validation": 6, "test": 6}:
        raise ValueError("Merged edits have an incomplete split")
    next_summary = {**new_summary, "cases": merged, "status": "generation_completed",
                    "counts": counts, "uncovered_task_ids": [],
                    "reused_candidates": len(reused), "new_candidates": len(fresh),
                    "reused_from": [str(path.relative_to(ROOT)) for path in old_datasets],
                    **published_formats(merged)}
    next_manifest = {**new_manifest, **{key: value for key, value in next_summary.items() if key != "cases"},
                     "schema": "ds-editor-candidates-v3"}
    staged = new_dataset / "candidates.jsonl.tmp"
    staged.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in merged))
    staged.replace(new_dataset / "candidates.jsonl")
    save(new_artifacts / "summary.json", next_summary)
    save(new_dataset / "dataset.json", next_manifest)
    return {"reused": len(reused), "new": len(fresh), "counts": counts}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--reuse-from", type=Path, action="append")
    parser.add_argument("--source-dataset", type=Path)
    args = parser.parse_args()
    if args.reuse_from is not None:
        if args.source_dataset is None:
            parser.error("--reuse-from requires --source-dataset")
        result = publish_reused_candidates_v3(args.source_dataset, args.reuse_from, args.dataset)
    else:
        if args.source_dataset is not None:
            parser.error("--source-dataset requires --reuse-from")
        result = assemble_published(args.dataset)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
