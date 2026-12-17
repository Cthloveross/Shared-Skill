"""Recovery must preserve valid source evidence and cumulative provider budgets."""

from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from experiments.RL.editor import collect_sources as collector
from experiments.RL.editor import offline_reward


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def _previous_run(tmp_path, monkeypatch):
    specs = collector.source_specs()[:2]
    config = {
        "dataset_dir": "datasets/sources", "collection_workers": 1,
        "provider_budget": {"max_requests": 100}, "budgets": {"wall_seconds": 120},
    }
    old = tmp_path / "evidence/RL/previous"
    dataset = tmp_path / config["dataset_dir"]
    task = {**specs[0], "user_request": "Write done to result.txt", "initial_files": {"input.txt": "input"},
            "task_check": [{"path": "result.txt", "kind": "text", "expected": "done"}]}
    task_path = dataset / "tasks" / specs[0]["task_id"] / "task.json"
    _save(task_path, task)
    (task_path.parent / "initial").mkdir()
    (task_path.parent / "initial/input.txt").write_text("input")
    case = old / "cases" / specs[0]["task_id"] / "execution-01"
    home = case / "native/agent-home"
    workspace = case / "native/workspace"
    workspace.mkdir(parents=True)
    (workspace / "result.txt").write_text("done")
    transcript = home / ".openclaw/agents/main/sessions/session.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"message": {"role": "user", "content": task["user_request"]}}) + "\n"
                          + json.dumps({"message": {"role": "assistant", "content": "done"}}) + "\n")
    _save(home / "agent-quiescence.json", {
        "deadline_expired": False, "quiescent": True, "surviving_writers": [], "agent_exit_code": 0,
    })
    grade = {"status": "pass", "score": 1.0,
             "checks": [{"path": "result.txt", "passed": True, "reason": "Matched"}]}
    execution_path = case / "execution.json"
    _save(execution_path, {"task_id": specs[0]["task_id"], "complete": True, "real_execution": True,
                           "status": "completed", "source_transcript": str(transcript.relative_to(tmp_path)),
                           "task_result": grade})
    ready = {**specs[0], "status": "ready", "task_path": str(task_path.relative_to(tmp_path)),
             "execution_path": str(execution_path.relative_to(tmp_path)), "task_result": grade}
    summary = {"run_id": "previous", "status": "incomplete", "wall_seconds": 45,
               "cases": {specs[0]["task_id"]: ready, specs[1]["task_id"]: {**specs[1], "status": "author_failed"}}}
    _save(old / "config.json", config)
    _save(tmp_path / "artifacts/RL/previous/summary.json", summary)
    _save(dataset / "tasks.json", specs)
    _save(dataset / "dataset.json", {"run_id": "previous"})
    meter = {"requests": 12, "accounted_tokens": 3456, "pending": {}, "budget": config["provider_budget"]}
    cost = {"cost_upper_bound_usd": 0.2, "requests_settled": 12, "pending": {}}
    _save(old / "logs/provider/bridge-usage.json", meter)
    _save(old / "logs/provider/paid-api/budget.json", cost)
    config_path = tmp_path / "config.json"
    _save(config_path, config)
    monkeypatch.setattr(collector, "ROOT", tmp_path)
    monkeypatch.setattr(offline_reward, "ROOT", tmp_path)
    monkeypatch.setattr(collector, "source_specs", lambda: specs)
    monkeypatch.setattr(collector, "credential", lambda _: "test-key")
    monkeypatch.setattr(collector.subprocess, "check_output", lambda *args, **kwargs: "test-commit\n")
    return specs, config_path, old, dataset, meter, cost, ready


def test_recovery_runs_only_missing_sources_and_keeps_budgets(tmp_path, monkeypatch):
    specs, config_path, old, dataset, meter, cost, ready = _previous_run(tmp_path, monkeypatch)
    calls = []

    @contextmanager
    def service(config, evidence, *, api_key):
        assert json.loads((evidence / "logs/provider/bridge-usage.json").read_text()) == meter
        assert json.loads((evidence / "logs/provider/paid-api/budget.json").read_text()) == cost
        yield object()

    def collect_case(spec, config, service, evidence, deadline, seen, lock):
        calls.append(spec["task_id"])
        assert json.loads((dataset / "dataset.json").read_text())["run_id"] == "previous"
        assert 0 < deadline - collector.time.monotonic() <= 75
        assert json.dumps({"input.txt": "input"}, sort_keys=True) in seen[spec["task_family_id"]]
        return {**spec, "status": "ready"}

    monkeypatch.setattr(collector, "source_service", service)
    monkeypatch.setattr(collector, "_collect_case", collect_case)
    result = collector.collect(config_path, "recovered", reuse_from="previous")
    assert calls == [specs[1]["task_id"]]
    assert result["status"] == "completed"
    assert result["cases"][specs[0]["task_id"]]["execution_path"] == ready["execution_path"]
    assert result["total_wall_seconds"] >= 45
    assert json.loads((dataset / "dataset.json").read_text())["run_id"] == "recovered"
    assert json.loads((old / "logs/provider/bridge-usage.json").read_text()) == meter


@pytest.mark.parametrize("fault", ["pending", "bad_delivery", "running"])
def test_recovery_rejects_unsettled_or_unverified_sources(tmp_path, monkeypatch, fault):
    specs, config_path, old, dataset, meter, cost, ready = _previous_run(tmp_path, monkeypatch)
    if fault == "pending":
        meter["pending"] = {"unfinished": 100}
        _save(old / "logs/provider/bridge-usage.json", meter)
    elif fault == "bad_delivery":
        (tmp_path / ready["execution_path"]).parent.joinpath("native/workspace/result.txt").write_text("wrong")
    else:
        path = tmp_path / "artifacts/RL/previous/summary.json"
        summary = json.loads(path.read_text())
        summary["status"] = "running"
        _save(path, summary)
    with pytest.raises(ValueError):
        collector.collect(config_path, "recovered", reuse_from="previous")
    assert not (tmp_path / "evidence/RL/recovered").exists()
