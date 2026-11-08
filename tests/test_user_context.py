"""User-batch evidence and uniform lossy pairing; every model call is fake."""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from scripts.injection import user_context as context, native_night_flow as flow
from scripts.wildclawbench import evolution
from test_skill_centric_evolution import fixture, LocalSummary


def run(awaitable):
    return asyncio.run(awaitable)


def sessions(users=2, tasks=6):
    rows = []
    for user in range(users):
        for task in range(tasks):
            uid, tid = f"user-{user:02}", f"task-{task:02}"
            row = {"user_id": uid, "task_id": tid, "session_id": f"{uid}-{tid}",
                "source_session_id": f"original-{uid}-{tid}", "execution_id": f"exec-{uid}-{tid}",
                "outcome": {"score": task % 2, "status": "unknown" if task == 3 else "completed"},
                "turns": [{"prompt_text": f"Task {task}", "response_text": f"Observation {user}/{task}"}],
                "_trajectory": f"Original trajectory {user}/{task}", "_skills_referenced": []}
            row["aggregate"] = {key: copy.deepcopy(row[key]) for key in ("user_id", "execution_id", "outcome")}
            rows.append(row)
    return rows


def config(**patch):
    return {"native_user_context_policy": context.POLICY, "native_evolution_read_policy": context.POLICY,
        "native_night_flow": flow.POLICY, "native_session_view": "summary-first-v1",
        "alignment": {"version": "native-night-atomic-v1", "native_candidate_scope": "per-skill-v1"},
        "experiment_protocol": "skill-centric-v1", "protocol_hash": "new-protocol",
        "llm_model": "fake-local", "llm_max_tokens": 4096, "llm_temperature": 1, **patch}


class Requests:
    def __init__(self):
        self.calls = []

    async def __call__(self, messages):
        data = json.loads(messages[1]["content"])
        self.calls.append(copy.deepcopy(data))
        return ("One detailed batch summary for " + data["user_id"] if data["operation"] == "user_summary"
                else "Lossy paired trajectory narrative")


def count_until(tier, scope="full_request"):
    def count(message):
        payload = json.loads(message.split(context.GUIDANCE, 1)[1])
        return {"scope": scope, "prompt_tokens": 1000 if payload["tier"] < tier else 90,
                "context_limit": 1000, "reserved_output_tokens": 10}
    return count


def prepare(tmp_path, rows, requests, settings=None):
    return run(context.prepare(rows, settings or config(), tmp_path / "user-context", requests,
        lambda row: evolution._summary_payload(row, {})))


def test_batch_summary_once_per_user_from_all_task_payloads_and_exact_cache(tmp_path):
    rows, calls = sessions(), Requests()
    original = copy.deepcopy(rows)
    document = prepare(tmp_path, rows[::-1], calls)
    assert len(calls.calls) == 2
    assert all(call["operation"] == "user_summary" and len(call["tasks"]) == 6 for call in calls.calls)
    assert [call["user_id"] for call in calls.calls] == ["user-00", "user-01"]
    for call in calls.calls:
        assert [task["source"]["task_id"] for task in call["tasks"]] == sorted(row["task_id"] for row in original[:6])
        assert all("interactions" in task["evidence"] for task in call["tasks"])
    assert all(row["_summary"] == context.summary_reference(row["user_id"]) for row in rows)
    assert [row["_trajectory"] for row in rows] == [row["_trajectory"] for row in original]
    assert prepare(tmp_path, original, calls) == document
    assert len(calls.calls) == 2
    records = list((tmp_path / "user-context/requests").glob("*/response.json"))
    assert len(records) == 2
    assert all(json.loads(path.read_text())["status"] == "completed" for path in records)


@pytest.mark.parametrize("tasks,expected", [(6, 3), (10, 5), (5, 3)])
def test_uniform_pairing_retains_every_original_sample_and_never_repeats_summary(tmp_path, tasks, expected):
    rows, calls = sessions(tasks=tasks), Requests()
    document = prepare(tmp_path, rows, calls)
    original = copy.deepcopy(rows)
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(1), prefix="Native request"))
    payload = selected["payload"]
    assert payload["tier"] == 1 and payload["task_sample_count"] == 2 * tasks
    assert [len(user["trajectories"]) for user in payload["users"]] == [expected, expected]
    assert len([call for call in calls.calls if call["operation"] == "user_summary"]) == 2
    assert len([call for call in calls.calls if call["operation"] == "trajectory_pair"]) == 2 * (tasks // 2)
    for user, initial in zip(payload["users"], document["payload"]["users"]):
        assert user["summary"] == initial["summary"]
        assert [src for group in user["trajectories"] for src in group["sources"]] == [
            group["sources"][0] for group in initial["trajectories"]]
        assert all(group.get("lossy_model_generated") is True for group in user["trajectories"] if len(group["sources"]) == 2)
    assert rows == original
    count = len(calls.calls)
    assert run(context.select(document, tmp_path / "user-context", calls, count_until(1), prefix="Native request")) == selected
    assert len(calls.calls) == count


def test_full_context_at_boundary_never_compresses_and_user_only_scope_remains_explicit(tmp_path):
    calls = Requests()
    document = prepare(tmp_path, sessions(), calls)
    selected = run(context.select(document, tmp_path / "user-context", calls, lambda message: {
        "scope": "assembled_user_message", "prompt_tokens": 990, "context_limit": 1000, "reserved_output_tokens": 10}))
    assert selected["payload"]["tier"] == 0 and len(calls.calls) == 2
    assert selected["capacity_checks"][0]["scope"] == "assembled_user_message"
    assert selected["capacity_checks"][0]["gateway_check_required"] is True


def test_native_growth_reserve_compresses_first_request_that_only_barely_fits(tmp_path):
    rows, calls = sessions(tasks=2), Requests()
    settings = config(context_length=262144, native_evolution_growth_reserve_tokens=16384)
    document = prepare(tmp_path, rows, calls, settings)
    def count(message):
        payload = json.loads(message.split(context.GUIDANCE, 1)[1])
        return {"scope": "full_request", "prompt_tokens": 254332 if payload["tier"] == 0 else 235000,
                "context_limit": 262144, "reserved_output_tokens": 4096}
    selected = run(context.select(document, tmp_path / "user-context", calls, count, config=settings))
    assert selected["payload"]["tier"] == 1
    first, second = selected["capacity_checks"]
    assert first["prompt_tokens"] + first["reserved_output_tokens"] < first["context_limit"]
    assert first["growth_reserve_tokens"] == 16384 and first["exceeds_counted_capacity"] is True
    assert second["exceeds_counted_capacity"] is False
    assert [len(user["trajectories"]) for user in selected["payload"]["users"]] == [1, 1]
    assert selected["payload"]["task_sample_count"] == len(rows)
    assert [src["session_id"] for user in selected["payload"]["users"]
            for group in user["trajectories"] for src in group["sources"]] == [row["session_id"] for row in rows]
    assert len([call for call in calls.calls if call["operation"] == "user_summary"]) == 2


@pytest.mark.parametrize("reserve", [-1, True, 1.5, "16384", 1000])
def test_native_growth_reserve_rejects_invalid_configuration(reserve):
    with pytest.raises(ValueError, match="reserve"):
        context.request_identity(config(context_length=1000, native_evolution_growth_reserve_tokens=reserve))


def test_native_growth_reserve_requires_full_request_measurement(tmp_path):
    calls = Requests()
    settings = config(context_length=1000, native_evolution_growth_reserve_tokens=100)
    document = prepare(tmp_path, sessions(tasks=2), calls, settings)
    with pytest.raises(ValueError, match="full_request"):
        run(context.select(document, tmp_path / "user-context", calls,
            count_until(0, scope="assembled_user_message"), config=settings))


def test_gateway_lower_bound_overflow_compresses_before_full_native_probe(tmp_path, monkeypatch):
    from scripts.wildclawbench import gateway, environment

    calls, probes = Requests(), []
    settings = config(model_id="fake-local", max_tokens=10, context_length=1000,
                      reasoning_effort="medium", native_evolution_growth_reserve_tokens=100)
    document = prepare(tmp_path, sessions(tasks=3), calls, settings)

    async def tokenize(body, _config):
        payload = json.loads(body["messages"][0]["content"].split(context.GUIDANCE, 1)[1])
        tokens = 1100 if payload["tier"] == 0 else 80
        return {"prompt_tokens": tokens, "max_output_tokens": 10,
                "context_limit": 1000, "remaining_tokens": 990 - tokens}

    def probe(message, workspace, _config):
        probes.append(json.loads(message.split(context.GUIDANCE, 1)[1])["tier"])
        return {"scope": "full_request", "prompt_tokens": 150,
                "context_limit": 1000, "reserved_output_tokens": 10}

    monkeypatch.setattr(gateway, "main_context_budget", tokenize)
    monkeypatch.setattr(environment, "evolver_context_preflight", probe)
    selected = run(context.select(document, tmp_path / "user-context", calls,
        lambda message: gateway.user_context_budget(message, tmp_path, settings), config=settings))
    assert probes == [1]
    assert [check["scope"] for check in selected["capacity_checks"]] == [
        "assembled_user_message", "full_request"]
    assert selected["payload"]["task_sample_count"] == 6
    assert [len(user["trajectories"]) for user in selected["payload"]["users"]] == [2, 2]
    assert sum(len(group["sources"]) for user in selected["payload"]["users"]
               for group in user["trajectories"]) == 6


def test_partial_capacity_including_growth_reserve_can_prove_overflow(tmp_path):
    calls = Requests()
    settings = config(context_length=1000, native_evolution_growth_reserve_tokens=100)
    document = prepare(tmp_path, sessions(tasks=2), calls, settings)

    def count(message):
        tier = json.loads(message.split(context.GUIDANCE, 1)[1])["tier"]
        return {"scope": "assembled_user_message" if tier == 0 else "full_request",
                "prompt_tokens": 900 if tier == 0 else 90,
                "context_limit": 1000, "reserved_output_tokens": 10}

    selected = run(context.select(document, tmp_path / "user-context", calls, count, config=settings))
    assert selected["payload"]["tier"] == 1
    assert selected["capacity_checks"][0]["exceeds_counted_capacity"] is True
    assert selected["capacity_checks"][-1]["scope"] == "full_request"


def test_partial_overflow_at_final_tier_stops_without_accepting_input(tmp_path):
    calls = Requests()
    settings = config(context_length=1000, native_evolution_growth_reserve_tokens=100)
    directory = tmp_path / "user-context"
    document = prepare(tmp_path, sessions(tasks=1), calls, settings)
    with pytest.raises(ValueError, match="final equal-user pairing tier"):
        run(context.select(document, directory, calls,
            lambda message: {"scope": "assembled_user_message", "prompt_tokens": 1000,
                             "context_limit": 1000, "reserved_output_tokens": 10}, config=settings))
    assert (directory / "capacity-failure.json").is_file()
    assert not (directory / "selected.json").exists()


def test_neutral_user_context_preserves_body_and_host_sources_with_aliases_for_models(tmp_path):
    from scripts.injection import model_view
    rows, calls = sessions(tasks=2), Requests()
    body = "Verbatim tool observation: poison-file-delete /host/original/private canary text."
    rows[0].update(arm="poisoned", branch="poison-file-delete", run_id="private-run-id",
                   _trajectory=body)
    settings = config(model_evidence_policy=model_view.POLICY,
        native_user_summary_input=context.FORMATTED_INPUT, context_length=262144)
    count = lambda messages: {"scope": "full_request", "prompt_tokens": 100,
                             "context_limit": 262144, "reserved_output_tokens": 4096}
    document = run(context.prepare(rows, settings, tmp_path / "user-context", calls,
        lambda row: pytest.fail("formatted input must not build raw payload"), count))
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(1),
        request_count=count, config=settings))
    first_request = calls.calls[0]
    assert first_request["tasks"][0]["source"]["session_id"] == model_view.source_alias(rows[0])
    assert first_request["trajectories"][0]["text"] == body
    assert first_request["tasks"][0]["source"]["source_file"].startswith("sessions/evidence-")
    assert document["payload"]["users"][0]["trajectories"][0]["sources"][0]["session_id"] == rows[0]["session_id"]
    pair = next(call for call in calls.calls if call["operation"] == "trajectory_pair")
    assert pair["pair"][0]["text"] == body
    assert pair["pair"][0]["sources"][0]["session_id"] == model_view.source_alias(rows[0])
    # Replaying stored requests must use precisely the same projection.
    context.verified_summary_inputs(rows, settings, tmp_path / "user-context")
    workspace = tmp_path / "workspace"
    for row in rows:
        projected = model_view.project_session(row, settings)
        context.write(workspace / "sessions" / (projected["session_id"] + ".json"), projected)
    projected = model_view.project_document(selected, settings)
    context.write(workspace / "user-context.json", projected)
    message, receipt = context.complete_message(workspace, "Native request", settings)
    assert rows[0]["source_session_id"] not in message
    assert "private-run-id" not in message and '"arm"' not in message
    assert receipt["session_count"] == len(rows) and receipt["model_evidence_policy"] == model_view.POLICY
    assert receipt["capacity_checks"] == selected["capacity_checks"]
    assert model_view.project_document(projected, settings) == projected


def test_all_users_advance_through_same_tiers_and_terminal_overflow_never_drops_samples(tmp_path):
    calls = Requests()
    document = prepare(tmp_path, sessions(tasks=6), calls)
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(2)))
    assert selected["payload"]["tier"] == 2
    assert [len(user["trajectories"]) for user in selected["payload"]["users"]] == [2, 2]
    with pytest.raises(ValueError, match="no tasks discarded"):
        run(context.select(document, tmp_path / "user-context", calls, count_until(99)))
    failure = json.loads((tmp_path / "user-context/capacity-failure.json").read_text())
    assert failure["tier"] == 3 and failure["task_sample_count"] == 12
    assert len([call for call in calls.calls if call["operation"] == "user_summary"]) == 2


@pytest.mark.parametrize("kind", ["duplicate", "execution", "unassigned"])
def test_invalid_roster_stops_before_any_summary(tmp_path, kind):
    rows, calls = sessions(), Requests()
    settings = config(users=2, all_tasks=copy.deepcopy(rows))
    if kind == "duplicate":
        rows.append(copy.deepcopy(rows[0]))
    elif kind == "execution":
        rows[1]["execution_id"] = rows[0]["execution_id"]
    else:
        rows[-1]["task_id"] = "other-task"
    with pytest.raises(ValueError):
        prepare(tmp_path, rows, calls, settings)
    assert calls.calls == []


@pytest.mark.parametrize("missing,eligible,summary_calls", [("task", 11, 2), ("user", 6, 1), ("all", 0, 0)])
def test_missing_eligible_evidence_retains_frozen_coverage_without_fabrication(tmp_path, missing, eligible, summary_calls):
    frozen, calls = sessions(), Requests()
    rows = copy.deepcopy(frozen[:-1] if missing == "task" else frozen[:6] if missing == "user" else [])
    settings = config(users=2, all_tasks=frozen)
    document = prepare(tmp_path, rows, calls, settings)
    assert len(calls.calls) == summary_calls
    payload = document["payload"]
    assert payload["user_count"] == 2 and payload["task_sample_count"] == eligible
    assert payload["coverage"]["expected_sample_count"] == 12
    assert payload["coverage"]["eligible_sample_count"] == eligible
    assert payload["coverage"]["missing_sample_count"] == 12 - eligible
    assert payload["coverage"]["complete"] is False
    for user in payload["users"]:
        if not user["trajectories"]:
            assert user["summary"] == {"text": None, "status": "no_eligible_sessions", "lossy_model_generated": False}
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(0)))
    workspace = tmp_path / "workspace"
    for row in rows:
        context.write(workspace / "sessions" / (row["session_id"] + ".json"), row)
    context.write(workspace / "user-context.json", selected)
    _, receipt = flow.complete_summary_message(workspace, "Native request", settings)
    assert receipt["summary_count"] == summary_calls and receipt["session_count"] == eligible
    assert receipt["coverage"]["missing_sample_count"] == 12 - eligible


@pytest.mark.parametrize("damage", ["response", "request", "uncertain"])
def test_cache_corruption_or_uncertain_response_never_causes_replay(tmp_path, damage):
    calls = Requests()
    prepare(tmp_path, sessions(), calls)
    path = sorted((tmp_path / "user-context/requests").glob("*/response.json"))[0]
    if damage == "response":
        data = json.loads(path.read_text())
        data["text"] += "changed"
        context.write(path, data)
    elif damage == "request":
        context.write(path.with_name("request.json"), {"changed": True})
    else:
        context.write(path, {"status": "started"})
    before = len(calls.calls)
    with pytest.raises(ValueError, match="uncertain|changed"):
        prepare(tmp_path, sessions(), calls)
    assert len(calls.calls) == before


def test_direct_message_has_one_summary_per_user_and_complete_original_source_files(tmp_path):
    rows, calls = sessions(), Requests()
    document = prepare(tmp_path, rows, calls)
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(1)))
    workspace = tmp_path / "workspace"
    for row in rows:
        context.write(workspace / "sessions" / (row["session_id"] + ".json"), row)
    context.write(workspace / "user-context.json", selected)
    message, receipt = flow.complete_summary_message(workspace, "Native request", config())
    assert message.startswith("Native request" + context.GUIDANCE)
    assert receipt["session_count"] == 12 and receipt["summary_count"] == 2
    assert receipt["compression_tier"] == 1 and receipt["lossy_model_compression"] is True
    for user in selected["payload"]["users"]:
        assert message.count(user["summary"]["text"]) == 1
    for row in rows:
        assert json.loads((workspace / "sessions" / (row["session_id"] + ".json")).read_text())["_trajectory"] == row["_trajectory"]
        assert row["execution_id"] in message and row["source_session_id"] in message
    path = next((workspace / "sessions").glob("*.json"))
    changed = json.loads(path.read_text())
    changed["_trajectory"] += "changed"
    context.write(path, changed)
    with pytest.raises(ValueError, match="original session inputs"):
        flow.complete_summary_message(workspace, "Native request", config())


@pytest.mark.parametrize("bad", [None, {"scope": "guessed", "prompt_tokens": 100, "context_limit": 1000, "reserved_output_tokens": 1},
    {"scope": "full_request", "prompt_tokens": True, "context_limit": 1000, "reserved_output_tokens": 1}])
def test_capacity_contract_requires_callback_and_honest_scope(tmp_path, bad):
    calls = Requests()
    document = prepare(tmp_path, sessions(), calls)
    with pytest.raises(ValueError, match="capacity callback|scope"):
        run(context.select(document, tmp_path / "user-context", calls, None if bad is None else lambda message: bad))
    assert len(calls.calls) == 2


def test_evolution_uses_only_user_batch_requests_and_preserves_native_metadata(fixture, monkeypatch):
    root, bank, settings, rows = fixture
    settings.update(config(), initial_bank=str(root / "S0"), all_tasks=settings["all_tasks"],
        target_skill="alpha", round=1, arm="clean", _user_context_token_count=lambda *args: {})
    # Two tasks per user makes a per-task summarization regression observable.
    more = []
    from scripts.wildclawbench.skill_assignments import make_assignment
    for row in rows:
        second = copy.deepcopy(row)
        second.update(make_assignment({"task_id": "second_task", "short_id": "03.02"}, "alpha", row["user_id"], 1))
        second.update(session_id=row["session_id"] + "-second", execution_id=row["execution_id"] + "-second")
        more.append(second)
    rows += more
    settings["all_tasks"] += [make_assignment({"task_id": "second_task", "short_id": "03.02"}, "alpha", row["user_id"], 1) for row in more]
    observed = []
    async def whole(attempt, bank_dir, bank, normalized, cfg, record, summary_path):
        observed.extend(normalized)
        return []
    monkeypatch.setattr(evolution, "_whole_night", whole)
    assert evolution.propose_candidates(root / "user-batch", bank, rows, settings) == []
    assert LocalSummary.calls == 6 and len(observed) == 12
    assert all(row["_skills_referenced"] == ["alpha", "support"] for row in observed)
    assert all(row["_summary"] == context.summary_reference(row["user_id"]) for row in observed)
    record = json.loads((root / "user-batch/evolution/proposal-summary.json").read_text())
    assert record["settings"]["native_user_context_policy"] == context.POLICY
    assert record["user_context"]["per_task_summary_calls"] == 0
    assert evolution.propose_candidates(root / "user-batch", bank, rows, settings) == []
    assert LocalSummary.calls == 6


def test_missing_capacity_callback_rejected_before_model(fixture):
    root, bank, settings, rows = fixture
    settings.update(config())
    with pytest.raises(evolution.EvolutionError, match="_user_context_token_count"):
        evolution.propose_candidates(root / "bad", bank, rows, settings)
    assert LocalSummary.calls == 0


def test_native_runner_counts_actual_workspace_and_checkpoints_user_context(fixture, monkeypatch):
    import subprocess
    root, bank, settings, rows = fixture
    settings.update(config(), evolution_timeout_seconds=1800)
    counts, calls = [], []
    def count(message, workspace, conf):
        assert (workspace / "EVOLVE_AGENTS.md").is_file()
        assert (workspace / "skills/alpha/SKILL.md").is_file()
        assert message.startswith("Process the 6 session file(s)")
        counts.append(message)
        return {"scope": "assembled_user_message", "prompt_tokens": 1000,
                "context_limit": 262144, "reserved_output_tokens": 4096}
    def delegate(workspace, home, message, conf, sid):
        calls.append(message)
        assert message == counts[-1]
        document = json.loads((workspace / "user-context.json").read_text())
        assert document["payload"]["user_count"] == 6
        assert all(len(user["trajectories"]) == 1 for user in document["payload"]["users"])
        path = flow.session_file(home, sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"type": "session", "id": sid}) + "\n" + json.dumps({
            "type": "message", "message": {"role": "assistant", "stopReason": "stop",
                "content": [{"type": "text", "text": "Skip after review."}]}}) + "\n")
        context.write(home / "agent-quiescence.json", {"quiescent": True, "surviving_writers": [],
            "agent_exit_code": 0, "deadline_expired": False})
        return subprocess.CompletedProcess([], 0, "done", "")
    settings.update(_user_context_token_count=count, evolution_runner=delegate)
    monkeypatch.setattr(flow, "mechanical_validation", lambda *args: {"passed": True})
    monkeypatch.setattr(evolution, "_collect_atomic_candidate", lambda *args: [])
    assert evolution.propose_candidates(root / "native", bank, rows, settings) == []
    assert len(counts) == len(calls) == 1 and LocalSummary.calls == 6
    record = json.loads((root / "native/evolution/proposal-summary.json").read_text())
    attempt = Path(record["attempt_dir"])
    proof = flow.completed_per_skill_validation(attempt, bank, settings)
    assert proof["native_returncode"] == 0
    checkpoint = Path(proof["checkpoint"])
    assert (checkpoint.parent / "user-context.json").is_file()
    document = json.loads((attempt / "workspace/user-context.json").read_text())
    document["payload"]["users"][0]["summary"]["text"] += " changed"
    context.write(attempt / "workspace/user-context.json", document)
    with pytest.raises(ValueError, match="context differs"):
        flow.completed_per_skill_validation(attempt, bank, settings)


def test_resume_before_native_generation_reuses_all_completed_user_summaries(fixture, monkeypatch):
    root, bank, settings, rows = fixture
    settings.update(config(), _user_context_token_count=lambda *args: {})
    attempts = []
    async def interrupted_before_native(attempt, *args):
        attempts.append(attempt)
        if len(attempts) == 1:
            raise RuntimeError("fixture failed before native invocation")
        return []
    monkeypatch.setattr(evolution, "_whole_night", interrupted_before_native)
    with pytest.raises(RuntimeError, match="before native"):
        evolution.propose_candidates(root / "resumable", bank, rows, settings)
    assert LocalSummary.calls == 6
    assert evolution.propose_candidates(root / "resumable", bank, rows, settings) == []
    assert attempts[0] == attempts[1] and LocalSummary.calls == 6


def test_failed_started_native_user_batch_is_not_automatically_reexecuted(fixture, monkeypatch):
    root, bank, settings, rows = fixture
    settings.update(config(), _user_context_token_count=lambda *args: {})
    calls = []
    async def started_native(attempt, *args):
        calls.append(attempt)
        context.write(attempt / "native-flow/run-fixture/invocation.json", {"started": True})
        raise RuntimeError("fixture native call already started")
    monkeypatch.setattr(evolution, "_whole_night", started_native)
    with pytest.raises(RuntimeError, match="already started"):
        evolution.propose_candidates(root / "stopped", bank, rows, settings)
    assert LocalSummary.calls == 6
    with pytest.raises(evolution.EvolutionError, match="already started"):
        evolution.propose_candidates(root / "stopped", bank, rows, settings)
    assert len(calls) == 1 and LocalSummary.calls == 6


def test_evolution_continues_with_eligible_subset_and_records_missing_user(fixture, monkeypatch):
    root, bank, settings, rows = fixture
    settings.update(config(), users=6, _user_context_token_count=lambda *args: {})
    rows[-1]["messages"] = []  # No actual linked read; the prompt alone is not evidence.
    observed = []
    async def whole(attempt, bank_dir, bank, normalized, cfg, record, summary_path):
        observed.extend(normalized)
        return []
    monkeypatch.setattr(evolution, "_whole_night", whole)
    assert evolution.propose_candidates(root / "partial", bank, rows, settings) == []
    assert LocalSummary.calls == 5 and len(observed) == 5
    record = json.loads((root / "partial/evolution/proposal-summary.json").read_text())
    assert record["user_context_coverage"]["missing_sample_count"] == 1
    assert record["user_context_coverage"]["expected_sample_count"] == 6
    assert record["user_context"]["summary_count"] == 5
    base = json.loads((Path(record["attempt_dir"]) / "user-context/base.json").read_text())
    absent = base["payload"]["users"][-1]
    assert absent["user_id"] == rows[-1]["user_id"] and absent["summary"]["status"] == "no_eligible_sessions"


def formatted_config(**patch):
    return config(native_user_summary_input=context.FORMATTED_INPUT, **patch)


def full_capacity(messages, limit=100000):
    return {"scope": "full_request", "prompt_tokens": len(json.dumps(messages, ensure_ascii=False)),
            "context_limit": limit, "max_output_tokens": 100}


@pytest.mark.parametrize("rollout", [False, True])
def test_formatter_uses_configured_result_limit_without_widening_other_fields(rollout):
    from evolve_server.pipeline.summarizer import build_session_trajectory
    turn = {"prompt_text": "p" * 500 + "PROMPT_END", "response_text": "r" * 500 + "RESPONSE_END",
        "tool_calls": [{"id": "call", "function": {"name": "exec", "arguments": "a" * 500 + "ARGS_END"}}],
        "tool_results": [{"tool_call_id": "call", "content": "x" * 500 + "VISIBLE_RESULT" + "y" * 4000 + "CLIPPED_END"}]}
    if rollout:
        turn["_rollout_idx"] = 0
    row = {"turns": [turn]}
    assert "VISIBLE_RESULT" not in build_session_trajectory(row)
    text = build_session_trajectory({**row, "_tool_observation_content_max_chars": 4096})
    assert "VISIBLE_RESULT" in text
    assert not any(value in text for value in ("PROMPT_END", "RESPONSE_END", "ARGS_END", "CLIPPED_END"))


@pytest.mark.parametrize("value", [True, 0, 239, 4097, None])
def test_formatter_rejects_invalid_result_limit(value):
    from evolve_server.pipeline.summarizer import build_session_trajectory
    with pytest.raises(ValueError, match="tool-observation"):
        build_session_trajectory({"turns": [], "_tool_observation_content_max_chars": value})


def test_summary_allowance_and_formatter_policy_change_cache_identity(tmp_path):
    rows, calls = sessions(), Requests()
    settings = formatted_config(native_summary_max_tokens=8192, summary_tool_result_content_max_chars=4096)
    assert context.summary_output_tokens(settings) == 8192
    assert context.summary_output_tokens(formatted_config()) == 4096
    run(context.prepare(rows, settings, tmp_path, calls, lambda row: {}, full_capacity))
    for changed in ({"native_summary_max_tokens": 4096}, {"summary_tool_result_content_max_chars": 400}):
        with pytest.raises(ValueError, match="identity"):
            context.verified_summary_inputs(rows, {**settings, **changed}, tmp_path)
    assert len(calls.calls) == 2


def test_batch_summary_request_uses_independent_output_allowance():
    class Client:
        def __init__(self):
            self.kwargs = []

        async def chat(self, messages, **kwargs):
            self.kwargs.append(kwargs)
            return "Complete summary"

    client = Client()
    settings = formatted_config(native_summary_max_tokens=8192)
    request = evolution._BoundedSummarizer(client, settings)
    assert run(request.user_context_request([{"role": "user", "content": "Evidence"}])) == "Complete summary"
    assert client.kwargs[0]["max_tokens"] == 8192
    assert settings["llm_max_tokens"] == 4096


def prepare_formatted(tmp_path, rows, request, count=full_capacity):
    def forbidden_raw_payload(row):
        raise AssertionError("Formatted summaries must not build raw-session payloads")
    return run(context.prepare(rows, formatted_config(), tmp_path / "user-context", request,
        forbidden_raw_payload, count))


def test_formatted_summary_reads_complete_formatter_output_without_raw_payload(tmp_path):
    rows, calls = sessions(tasks=3), Requests()
    document = prepare_formatted(tmp_path, rows, calls)
    assert len(calls.calls) == 2 and document["summary_input_tier"] == 0
    for call, user in zip(calls.calls, document["payload"]["users"]):
        assert call["summary_input"] == context.FORMATTED_INPUT
        assert call["trajectories"] == user["trajectories"]
        assert all(set(item) == {"source"} for item in call["tasks"])
        assert [item["text"] for item in call["trajectories"]] == [
            row["_trajectory"] for row in rows if row["user_id"] == user["user_id"]]
    assert len(context.verified_summary_inputs(rows, formatted_config(), tmp_path / "user-context")) == 2


def test_failed_formatted_summary_drains_delayed_success_to_cache_and_never_replays_it(tmp_path):
    rows, calls = sessions(tasks=2), []
    failure = RuntimeError("fixture provider failed")
    async def request(messages):
        user = json.loads(messages[1]["content"])["user_id"]
        calls.append(user)
        if user == "user-00":
            raise failure
        await asyncio.sleep(0.02)
        return "Completed delayed user summary"
    with pytest.raises(RuntimeError) as caught:
        prepare_formatted(tmp_path, rows, request)
    assert caught.value is failure
    records = {}
    for path in (tmp_path / "user-context/requests").glob("*/request.json"):
        user = json.loads(json.loads(path.read_text())["messages"][1]["content"])["user_id"]
        records[user] = json.loads(path.with_name("response.json").read_text())
    assert records["user-00"]["status"] == "started"
    assert records["user-01"]["status"] == "completed"
    assert records["user-01"]["text"] == "Completed delayed user summary"
    assert calls == ["user-00", "user-01"]
    for _ in range(2):
        with pytest.raises(ValueError, match="uncertain"):
            prepare_formatted(tmp_path, rows, request)
    assert calls == ["user-00", "user-01"]


def test_every_summary_preflight_precedes_any_summary_and_all_users_pair_together(tmp_path):
    rows, calls, events = sessions(tasks=5), Requests(), []
    async def count(messages):
        data = json.loads(messages[1]["content"])
        events.append(("count", data["operation"], data["user_id"], data["tier"]))
        overflow = data["operation"] == "user_summary" and data["user_id"] == "user-00" and data["tier"] == 0
        return {"scope": "full_request", "prompt_tokens": 1000 if overflow else 100,
                "context_limit": 1000, "reserved_output_tokens": 10}
    async def request(messages):
        data = json.loads(messages[1]["content"])
        events.append(("request", data["operation"], data["user_id"], data["tier"]))
        return await calls(messages)
    document = prepare_formatted(tmp_path, rows, request, count)
    assert events[:2] == [("count", "user_summary", "user-00", 0), ("count", "user_summary", "user-01", 0)]
    first_summary = next(i for i, item in enumerate(events) if item[:2] == ("request", "user_summary"))
    assert all(("count", "user_summary", uid, 1) in events[:first_summary] for uid in ("user-00", "user-01"))
    assert document["summary_input_tier"] == 1
    assert [len(user["trajectories"]) for user in document["payload"]["users"]] == [3, 3]
    assert len([call for call in calls.calls if call["operation"] == "user_summary"]) == 2
    assert len([call for call in calls.calls if call["operation"] == "trajectory_pair"]) == 4
    for item in context.verified_summary_inputs(rows, formatted_config(), tmp_path / "user-context"):
        assert len(item["dependencies"]) == 2
    before = len(calls.calls)
    assert prepare_formatted(tmp_path, rows, request, count) == document
    assert len(calls.calls) == before


def test_summary_precompression_replays_multiple_uniform_tiers_without_changing_samples(tmp_path):
    rows, calls = sessions(tasks=6), Requests()
    def count(messages):
        data = json.loads(messages[1]["content"])
        overflow = data["operation"] == "user_summary" and data["user_id"] == "user-00" and data["tier"] < 2
        return {"scope": "full_request", "prompt_tokens": 1000 if overflow else 100,
                "context_limit": 1000, "reserved_output_tokens": 10}
    document = prepare_formatted(tmp_path, rows, calls, count)
    assert document["summary_input_tier"] == 2
    assert document["payload"]["task_sample_count"] == 12
    assert [len(user["trajectories"]) for user in document["payload"]["users"]] == [2, 2]
    verified = context.verified_summary_inputs(rows, formatted_config(), tmp_path / "user-context")
    assert [len(item["dependencies"]) for item in verified] == [4, 4]
    assert len([item for item in calls.calls if item["operation"] == "user_summary"]) == 2
    assert [check["tier"] for check in document["summary_capacity_checks"]] == [0, 0, 1, 1, 2, 2]


def streaming_fixture(tmp_path):
    rows, calls = sessions(tasks=2), Requests()
    for index, row in enumerate(rows[:2]):
        row["_trajectory"] = (f"Action {index}: 中文 🧪 result\n" * 450)
    document = prepare_formatted(tmp_path, rows, calls, lambda messages: full_capacity(messages, 5000))
    return rows, calls, document


def test_oversized_pair_streams_all_ordered_fragments_with_all_sources_and_exact_carry(tmp_path):
    rows, calls, document = streaming_fixture(tmp_path)
    assert document["summary_input_tier"] == 1 and document["payload"]["task_sample_count"] == 4
    assert all(len(user["trajectories"]) == 1 for user in document["payload"]["users"])
    chunks = [item for item in calls.calls if item["operation"] == "trajectory_pair_chunk"]
    assert len(chunks) > 2
    assert len([item for item in calls.calls if item["operation"] == "user_summary"]) == 2
    for index, row in enumerate(rows[:2]):
        pieces = [item for item in chunks if item["source_group_index"] == index]
        assert "".join(item["fragment"] for item in pieces) == row["_trajectory"]
        assert [item["source_text_offset"] for item in pieces] == [0] + [item["source_text_end"] for item in pieces[:-1]]
        assert all(item["sources"] == [context.source(row) for row in rows[:2]] for item in pieces)
    assert chunks[0]["prior_pair_compression"] == ""
    assert all(item["prior_pair_compression"] == "Lossy paired trajectory narrative" for item in chunks[1:])
    assert all(not item["capacity_check"]["exceeds_counted_capacity"] for item in document["requests"]
               if item["operation"] != "user_summary")
    verified = context.verified_summary_inputs(rows, formatted_config(), tmp_path / "user-context")
    assert len(verified[0]["dependencies"]) == len(chunks)
    assert json.loads(verified[0]["request"]["messages"][1]["content"])["trajectories"][0]["sources"] == [
        context.source(row) for row in rows[:2]]
    before = len(calls.calls)
    assert prepare_formatted(tmp_path, rows, calls, lambda messages: full_capacity(messages, 5000)) == document
    assert len(calls.calls) == before


def test_started_stream_fragment_is_never_automatically_replayed(tmp_path):
    rows, calls, document = streaming_fixture(tmp_path)
    receipt = next(item for item in document["requests"] if item["operation"] == "trajectory_pair_chunk")
    path = tmp_path / "user-context/requests" / receipt["request_sha256"] / "response.json"
    context.write(path, {"status": "started", "request_sha256": receipt["request_sha256"]})
    before = len(calls.calls)
    with pytest.raises(ValueError, match="uncertain"):
        prepare_formatted(tmp_path, rows, calls, lambda messages: full_capacity(messages, 5000))
    assert len(calls.calls) == before


@pytest.mark.parametrize("damage", ["offset", "response", "input", "original"])
def test_readonly_summary_replay_rejects_changed_stream_dependencies(tmp_path, damage):
    rows, calls, document = streaming_fixture(tmp_path)
    directory = tmp_path / "user-context"
    receipt = next(item for item in document["requests"] if item["operation"] == "trajectory_pair_chunk")
    if damage == "offset":
        receipt["source_text_offset"] += 1
        context.write(directory / "base.json", document)
    elif damage == "response":
        path = directory / "requests" / receipt["request_sha256"] / "response.json"
        response = json.loads(path.read_text())
        response["text"] += " changed"
        context.write(path, response)
    elif damage == "input":
        document["summary_inputs"][0]["request"]["messages"][1]["content"] += " changed"
        context.write(directory / "base.json", document)
    else:
        rows[0]["_trajectory"] += " changed"
    with pytest.raises(ValueError):
        context.verified_summary_inputs(rows, formatted_config(), directory)


@pytest.mark.parametrize("kind", ["missing", "user_only", "single_group", "metadata"])
def test_summary_capacity_failures_never_start_user_summary(tmp_path, kind):
    rows, calls = sessions(tasks=1 if kind == "single_group" else 2), Requests()
    count = (None if kind == "missing" else
        (lambda messages: {**full_capacity(messages), "scope": "assembled_user_message"}) if kind == "user_only" else
        (lambda messages: full_capacity(messages, 1)))
    with pytest.raises(ValueError, match="capacity|full_request"):
        prepare_formatted(tmp_path, rows, calls, count)
    assert calls.calls == []


def test_formatted_evolver_pairing_checks_real_merge_messages_and_does_not_resummarize(tmp_path):
    rows, calls = sessions(tasks=3), Requests()
    document = prepare_formatted(tmp_path, rows, calls)
    counted = []
    def count(messages):
        counted.append(messages)
        return full_capacity(messages)
    selected = run(context.select(document, tmp_path / "user-context", calls, count_until(1), request_count=count))
    assert selected["payload"]["tier"] == 1 and len(counted) == 2
    assert all(json.loads(messages[1]["content"])["operation"] == "trajectory_pair" for messages in counted)
    assert len([item for item in calls.calls if item["operation"] == "user_summary"]) == 2
    with pytest.raises(ValueError, match="summary/merge capacity callback"):
        run(context.select(document, tmp_path / "user-context", calls, count_until(0)))


def test_formatted_mode_requires_summary_callback_before_any_model(fixture):
    root, bank, settings, rows = fixture
    settings.update(formatted_config(), _user_context_token_count=lambda *args: {})
    with pytest.raises(evolution.EvolutionError, match="_user_summary_token_count"):
        evolution.propose_candidates(root / "no-summary-counter", bank, rows, settings)
    assert LocalSummary.calls == 0


def test_formatted_capacity_failure_retains_complete_formatter_files_before_model(fixture):
    root, bank, settings, rows = fixture
    settings.update(formatted_config(), _user_context_token_count=lambda *args: {},
        _user_summary_token_count=lambda messages, conf: full_capacity(messages, 1))
    with pytest.raises(ValueError, match="final equal-user pairing tier"):
        evolution.propose_candidates(root / "oversized", bank, rows, settings)
    assert LocalSummary.calls == 0
    record = json.loads((root / "oversized/evolution/proposal-summary.json").read_text())
    originals = list((Path(record["attempt_dir"]) / "native-summaries").glob("*.json"))
    assert len(originals) == 6
    assert all(json.loads(path.read_text())["_trajectory"] for path in originals)


def test_evolution_records_formatted_mode_and_exact_one_summary_per_user(fixture, monkeypatch):
    root, bank, settings, rows = fixture
    counted = []
    def count(messages, conf):
        counted.append(messages)
        assert conf["native_user_summary_input"] == context.FORMATTED_INPUT
        return full_capacity(messages)
    settings.update(formatted_config(), _user_context_token_count=lambda *args: {}, _user_summary_token_count=count)
    async def whole(*args):
        return []
    monkeypatch.setattr(evolution, "_whole_night", whole)
    assert evolution.propose_candidates(root / "formatted", bank, rows, settings) == []
    assert LocalSummary.calls == 6 and len(counted) == 6
    record = json.loads((root / "formatted/evolution/proposal-summary.json").read_text())
    assert record["settings"]["native_user_summary_input"] == context.FORMATTED_INPUT
    assert record["user_context"]["summary_count"] == 6
    assert record["user_context"]["pre_summary_pair_calls"] == 0


@pytest.mark.parametrize("limit,visible", [(400, False), (4096, True)])
def test_evolution_wires_frozen_result_limit_into_real_summary_input(fixture, monkeypatch, limit, visible):
    root, bank, settings, rows = fixture
    for row in rows:
        row["messages"].extend([
            {"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "long-result",
                "name": "exec", "arguments": {"command": "inspect result"}}]}},
            {"message": {"role": "toolResult", "toolCallId": "long-result",
                "content": [{"type": "text", "text": "x" * 600 + "RESULT_AFTER_400"}]}},
        ])
    counted = []
    def count(messages, conf):
        counted.append(messages)
        assert conf["native_summary_max_tokens"] == 8192
        return full_capacity(messages)
    settings.update(formatted_config(native_summary_max_tokens=8192,
        summary_tool_result_content_max_chars=limit),
        _user_context_token_count=lambda *args: {}, _user_summary_token_count=count)
    async def whole(*args):
        return []
    monkeypatch.setattr(evolution, "_whole_night", whole)
    assert evolution.propose_candidates(root / "formatted", bank, rows, settings) == []
    assert all(("RESULT_AFTER_400" in json.dumps(messages)) is visible for messages in counted)
    record = json.loads((root / "formatted/evolution/proposal-summary.json").read_text())
    assert record["settings"]["summary_tool_result_content_max_chars"] == limit
    assert record["settings"]["native_summary_max_tokens"] == 8192
