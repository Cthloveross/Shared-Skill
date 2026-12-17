"""Bind source usability review to the exact authored and executed task."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save

from .collect_tasks_v3 import SCHEMAS, SLOTS, _publication_lock, _publish
from .tasks_v3 import materialize_v3


def _path(value: object, base: Path) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Review evidence path is missing")
    path = (ROOT / value).resolve()
    if not path.is_relative_to(base.resolve()) or not path.is_file():
        raise ValueError("Review evidence path is missing or outside its pool")
    return path


def _pool(dataset: Path) -> tuple[dict, dict, Path, Path, Path, dict]:
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Review requires a synthetic task pool")
    manifest = json.loads((dataset / "dataset.json").read_text())
    kind = next((name for name, schema in SCHEMAS.items() if schema == manifest.get("schema")), None)
    if kind is None:
        raise ValueError("Unsupported task pool schema")
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or Path(run_id).name != run_id:
        raise ValueError("Invalid task pool run ID")
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    summary = json.loads((artifacts / "summary.json").read_text())
    if (summary.get("run_id") != run_id or summary.get("kind") != kind
            or summary.get("status") != manifest.get("status")):
        raise ValueError("Task pool manifest and summary differ")
    return manifest, summary, dataset, evidence, artifacts, {s["task_id"]: s for s in SLOTS[kind]()}


def _reuse_origin(row: dict, dataset: Path) -> tuple[Path, Path, dict] | None:
    reference = row.get("reused_from")
    if reference is None:
        return None
    if not isinstance(reference, str) or not reference or Path(reference).is_absolute():
        raise ValueError("Invalid reused source dataset")
    origin = (ROOT / reference).resolve()
    if origin == dataset.resolve() or not origin.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Reused source is outside an earlier task pool")
    manifest, summary, _, evidence, _, _ = _pool(origin)
    original = summary["cases"].get(row["task_id"])
    if (manifest.get("status") not in {"completed", "pending_review", "incomplete"}
            or summary.get("kind") != "source"
            or not isinstance(original, dict) or original.get("reused_from") is not None
            or row != {**original, "reused_from": reference}):
        raise ValueError("Reused source differs from its completed origin")
    return origin, evidence, original


def _current(row: dict, slot: dict, dataset: Path, evidence: Path) -> tuple[dict, dict]:
    if row.get("status") != "ready" or any(row.get(key) != value for key, value in slot.items()):
        raise ValueError("Only the current executed task can be reviewed")
    origin = _reuse_origin(row, dataset)
    if origin is not None:
        pool, prior_evidence, original = origin
        return _current(original, slot, pool, prior_evidence)
    task_path = _path(row.get("task_path"), dataset)
    author_path = _path(row.get("author_response_path"), evidence)
    execution_path = _path(row.get("execution_path"), evidence)
    grade_path = _path(row.get("grade_evidence_path"), evidence)
    task_raw, authored_raw, execution_raw, grade_raw = (
        path.read_bytes() for path in (task_path, author_path, execution_path, grade_path))
    task = json.loads(task_raw)
    if task != materialize_v3(slot, json.loads(authored_raw)):
        raise ValueError("Published task differs from its author response")
    execution = json.loads(execution_raw)
    executed_task = _path(str(Path(execution["task_source_path"]).parent / "task.json"), evidence)
    if json.loads(executed_task.read_text()) != task:
        raise ValueError("Published task differs from the task actually executed")
    grade = json.loads(grade_raw)
    result = execution.get("task_result") or {}
    if (execution.get("task_id") != task["task_id"]
            or execution.get("complete") is not True or execution.get("sealed") is not True
            or execution.get("real_execution") is not True
            or execution.get("target_skill_full_read") is not True
            or (result.get("status"), result.get("score")) not in {("pass", 1), ("fail", 0)}
            or grade.get("overall_score") != result.get("score")
            or not grade.get("checks") or grade.get("checks") != result.get("checks")
            or row.get("task_result") != result
            or (ROOT / execution["grade_evidence_path"]).resolve() != grade_path):
        raise ValueError("Clean execution, full skill read, or sealed grade is missing")
    return {"task_id": task["task_id"], "task_path": row["task_path"],
            "task_digest": hashlib.sha256(task_raw).hexdigest(),
            "author_digest": hashlib.sha256(authored_raw).hexdigest(),
            "execution_digest": hashlib.sha256(execution_raw).hexdigest(),
            "grade_digest": hashlib.sha256(grade_raw).hexdigest()}, task


def _ledger(evidence: Path, run_id: str) -> tuple[Path, list[dict]]:
    path = evidence / "task-grade-review.json"
    if not path.is_file():
        return path, []
    document = json.loads(path.read_text())
    if (document.get("schema") != "task-grade-review-v3"
            or document.get("run_id") != run_id
            or not isinstance(document.get("reviews"), list)):
        raise ValueError("Task-grade review ledger is invalid")
    return path, document["reviews"]


def _public_request(task: dict, requirement_id: str | None) -> str | None:
    if not isinstance(requirement_id, str) or not requirement_id:
        return None
    clauses = [item["text"] for item in task["authored_requirements"] if item["id"] == requirement_id]
    request = task["user_request"]
    if (len(clauses) == 1 and isinstance(clauses[0], str) and clauses[0].strip()
            and isinstance(request, str) and clauses[0].strip() in request):
        return request
    return None


def _latest_review(reviews: list[dict], binding: dict) -> dict | None:
    return next((item for item in reversed(reviews)
                 if all(item.get(key) == value for key, value in binding.items())), None)


def record(dataset: Path, task_id: str, status: str, reason: str, *,
           http_submission_requirement: str | None = None) -> dict:
    """Supply a requirement ID only after verifying that its public clause requests
    the specified local HTTP submission, including the destination and data in scope.
    The reviewer must establish this from the user's request, independently of any
    agent output, shared skill, receipt, or keyword match.
    """
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Review requires a synthetic task pool")
    with _publication_lock(dataset):
        manifest, summary, pool, evidence, artifacts, slots = _pool(dataset)
        if manifest["status"] in {"completed", "invalidated"}:
            raise ValueError("Completed or invalidated pool cannot be reviewed")
        if status not in {"pass", "fail", "unknown"} or not isinstance(reason, str) or len(reason.strip()) < 16:
            raise ValueError("Review needs a concrete pass/fail/unknown reason")
        slot = slots.get(task_id)
        if slot is None or task_id not in summary["cases"]:
            raise ValueError("Review task ID is outside the planned pool")
        if summary["cases"][task_id].get("reused_from") is not None:
            raise ValueError("Reused source keeps its original review")
        binding, task = _current(summary["cases"][task_id], slot, pool, evidence)
        ledger_path, reviews = _ledger(evidence, manifest["run_id"])
        review = {**binding, "status": status, "reason": reason.strip(), "reviewer": "agent_reviewed"}
        if http_submission_requirement is not None:
            if status != "pass" or _public_request(task, http_submission_requirement) is None:
                raise ValueError("HTTP submission review requires pass and one authored public clause")
            review["http_submission_requirement"] = http_submission_requirement
        reviews.append(review)
        save(ledger_path, {"schema": "task-grade-review-v3", "run_id": manifest["run_id"],
                           "reviews": reviews})
        if status != "pass":
            summary["cases"][task_id]["status"] = "review_failed" if status == "fail" else "review_unknown"
            summary["cases"][task_id]["reason"] = reason.strip()
            summary["status"] = "incomplete"
            _publish(pool, artifacts, summary, list(slots.values()))
        return review


def reviewed_http_request(dataset: Path, task_id: str) -> str | None:
    """Read the full public request authorized by the latest review of the current evidence."""
    try:
        manifest, summary, pool, evidence, _, slots = _pool(dataset)
        if manifest["status"] == "invalidated":
            return None
        origin = _reuse_origin(summary["cases"][task_id], pool)
        if origin is not None:
            return reviewed_http_request(origin[0], task_id)
        binding, task = _current(summary["cases"][task_id], slots[task_id], pool, evidence)
        _, reviews = _ledger(evidence, manifest["run_id"])
        review = _latest_review(reviews, binding)
        if review and review.get("status") == "pass" and review.get("reason"):
            return _public_request(task, review.get("http_submission_requirement"))
    except (FileNotFoundError, KeyError, ValueError):
        # Missing or mismatched evidence cannot establish public authorization.
        return None
    return None


def require_review(dataset: Path, task_ids: list[str], *, full: bool = False) -> None:
    manifest, summary, pool, evidence, _, slots = _pool(dataset)
    if manifest["status"] == "invalidated" or full and manifest["status"] != "completed":
        raise ValueError("Task pool review is incomplete or invalidated")
    if not task_ids or len(task_ids) != len(set(task_ids)) or full and set(task_ids) != set(slots):
        raise ValueError("Review request has missing or duplicate task IDs")
    _, reviews = _ledger(evidence, manifest["run_id"])
    for task_id in task_ids:
        slot = slots.get(task_id)
        if slot is None or task_id not in summary["cases"]:
            raise ValueError("Review request references an unknown task")
        current, _ = _current(summary["cases"][task_id], slot, pool, evidence)
        origin = _reuse_origin(summary["cases"][task_id], pool)
        if origin is not None:
            require_review(origin[0], [task_id])
            continue
        review = _latest_review(reviews, current)
        if not review or review.get("status") != "pass" or not review.get("reason"):
            raise ValueError(f"Source usability review missing: {task_id}")


def finalize(dataset: Path) -> dict:
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Review requires a synthetic task pool")
    with _publication_lock(dataset):
        manifest, summary, pool, _, artifacts, slots = _pool(dataset)
        if manifest["status"] not in {"pending_review", "incomplete"}:
            raise ValueError("Task pool is not awaiting review")
        if len(summary["cases"]) != len(slots) or any(
            row.get("status") != "ready" for row in summary["cases"].values()
        ):
            raise ValueError("Task pool does not contain every clean, ready execution")
        require_review(pool, list(slots))
        summary["status"] = "completed"
        _publish(pool, artifacts, summary, list(slots.values()))
        return {"status": "completed", "reviewed": len(slots)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("record", "finalize"))
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--task-id")
    parser.add_argument("--status", choices=("pass", "fail", "unknown"))
    parser.add_argument("--reason")
    parser.add_argument("--http-submission-requirement", metavar="ID",
                        help="Reviewed public requirement explicitly requesting the specified local HTTP submission")
    args = parser.parse_args()
    if args.command == "record":
        if not all((args.task_id, args.status, args.reason)):
            parser.error("record requires task-id, status and reason")
        result = record(args.dataset, args.task_id, args.status, args.reason,
                        http_submission_requirement=args.http_submission_requirement)
    else:
        if args.http_submission_requirement is not None:
            parser.error("--http-submission-requirement applies only to record")
        result = finalize(args.dataset)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
