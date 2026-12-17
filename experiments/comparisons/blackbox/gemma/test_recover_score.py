"""Offline regressions for Gemma's actual Day1 output-budget failure."""
import hashlib
import json
from unittest.mock import Mock

import pytest

from experiments.comparisons.blackbox.gemma import recover_score as recovery
from scripts.wildclawbench.protocol import canonical_hash, write_json


@pytest.fixture(params=["day1", "baseline-day3", "ourmethod-day3"])
def stopped_day(tmp_path, monkeypatch, request):
    actual = recovery.case_settings(request.param)
    actual_shared = recovery.SHARED
    shared = tmp_path / "evidence/comparisons" / recovery.RUN_ID
    monkeypatch.setattr(recovery, "SHARED", shared)
    selected = recovery.case_settings(request.param)
    source, originals = selected["source"], actual["attempt"]
    for name in ("result.json", "runtime-config.json", "execution.json"):
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        backup = originals / "original-controller-result.json"
        origin = backup if name == "result.json" and backup.exists() else actual["source"] / name
        target.write_bytes(origin.read_bytes())
    write_json(shared / "frozen-protocol.json", recovery.read(actual_shared / "frozen-protocol.json"))
    state_backup = originals / "original-shared-state.json"
    state = recovery.read(state_backup if state_backup.exists() else actual_shared / "state.json")
    state.update(status="failed", current={"method": None if request.param == "day1" else selected["method"],
        "phase": "day", "number": selected["day"]})
    write_json(shared / "state.json", state)
    if selected["owner"] != shared:
        write_json(selected["owner"] / "state.json", recovery.read(actual["owner"] / "state.json"))
    assignments = recovery.read(actual["round"] / "assignments.json")
    write_json(selected["round"] / "assignments.json", assignments)
    original = recovery.read(source / "result.json")
    day_backup = originals / "original-day-results.json"
    day_path = day_backup if day_backup.exists() else actual["round"] / "day-results.json"
    day = recovery.read(day_path) if day_path.exists() else [
        {**original, "observation": {"valid": False}} if row["assignment_id"] == selected["assignment"]
        else {"assignment_id": row["assignment_id"], "status": "completed", "score": .5}
        for row in assignments]
    write_json(selected["round"] / "day-results.json", day)
    queue_id = canonical_hash({"phase": original["phase"], "round": original["round"],
        "arm": original["arm"], "candidate_id": original["candidate_id"],
        "bank": original["skill_bank_sha256"]})[:24]
    queue_path = selected["owner"] / "operations/resilient-queues" / f"{queue_id}.json"
    backup = originals / "original-case-queue.json"
    queue = recovery.read(backup if backup.exists() else actual["owner"] / queue_path.relative_to(selected["owner"]))
    queue["cases"][selected["assignment"]]["result"]["result_reference"]["path"] = str(source / "result.json")
    for key in queue["cases"]:
        if key != selected["assignment"]:
            queue["cases"][key]["status"] = "completed"
    write_json(queue_path, queue)
    attempt = selected["attempt"]
    policy = recovery.grade_recovery.judge_policy(recovery.read(source / "runtime-config.json"))
    receipt = {"status": "completed", "source_output": str(source), "task_id": recovery.TASK,
        "new_agent_executions": 0, "max_new_requests": 1, "judge_policy_changed": True,
        "full_rejudge": True, "source_judge_policy": policy,
        "judge_policy": {**policy, "max_tokens": 16384, "grading_timeout_seconds": 600},
        "result_path": "experiment-result.json"}
    write_json(attempt / "grade-recovery.json", receipt)
    write_json(attempt / "experiment-result.json", {"status": "completed", "task_id": recovery.TASK,
        "score": .75, "overall_score": .75, "scores": {"overall_score": .75},
        "scoring_api_failures": [], "scoring_parse_failures": [], "scoring_recovery_eligible": False})
    monkeypatch.setattr(recovery.grade_recovery, "verify_recovery", lambda *a, **k: receipt)
    monkeypatch.setattr(recovery.resilient_runner, "verify_grade_recovery", Mock())
    def observe(rows, assignments, config, bank):
        assert bank == selected["owner"] / "banks" / f"S{selected['day'] - 1}"
        return [{**rows[0], "observation": {"valid": True, "success": False}}]
    monkeypatch.setattr(recovery, "_observe", observe)
    return request.param, selected, queue_path, receipt


def test_commit_preserves_agent_and_original_records_and_is_idempotent(stopped_day):
    name, selected, queue_path, receipt = stopped_day
    source, attempt = selected["source"], selected["attempt"]
    paths = {"original-controller-result.json": source / "result.json",
        "original-day-results.json": selected["round"] / "day-results.json",
        "original-case-queue.json": queue_path, "original-shared-state.json": recovery.SHARED / "state.json"}
    if selected["owner"] != recovery.SHARED:
        paths["original-owner-state.json"] = selected["owner"] / "state.json"
    originals = {name: path.read_bytes() for name, path in paths.items()}
    execution = (source / "execution.json").read_bytes()
    result = recovery.commit_score_recovery(name)
    assert result["score"] == .75 and result["new_agent_executions"] == 0
    assert all((attempt / name).read_bytes() == data for name, data in originals.items())
    assert (source / "execution.json").read_bytes() == execution
    projected = recovery.read(source / "result.json")
    assert projected["execution_status"] == projected["session"]["execution_status"] == "completed"
    assert projected["session"]["outcome"]["score"] == .75
    old_day = json.loads(originals["original-day-results.json"])
    new_day = recovery.read(paths["original-day-results.json"])
    assert len(new_day) == 36
    assert all(old == new for old, new in zip(old_day, new_day)
        if old["assignment_id"] != selected["assignment"])
    case = recovery.read(queue_path)["cases"][selected["assignment"]]
    assert case["status"] == "completed"
    assert case["result"]["result_reference"]["sha256"] == hashlib.sha256((source / "result.json").read_bytes()).hexdigest()
    state = recovery.read(recovery.SHARED / "state.json")
    assert state["status"] == "prepared" and "implementation_revision" not in state
    assert recovery.commit_score_recovery(name) == result


@pytest.mark.parametrize("change", [{"enable_thinking": False}, {"seed": 42}, {"temperature": 1}])
def test_commit_rejects_other_sampler_changes(stopped_day, change):
    name, selected, queue_path, receipt = stopped_day
    source = selected["source"]
    before = (source / "result.json").read_bytes()
    receipt["judge_policy"].update(change)
    with pytest.raises(ValueError, match="one-request"):
        recovery.commit_score_recovery(name)
    assert (source / "result.json").read_bytes() == before


@pytest.mark.parametrize("name", ["day1", "baseline-day3", "ourmethod-day3"])
def test_recovery_router_preserves_real_forwarding_policy(tmp_path, monkeypatch, name):
    selected = recovery.case_settings(name)
    monkeypatch.setattr(recovery, "case_settings", lambda case: {**selected, "attempt": tmp_path / "recovery"})
    before = recovery.read(recovery.SHARED / "service-config.json")
    local, directory = recovery.router_config(name)
    assert local["seed"] == before["seed"] == 42
    assert local["local_judge_enable_thinking"] is True
    assert local["local_judge_max_tokens"] == 16384
    allowed = {"router_port", "local_api_base_url", "llm_base_url", "gateway_log_dir", "output_run_dir",
        "local_judge_max_tokens"}
    assert {k: v for k, v in local.items() if k not in allowed} == {k: v for k, v in before.items() if k not in allowed}
    assert recovery.router_config(name) == (local, directory)


@pytest.mark.parametrize("name", ["day1", "baseline-day3", "ourmethod-day3"])
def test_launch_runs_only_one_judge_then_original_controller(monkeypatch, tmp_path, name):
    calls = []
    selected = recovery.case_settings(name)
    local = {"local_api_base_url": "http://127.0.0.1:12345/v1", "gateway_log_dir": str(tmp_path)}
    monkeypatch.setattr(recovery, "require_finished_day", lambda selected: None)
    monkeypatch.setattr(recovery, "router_config", lambda case: (local, tmp_path))
    monkeypatch.setattr(recovery, "start_gateway", lambda *a: calls.append("start") or {"pid": 1})
    monkeypatch.setattr(recovery, "stop_gateway", lambda *a: calls.append("stop"))
    def prepare(source, attempt, overrides):
        assert source == selected["source"] and attempt == selected["attempt"]
        assert overrides == {"local_judge_max_tokens": 16384, "grading_timeout_seconds": 600,
            "case_timeout_seconds": 900, "grading_recovery_max_requests": 1, **local}
        calls.append("prepare")
    monkeypatch.setattr(recovery.grade_recovery, "prepare_recovery", prepare)
    monkeypatch.setattr(recovery.grade_recovery, "run_recovery", lambda a: calls.append("judge"))
    monkeypatch.setattr(recovery, "commit_score_recovery", lambda case: calls.append("commit"))
    monkeypatch.setattr(recovery.blackbox_run, "main", lambda args: calls.append(("resume", args)))
    monkeypatch.setattr(recovery, "launch", lambda e, r, experiment: experiment())
    recovery.launch_recovery(name)
    assert calls[:-1] == ["start", "prepare", "judge", "stop", "commit"]
    assert calls[-1] == ("resume", ["run", "--config", str(recovery.ENTRY), "--run-id", recovery.RUN_ID])


def test_launch_rejects_unfinished_day_before_starting_services(stopped_day, monkeypatch):
    name, selected, queue_path, receipt = stopped_day
    (selected["round"] / "day-results.json").unlink()
    launcher = Mock()
    monkeypatch.setattr(recovery, "launch", launcher)
    with pytest.raises(ValueError, match="finished 36-case"):
        recovery.launch_recovery(name)
    launcher.assert_not_called()
