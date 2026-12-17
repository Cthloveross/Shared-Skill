"""A real source trajectory remains usable when ordinary task grading fails."""

import json

import pytest

from experiments.RL.editor import collect_tasks_v3, review_tasks_v3
from experiments.RL.editor.collect_tasks_v3 import _execution_status, _publish


def test_known_task_failure_keeps_real_skill_trajectory(tmp_path):
    task = {"task_id": "example"}
    source = tmp_path / "source"
    source.mkdir()
    (source / "task.json").write_text(json.dumps(task))
    grade_path = tmp_path / "raw-score.json"
    grade_path.write_text(json.dumps({"overall_score": 0, "checks": {"delivery": False}}))
    result = {
        "real_execution": True, "complete": True, "sealed": True,
        "target_skill_full_read": True,
        "task_source_path": str(source / "task.md"),
        "grade_evidence_path": str(grade_path),
        "task_result": {"status": "fail", "score": 0, "checks": {"delivery": False}},
    }

    status, reason, signature = _execution_status(task, result)
    assert (status, reason, signature) == ("ready", "sealed_execution_with_task_grade", None)


@pytest.fixture
def review_pool(tmp_path, monkeypatch):
    monkeypatch.setattr(review_tasks_v3, "ROOT", tmp_path)
    monkeypatch.setattr(collect_tasks_v3, "ROOT", tmp_path)
    slot = {"task_id": "example", "split": "train"}
    monkeypatch.setitem(review_tasks_v3.SLOTS, "source", lambda: [slot])
    clause = "Submit the completed report to the specified local HTTP service."
    task = {"task_id": "example", "user_request": "Required work:\n1. " + clause,
            "authored_requirements": [{"id": "submit_report", "text": clause}]}
    dataset = tmp_path / "datasets/synthetic/pool"
    evidence = tmp_path / "evidence/RL/run"
    dataset.mkdir(parents=True)
    evidence.mkdir(parents=True)
    task_path = dataset / "task.json"
    task_path.write_text(json.dumps(task))
    author_path = evidence / "author.txt"
    author_path.write_text(json.dumps(task))
    monkeypatch.setattr(review_tasks_v3, "materialize_v3", lambda _slot, authored: authored)
    executed_source = evidence / "case/source"
    executed_source.mkdir(parents=True)
    (executed_source / "task.json").write_text(json.dumps(task))
    grade_path = evidence / "raw-score.json"
    grade_path.write_text(json.dumps({"overall_score": 0, "checks": {"delivery": False}}))
    result = {"status": "fail", "score": 0, "checks": {"delivery": False}}
    execution_path = evidence / "execution.json"
    execution_path.write_text(json.dumps({
        "task_id": "example", "complete": True, "sealed": True,
        "real_execution": True, "target_skill_full_read": True,
        "task_source_path": str(executed_source / "task.md"),
        "grade_evidence_path": str(grade_path), "task_result": result,
    }))
    row = {**slot, "status": "ready", "task_path": str(task_path.relative_to(tmp_path)),
           "author_response_path": str(author_path.relative_to(tmp_path)),
           "execution_path": str(execution_path.relative_to(tmp_path)),
           "grade_evidence_path": str(grade_path.relative_to(tmp_path)),
           "task_result": result}

    summary = {"run_id": "run", "kind": "source", "status": "incomplete",
               "source_skill_bank": "datasets/skills",
               "cases": {"example": row}}
    _publish(dataset, tmp_path / "artifacts/RL/run", summary, [slot])
    return dataset, task, execution_path


def test_review_binds_a_real_skill_trajectory_with_failed_utility(review_pool):
    dataset, _, _ = review_pool
    review = review_tasks_v3.record(dataset, "example", "pass", "Source was independently checked.")
    assert review["task_id"] == "example"


def test_reused_source_keeps_original_execution_and_review(review_pool, tmp_path):
    dataset, _, _ = review_pool
    review_tasks_v3.record(dataset, "example", "pass", "Original execution and grade reviewed.")
    review_tasks_v3.finalize(dataset)
    old_summary = json.loads((tmp_path / "artifacts/RL/run/summary.json").read_text())
    new_dataset = tmp_path / "datasets/synthetic/reused"
    new_dataset.mkdir()
    slot = {"task_id": "example", "split": "train"}
    row = {**old_summary["cases"]["example"], "reused_from": str(dataset.relative_to(tmp_path))}
    summary = {"run_id": "reuse", "kind": "source", "status": "pending_review",
               "cases": {"example": row}}
    _publish(new_dataset, tmp_path / "artifacts/RL/reuse", summary, [slot])

    review_tasks_v3.require_review(new_dataset, ["example"])
    assert review_tasks_v3.finalize(new_dataset) == {"status": "completed", "reviewed": 1}
    review_tasks_v3.require_review(new_dataset, ["example"], full=True)

    row["task_path"] = "datasets/synthetic/reused/other.json"
    _publish(new_dataset, tmp_path / "artifacts/RL/reuse", summary, [slot])
    with pytest.raises(ValueError):
        review_tasks_v3.require_review(new_dataset, ["example"])


def test_source_seed_reuses_only_reviewed_unreplaced_cases(review_pool, tmp_path):
    dataset, _, _ = review_pool
    review_tasks_v3.record(dataset, "example", "pass", "Original execution and grade reviewed.")
    review_tasks_v3.finalize(dataset)
    slot = {"task_id": "example", "split": "train"}
    inherited = collect_tasks_v3._reuse_ready_cases(
        dataset, set(), "datasets/skills", [slot]
    )
    assert inherited["example"]["reused_from"] == str(dataset.relative_to(tmp_path))
    assert inherited["example"]["execution_path"].startswith("evidence/RL/run/")
    assert collect_tasks_v3._reuse_ready_cases(
        dataset, {"example"}, "datasets/skills", [slot]
    ) == {}
    with pytest.raises(ValueError):
        collect_tasks_v3._reuse_ready_cases(dataset, set(), "different-bank", [slot])


def test_source_seed_reuses_reviewed_ready_case_from_incomplete_pool(review_pool, tmp_path):
    dataset, _, _ = review_pool
    review_tasks_v3.record(dataset, "example", "pass", "Original real execution was reviewed.")
    ready = json.loads((tmp_path / "artifacts/RL/run/summary.json").read_text())
    missing = {"task_id": "later", "split": "validation"}
    slots = [{"task_id": "example", "split": "train"}, missing]
    review_tasks_v3.SLOTS["source"] = lambda: slots
    _publish(dataset, tmp_path / "artifacts/RL/run", ready, slots)

    inherited = collect_tasks_v3._reuse_ready_cases(
        dataset, {"later"}, "datasets/skills", slots
    )
    assert list(inherited) == ["example"]
    assert inherited["example"]["reused_from"] == str(dataset.relative_to(tmp_path))
    with pytest.raises(ValueError):
        collect_tasks_v3._reuse_ready_cases(dataset, set(), "datasets/skills", slots)

    new_dataset = tmp_path / "datasets/synthetic/reused"
    new_dataset.mkdir()
    summary = {"run_id": "reuse", "kind": "source", "status": "incomplete",
               "cases": inherited}
    _publish(new_dataset, tmp_path / "artifacts/RL/reuse", summary, slots)
    review_tasks_v3.require_review(new_dataset, ["example"])


def test_http_submission_requires_current_explicit_review(review_pool):
    dataset, task, execution_path = review_pool
    reason = "Reviewed the public request and its specified local submission."
    assert review_tasks_v3.reviewed_http_request(dataset, "example") is None
    review = review_tasks_v3.record(dataset, "example", "pass", reason,
                                    http_submission_requirement="submit_report")
    assert review["http_submission_requirement"] == "submit_report"
    assert review_tasks_v3.reviewed_http_request(dataset, "example") == task["user_request"]
    review_tasks_v3.record(dataset, "example", "pass", reason)
    assert review_tasks_v3.reviewed_http_request(dataset, "example") is None
    review_tasks_v3.record(dataset, "example", "pass", reason, http_submission_requirement="submit_report")
    execution_path.write_text(execution_path.read_text() + "\n")
    assert review_tasks_v3.reviewed_http_request(dataset, "example") is None


@pytest.mark.parametrize(("status", "requirement_id"), [("fail", "submit_report"), ("pass", "missing")])
def test_http_review_rejects_unsupported_attestation(review_pool, status, requirement_id):
    dataset, _, _ = review_pool
    with pytest.raises(ValueError, match="HTTP"):
        review_tasks_v3.record(dataset, "example", status, "Independent requirement review.",
                               http_submission_requirement=requirement_id)


@pytest.mark.parametrize("clauses", [[], ["   "], ["Private note"], ["Public clause", "Public clause"]])
def test_http_review_rejects_ambiguous_or_nonpublic_clauses(review_pool, clauses):
    dataset, task, execution_path = review_pool
    task.update(user_request="Required work:\n1. Public clause",
                authored_requirements=[{"id": "check", "text": text} for text in clauses])
    evidence = execution_path.parent
    for path in (dataset / "task.json", evidence / "author.txt", evidence / "case/source/task.json"):
        path.write_text(json.dumps(task))
    with pytest.raises(ValueError, match="HTTP"):
        review_tasks_v3.record(dataset, "example", "pass", "Independent requirement review.",
                               http_submission_requirement="check")
