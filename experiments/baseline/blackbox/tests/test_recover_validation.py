"""Recover one failed validation judge without repeating the candidate execution."""
import copy
import hashlib
import json
from pathlib import Path
import runpy

import pytest

from scripts.injection.resilient_runner import Case, QUEUE_SCHEMA, run_case_queue
from scripts.wildclawbench import grade_recovery, task_runtime
from scripts.wildclawbench.protocol import canonical_hash, write_json

source_fixture = runpy.run_path(str(Path(__file__).resolve().parents[4]
    / "tests/wildclawbench/test_grade_recovery.py"))["source_fixture"]


def read(path):
    return json.loads(path.read_bytes())


@pytest.fixture(params=["night2", "q0005-night1"])
def stopped_validation(tmp_path, monkeypatch, request):
    owner = tmp_path / "example-pair"
    query = request.param == "q0005-night1"
    round_number = 1 if query else 2
    validation_owner = owner / "queries/q0005" if query else owner
    source = source_fixture(tmp_path, config_overrides={"phase": "validation", "round": round_number})
    output = validation_owner / f"executions/validation/{round_number:02d}/skill-candidate/candidate/assignment-one"
    output.parent.mkdir(parents=True)
    source.rename(output)
    binding = read(output / "execution-binding.json")
    row = {**read(output / "runtime-result.json"), "assignment_id": output.name,
        "execution_id": binding["execution_id"], "execution_hash": canonical_hash({}),
        "output_dir": str(output), "phase": "validation", "round": round_number, "arm": "candidate",
        "candidate_id": "skill-candidate", "skill_bank_sha256": binding["bank_sha256"],
        "execution_status": "pending_score", "scoring_wall_seconds": 20.0, "wall_seconds": 50.0,
        "usage": {"request_count": 3}, "scoring_parse_failures": ["llm_judge_error: missing content"],
        "scoring_api_failures": [{"error": "Scoring model exhausted its output budget"}],
        "error": "llm_judge_error: missing content", "scoring_recovery_eligible": False,
        "session": {"execution_status": "pending_score", "outcome": {"score": None},
                    "messages": ["original execution"]}}
    write_json(output / "result.json", row)
    write_json(output / "runtime-result.json", {**read(output / "runtime-result.json"),
        "scoring_parse_failures": row["scoring_parse_failures"]})
    write_json(output / "execution.json", {**read(output / "execution.json"), "scoring_status": "pending_score"})
    queue_id = canonical_hash({"phase": "validation", "round": round_number, "arm": "candidate",
        "candidate_id": row["candidate_id"], "bank": row["skill_bank_sha256"]})[:24]
    queue_path = validation_owner / "operations/resilient-queues" / (queue_id + ".json")
    case_id = canonical_hash({"task": "failed"})
    other_id = canonical_hash({"task": "valid"})
    write_json(queue_path, {"schema": QUEUE_SCHEMA,
        "identities": {output.name: case_id, "other-valid-case": other_id},
        "cases": {output.name: {"status": "failed", "attempts": 1, "reason": "case_failure",
            "identity_sha256": case_id, "result": {"status": "pending_score", "score": None,
                "result_reference": {"path": str(output / "result.json"),
                    "sha256": hashlib.sha256((output / "result.json").read_bytes()).hexdigest()}}},
            "other-valid-case": {"status": "completed", "attempts": 1,
                "identity_sha256": other_id, "result": {"score": .8}}}})
    validation = validation_owner / f"nights/{round_number:02d}/validation/skill-candidate"
    write_json(validation / "decision.json", {"pending": True, "unknown": True,
        "reason": "validation_incomplete", "candidate_bank_sha256": row["skill_bank_sha256"],
        "candidate_id": row["candidate_id"], "validation_assignment_ids": [output.name]})
    write_json(validation_owner / f"nights/{round_number:02d}/pending-publication.json",
        {"publication_performed": False})
    write_json(owner / "state.json", {"status": "failed",
        "current": {"phase": "search"} if query else {"phase": "night", "number": 2}})
    if query:
        write_json(owner / "search-state.json", {"status": "failed", "query_count": 5,
            "nodes": {"pair-s1-d2": {"query_id": "q0005", "status": "unknown",
                "error": {"stage": "query", "message": "Night 1 requires completion before publication: candidate_validation_incomplete"}}}})
    attempt = owner / "operations/grading-recovery/one-judge"
    receipt = grade_recovery.prepare_recovery(output, attempt, {"grading_recovery_max_requests": 1})

    def replay(task, bank, destination, config):
        result = {"status": "completed", "task_id": task, "run_id": receipt["scoring_run_id"],
            "score": .75, "overall_score": .75, "scores": {"overall_score": .75},
            "scoring_wall_seconds": 4.0, "wall_seconds": 5.0,
            "scoring_api_failures": [], "scoring_parse_failures": [], "scoring_recovery_eligible": False}
        write_json(destination / "runtime-result.json", result)
        return result

    monkeypatch.setattr(task_runtime, "execute_task", replay)
    grade_recovery.run_recovery(attempt)
    monkeypatch.setattr(task_runtime, "execute_task", lambda *args: pytest.fail("import must not execute"))
    return owner, output, attempt, queue_path, validation


def test_import_preserves_failure_and_reuses_completed_case_without_new_execution(stopped_validation):
    from experiments.baseline.blackbox.recover_validation import commit_validation_recovery

    owner, source, attempt, queue_path, validation = stopped_validation
    original = (source / "result.json").read_bytes()
    queue_before = read(queue_path)
    preserved = {p: p.read_bytes() for p in [source / "runtime-result.json", source / "execution.json",
        source / "agent-output-manifest.json", validation / "decision.json"]}
    result = commit_validation_recovery(owner, attempt)
    projected = read(source / "result.json")
    assert projected["score"] == .75 and projected["status"] == "completed"
    assert projected["wall_seconds"] == 55 and projected["scoring_wall_seconds"] == 24
    assert projected["usage"] == {"request_count": 3}
    assert projected["session"]["messages"] == ["original execution"]
    assert projected["session"]["outcome"]["score"] == .75
    assert (attempt / "original-controller-result.json").read_bytes() == original
    assert read(attempt / "original-case-queue.json") == queue_before
    assert all(p.read_bytes() == raw for p, raw in preserved.items())
    queue = read(queue_path)
    assert queue["cases"][source.name]["status"] == "completed"
    assert queue["cases"][source.name]["attempts"] == 1
    assert queue["cases"]["other-valid-case"] == queue_before["cases"]["other-valid-case"]
    assert commit_validation_recovery(owner, attempt) == result
    resumed = run_case_queue([Case(source.name, {"task": "failed"}),
        Case("other-valid-case", {"task": "valid"})],
        lambda case: pytest.fail("completed validation must not run again"), queue_path, max_workers=1)
    assert all(case["status"] == "completed" for case in resumed.values())


def test_import_resumes_after_queue_commit_before_marker_without_touching_other_35(stopped_validation, monkeypatch):
    from experiments.baseline.blackbox import recover_validation

    owner, source, attempt, queue_path, _ = stopped_validation
    queue = read(queue_path)
    for index in range(34):
        key = f"other-valid-{index}"
        queue["identities"][key] = canonical_hash({"task": key})
        queue["cases"][key] = {"status": "completed", "attempts": 1,
            "identity_sha256": queue["identities"][key], "result": {"score": .8}}
    write_json(queue_path, queue)
    other_cases = {key: value for key, value in queue["cases"].items() if key != source.name}
    original = (source / "result.json").read_bytes()

    def interrupt_marker(path, value):
        if path.name == "validation-import.json":
            raise OSError("interrupted before import marker")
        write_json(path, value)

    monkeypatch.setattr(recover_validation, "write_json", interrupt_marker)
    with pytest.raises(OSError, match="interrupted before import marker"):
        recover_validation.commit_validation_recovery(owner, attempt)
    assert read(source / "result.json")["status"] == "completed"
    assert read(queue_path)["cases"][source.name]["status"] == "completed"
    monkeypatch.setattr(recover_validation, "write_json", write_json)

    imported = recover_validation.commit_validation_recovery(owner, attempt)

    assert imported["score"] == .75
    assert (attempt / "original-controller-result.json").read_bytes() == original
    assert read(source / "result.json")["wall_seconds"] == 55
    resumed = read(queue_path)
    assert {key: value for key, value in resumed["cases"].items() if key != source.name} == other_cases
    assert resumed["cases"][source.name]["attempts"] == 1


@pytest.mark.parametrize("change", ["policy", "source", "unknown"])
def test_import_rejects_unapproved_or_incomplete_recovery_without_changing_case(stopped_validation, monkeypatch, change):
    from experiments.baseline.blackbox.recover_validation import commit_validation_recovery

    owner, source, attempt, queue_path, _ = stopped_validation
    receipt = copy.deepcopy(grade_recovery.verify_recovery(attempt))
    if change == "policy":
        receipt["judge_policy_changed"] = True
    elif change == "source":
        receipt["source_output"] = str(source.parent / "different-case")
    else:
        receipt["status"] = "unknown"
    monkeypatch.setattr(grade_recovery, "verify_recovery", lambda path: receipt)
    before = {p: p.read_bytes() for p in [source / "result.json", queue_path]}
    with pytest.raises((ValueError, FileNotFoundError)):
        commit_validation_recovery(owner, attempt)
    assert all(p.read_bytes() == raw for p, raw in before.items())
