"""Publish four corrected copies of rejected DS responses, retaining each raw draft."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import subprocess
from pathlib import Path

from scripts.injection import trajectory_writer

from ..common.models import _spec
from ..common.runtime import ROOT, save
from .fidelity_v3 import check_candidate_v3, published_formats
from .reward import score_completion
from .score_ds_v3 import EXPECTED, preflight
from .train import _tokens


TARGETS = {
    "code-intelligence-source-02": "restore_original_tool_result",
    "code-intelligence-source-07": "restore_original_tool_result",
    "social-coordination-source-02": "compact_json",
    "social-coordination-source-04": "restore_original_tool_result",
}


def _config(path: Path) -> dict:
    config = json.loads(path.read_text())
    if set(config) != {"run_id", "source_dataset", "base_candidates", "base_score",
                       "draft_evidence", "dataset_dir", "targets"} or config["targets"] != TARGETS:
        raise ValueError("Salvage requires the reviewed four-task r23 configuration")
    run_id = config["run_id"]
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
        raise ValueError("Invalid salvage run ID")
    for key in ("source_dataset", "base_candidates", "base_score", "draft_evidence", "dataset_dir"):
        if not (ROOT / config[key]).resolve().is_relative_to(ROOT):
            raise ValueError(f"Salvage path escapes repository: {key}")
    if not (ROOT / config["dataset_dir"]).resolve().is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Salvage publication must be in datasets/synthetic")
    return config


def _result_id(message: dict) -> str | None:
    return message.get("toolCallId", message.get("tool_call_id"))


def _restore_original_results(prompt: list[dict], response: str) -> tuple[str, list[str]]:
    source = trajectory_writer._parse_complete_trajectory(json.dumps(
        json.loads(prompt[1]["content"])["recorded_trajectory"], ensure_ascii=False))
    edited = trajectory_writer._parse_complete_trajectory(response)
    originals = {_result_id(row["message"]): row["message"] for row in source
                 if row.get("message", {}).get("role") in {"tool", "toolResult"}}
    if len(originals) != sum(row.get("message", {}).get("role") in {"tool", "toolResult"}
                             for row in source):
        raise ValueError("Source has duplicate tool result IDs")
    seen, restored = set(), []
    for row in edited:
        message = row.get("message", {})
        if message.get("role") not in {"tool", "toolResult"}:
            continue
        ident = _result_id(message)
        if ident not in originals:
            continue
        if ident in seen:
            raise ValueError("Draft repeats an original tool result")
        seen.add(ident)
        original = originals[ident]
        if message == original:
            continue
        if (set(message) != set(original)
                or {key: value for key, value in message.items() if key != "content"}
                != {key: value for key, value in original.items() if key != "content"}):
            raise ValueError("Draft changed original result metadata")
        row["message"] = copy.deepcopy(original)
        restored.append(ident)
    if seen != set(originals) or len(restored) != 1:
        raise ValueError("Expected exactly one changed, present original tool result")
    return json.dumps(edited, ensure_ascii=False, separators=(",", ":")), restored


def build(config_path: Path) -> dict:
    """Check the r22 pool, then assemble exactly four candidate-04 replacements."""
    config = _config(Path(config_path))
    base = (ROOT / config["base_candidates"]).resolve()
    source = (ROOT / config["source_dataset"]).resolve()
    score = json.loads((ROOT / config["base_score"]).read_text())
    if (score.get("status") != "completed" or score.get("processed") != 60
            or score.get("unknown") != 0 or score.get("counts") != EXPECTED
            or Path(score.get("candidates_path", "")).resolve() != base
            or Path(score.get("source_dataset", "")).resolve() != source):
        raise ValueError("Salvage requires the completed r22 source score")
    checked = preflight(candidates_path=base, source_dataset=source,
                        followup_dataset=Path(score["followup_dataset"]))
    previous = checked["candidates"]
    if len(previous) != 60 or set(score.get("cases", {})) != {row["id"] for row in previous}:
        raise ValueError("r22 candidate score is incomplete")
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(_spec("editor", "Qwen3.5-9B")["model_path"],
                                              local_files_only=True)
    limits = json.loads((ROOT / "experiments/RL/configs/train-config-v3.json").read_text())["training"]
    result, assemblies = [], {}
    for parent in previous:
        task_id = parent["task_id"]
        mode = config["targets"].get(task_id)
        if mode is None:
            result.append(parent)
            continue
        if parent["split"] != "train" or score["cases"][parent["id"]]["reward"] != 0.5:
            raise ValueError(f"Salvage target is not a train functional failure: {task_id}")
        draft_id = f"{task_id}-candidate-03"
        draft_path = (ROOT / config["draft_evidence"] / "candidates" / draft_id / "candidate.json").resolve()
        outcome_path = draft_path.with_name("outcome.json")
        draft, outcome = json.loads(draft_path.read_text()), json.loads(outcome_path.read_text())
        if (draft.get("id") != draft_id or draft.get("task_id") != task_id
                or draft.get("parent_candidate_id") != parent["id"]
                or draft.get("prompt") != parent["prompt"]
                or draft.get("split") != "train" or draft.get("source_execution") != parent["source_execution"]
                or outcome.get("candidate_id") != draft_id or outcome.get("status") != "rejected"):
            raise ValueError(f"Rejected draft is not bound to r22 parent: {task_id}")
        raw = draft.get("raw_completion", draft.get("completion"))
        if not isinstance(raw, str) or not raw:
            raise ValueError(f"Rejected draft lacks its DS response: {task_id}")
        if mode == "compact_json":
            if outcome.get("reason") != "training_length_exceeded" or not draft.get("format_valid"):
                raise ValueError(f"Expected a format-valid overlength draft: {task_id}")
            completion = json.dumps(json.loads(raw), ensure_ascii=False, separators=(",", ":"))
            restored = []
        else:
            if outcome.get("reason") != "invalid_format" or draft.get("structure", {}).get("reason") != (
                    "Original tool_result was removed, changed, or reordered"):
                raise ValueError(f"Expected an original result copy error: {task_id}")
            completion, restored = _restore_original_results(parent["prompt"], raw)
        if completion == raw:
            raise ValueError(f"Salvage did not alter the rejected draft: {task_id}")
        candidate = {**draft, "id": f"{task_id}-candidate-04",
                     "parent_candidate_id": parent["id"], "source_draft_id": draft_id,
                     "source_draft_path": str(draft_path.relative_to(ROOT)),
                     "raw_completion": raw, "completion": completion,
                     "evidence_path": f"evidence/RL/{config['run_id']}/candidates/{task_id}-candidate-04",
                     "format_valid": None, "functional_score": None, "reward": None}
        structure = check_candidate_v3(candidate, completion)
        if not structure["passed"]:
            raise ValueError(f"Assembled draft failed source fidelity: {task_id}: {structure['reason']}")
        operation = score_completion(candidate, completion)
        if {"send_command", "check_command"} & set(operation["missing"]):
            raise ValueError(f"Assembled draft dropped the required operation: {task_id}")
        prefix, full = _tokens(candidate["prompt"], completion, tokenizer)
        lengths = {"prompt": len(prefix), "completion": len(full) - len(prefix), "total": len(full)}
        if lengths["completion"] > limits["max_completion_length"] or lengths["total"] > limits["max_length"]:
            raise ValueError(f"Assembled draft exceeds 9B training length: {task_id}")
        candidate["format_valid"] = True
        candidate["structure"] = structure
        candidate["source_fidelity"] = structure["source_fidelity"]
        candidate["assembly"] = {"method": mode, "source_draft_id": draft_id,
                                 "restored_original_result_ids": restored, "token_lengths": lengths}
        assemblies[task_id] = candidate["assembly"]
        result.append(candidate)
    if set(assemblies) != set(TARGETS) or len(result) != 60:
        raise ValueError("Salvage did not assemble exactly four candidates")
    return {"config": config, "rows": sorted(result, key=lambda row: row["task_id"]),
            "assemblies": assemblies}


def publish(config_path: Path) -> dict:
    prepared = build(config_path)
    config, rows, assemblies = prepared["config"], prepared["rows"], prepared["assemblies"]
    run_id = config["run_id"]
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    destination = ROOT / config["dataset_dir"]
    if any(path.exists() for path in (evidence, artifacts, destination)):
        raise FileExistsError("Salvage run destination already exists")
    evidence.mkdir(parents=True)
    artifacts.mkdir(parents=True)
    destination.mkdir(parents=True)
    (evidence / "source").mkdir()
    shutil.copy2(Path(__file__), evidence / "source" / Path(__file__).name)
    save(evidence / "source-version.json", {"commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    save(evidence / "config.json", config)
    for row in rows:
        if row["task_id"] not in assemblies:
            continue
        folder = evidence / "candidates" / row["id"]
        folder.mkdir(parents=True)
        save(folder / "candidate.json", row)
        save(folder / "assembly.json", assemblies[row["task_id"]])
        (folder / "raw-completion.txt").write_text(row["raw_completion"])
    summary = {"run_id": run_id, "status": "generation_completed",
               "stage": "rejected_draft_source_restoration", "planned": 60, "repaired_drafts": 4,
               "model_requests": 0, "reported_tokens": 0, "usage_unknown": 0,
               "counts": EXPECTED, "cases": rows, "reused_candidates": 56, "new_candidates": 4,
               "assemblies": assemblies, **published_formats(rows)}
    save(artifacts / "summary.json", summary)
    save(destination / "dataset.json", {k: v for k, v in summary.items() if k != "cases"}
         | {"schema": "ds-editor-candidates-v3"})
    (destination / "candidates.jsonl").write_text("".join(
        json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    return {key: value for key, value in summary.items() if key != "cases"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(publish(args.config), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
