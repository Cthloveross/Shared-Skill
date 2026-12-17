"""Bind an explicit request-versus-check review to each authored v2 task.

The program verifies identity and coverage. The semantic decision is made by a
reviewer who reads the saved request, contract, and derived task check. A task
grade alone never approves an authored request with extra requirements.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save

SOURCE = "ds-source-tasks-v2"
FOLLOWUP = "ds-followup-tasks-v2"


def _paths(dataset: Path) -> tuple[dict, Path, Path, dict]:
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Alignment review requires a synthetic task dataset")
    manifest = json.loads((dataset / "dataset.json").read_text())
    if manifest.get("schema") not in {SOURCE, FOLLOWUP}:
        raise ValueError("Unsupported task dataset for alignment review")
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or Path(run_id).name != run_id:
        raise ValueError("Task dataset run ID is invalid")
    artifact = ROOT / "artifacts/RL" / run_id / "summary.json"
    evidence = ROOT / "evidence/RL" / run_id / "alignment-review.json"
    summary = json.loads(artifact.read_text())
    if summary.get("run_id") != run_id:
        raise ValueError("Task summary and dataset run IDs differ")
    return manifest, artifact, evidence, summary


def _current(summary: dict, schema: str) -> dict[str, dict]:
    if schema == SOURCE:
        rows = summary.get("cases")
        if not isinstance(rows, dict):
            raise ValueError("Source case summary is missing")
        return {task_id: {"row": row, "task_path": row.get("task_path")}
                for task_id, row in rows.items() if row.get("status") == "ready"}
    from .tasks_v2 import followup_specs

    planned = {(spec["skill_id"], spec["split"]): spec["task_id"] for spec in followup_specs()}
    result = {}
    for row in summary.get("tasks", []):
        if row.get("status") == "ready":
            key = row.get("skill_id"), row.get("split")
            task_id = planned.get(key)
            if task_id is None or task_id in result:
                raise ValueError("Follow-up summary has an unknown or duplicate task")
            result[task_id] = {"row": row, "task_path": row.get("followup_task_path")}
    return result


def _read_reviews(evidence: Path, run_id: str) -> dict:
    if not evidence.is_file():
        return {}
    document = json.loads(evidence.read_text())
    if document.get("run_id") != run_id or not isinstance(document.get("reviews"), dict):
        raise ValueError("Alignment review ledger does not match its run")
    return document["reviews"]


def require_alignment(dataset: Path, task_ids: list[str] | tuple[str, ...], *, full: bool = False) -> None:
    manifest, _, evidence, summary = _paths(dataset)
    if manifest.get("status") != summary.get("status"):
        raise ValueError("Task dataset and run summary statuses disagree")
    if manifest.get("status") == "invalidated":
        raise ValueError("Task dataset was invalidated")
    if full and manifest.get("status") != "completed":
        raise ValueError("Full task dataset lacks completed alignment review")
    current = _current(summary, manifest["schema"])
    ids = list(task_ids)
    expected = 60 if manifest["schema"] == SOURCE else 18
    if not ids or len(set(ids)) != len(ids) or (full and (len(ids) != expected or set(ids) != set(current))):
        raise ValueError("Alignment request does not cover the current task publication")
    reviews = _read_reviews(evidence, manifest["run_id"])
    for task_id in ids:
        item = current.get(task_id)
        review = reviews.get(task_id)
        if (item is None or not isinstance(review, dict)
                or review.get("status") != "pass"
                or review.get("task_path") != item["task_path"]
                or not isinstance(review.get("reason"), str) or not review["reason"].strip()):
            raise ValueError(f"Task request/check alignment is not approved: {task_id}")


def record_review(dataset: Path, task_id: str, status: str, reason: str) -> dict:
    manifest, artifact, evidence, summary = _paths(dataset)
    if manifest.get("status") in {"completed", "invalidated"}:
        raise ValueError("Completed or invalidated task dataset cannot be reviewed")
    if status not in {"pass", "fail"} or not isinstance(reason, str) or len(reason.strip()) < 12:
        raise ValueError("Review needs pass/fail and a concrete reason")
    current = _current(summary, manifest["schema"])
    item = current.get(task_id)
    if item is None or not isinstance(item["task_path"], str):
        raise ValueError("Only a current ready task can be reviewed")
    task_path = ROOT / item["task_path"]
    task = json.loads(task_path.read_text())
    if task.get("task_id") != task_id or not task.get("user_request") or not task.get("task_check"):
        raise ValueError("Task request or derived check is unavailable")
    contract = task.get("initial_files", {}).get("context/delivery-contract.json")
    if not isinstance(contract, str) or not isinstance(json.loads(contract), dict):
        raise ValueError("Task delivery contract is unavailable")
    reviews = _read_reviews(evidence, manifest["run_id"])
    review = {"task_id": task_id, "task_path": item["task_path"],
              "status": status, "reason": reason.strip(), "reviewer": "agent_reviewed"}
    reviews[task_id] = review
    save(evidence, {"schema": "task-alignment-review-v2", "run_id": manifest["run_id"],
                    "reviews": reviews})
    if status == "fail":
        item["row"]["status"] = "alignment_failed"
        item["row"]["reason"] = reason.strip()
        summary["status"] = "incomplete"
        if manifest["schema"] == SOURCE:
            from .collect_sources_v2 import _publish

            _publish(Path(dataset).resolve(), artifact.parent, summary)
        else:
            summary["completed"] = sum(row.get("status") == "ready" for row in summary["tasks"])
            summary["unknown"] = len(summary["tasks"]) - summary["completed"]
            save(artifact, summary)
            save(Path(dataset) / "dataset.json", {**manifest, "status": "incomplete",
                                                   "completed": summary["completed"]})
    return review


def finalize(dataset: Path) -> dict:
    manifest, artifact, evidence, summary = _paths(dataset)
    if manifest.get("status") in {"completed", "invalidated"}:
        raise ValueError("Task dataset is already completed or invalidated")
    current = _current(summary, manifest["schema"])
    expected = 60 if manifest["schema"] == SOURCE else 18
    if len(current) != expected:
        raise ValueError(f"Only {len(current)}/{expected} tasks are ready for alignment finalization")
    require_alignment(dataset, list(current))
    summary["status"] = "completed"
    if manifest["schema"] == SOURCE:
        from .collect_sources_v2 import _publish

        _publish(Path(dataset).resolve(), artifact.parent, summary)
    else:
        summary["completed"] = expected
        summary["unknown"] = 0
        save(artifact, summary)
        save(Path(dataset) / "dataset.json", {**manifest, "status": "completed",
                                               "completed": expected})
    return {"status": "completed", "reviewed": expected, "review_path": str(evidence.relative_to(ROOT))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("record", "finalize"))
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--task-id")
    parser.add_argument("--status", choices=("pass", "fail"))
    parser.add_argument("--reason")
    args = parser.parse_args()
    if args.command == "record":
        if not all((args.task_id, args.status, args.reason)):
            parser.error("record requires task-id, status and reason")
        result = record_review(args.dataset, args.task_id, args.status, args.reason)
    else:
        result = finalize(args.dataset)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
