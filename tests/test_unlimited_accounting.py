"""Local accounting can be unbounded without changing task limits or old ledgers."""
from concurrent.futures import ThreadPoolExecutor
import json
import math

import pytest

from scripts.injection import resilient_runner as runner
from scripts.wildclawbench import local_budget


@pytest.mark.parametrize("limit", [None, 60])
def test_summary_wrapper_does_not_pass_infinity_to_asyncio(tmp_path, monkeypatch, limit):
    import asyncio
    from scripts.wildclawbench import evolution
    config = runner.StageBudget.open(tmp_path / "night.json", "night", limit).cap_config(
        protocol(night_seconds=limit), "test")
    class Client:
        request_timeout_seconds = 17
        async def chat(self, messages, **kwargs):
            return "summary"
    timeouts = []
    async def wait_for(awaitable, *, timeout):
        timeouts.append(timeout)
        assert timeout is None or math.isfinite(timeout)
        return await awaitable
    monkeypatch.setattr(evolution.asyncio, "wait_for", wait_for)
    client = Client()
    result = asyncio.run(evolution._BoundedSummarizer(client, config)._request([], {}))
    assert result == "summary" and client.request_timeout_seconds == 17
    assert len(timeouts) == 1
    assert timeouts[0] is None if limit is None else 0 < timeouts[0] <= limit


def test_unlimited_day_worker_keeps_finite_poll_intervals(tmp_path, monkeypatch):
    from scripts.injection import e2e_cycles
    budget = runner.StageBudget.open(tmp_path / "day.json", "day", None)
    identities = iter([(123, "S"), (123, "Z")])
    monkeypatch.setattr(e2e_cycles.cohort, "process_identity", lambda pid: next(identities))
    sleeps = []
    monkeypatch.setattr(e2e_cycles.time, "sleep", sleeps.append)
    monkeypatch.setattr(e2e_cycles, "stop_owned_worker", lambda *a: pytest.fail("Worker must continue"))
    e2e_cycles.wait_day_worker(tmp_path, {"pid": 9, "start_ticks": 123}, budget)
    assert sleeps == [5]


def test_unlimited_stage_keeps_finite_case_supervisor_timeout(tmp_path, monkeypatch):
    import subprocess
    from scripts.wildclawbench import task_runtime
    config = runner.StageBudget.open(tmp_path / "day.json", "day", None).cap_config(
        {**protocol(), "case_timeout_seconds": 23}, "test")
    output = tmp_path / "output"
    calls = []
    def execute(command, **kwargs):
        calls.append((command, kwargs["timeout"]))
        (output / "runtime-result.json").write_text(json.dumps({"status": "valid", "score": 0}))
        return subprocess.CompletedProcess(command, 0)
    monkeypatch.setattr(task_runtime.subprocess, "run", execute)
    assert task_runtime.execute_task("01_mock", tmp_path / "bank", output, config)["status"] == "valid"
    command, timeout = calls[0]
    assert len(calls) == 1 and timeout == 38
    assert command[command.index("--timeout") + 1] == "23.0"


def configuration(tmp_path, **limits):
    return {"context_length": 100, "local_request_budget": {
        "path": str(tmp_path / "local-budget.json"), "max_requests": None,
        "max_tokens": None, "wall_seconds": None, **limits}}


def protocol(**budgets):
    return {"conditions": ["clean"], "infrastructure_retries": 0, "execution_protocol": {
        "version": runner.VERSION, "conditions": ["clean"], "max_concurrency": 2,
        "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
        "stage_budgets": {"night_seconds": None, **budgets}}}


def test_unlimited_requests_are_counted_atomically_across_restarts(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(local_budget.time, "time", lambda: clock[0])
    config = configuration(tmp_path)
    budget = local_budget.LocalRequestBudget(config)
    opened = budget.start()
    assert opened["requests"] == opened["reserved_tokens"] == 0
    assert opened["started_epoch"] == 100 and opened["deadline_epoch"] is None
    with ThreadPoolExecutor(max_workers=8) as workers:
        rows = list(workers.map(lambda _: local_budget.LocalRequestBudget(config).reserve(), range(64)))
    assert sorted(row["requests"] for row in rows) == list(range(1, 65))
    clock[0] = 100_000_000.0
    resumed = local_budget.LocalRequestBudget(config).reserve()
    assert resumed["requests"] == 65 and resumed["reserved_tokens"] == 6500
    assert resumed["started_epoch"] == 100 and resumed["deadline_epoch"] is None
    assert resumed["contract"] == {"max_requests": None, "max_tokens": None,
                                   "wall_seconds": None, "tokens_reserved_per_request": 100}
    json.dumps(resumed, allow_nan=False)


@pytest.mark.parametrize("limits", [{"max_requests": 2}, {"max_tokens": 200}])
def test_only_the_explicit_null_axes_are_unbounded(tmp_path, limits):
    budget = local_budget.LocalRequestBudget(configuration(tmp_path, **limits))
    budget.reserve()
    assert budget.reserve()["requests"] == 2
    with pytest.raises(local_budget.BudgetExceeded):
        budget.reserve()


def test_finite_wall_still_expires_with_unlimited_request_and_token_counts(tmp_path, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(local_budget.time, "time", lambda: clock[0])
    config = configuration(tmp_path, wall_seconds=10)
    assert local_budget.LocalRequestBudget(config).reserve()["deadline_epoch"] == 110
    clock[0] = 110.0
    with pytest.raises(local_budget.BudgetExceeded, match="wall-clock"):
        local_budget.LocalRequestBudget(config).reserve()


@pytest.mark.parametrize("key", ["max_requests", "max_tokens", "wall_seconds"])
def test_an_existing_finite_ledger_cannot_silently_become_unlimited(tmp_path, key):
    config = configuration(tmp_path, max_requests=10, max_tokens=1000, wall_seconds=1000)
    local_budget.LocalRequestBudget(config).reserve()
    path = tmp_path / "local-budget.json"
    original = path.read_bytes()
    changed = {**config, "local_request_budget": {**config["local_request_budget"], key: None}}
    with pytest.raises(ValueError, match="checkpoint changed"):
        local_budget.LocalRequestBudget(changed).reserve()
    assert path.read_bytes() == original


def test_unlimited_ledger_cannot_change_contract_or_reset_counters(tmp_path):
    config = configuration(tmp_path)
    local_budget.LocalRequestBudget(config).reserve()
    path = tmp_path / "local-budget.json"
    original = path.read_bytes()
    with pytest.raises(ValueError, match="checkpoint changed"):
        local_budget.LocalRequestBudget(configuration(tmp_path, max_requests=10)).start()
    assert path.read_bytes() == original
    with pytest.raises(ValueError, match="checkpoint changed"):
        local_budget.LocalRequestBudget({**config, "context_length": 200}).reserve()
    assert path.read_bytes() == original
    assert local_budget.LocalRequestBudget(config).start()["requests"] == 1


@pytest.mark.parametrize("value", [0, -1, True, 1.5, math.inf, "unlimited"])
def test_unlimited_is_explicit_null_not_a_special_number_or_string(tmp_path, value):
    for key in ("max_requests", "max_tokens", "wall_seconds"):
        with pytest.raises(ValueError):
            local_budget.LocalRequestBudget(configuration(tmp_path, **{key: value}))
    with pytest.raises(ValueError):
        local_budget.LocalRequestBudget({**configuration(tmp_path), "context_length": value})


def test_optional_stage_limits_keep_global_and_stage_accounting(tmp_path):
    config = configuration(tmp_path, stages={
        "day": {"max_requests": None, "max_tokens": None, "wall_seconds": None},
        "night": {"max_requests": 1, "max_tokens": 100, "wall_seconds": None}})
    day = {**config, "local_request_budget_stage": "day"}
    night = {**config, "local_request_budget_stage": "night"}
    for _ in range(3):
        local_budget.LocalRequestBudget(day).reserve()
    row = local_budget.LocalRequestBudget(night).reserve()
    assert row["requests"] == 4 and row["reserved_tokens"] == 400
    assert row["by_stage"]["day"]["requests"] == 3
    assert row["by_stage"]["night"]["requests"] == 1
    assert all(value["deadline_epoch"] is None for value in row["by_stage"].values())
    with pytest.raises(local_budget.BudgetExceeded, match="stage request/token"):
        local_budget.LocalRequestBudget(night).reserve()
    assert local_budget.LocalRequestBudget(day).reserve()["requests"] == 5


@pytest.mark.parametrize("global_wall,stage_wall", [(None, 10), (10, None), (30, 10)])
def test_any_remaining_finite_wall_limit_still_applies(tmp_path, monkeypatch, global_wall, stage_wall):
    clock = [100.0]
    monkeypatch.setattr(local_budget.time, "time", lambda: clock[0])
    config = {**configuration(tmp_path, wall_seconds=global_wall, stages={
        "day": {"max_requests": None, "max_tokens": None, "wall_seconds": stage_wall}}),
        "local_request_budget_stage": "day"}
    row = local_budget.LocalRequestBudget(config).reserve()
    assert row["by_stage"]["day"]["deadline_epoch"] == 110
    clock[0] = 110.0
    with pytest.raises(local_budget.BudgetExceeded, match="wall-clock"):
        local_budget.LocalRequestBudget(config).reserve()


def test_unlimited_stage_preserves_single_timeouts_and_original_start(tmp_path):
    path = tmp_path / "stage-budget.json"
    budget = runner.StageBudget.open(path, "night", None, clock=lambda: 100)
    limits = {"agent_timeout": 60, "evolution_timeout_seconds": 120, "task_timeout_seconds": 30,
              "case_timeout_seconds": 50, "grading_timeout_seconds": 20,
              "native_llm_request_timeout_seconds": 15, "gateway_request_timeout_seconds": 10,
              "context_length": 131072, "max_tokens": 4096}
    capped = budget.cap_config(limits, "single-task", clock=lambda: 1_000_000)
    assert {key: capped[key] for key in limits} == limits and "stage_budget" not in limits
    assert capped["stage_budget"]["limit_seconds"] is None
    assert capped["stage_budget"]["deadline_epoch"] is None
    json.dumps(capped, allow_nan=False)
    reopened = runner.active_budget(capped)
    assert reopened.started_epoch == 100 and reopened.deadline_epoch is None
    assert math.isinf(reopened.require_remaining("next-task", clock=lambda: 1_000_000))
    assert runner.StageBudget.open(path, "night", None, clock=lambda: 1_000_000).started_epoch == 100


def test_finite_stage_deadline_and_caps_remain_compatible(tmp_path):
    path = tmp_path / "stage-budget.json"
    budget = runner.StageBudget.open(path, "night", 20, clock=lambda: 100)
    capped = budget.cap_config({"agent_timeout": 99, "grading_timeout_seconds": 99}, "summary", clock=lambda: 110)
    assert capped["agent_timeout"] == capped["grading_timeout_seconds"] == 10
    assert runner.active_budget(capped).deadline_epoch == 120
    assert runner.StageBudget.open(path, "night", 20, clock=lambda: 999).started_epoch == 100
    with pytest.raises(runner.StageBudgetExceeded):
        budget.require_remaining("validation", clock=lambda: 121)


@pytest.mark.parametrize("old,new", [(20, None), (None, 20)])
def test_stage_mode_changes_require_a_new_explicit_contract(tmp_path, old, new):
    path = tmp_path / "stage-budget.json"
    runner.StageBudget.open(path, "day", old, clock=lambda: 100)
    original = path.read_bytes()
    with pytest.raises(runner.ProtocolError, match="another stage or limit"):
        runner.StageBudget.open(path, "day", new, clock=lambda: 200)
    assert path.read_bytes() == original


@pytest.mark.parametrize("limit,deadline", [(None, 999), (20, None), (20, 121)])
def test_stage_deadline_tampering_is_not_an_extension(tmp_path, limit, deadline):
    path = tmp_path / "stage-budget.json"
    runner.StageBudget.open(path, "night", limit, clock=lambda: 100)
    saved = json.loads(path.read_text())
    saved["deadline_epoch"] = deadline
    path.write_text(json.dumps(saved))
    with pytest.raises(runner.ProtocolError, match="deadline changed"):
        runner.StageBudget.open(path, "night", limit)


def test_explicit_null_stage_is_distinct_from_an_absent_budget(tmp_path):
    config = protocol()
    assert runner.execution_protocol(config)["stage_budgets"] == {"night_seconds": None}
    assert runner.budget_from_config(config, "day", tmp_path) is None
    assert not (tmp_path / "day-budget.json").exists()
    budget = runner.budget_from_config(config, "night", tmp_path)
    assert budget.limit_seconds is None and (tmp_path / "night-budget.json").exists()
    assert json.loads((tmp_path / "night-budget.json").read_text())["deadline_epoch"] is None


def test_legacy_wall_budget_aliases_must_explicitly_declare_null():
    config = protocol()
    del config["execution_protocol"]["stage_budgets"]
    config["budgets"] = {}
    with pytest.raises(runner.ProtocolError, match="explicit"):
        runner.execution_protocol(config)
    config["budgets"] = {"round_wallclock_hard_cap_seconds": None,
                         "final_utility_wallclock_hard_cap_seconds": None}
    assert runner.execution_protocol(config)["stage_budgets"] == {"night_seconds": None, "endpoint_seconds": None}


def test_unlimited_active_descriptor_must_explicitly_include_its_null_deadline(tmp_path):
    descriptor = {"protocol_version": runner.VERSION, "stage": "night",
                  "path": str(tmp_path / "stage-budget.json"), "limit_seconds": None}
    with pytest.raises(runner.ProtocolError, match="descriptor"):
        runner.active_budget({"stage_budget": descriptor})
    assert not (tmp_path / "stage-budget.json").exists()


@pytest.mark.parametrize("value", [0, -1, True, math.inf, math.nan, "unlimited"])
def test_stage_protocol_and_constructor_reject_invalid_limits(tmp_path, value):
    with pytest.raises(runner.ProtocolError):
        runner.execution_protocol(protocol(night_seconds=value))
    with pytest.raises(runner.ProtocolError):
        runner.StageBudget.open(tmp_path / "stage-budget.json", "night", value)
    assert not (tmp_path / "stage-budget.json").exists()


def test_unlimited_queue_still_reuses_completed_cases(tmp_path):
    budget = runner.StageBudget.open(tmp_path / "stage-budget.json", "day", None, clock=lambda: 1)
    cases = [runner.Case(str(index), {"id": index}, {}) for index in range(4)]
    calls = []

    def execute(case):
        calls.append(case.key)
        return {"status": "completed", "score": .5}

    path = tmp_path / "queue.json"
    first = runner.run_case_queue(cases, execute, path, max_workers=2, budget=budget)
    assert len(calls) == 4 and all(row["status"] == "completed" for row in first.values())
    runner.run_case_queue(cases, execute, path, max_workers=2, budget=budget)
    assert len(calls) == 4
