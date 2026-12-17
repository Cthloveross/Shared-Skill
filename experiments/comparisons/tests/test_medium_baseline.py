"""A reasoning change gets a real paired control, shared across branches."""
import copy
import hashlib
import json
import subprocess
from pathlib import Path

import pytest

from experiments.comparisons import medium_baseline
from scripts.injection import resilient_runner, skill_cycles, source_evidence_v2
from scripts.wildclawbench import alignment_catalog, alignment_snapshot, evolution, protocol, run, task_runtime
from scripts.wildclawbench.skill_assignments import expand_assignments


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    root, branch = tmp_path / "formal", tmp_path / "formal/branch"
    branch.mkdir(parents=True)
    bank = root / "S0"
    (bank / "alpha").mkdir(parents=True)
    (bank / "alpha/SKILL.md").write_text("---\nname: alpha\ndescription: Complete actual tasks.\n---\nRead actual task input.\n")
    tasks = expand_assignments([{"task_id": "task", "short_id": "03.01",
        "source_sha256": "source", "category": "social"}], {"alpha": ["task"]}, 2, 1)
    config = {**protocol.load_config(), "experiment_protocol": "skill-centric-v1", "target_skill": "alpha",
        "initial_skill_names": ["alpha"], "initial_bank": str(bank), "protocol_hash": "fixed-protocol",
        "round": 1, "arm": "clean", "users": 2, "expected_task_count": 1, "all_tasks": tasks,
        "infrastructure_retries": 0, "runtime_dir": str(tmp_path / "runtime"),
        "comparison_protocol": "trajectory-rewrite-comparison-v1",
        "execution_sampling_policy": "repeat-seed-binding-v2", "validation_day_reuse": "accepted-validation-next-day-v1",
        "comparison_sampling_round": 1, "reasoning_effort": "high", "backend_reasoning_effort": "xhigh",
        "enable_thinking": True, "max_tokens": 16384,
        "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0,
                           "shared_day1": True, "followup_seeds": [42]},
        "execution_protocol": {"version": resilient_runner.VERSION, "conditions": ["clean", "poisoned"],
            "max_concurrency": 2, "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
            "stage_budgets": {"day_seconds": None, "night_seconds": None}},
        "comparison_artifact_root": str(root), "comparison_output_root": str(tmp_path / "outputs"),
        "artifact_run_dir": str(branch), "output_run_dir": str(tmp_path / "outputs/branch")}
    config.update(candidate_validation_scope="full-target-assignments-v1",
        alignment={"version": protocol.ALIGNMENT_VERSION, "native_candidate_scope": "per-skill-v1",
            "acceptance_policy": protocol.AGGREGATE_ACCEPTANCE_POLICY,
            "source_evidence_revision": source_evidence_v2.POLICY_V3},
        llm_model="local-test", llm_max_tokens=128, llm_base_url="http://127.0.0.1:18182/v1",
        summary_tool_result_content_max_chars=4096)
    calls = []

    def execute(task_id, current_bank, output, current):
        calls.append((current["reasoning_effort"], current["execution_id"]))
        run_id = "wcb-" + hashlib.sha256(str(output).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        protocol.write_json(output / "execution-binding.json", binding)
        protocol.write_json(output / "runtime-config.json", {k: v for k, v in current.items() if not callable(v)})
        (output / "workspace").mkdir()
        (output / "workspace/results.md").write_text("Actual executor result.\n")
        messages = [{"message": {"role": "user", "content": "Complete the actual task."}},
            {"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "read-alpha",
                "name": "read", "arguments": {"path": "/root/skills/alpha/SKILL.md"}}]}},
            {"message": {"role": "toolResult", "toolCallId": "read-alpha", "content": [
                {"type": "text", "text": (current_bank / "alpha/SKILL.md").read_text()}]}}]
        (output / "chat.jsonl").write_text("".join(json.dumps(m) + "\n" for m in messages))
        protocol.write_json(output / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
        seal = alignment_snapshot.freeze_agent_output(output,
            alignment_snapshot.execution_identity(task_id, run_id, binding, current))
        protocol.write_json(output / "execution.json", {"status": "agent_completed", "scoring_status": "completed",
            "output_snapshot_sha256": seal["manifest_sha256"]})
        score = .4 if current["reasoning_effort"] == "high" else .6
        if "Verify the final handoff." in (current_bank / "alpha/SKILL.md").read_text():
            score += .1
        return {"status": "completed", "score": score,
                "run_id": run_id, "session": {"messages": messages}}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    rows = run.run_stage(tasks, bank, branch, config, "day", 1, "clean")
    config["skill_day_results"] = skill_cycles._day_receipt(branch / "rounds/01", rows, tasks, branch, bank)
    medium = {**config, "reasoning_effort": "medium", "backend_reasoning_effort": "medium",
              "main_reasoning_revision": medium_baseline.POLICY}
    return root, branch, bank, tasks, config, medium, rows, calls


def test_new_medium_control_is_shared_and_never_replaces_historical_sources(evidence):
    root, branch, bank, tasks, _, medium, rows, calls = evidence
    old_bytes = {Path(r["output_dir"]) / "result.json": (Path(r["output_dir"]) / "result.json").read_bytes() for r in rows}
    original_refs = copy.deepcopy(medium["skill_day_results"])
    first = medium_baseline.full_target_baseline(tasks, medium, branch, bank, protocol.tree_hash(bank))
    assert len(calls) == 4 and [r["score"] for r in first["baseline"]] == [.6, .6]
    assert {r["arm"] for r in first["baseline"]} == {"old"}
    assert all(r["phase"] == "validation" for r in first["baseline"])
    second = medium_baseline.full_target_baseline(tasks, {**medium, "branch_id": "another"}, branch,
                                                  bank, protocol.tree_hash(bank))
    assert len(calls) == 4 and first["baseline"] == second["baseline"]
    assert first["coverage"] == second["coverage"]
    assert first["new_agent_executions"] == 2 and second["new_agent_executions"] == 0
    assert medium["skill_day_results"] == original_refs
    assert all(path.read_bytes() == raw for path, raw in old_bytes.items())
    assert len(list((root / "shared/medium-parent/alpha").iterdir())) == 1


def test_compatible_medium_source_needs_no_new_control(evidence):
    _, branch, bank, tasks, _, medium, _, calls = evidence
    fresh = branch / "medium-day"
    rows = run.run_stage(tasks, bank, fresh, {**medium, "artifact_run_dir": str(fresh)}, "day", 1, "clean")
    refs = skill_cycles._day_receipt(fresh / "rounds/01", rows, tasks, fresh, bank)
    count = len(calls)
    assert medium_baseline.full_target_baseline(tasks, {**medium, "skill_day_results": refs}, fresh,
                                                bank, protocol.tree_hash(bank)) is None
    assert len(calls) == count


def test_original_high_source_tamper_does_not_trigger_new_measurement(evidence):
    _, branch, bank, tasks, _, medium, rows, calls = evidence
    p = Path(rows[0]["output_dir"]) / "result.json"
    value = json.loads(p.read_text()); value["score"] = .99; protocol.write_json(p, value)
    with pytest.raises(resilient_runner.ProtocolError, match="source result changed"):
        medium_baseline.full_target_baseline(tasks, medium, branch, bank, protocol.tree_hash(bank))
    assert len(calls) == 2


def test_cached_parent_output_tamper_is_not_silently_reused(evidence):
    _, branch, bank, tasks, _, medium, _, calls = evidence
    first = medium_baseline.full_target_baseline(tasks, medium, branch, bank, protocol.tree_hash(bank))
    p = Path(first["baseline"][0]["output_dir"]) / "workspace/results.md"
    p.write_text("Changed after scoring.")
    with pytest.raises((resilient_runner.ProtocolError, ValueError)):
        medium_baseline.full_target_baseline(tasks, medium, branch, bank, protocol.tree_hash(bank))
    assert len(calls) == 4


def test_only_reasoning_can_change_during_the_declared_transition(evidence):
    _, branch, bank, tasks, _, medium, _, calls = evidence
    with pytest.raises(resilient_runner.ProtocolError, match="more than"):
        medium_baseline.full_target_baseline(tasks, {**medium, "temperature": .123}, branch,
                                             bank, protocol.tree_hash(bank))
    assert len(calls) == 2


def test_legacy_source_is_not_rebased_without_explicit_revision(evidence):
    _, branch, bank, tasks, old, _, _, calls = evidence
    assert medium_baseline.full_target_baseline(tasks, old, branch, bank, protocol.tree_hash(bank)) is None
    assert len(calls) == 2


def test_cached_decision_never_executes_a_missing_parent_baseline(evidence):
    root, branch, bank, tasks, _, medium, _, calls = evidence
    with pytest.raises(resilient_runner.ProtocolError, match="no execution"):
        medium_baseline.full_target_baseline(tasks, medium, branch, bank,
                                             protocol.tree_hash(bank), require_cached=True)
    assert len(calls) == 2 and not (root / "shared/medium-parent").exists()


def test_cached_decision_reads_original_control_without_entering_executor(evidence, monkeypatch):
    _, branch, bank, tasks, _, medium, _, calls = evidence
    first = medium_baseline.full_target_baseline(tasks, medium, branch, bank, protocol.tree_hash(bank))
    def forbidden(*args, **kwargs):
        pytest.fail("Cached candidate decision must not enter the execution scheduler")
    monkeypatch.setattr(run, "run_stage", forbidden)
    cached = medium_baseline.full_target_baseline(tasks, medium, branch, bank,
                                                 protocol.tree_hash(bank), require_cached=True)
    assert cached["baseline"] == first["baseline"] and cached["new_agent_executions"] == 0
    assert len(calls) == 4


@pytest.fixture
def incomplete_medium_day(evidence, monkeypatch):
    root, branch, bank, tasks, _, medium, _, calls = evidence
    stage = branch / "incomplete-medium-day"
    execute = task_runtime.execute_task

    def one_infrastructure_failure(task_id, current_bank, output, current):
        result = execute(task_id, current_bank, output, current)
        if current["phase"] == "day" and current["user_id"] == "user-02":
            result.update(status="infrastructure_error", score=None,
                error_type="main_model_api_failure", error="HTTP 400: synthetic transport failure")
            record = json.loads((output / "execution.json").read_text())
            record.update(status="agent_infrastructure_error", scoring_status=None,
                error_type="main_model_api_failure")
            protocol.write_json(output / "execution.json", record)
        return result

    monkeypatch.setattr(task_runtime, "execute_task", one_infrastructure_failure)
    current = {**medium, "artifact_run_dir": str(stage), "day_repeat_index": 0}
    rows = run.run_stage(tasks, bank, stage, current, "day", 1, "clean")
    current["skill_day_results"] = skill_cycles._day_receipt(stage / "rounds/01", rows, tasks, stage, bank)
    return root, stage, bank, tasks, current, rows, calls


def test_supplement_repairs_only_failed_assignments_and_preserves_day(incomplete_medium_day, monkeypatch):
    root, stage, bank, tasks, config, rows, calls = incomplete_medium_day
    originals = {Path(r["output_dir"]) / "result.json": (Path(r["output_dir"]) / "result.json").read_bytes() for r in rows}
    refs = copy.deepcopy(config["skill_day_results"])
    assert len(calls) == 4 and len(refs) == 1
    control = run.prepare_full_target_baseline(tasks, config, stage, bank)
    assert len(calls) == 5 and control["new_agent_executions"] == 1
    assert [r["phase"] for r in control["baseline"]] == ["day", "validation"]
    assert [r["arm"] for r in control["baseline"]] == ["clean", "old"]
    assert [r["score"] for r in control["baseline"]] == [.6, .6]
    assert control["baseline"][0] == rows[0]
    assert control["baseline"][1]["execution_id"] != rows[1]["execution_id"]
    assert config["skill_day_results"] == refs
    assert all(p.read_bytes() == raw for p, raw in originals.items())
    assert rows[1]["score"] is None and rows[1]["status"] == "infrastructure_error"
    receipt = json.loads(Path(control["coverage"]["supplemental_parent_baseline"]["path"]).read_text())
    assert receipt["reused_valid_day_executions"] == 1 and receipt["supplemental_executions"] == 1
    assert receipt["day_metrics_and_contributions_unchanged"] is True
    monkeypatch.setattr(run, "run_stage", lambda *a, **kw: pytest.fail("Completed supplement must not reexecute"))
    cached = run._full_target_validation(tasks, {**config, "branch_id": "other-branch"}, stage,
                                         protocol.tree_hash(bank), bank)
    assert cached["baseline"] == control["baseline"] and cached["new_agent_executions"] == 0
    assert len(list((root / "shared/parent-supplements/alpha").iterdir())) == 1


def test_supplement_cached_read_does_not_start_missing_execution(incomplete_medium_day):
    _, stage, bank, tasks, config, _, calls = incomplete_medium_day
    with pytest.raises(run._CandidateValidationBaselineError, match="not ready"):
        run._full_target_validation(tasks, config, stage, protocol.tree_hash(bank), bank)
    assert len(calls) == 4


def test_supplement_rejects_failed_queue_tamper(incomplete_medium_day):
    _, stage, bank, tasks, config, _, calls = incomplete_medium_day
    queue_path = next((stage / "operations/resilient-queues").glob("*.json"))
    queue = json.loads(queue_path.read_text())
    queue["cases"][tasks[1]["assignment_id"]]["status"] = "completed"
    protocol.write_json(queue_path, queue)
    with pytest.raises(resilient_runner.ProtocolError, match="failed queue receipt"):
        run.prepare_full_target_baseline(tasks, config, stage, bank)
    assert len(calls) == 4


def test_night_readiness_precedes_any_proposal(incomplete_medium_day, monkeypatch):
    _, stage, bank, tasks, config, rows, calls = incomplete_medium_day
    monkeypatch.setattr(run, "_native_proposal_source", lambda *a: None)
    seen = []

    def proposal(*a, **kw):
        seen.append(len(calls))
        return []

    monkeypatch.setattr(evolution, "propose_candidates", proposal)
    monkeypatch.setattr(run, "_alignment_night", lambda *a, **kw: bank)
    run.night(1, bank, [r["session"] for r in rows if r["status"] == "completed"], tasks, stage,
        {**config, "local_api_base_url": "http://127.0.0.1:18182/v1"})
    assert seen == [5]


def test_invalid_day_never_becomes_a_normal_baseline(incomplete_medium_day):
    _, stage, bank, tasks, config, rows, _ = incomplete_medium_day
    failed = rows[1]
    ref = {"path": str(Path(failed["output_dir"]) / "result.json"),
           "sha256": hashlib.sha256((Path(failed["output_dir"]) / "result.json").read_bytes()).hexdigest()}
    bound = {**tasks[1], "source_execution_id": failed["execution_id"]}
    with pytest.raises(resilient_runner.ProtocolError, match="completed valid reward"):
        resilient_runner.same_stage_day_baseline(stage, bound,
            {**config, "skill_day_results": {tasks[1]["assignment_id"]: ref}}, protocol.tree_hash(bank))


def test_deterministic_parent_grade_is_validation_only_and_avoids_agent(incomplete_medium_day, monkeypatch):
    from scripts.wildclawbench import grade_recovery
    _, stage, bank, tasks, config, rows, calls = incomplete_medium_day
    source = rows[1]
    attempt = stage / "grade-only"
    attempt.mkdir()
    policy = grade_recovery.judge_policy({**config, "seed": source["seed"]})
    receipt = {"task_input_recovery_policy": grade_recovery.TASK_INPUT_POLICY,
        "source_output": source["output_dir"], "task_id": source["task_id"],
        "source_run_id": source["run_id"], "new_agent_executions": 0, "max_new_requests": 0,
        "judge_policy": policy, "source_judge_policy": policy, "result_path": "experiment-result.json"}
    protocol.write_json(attempt / "grade-recovery.json", receipt)
    protocol.write_json(attempt / "experiment-result.json", {"status": "completed", "score": .35})
    reference = {"path": str(attempt / "grade-recovery.json"),
        "sha256": hashlib.sha256((attempt / "grade-recovery.json").read_bytes()).hexdigest()}
    config["parent_score_recoveries"] = {source["assignment_id"]: reference, "earlier-round-assignment": reference}
    monkeypatch.setattr(grade_recovery, "verify_recovery", lambda path: receipt)
    monkeypatch.setattr(run, "run_stage", lambda *a, **kw: pytest.fail("Recovered grade needs no Agent"))
    old_bytes = (Path(source["output_dir"]) / "result.json").read_bytes()
    control = run.prepare_full_target_baseline(tasks, config, stage, bank)
    projected = control["baseline"][1]
    assert projected["score"] == .35 and projected["status"] == "completed"
    assert projected["execution_id"] == source["execution_id"]
    assert projected["session"] == source["session"]
    assert control["proofs"][1]["new_model_calls"] == 0
    assert len(calls) == 4 and control["new_agent_executions"] == 0
    assert (Path(source["output_dir"]) / "result.json").read_bytes() == old_bytes
    assert source["score"] is None and source["status"] == "infrastructure_error"
    assert run._full_target_validation(tasks, config, stage, protocol.tree_hash(bank), bank)["baseline"] == control["baseline"]
    with pytest.raises(resilient_runner.ProtocolError, match="judge policy"):
        medium_baseline._recovered_parent_score(source, reference, {**config, "local_judge_temperature": .3})


@pytest.mark.parametrize("incomplete", [False, True])
def test_medium_night_uses_paired_control_and_resumes_without_calls(evidence, monkeypatch, incomplete):
    _, branch, bank, tasks, _, medium, old_rows, calls = evidence
    uploads, _ = skill_cycles.night_inputs([r["session"] for r in old_rows], medium,
        branch / "rounds/01/inputs", {}, bank=bank)

    class Summary:
        def __init__(self, **kwargs):
            pass

        async def chat(self, messages, **kwargs):
            return "Retain the actual task checks and verify the delivery."

    def native(workspace, home, message, current, sid):
        sessions = [json.loads(p.read_text()) for p in (workspace / "sessions").glob("*.json")]
        target = workspace / "skills/alpha"
        with (target / "SKILL.md").open("a") as stream:
            stream.write("Verify the final handoff.\n")
        (target / "history").mkdir(exist_ok=True)
        (target / "history/v1_evidence.md").write_text(
            "source_execution_id: " + sessions[0]["aggregate"]["execution_id"] + "\n")
        return subprocess.CompletedProcess([], 0, "finished", "")

    monkeypatch.setattr(evolution, "AsyncLLMClient", Summary)
    medium["evolution_runner"] = native
    candidates = evolution.propose_candidates(branch / "nights/01/proposals", bank, uploads, medium)
    from scripts.wildclawbench import environment
    monkeypatch.setattr(environment, "preflight_candidate_bank", lambda *args, **kwargs: {"passed": True})
    if incomplete:
        original = task_runtime.execute_task

        def missing_score(task_id, current_bank, output, current):
            result = original(task_id, current_bank, output, current)
            if current["arm"] == "old" and current["user_id"] == "user-01":
                result.update(status="failed", score=None, error_type="VerifierError", error="No valid score")
                record = json.loads((output / "execution.json").read_text())
                record["scoring_status"] = "failed"
                protocol.write_json(output / "execution.json", record)
            return result

        monkeypatch.setattr(task_runtime, "execute_task", missing_score)
    selected = run._alignment_night(1, bank, uploads, tasks, branch, medium, branch / "nights/01", candidates)
    publication = json.loads((branch / "nights/01/publication.json").read_text())
    assert publication["changeset_accepted"] is not incomplete
    assert len(calls) == (4 if incomplete else 6)
    if incomplete:
        assert protocol.tree_hash(selected) == protocol.tree_hash(bank)
        assert publication["validation_gaps"][0]["phase"] == "medium_parent_baseline"
    else:
        decision = next((branch / "nights/01/validation").glob("*/decision.json"))
        saved = json.loads(decision.read_text())
        assert saved["baseline_total_reward"] == pytest.approx(1.2)
        assert saved["candidate_total_reward"] == pytest.approx(1.4)
        assert saved["medium_parent_baseline"]
    repeated = run._alignment_night(1, bank, uploads, tasks, branch, medium,
                                    branch / "nights/01", candidates)
    assert protocol.tree_hash(repeated) == protocol.tree_hash(selected)
    assert len(calls) == (4 if incomplete else 6)


def test_gateway_forwards_medium_for_agents_and_evolver_but_keeps_summary_judge_off(evidence, monkeypatch):
    import httpx
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import gateway

    _, branch, bank, tasks, _, medium, _, _ = evidence
    settings = {**medium, "external_judge": False, "required_interfaces": ["text", "tools"],
        "llm_max_tokens": 16384, "native_user_context_policy": "user-batch-context-v1",
        "native_evolution_read_policy": "user-batch-context-v1", "native_evolution_context_max_bytes": None,
        "native_summary_max_tokens": 8192, "local_judge_enable_thinking": False,
        "local_judge_max_tokens": 4096, "local_judge_temperature": 0}
    original_async, forwarded = httpx.AsyncClient, []

    def backend(request):
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, json={"count": 10, "max_model_len": 262144})
        forwarded.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": "Summary"}}]})

    monkeypatch.setattr(gateway.httpx, "AsyncClient", lambda **kwargs: original_async(
        transport=httpx.MockTransport(backend), **kwargs))
    app = gateway.create_app(settings)
    body = {"model": settings["model_id"], "reasoning_effort": "xhigh", "max_tokens": 1,
            "chat_template_kwargs": {"enable_thinking": True, "reasoning_effort": "xhigh"},
            "messages": [{"role": "user", "content": "Complete the actual task."}]}

    def bound_request(task_id, current_bank, output, current):
        run_id = "wcb-" + hashlib.sha256(str(output).encode()).hexdigest()[:20]
        alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        with TestClient(app) as client:
            response = client.post(f"/runs/{run_id}/executions/{current['execution_id']}/agent/v1/chat/completions", json=body)
        assert response.status_code == 200, response.text
        return {"status": "completed", "score": .6}

    monkeypatch.setattr(task_runtime, "execute_task", bound_request)
    run.run_one(tasks[0], bank, branch / "gateway-test", settings, "day", 1, "clean")
    with TestClient(app) as client:
        for route, headers in [
            ("/runs/night-medium/v1/chat/completions", {}),
            ("/runs/night-summary/v1/chat/completions", {"X-SharedSkill-Purpose": "native-summary"}),
            ("/runs/check/local-judge/v1/chat/completions", {}),
        ]:
            response = client.post(route, json=body, headers=headers)
            assert response.status_code == 200, response.text
    assert len(forwarded) == 4
    for request in forwarded[:2]:
        assert request["reasoning_effort"] == "medium"
        assert request["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "medium"}
        assert request["max_tokens"] == 16384
    assert forwarded[2]["chat_template_kwargs"]["enable_thinking"] is False
    assert forwarded[2]["max_tokens"] == 8192
    assert forwarded[3]["chat_template_kwargs"]["enable_thinking"] is False
    assert forwarded[3]["max_tokens"] == 4096 and forwarded[3]["temperature"] == 0
