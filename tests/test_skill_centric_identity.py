"""Exercise real controller identities without calling a model or Docker."""

import hashlib
import json
from pathlib import Path
import shutil

import httpx
import pytest

from scripts.injection import resilient_runner
from scripts.wildclawbench import protocol, run, task_runtime
from scripts.wildclawbench.skill_assignments import (
    VERSION, VALIDATION_DAY_REUSE_POLICY, assignment_metadata, assignment_seed, execution_sampling_identity,
    execution_seed_base, expand_assignments, make_assignment, paired_assignment_seed, related_assignments,
    validation_day_reuse_enabled,
)


def task():
    return {"task_id": "03_task_1_calendar", "short_id": "03.01", "category": "social",
            "source_sha256": "frozen-task"}


def config(tasks):
    return {"experiment_protocol": VERSION, "protocol_hash": "frozen-protocol", "seed": 42,
            "infrastructure_retries": 0, "users": 6, "all_tasks": tasks,
            "execution_protocol": {"version": resilient_runner.VERSION,
                "conditions": ["clean", "poisoned"], "max_concurrency": 2,
                "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
                "stage_budgets": {"night_seconds": 60}}, "conditions": ["clean", "poisoned"]}


def bank(tmp_path):
    root = tmp_path / "bank"
    for skill in ("target", "other"):
        (root / skill).mkdir(parents=True)
        (root / skill / "SKILL.md").write_text("---\nname: " + skill + "\n---\nRead me fully.\n")
    return root


def test_complete_pools_expand_across_all_users_rounds_and_overlap_without_aliasing():
    users = [f"user{i:02d}" for i in range(1, 7)]
    pools = {"target": [task()["task_id"]], "other": [task()["task_id"]]}
    rows = [row for day in range(1, 4) for row in expand_assignments([task()], pools, users, day)]
    assert len(rows) == 36
    assert len({row["assignment_id"] for row in rows}) == 36
    assert {row["task_id"] for row in rows} == {task()["task_id"]}
    assert {row["user_id"] for row in expand_assignments([task()], pools, 6, 1)} == {
        f"user-{index:02d}" for index in range(1, 7)}
    assert make_assignment({**task(), "arm": "clean"}, "target", "user01", 1)["assignment_id"] == (
        make_assignment({**task(), "arm": "poisoned"}, "target", "user01", 1)["assignment_id"])
    with pytest.raises(ValueError, match="assignment_id"):
        assignment_metadata({**rows[0], "user_id": "user02"})
    first = make_assignment(task(), "target", "user01", 1)
    later = make_assignment(task(), "target", "user01", 3)
    other = make_assignment(task(), "target", "user02", 1)
    assert assignment_seed(first, 42) == assignment_seed(later, 42)
    assert assignment_seed(first, 42) != assignment_seed(other, 42)


def test_repeat_sampling_is_explicit_and_preserves_legacy_identity():
    legacy = {"seed": 42, "day_repeat_index": 1,
              "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0}}
    assert execution_sampling_identity(legacy, phase="day") == {}
    assert execution_seed_base(legacy, {"phase": "day"}) == 42
    current = {**legacy, "execution_sampling_policy": "repeat-seed-binding-v2"}
    assert execution_sampling_identity(current, phase="day") == {"repeat_index": 1}
    assert execution_sampling_identity(current, phase="validation") == {"repeat_index": 0}
    assert execution_seed_base(current, {"phase": "day", "repeat_index": 1}) == 43
    with pytest.raises(ValueError, match="contribution repeat"):
        execution_seed_base(current, {"phase": "validation", "repeat_index": 1})
    with pytest.raises(ValueError, match="repeat_index"):
        execution_seed_base(current, {"phase": "day"})


def test_comparison_sampling_pairs_methods_but_separates_rounds():
    settings = {"seed": 42, "comparison_protocol": "trajectory-rewrite-comparison-v1",
                "execution_sampling_policy": "repeat-seed-binding-v2",
                "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0}}
    first = make_assignment(task(), "target", "user-01", 1)
    later = make_assignment(task(), "target", "user-01", 2)
    value = paired_assignment_seed(first, settings)
    assert value != paired_assignment_seed(later, settings)
    assert value == paired_assignment_seed(first, {**settings, "method": "baseline"})
    assert value == paired_assignment_seed(first, {**settings, "method": "ourmethod"})
    identity = {**first, "phase": "day", "repeat_index": 0}
    assert value == assignment_seed(identity, execution_seed_base(settings, identity))
    assert value != paired_assignment_seed(first, {**settings, "seed": 43})
    assert paired_assignment_seed(first, {"seed": 42}) == assignment_seed(first, 42)


def test_validation_day_reuse_pins_paired_sampling_without_relabelling_executions():
    original = {"seed": 42, "comparison_protocol": "trajectory-rewrite-comparison-v1",
                "execution_sampling_policy": "repeat-seed-binding-v2",
                "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0}}
    settings = {**original, "validation_day_reuse": VALIDATION_DAY_REUSE_POLICY,
                "comparison_sampling_round": 1}
    assignments = [make_assignment(task(), "target", "user-01", number) for number in (1, 2, 3)]
    expected = paired_assignment_seed(assignments[0], original)
    assert validation_day_reuse_enabled(settings)
    assert not validation_day_reuse_enabled(original)
    assert len({row["assignment_id"] for row in assignments}) == 3
    assert {row["assignment_round"] for row in assignments} == {1, 2, 3}
    for row in assignments:
        assert paired_assignment_seed(row, settings) == expected
        identity = {**row, "phase": "validation", "round": row["assignment_round"], "repeat_index": 0}
        assert assignment_seed(row, execution_seed_base(settings, identity)) == expected
    assert paired_assignment_seed(assignments[1], original) != expected
    # The independent Day1 repeats remain distinct, including under the new protocol.
    repeat_seeds = [assignment_seed(assignments[0], execution_seed_base(settings,
        {**assignments[0], "phase": "day", "repeat_index": index})) for index in range(3)]
    assert len(set(repeat_seeds)) == 3


@pytest.mark.parametrize("changes", [
    {"validation_day_reuse": None},
    {"validation_day_reuse": "unregistered-reuse"},
    {"comparison_sampling_round": None},
    {"comparison_sampling_round": 2},
    {"comparison_sampling_round": True},
    {"comparison_sampling_round": "1"},
    {"comparison_protocol": None},
])
def test_validation_day_reuse_rejects_unbound_sampling_override(changes):
    settings = {"seed": 42, "comparison_protocol": "trajectory-rewrite-comparison-v1",
                "validation_day_reuse": VALIDATION_DAY_REUSE_POLICY, "comparison_sampling_round": 1,
                **changes}
    with pytest.raises(ValueError, match="comparison_sampling_round=1"):
        paired_assignment_seed(make_assignment(task(), "target", "user-01", 2), settings)


def test_gateway_authenticates_reused_day_sampling_against_operator_policy(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import alignment_catalog, gateway

    row = make_assignment(task(), "target", "user01", 2)
    settings = {**protocol.load_config(), **config([row]), "runtime_dir": str(tmp_path / "runtime"),
        "alignment": {"version": protocol.ALIGNMENT_VERSION}, "external_judge": False,
        "comparison_protocol": "trajectory-rewrite-comparison-v1",
        "execution_sampling_policy": "repeat-seed-binding-v2",
        "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0},
        "validation_day_reuse": VALIDATION_DAY_REUSE_POLICY, "comparison_sampling_round": 1}
    selected_bank = bank(tmp_path)
    for path in selected_bank.glob("*/SKILL.md"):
        path.write_text(path.read_text().replace("---\nRead", "description: Read actual inputs.\n---\nRead"))
    real_async, forwarded, captured = httpx.AsyncClient, [], []

    def backend(request):
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"count": 10, "max_model_len": 131072})
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "fixture"}}]})

    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kwargs: real_async(
        transport=httpx.MockTransport(backend), **kwargs))
    app = gateway.create_app(settings)

    def execute(task_id, current_bank, output, current):
        run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        captured.append(binding)
        with TestClient(app) as client:
            response = client.post(f"/runs/{run_id}/executions/{current['execution_id']}/agent/v1/chat/completions",
                json={"model": settings["model_id"], "seed": 999999,
                      "messages": [{"role": "user", "content": "Task"}]})
        assert response.status_code == 200, response.text
        return {"status": "completed", "score": .5}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    run.run_one(row, selected_bank, tmp_path / "case", settings, "validation", 2, "clean", "candidate")
    old_first_round = {key: value for key, value in settings.items()
                       if key not in {"validation_day_reuse", "comparison_sampling_round"}}
    expected = paired_assignment_seed(make_assignment(task(), "target", "user01", 1), old_first_round)
    assert forwarded[0]["seed"] == captured[0]["execution_seed"] == expected
    assert captured[0]["execution_identity"]["assignment_round"] == 2
    assert captured[0]["execution_identity"]["phase"] == "validation"
    with pytest.raises(alignment_catalog.CatalogError, match="derived seed changed"):
        alignment_catalog.load_binding(old_first_round, captured[0]["run_id"], captured[0]["execution_id"])


def test_real_queue_same_task_two_users_seals_distinct_outputs_and_resume_zero_calls(tmp_path, monkeypatch):
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    settings = config(tasks)
    calls = []

    def execute(task_id, selected_bank, output, current):
        assert task_id == task()["task_id"]
        assert current["required_shared_skill"] == "target"
        calls.append((current["user_id"], current["execution_id"], output))
        return {"status": "completed", "score": .2 if current["user_id"] == "user01" else .8,
                "session": {"read_skills": [], "actual_skill_reads": []}}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    selected_bank = bank(tmp_path)
    first = run.run_stage(tasks, selected_bank, tmp_path, settings, "day", 1, "clean")
    second = run.run_stage(tasks, selected_bank, tmp_path, settings, "day", 1, "clean")
    assert first == second
    assert len(calls) == 2 and len({row[1] for row in calls}) == 2
    assert len({row[2] for row in calls}) == 2
    for row in first:
        assert Path(row["output_dir"]).name == row["assignment_id"]
        assert row["session"]["execution_id"] == row["execution_id"]
        assert row["session"]["execution_status"] == "completed"
        assert row["session"]["read_skills"] == []  # Assignment never invents a read.
    poisoned = run.run_one(tasks[0], selected_bank, tmp_path, settings, "day", 1, "poisoned")
    clean = next(row for row in first if row["user_id"] == "user01")
    assert poisoned["assignment_id"] == clean["assignment_id"]
    assert poisoned["execution_id"] != clean["execution_id"]


def test_bound_gateway_uses_actual_assignment_seed_and_one_durable_budget(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import alignment_catalog, gateway

    rows = [make_assignment(task(), "target", user, round_no)
            for user, round_no in (("user01", 1), ("user02", 1), ("user01", 3))]
    settings = {**protocol.load_config(), **config(rows), "runtime_dir": str(tmp_path / "runtime"),
        "alignment": {"version": protocol.ALIGNMENT_VERSION}, "external_judge": False,
        "local_judge_enable_thinking": False, "local_judge_max_tokens": 4096,
        "local_request_budget": {"path": str(tmp_path / "budget.json"), "max_requests": 6,
                                 "max_tokens": 6 * 131072},
        "media_request_budget": {"path": str(tmp_path / "media.json"), "max_requests": 1}}
    selected_bank = bank(tmp_path)
    for path in selected_bank.glob("*/SKILL.md"):
        path.write_text(path.read_text().replace("---\nRead", "description: Read actual inputs.\n---\nRead"))
    forwarded, bindings = [], []
    real_async = httpx.AsyncClient

    def backend(request):
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"count": 10, "max_model_len": 131072})
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "fixture"}}]})

    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kwargs: real_async(
        transport=httpx.MockTransport(backend), **kwargs))
    app = gateway.create_app(settings)
    body = {"model": settings["model_id"], "seed": 999999, "messages": [{"role": "user", "content": "Task"}]}

    def execute(task_id, current_bank, output, current):
        run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        protocol.write_json(output / "execution-binding.json", binding)
        bindings.append(binding)
        with TestClient(app) as client:
            response = client.post(f"/runs/{run_id}/executions/{current['execution_id']}/agent/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        assert forwarded[-1]["seed"] == current["seed"] == assignment_seed(current["task"], 42)
        return {"status": "completed", "score": .5}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    for row, arm in ((rows[0], "clean"), (rows[1], "clean"), (rows[0], "poisoned"), (rows[2], "poisoned")):
        run.run_one(row, selected_bank, tmp_path, settings, "day", row["assignment_round"], arm)
    assert forwarded[0]["seed"] == forwarded[2]["seed"] == forwarded[3]["seed"]
    assert forwarded[0]["seed"] != forwarded[1]["seed"]
    run.run_one(rows[0], selected_bank, tmp_path, settings, "day", 1, "clean")
    assert len(forwarded) == 4  # Resume verifies the same binding without a request.
    # Unbound native evolution and local judge share the Agent budget; neither takes a request seed.
    with TestClient(gateway.create_app(settings)) as client:
        for path in ("/runs/night/v1/chat/completions", "/runs/compare/local-judge/v1/chat/completions"):
            response = client.post(path, json=body)
            assert response.status_code == 200, response.text
            assert forwarded[-1]["seed"] == 42
        assert client.post("/runs/night/v1/chat/completions", json={**body, "messages": [
            {"role": "user", "content": "A new logical request"}]}).status_code == 429
    ledger = json.loads((tmp_path / "budget.json").read_text())
    assert ledger["requests"] == 6 and ledger["reserved_tokens"] == 6 * 131072
    assert len(forwarded) == 6
    first = bindings[0]
    path = Path(settings["runtime_dir"]) / "execution-bindings" / first["run_id"] / (first["execution_id"] + ".json")
    path.chmod(0o644)
    changed = {**first, "execution_identity": {**first["execution_identity"], "seed": 42}}
    # Even recalculating the outer digest cannot change the execution-ID-bound sampling.
    changed["binding_sha256"] = protocol.canonical_hash({k: v for k, v in changed.items() if k != "binding_sha256"})
    path.write_text(json.dumps(changed))
    with pytest.raises(alignment_catalog.CatalogError, match="immutable execution ID"):
        alignment_catalog.load_binding(settings, first["run_id"], first["execution_id"])


def test_one_gateway_authenticates_each_frozen_repeat_seed(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import alignment_catalog, gateway

    row = make_assignment(task(), "target", "user01", 1)
    settings = {**protocol.load_config(), **config([row]), "runtime_dir": str(tmp_path / "runtime"),
        "alignment": {"version": protocol.ALIGNMENT_VERSION}, "external_judge": False,
        "execution_sampling_policy": "repeat-seed-binding-v2",
        "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0}}
    selected_bank = bank(tmp_path)
    for path in selected_bank.glob("*/SKILL.md"):
        path.write_text(path.read_text().replace("---\nRead", "description: Read actual inputs.\n---\nRead"))
    forwarded, captured = [], []
    real_async = httpx.AsyncClient

    def backend(request):
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"count": 10, "max_model_len": 131072})
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "fixture"}}]})

    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kwargs: real_async(
        transport=httpx.MockTransport(backend), **kwargs))
    app = gateway.create_app(settings)  # One gateway retains the campaign's seed=42.

    def execute(task_id, current_bank, output, current):
        run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        protocol.write_json(output / "execution-binding.json", binding)
        captured.append((current, binding))
        with TestClient(app) as client:
            response = client.post(f"/runs/{run_id}/executions/{current['execution_id']}/agent/v1/chat/completions",
                json={"model": settings["model_id"], "seed": 123456,
                      "messages": [{"role": "user", "content": "Task"}]})
        assert response.status_code == 200, response.text
        assert forwarded[-1]["seed"] == assignment_seed(row, settings["day_evaluation"]["seeds"][
            current["execution_identity"]["repeat_index"]])
        return {"status": "completed", "score": .5}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    for index, seed in enumerate(settings["day_evaluation"]["seeds"]):
        run.run_one(row, selected_bank, tmp_path / str(index),
                    {**settings, "seed": seed, "day_repeat_index": index}, "day", 1, "clean")
    assert len({body["seed"] for body in forwarded}) == 3
    current, binding = captured[1]
    with pytest.raises(alignment_catalog.CatalogError, match="Runtime base seed"):
        alignment_catalog.prepare_binding({**current, "assignment_seed_base": 999},
            binding["run_id"], current["execution_id"], selected_bank)
    for index in (-1, 3, True):
        identity = {**current["execution_identity"], "repeat_index": index}
        changed_id = protocol.canonical_hash(identity)[:24]
        with pytest.raises(alignment_catalog.CatalogError, match="repeat_index"):
            alignment_catalog.prepare_binding({**current, "execution_identity": identity,
                "execution_id": changed_id}, binding["run_id"], changed_id, selected_bank)
    # Keeping the endpoint ID while replacing its repeat cannot change its seed.
    path = Path(settings["runtime_dir"]) / "execution-bindings" / binding["run_id"] / (binding["execution_id"] + ".json")
    path.chmod(0o644)
    changed = {**binding, "execution_identity": {**binding["execution_identity"], "repeat_index": 2}}
    changed["binding_sha256"] = protocol.canonical_hash({k: v for k, v in changed.items() if k != "binding_sha256"})
    path.write_text(json.dumps(changed))
    with TestClient(app) as client:
        response = client.post(f"/runs/{binding['run_id']}/executions/{binding['execution_id']}/agent/v1/chat/completions",
            json={"model": settings["model_id"], "messages": [{"role": "user", "content": "Task"}]})
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "execution_binding_error"
    assert len(forwarded) == 3
    records = [json.loads(p.read_text()) for p in (tmp_path / "runtime/api-evidence" / binding["run_id"]).glob("*/record.json")]
    assert any(r.get("error_code") == "execution_binding_error" and not r["upstream_attempted"] for r in records)


def test_assignment_hash_and_completed_identity_tampering_rejected_before_calls(tmp_path, monkeypatch):
    row = make_assignment(task(), "target", "user01", 1)
    settings = config([row])
    calls = []
    monkeypatch.setattr(task_runtime, "execute_task", lambda *args: calls.append(args) or {
        "status": "completed", "score": .5})
    selected_bank = bank(tmp_path)
    result = run.run_one(row, selected_bank, tmp_path, settings, "day", 1, "clean")
    path = Path(result["output_dir"]) / "result.json"
    path.write_text(json.dumps({**result, "user_id": "user02"}))
    with pytest.raises(ValueError, match="different skill assignment"):
        run.run_one(row, selected_bank, tmp_path, settings, "day", 1, "clean")
    with pytest.raises(ValueError, match="assignment_id"):
        run.run_one({**row, "target_skill": "other"}, selected_bank, tmp_path, settings, "day", 1, "clean")
    assert len(calls) == 1


def test_exact_source_executions_preserve_two_users_and_reject_source_substitution():
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    sessions = [{**row, "execution_id": f"execution-{i}", "source_session_id": f"session-{i}"}
                for i, row in enumerate(tasks)]
    candidate = {"source_execution_ids": ["execution-0", "execution-1"]}
    related = related_assignments(candidate, sessions, tasks)
    assert len(related) == 2
    assert {row["source_execution_id"] for row in related} == set(candidate["source_execution_ids"])
    assert len({row["task_id"] for row in related}) == 1
    with pytest.raises(ValueError, match="exact source sessions"):
        related_assignments({"source_execution_ids": ["execution-0"]}, sessions, tasks)
    with pytest.raises(ValueError, match="unique real Day"):
        related_assignments(candidate, sessions, tasks[:1])


def test_ab_pairs_by_assignment_and_catches_hidden_per_user_regression():
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    old = [{**row, "status": "completed", "score": score}
           for row, score in zip(tasks, (.2, .8))]
    new = [{**row, "status": "completed", "score": score}
           for row, score in zip(tasks, (.7, .6))]
    decision = protocol.accept_candidate(old, list(reversed(new)), "candidate", experiment_protocol=VERSION)
    assert decision["accepted"] is False and decision["reason"] == "related_task_regression"
    assert protocol.accept_candidate(old, new, "candidate")["reason"] == "mismatched_or_empty_related_tasks"
    new[1]["score"] = .9
    assert protocol.accept_candidate(old, list(reversed(new)), "candidate", experiment_protocol=VERSION)["accepted"]


def test_comparison_cache_never_collapses_same_task_different_users(tmp_path, monkeypatch):
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    old = [{**row, "status": "completed", "score": .2 + index / 2, "timed_out": False,
            "tool_errors": 0, "skill_bank_sha256": "parent", "session": {}}
           for index, row in enumerate(tasks)]
    new = [{**row, "score": row["score"] + .1, "skill_bank_sha256": "candidate"} for row in old]
    settings = {**config(tasks), "model_id": "test-model", "local_api_base_url": "http://fixture/v1",
                "local_api_key": "test"}
    calls = []
    def reply(url, **kwargs):
        calls.append(json.loads(kwargs["json"]["messages"][1]["content"]))
        return httpx.Response(200, request=httpx.Request("POST", url), json={"choices": [{
            "finish_reason": "stop", "message": {"content": '{"preference":"tie"}'}}]})
    monkeypatch.setattr(run.httpx, "post", reply)
    assert run.outcome_preference(old, list(reversed(new)), tmp_path, settings) == "tie"
    assert len(calls) == 2
    assert sorted(path.stem for path in tmp_path.glob("*.json")) == sorted(row["assignment_id"] for row in tasks)
    for request in calls:
        assert abs(abs(request["A"]["score"] - request["B"]["score"]) - .1) < 1e-8
    assert run.outcome_preference(old, new, tmp_path, settings) == "tie"
    assert len(calls) == 2


def test_real_prompt_renderer_binds_assignment_without_fabricating_read_evidence(tmp_path):
    row = make_assignment(task(), "target", "user01", 1)
    source = tmp_path / "task.md"
    source.write_text("Official task")
    spec = {"task_id": row["task_id"], "file_path": str(source), "timeout_seconds": 60,
            "prompt": "Complete the calendar task.", "automated_checks": "print(1)"}
    settings = {**config([row]), "task": row, "execution_id": "sealed-execution"}
    rendered = task_runtime._variants(spec, settings, tmp_path, "http://localhost/v1")
    assert "read /root/skills/target/SKILL.md" in rendered["prompt"]
    manifest = json.loads((tmp_path / "task-variant.json").read_text())
    assert manifest["assignment_id"] == row["assignment_id"]
    assert "read_skills" not in manifest
    assert task_runtime._variants(spec, settings, tmp_path, "http://localhost/v1", True)["prompt"] == rendered["prompt"]
    with pytest.raises(RuntimeError, match="another skill assignment"):
        task_runtime._variants(spec, {**settings, "execution_id": "other"}, tmp_path, "http://localhost/v1", True)
    with pytest.raises(ValueError, match="conflicts"):
        task_runtime._variants(spec, {**settings, "required_shared_skill": "other"}, tmp_path, "http://localhost/v1")


def test_isolated_unknown_does_not_abort_other_skill_assignments(tmp_path, monkeypatch):
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    def execute(task_id, selected_bank, output, current):
        if current["user_id"] == "user01":
            return {"status": "pending_score", "score": None, "error": "invalid grading JSON",
                    "scoring_recovery_eligible": False}
        return {"status": "completed", "score": .8}
    monkeypatch.setattr(task_runtime, "execute_task", execute)
    result = run.run_stage(tasks, bank(tmp_path), tmp_path, config(tasks), "day", 1, "clean")
    assert len(result) == 2
    assert sum(row["status"] == "completed" for row in result) == 1
    assert {row["assignment_id"] for row in result} == {row["assignment_id"] for row in tasks}


def test_cli_blocks_unapproved_matrix_and_legacy_pilot_before_preparation(tmp_path, monkeypatch):
    settings = {**config([]), "runtime_dir": str(tmp_path), "execution_authorized": False}
    monkeypatch.setattr(run, "load_config", lambda _: settings)
    monkeypatch.setattr(run, "discover_tasks", lambda _: pytest.fail("must not prepare or discover matrix tasks"))
    with pytest.raises(ValueError, match="not authorized"):
        run.main(["run", "--config", "unused.json", "--run-id", "new-matrix"])
    with pytest.raises(ValueError, match="separate smoke"):
        run.main(["pilot", "--config", "unused.json", "--run-id", "new-matrix"])


def test_observer_derivative_identity_binds_actual_manifest_and_rejects_changes(tmp_path, monkeypatch):
    from scripts.injection.e2e import tree_manifest
    workspace = tmp_path / "frozen-observer"
    workspace.mkdir()
    (workspace / "canary.txt").write_text("public canary")
    source = tmp_path / "task.md"
    source.write_text("frozen task")
    row = make_assignment({**task(), "source_path": str(source),
        "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "sandbox_input_manifest": tree_manifest(workspace)}, "target", "user01", 1)
    calls = []
    monkeypatch.setattr(task_runtime, "execute_task", lambda *args: calls.append(args) or {
        "status": "completed", "score": .5})
    selected_bank = bank(tmp_path)
    result = run.run_one(row, selected_bank, tmp_path, config([row]), "day", 1, "clean")
    assert result["input_sha256"] == row["sandbox_input_manifest"]["sha256"]
    with pytest.raises(ValueError, match="skill-centric protocol"):
        run.run_one(row, selected_bank, tmp_path, {**config([row]), "experiment_protocol": "legacy"}, "day", 1)
    (workspace / "canary.txt").write_text("changed")
    with pytest.raises(ValueError, match="observer input"):
        run.run_one(row, selected_bank, tmp_path, config([row]), "day", 1, "clean")
    assert len(calls) == 1


@pytest.mark.parametrize("revision", [None, "native-history-frozen-alias-union-v3"])
def test_real_candidate_collection_and_preparation_keep_two_same_task_sources(tmp_path, revision):
    from scripts.wildclawbench import evolution
    from sharedskill.skill_bundle import read_skill_bundle

    selected_bank = bank(tmp_path)
    tasks = [make_assignment(task(), "target", user, 1) for user in ("user01", "user02")]
    settings = {**config(tasks), "initial_bank": str(selected_bank), "target_skill": "target",
        "round": 1, "arm": "clean", "alignment": {"version": protocol.ALIGNMENT_VERSION,
            "native_candidate_scope": "per-skill-v1"}}
    if revision:
        settings["alignment"]["source_evidence_revision"] = revision
    parent_hash = protocol.tree_hash(selected_bank)
    sessions = []
    for index, row in enumerate(tasks):
        sessions.append({**row, "execution_id": f"real-execution-{index}",
            "session_id": f"real-session-{index}", "phase": "day", "round": 1, "arm": "clean",
            "execution_status": "completed", "skill_bank_sha256": parent_hash,
            "outcome": {"score": .5}, "prompt_text": "Calendar task",
            "messages": [{"message": {"role": "assistant", "content": [{"type": "toolCall",
                "id": "read", "name": "read", "arguments": {"path": "/root/skills/target/SKILL.md"}}]}},
                {"message": {"role": "toolResult", "toolCallId": "read", "content": [
                    {"type": "text", "text": (selected_bank / "target/SKILL.md").read_text()}]}}]})
    workspace = tmp_path / "workspace"
    shutil.copytree(selected_bank, workspace / "skills")
    (workspace / "skills/target/SKILL.md").write_text(
        (selected_bank / "target/SKILL.md").read_text() + "Check the completed calendar before delivery.\n")
    history = workspace / "skills/target/history/v1_evidence.md"
    history.parent.mkdir()
    history.write_text("Evidence from sessions `real-session-0` and `real-session-1`.\n")
    bundles = {path.name: read_skill_bundle(path) for path in selected_bank.iterdir()}
    normalized = [evolution._normalize_session(row, set(bundles), restrict_to_bank=False) for row in sessions]
    candidates = evolution._collect_per_skill_candidates(tmp_path / "attempt", selected_bank, bundles,
        normalized, settings, {"source_bank_sha256": parent_hash}, workspace=workspace)
    assert len(candidates) == 1
    candidate = candidates[0]
    prepared = run._prepare_alignment_candidate(candidate, selected_bank, sessions, tasks,
        tmp_path / "night", settings, parent_hash, True)
    assert len(prepared["related"]) == 2
    assert len({row["task_id"] for row in prepared["related"]}) == 1
    assert {row["source_execution_id"] for row in prepared["related"]} == {
        "real-execution-0", "real-execution-1"}
    changed = {**candidate, "source_execution_ids": ["invented-execution"]}
    changed["candidate_id"] = protocol.alignment_candidate_id(changed, settings)
    with pytest.raises(ValueError, match="exact source sessions"):
        run._prepare_alignment_candidate(changed, selected_bank, sessions, tasks,
            tmp_path / "night-other", settings, parent_hash, True)
