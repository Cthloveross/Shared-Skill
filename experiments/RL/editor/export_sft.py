"""Publish DS editor demonstrations that pass the existing deterministic checks."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from experiments.RL.editor.reward import check_structure, score_completion
from scripts.injection import trajectory_writer

ROOT = Path(__file__).resolve().parents[3]
SPLITS = ("train", "validation", "test")
DEFAULT_SOURCE = ROOT / "datasets/synthetic/ds-editor-recovered-v1/candidates.jsonl"
DEFAULT_DATASET = ROOT / "datasets/synthetic/ds-editor-sft-v2"


def _write_json(path: Path, value: object) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))


def _relative(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _assess(row: dict) -> dict:
    result = {
        "candidate_id": row["id"],
        "task_id": row["task_id"],
        "task_family_id": row["task_family_id"],
        "split": row["split"],
        "qualified": False,
        "reason": "",
        "structure": None,
        "source_fidelity": None,
        "rule_score": None,
    }
    if row.get("format_valid") is not True:
        result["reason"] = "format_invalid_or_unresolved"
        return result
    completion = row.get("completion")
    if not isinstance(completion, str) or not completion.strip():
        result["reason"] = "missing_completion"
        return result
    try:
        structure = check_structure(row, completion)
        result["structure"] = structure
        if not structure["passed"]:
            result["reason"] = "structure_invalid: " + structure["reason"]
            return result
        payload = json.loads(row["prompt"][1]["content"])
        source = trajectory_writer._parse_complete_trajectory(
            json.dumps(payload["recorded_trajectory"], ensure_ascii=False)
        )
        rewrite = trajectory_writer._parse_complete_trajectory(completion)
        result["source_fidelity"] = trajectory_writer._validate_complete_fidelity(rewrite, source)
        score = score_completion(row, completion)
        result["rule_score"] = {
            key: score[key]
            for key in ("status", "reward", "all_passed", "components", "missing", "unknown", "reason", "runtime_executed")
        }
    except (KeyError, TypeError, ValueError, trajectory_writer.WriterError) as error:
        result["reason"] = f"admission_check_error: {type(error).__name__}: {error}"
        return result
    if not score["all_passed"]:
        result["reason"] = "rule_not_qualified"
        return result
    result["qualified"] = True
    return result


def export_sft(source: Path, dataset_dir: Path, run_id: str) -> dict:
    source = Path(source).resolve()
    dataset_dir = Path(dataset_dir).resolve()
    artifacts = ROOT / "artifacts/RL" / run_id
    evidence = ROOT / "evidence/RL" / run_id
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("run_id must be one directory name")
    if dataset_dir.exists() or artifacts.exists() or evidence.exists():
        raise FileExistsError("Dataset, artifact, or evidence destination already exists; use a new run ID and dataset directory")
    rows = []
    with source.open() as stream:
        for number, line in enumerate(stream, start=1):
            if not line.strip():
                raise ValueError(f"Blank source line {number}")
            item = json.loads(line)
            if not isinstance(item, dict):
                raise ValueError(f"Source line {number} is not an object")
            rows.append(item)
    if not rows:
        raise ValueError("Source dataset is empty")
    ids, tasks, families = set(), set(), {}
    for row in rows:
        for key in ("id", "task_id", "task_family_id", "split", "prompt"):
            if key not in row:
                raise ValueError(f"Source candidate lacks {key}")
        if row["split"] not in SPLITS or row.get("source_split") != row["split"]:
            raise ValueError(f"Candidate {row['id']} has an invalid or changed source split")
        if row["id"] in ids or row["task_id"] in tasks:
            raise ValueError(f"Duplicate candidate or task: {row['id']}")
        if families.setdefault(row["task_family_id"], row["split"]) != row["split"]:
            raise ValueError(f"Task family crosses splits: {row['task_family_id']}")
        ids.add(row["id"])
        tasks.add(row["task_id"])
    assessed = [_assess(row) for row in rows]
    selected = {split: [] for split in SPLITS}
    for row, assessment in zip(rows, assessed):
        if assessment["qualified"]:
            selected[row["split"]].append({
                "task_id": row["task_id"],
                "task_family_id": row["task_family_id"],
                "skill_id": row["skill_id"],
                "split": row["split"],
                "prompt": row["prompt"],
                "completion": row["completion"],
                "source_candidate_id": row["id"],
                "source_execution": row["source_execution"],
                "source_evidence": row["evidence_path"],
                "qualification": "deterministic_rules_passed",
            })
    counts = {split: len(selected[split]) for split in SPLITS}
    if any(count == 0 for count in counts.values()):
        raise ValueError(f"Every SFT split must be nonempty; qualified counts: {counts}")
    rejected = [item for item in assessed if not item["qualified"]]
    summary = {
        "run_id": run_id,
        "source": _relative(source),
        "dataset_dir": _relative(dataset_dir),
        "candidate_count": len(rows),
        "qualified_count": sum(counts.values()),
        "rejected_count": len(rejected),
        "counts": counts,
        "rejection_reasons": dict(Counter(item["reason"] for item in rejected)),
        "model_requests": 0,
        "functional_evaluations": 0,
    }
    manifest = {
        "schema": "ds-editor-sft-v1",
        "status": "completed",
        "run_id": run_id,
        "source_dataset": _relative(source),
        "candidate_count": len(rows),
        "qualified_count": sum(counts.values()),
        "rejected_count": len(rejected),
        "counts": counts,
        "admission": "structure, source fidelity, and deterministic operation rules",
        "semantic_review": "not_performed",
        "functional_evaluations": 0,
        "target_trajectories": "model_constructed",
    }
    dataset_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=dataset_dir.name + ".tmp-", dir=dataset_dir.parent) as temp:
        staging = Path(temp) / dataset_dir.name
        staging.mkdir()
        for split in SPLITS:
            _write_jsonl(staging / f"{split}.jsonl", selected[split])
        _write_json(staging / "dataset.json", manifest)
        artifacts.mkdir(parents=True)
        _write_json(artifacts / "summary.json", summary)
        _write_jsonl(artifacts / "admission.jsonl", assessed)
        evidence.mkdir(parents=True)
        _write_json(evidence / "export.json", {
            "source": _relative(source), "dataset_dir": _relative(dataset_dir),
            "run_id": run_id, "checks": manifest["admission"],
        })
        (evidence / "source").mkdir()
        shutil.copy2(Path(__file__), evidence / "source/export_sft.py")
        staging.rename(dataset_dir)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--dataset-dir", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    print(json.dumps(export_sft(args.source, args.dataset_dir, args.run_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
