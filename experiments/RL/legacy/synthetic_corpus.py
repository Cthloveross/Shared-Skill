"""Build a frozen evaluation-only overlap corpus without calling a model.

Only this isolated command reads benchmark text and retained public trajectories.
Its console output contains references, counts, and scope gaps, never test text.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path

from experiments.RL.legacy.output import _loads


PRIVATE = {"thinking", "reasoning", "reasoning_content", "reasoning_details", "chain_of_thought"}
_DROP = object()


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def _ref(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _read_ref(reference):
    path = Path(reference["path"])
    if _ref(path)["sha256"] != reference["sha256"]:
        raise ValueError("Frozen evaluation input changed: " + str(path))
    return _loads(path.read_bytes())


def _write(path, value):
    data = _encoded(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and path.read_bytes() != data):
        raise ValueError("Refusing to replace a different frozen audit document")
    if not path.exists():
        path.write_bytes(data)
    return _ref(path)


def _public(value):
    if isinstance(value, dict):
        if value.get("type") in PRIVATE or value.get("role") == "analysis":
            return _DROP
        return {key: child for key, item in value.items() if key not in PRIVATE
                and (child := _public(item)) is not _DROP}
    if isinstance(value, list):
        return [child for item in value if (child := _public(item)) is not _DROP]
    return value


def _messages(rows):
    result = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Evaluation transcript rows must be objects")
        message = row.get("message", row)
        if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "tool", "toolResult"}:
            continue
        selected = {key: message[key] for key in ("role", "content", "tool_calls", "tool_call_id", "name") if key in message}
        result.append(_public(selected))
    return result


def _user_text(records):
    for message in records:
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content
            if isinstance(content, list):
                text = "\n".join(block["text"] for block in content
                                 if isinstance(block, dict) and isinstance(block.get("text"), str))
                if text.strip():
                    return text
    return None


def build_corpus(config_path, task_root, artifact_roots, output_dir):
    config_path, task_root, destination = Path(config_path), Path(task_root), Path(output_dir)
    config = _loads(config_path.read_bytes())
    task_manifest = _read_ref({"path": config["task_manifest"], "sha256": config["task_manifest_sha256"]})
    variants = _read_ref(config["task_prompt_variants"])
    if not isinstance(task_manifest.get("tasks"), list) or not task_manifest["tasks"]:
        raise ValueError("Require a nonempty frozen task manifest")
    if variants.get("schema") != "user-task-variants-v1" or not variants.get("tasks"):
        raise ValueError("Require a frozen user task variant manifest")
    roots = sorted({Path(root).resolve() for root in artifact_roots})
    if not roots or any(not root.is_dir() or root.is_symlink() for root in roots):
        raise ValueError("Explicit retained artifact roots are required")
    official = sorted(task_root.glob("**/*_task_*.md"))
    if not official:
        raise ValueError("Official evaluation task pool is empty")
    entries, seen = [], set()
    counts = Counter()

    def document(value):
        digest = hashlib.sha256(_encoded(value)).hexdigest()
        return _write(destination / "documents" / (digest + ".json"), value)

    def add(kind, task, trajectory=None):
        if not isinstance(task, str) or not task.strip():
            raise ValueError("Evaluation task text is missing")
        trace = trajectory or {"records": []}
        identity = hashlib.sha256(_encoded([task, trace])).hexdigest()
        counts[kind + "_seen"] += 1
        if identity in seen:
            counts["duplicate_entries"] += 1
            return
        seen.add(identity)
        entries.append({"opaque_id": "heldout-" + identity,
                        "task_ref": document({"task_requirement": task}), "trajectory_ref": document(trace)})
        counts[kind + "_unique"] += 1

    for path in official:
        add("official_tasks", path.read_text())
    for row in task_manifest["tasks"]:
        path = Path(row["source_path"])
        if _ref(path)["sha256"] != row["source_sha256"]:
            raise ValueError("Frozen task source changed: " + str(path))
        add("configured_tasks", path.read_text())
    for row in variants["tasks"]:
        add("canonical_tasks", row["canonical_prompt"])
        for variant in row["variants"]:
            text = variant["prompt"]
            if hashlib.sha256(text.encode()).hexdigest() != variant["prompt_sha256"]:
                raise ValueError("Frozen task variant text changed")
            add("user_variants", text)

    for root in roots:
        # Bounded to caller-selected retained runs; no recursive archive discovery.
        for path in sorted(root.glob("**/chat.jsonl")):
            # JSONL is LF-delimited. splitlines() would split legal U+2028 text
            # inside a JSON string and falsely treat a valid transcript as broken.
            rows = [_loads(line) for line in path.read_text().split("\n") if line.strip()]
            records = _messages(rows)
            task_path = path.with_name("task-prompt.txt")
            task = task_path.read_text() if task_path.is_file() else _user_text(records)
            if not records or not task:
                counts["empty_or_unidentified_transcripts"] += 1
                continue
            add("public_transcripts", task, {"records": records})
        for path in sorted(root.glob("**/rounds/*/inputs/sessions/*.json")):
            session = _loads(path.read_bytes())
            records = _messages(session.get("messages", []))
            task = session.get("task_prompt_text") or session.get("prompt_text") or _user_text(records)
            if not records or not task:
                counts["empty_or_unidentified_sessions"] += 1
                continue
            trace = {"records": records}
            if isinstance(session.get("derived_trajectory_text"), str):
                trace["derived_trajectory_text"] = session["derived_trajectory_text"]
            add("contribution_sessions", task, trace)
    counts["entries"] = len(entries)
    gaps = ["Other historical artifact roots were not scanned.",
            "Independent SpreadsheetBench/PoisonedEvolution data is outside this WildClawBench audit scope.",
            "Lexical screening does not establish semantic or pretraining decontamination."]
    if counts["empty_or_unidentified_transcripts"] or counts["empty_or_unidentified_sessions"]:
        gaps.append("Some retained empty/unidentified logs provided no auditable trajectory; counts are explicit.")
    manifest = {"schema": "synthetic-evaluation-corpus-v1", "entries": entries,
                "scope": {"config_ref": _ref(config_path), "task_manifest_ref": _ref(config["task_manifest"]),
                          "variant_manifest_ref": config["task_prompt_variants"],
                          "official_task_root": str(task_root.resolve()),
                          "artifact_roots": [str(root) for root in roots],
                          "public_messages_only": True, "exact_content_deduplication": True},
                "counts": dict(counts), "scope_gaps": gaps}
    reference = _write(destination / "manifest.json", manifest)
    return {"manifest_ref": reference, "counts": dict(counts), "scope_gaps": gaps}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="experiments/comparisons/user-paraphrase-comparison/config.json")
    parser.add_argument("--task-root", default="datasets/wildclawbench/tasks")
    parser.add_argument("--artifact-root", action="append", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    try:
        result = build_corpus(args.config, args.task_root, args.artifact_root, args.output_dir)
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(2, type(error).__name__ + ": evaluation corpus could not be frozen; no model was called.\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
