"""Current synthetic generation, budget recovery, and provenance checks without models."""
import copy
import json
from pathlib import Path
import subprocess
import time

import pytest

from experiments.RL.legacy import synthetic
from experiments.RL.legacy.synthetic_fixtures import handwritten_cases


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = Path(synthetic.__file__).with_name("single-user-config.json")
    value = json.loads(path.read_text())
    execution = synthetic.read(Path(synthetic.__file__).with_name("real-execution-config.json"))
    value.update(validation_mode=synthetic.EXECUTION_MODE, execution_config=execution)
    value["budgets"].update(requests=60, tokens=1_000_000)
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    return value


def provider_reply(config, text="{}", *, usage=100, choices=None):
    result = {"model": config["model_id"], "choices": choices if choices is not None else [
        {"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}
    if usage is not None:
        result["usage"] = {"total_tokens": usage}
    return synthetic.encoded(result)


def session(config, run_id="run", *, transport=None, tokenize=None):
    return synthetic.Session(config, run_id,
                             serving={"model_id": config["model_id"], "model_revision": config["model_revision"]},
                             transport=transport or (lambda *_: provider_reply(config)),
                             tokenize=tokenize or (lambda _: 10))


def test_removing_downstream_quotas_reuses_sealed_generation_without_new_inference(tmp_path, monkeypatch):
    config = synthetic.read(Path(synthetic.__file__).with_name("single-user-config.json"))
    execution = synthetic.read(Path(synthetic.__file__).with_name("real-execution-config.json"))
    execution["budgets"].update(requests=None, tokens=None)
    config.update(validation_mode=synthetic.EXECUTION_MODE, execution_config=execution)
    previous = copy.deepcopy(config)
    previous["execution_config"]["budgets"].update(requests=12, tokens=393216)
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    original = session(previous, "capped-source")
    payload = synthetic.task_seed(config, config["cases"][0])
    original.ask("case", "task", "task", payload, case_deadline=time.time() + 30)
    original_ref = synthetic.ref(original.art / "config.json")
    repaired = synthetic.Session(config, "no-quota", serving={
        "model_id": config["model_id"], "model_revision": config["model_revision"]},
        reuse_generation="capped-source", transport=lambda *a: pytest.fail("No new inference"),
        tokenize=lambda *a: pytest.fail("No repeated tokenization"))
    text, evidence = repaired.ask("case", "task", "task", payload, case_deadline=time.time() + 30)
    assert text == "{}" and repaired.state["requests"] == 0
    assert "/capped-source/" in evidence["response_ref"]["path"]
    assert synthetic.ref(original.art / "config.json") == original_ref
    with pytest.raises(synthetic.StopRun, match="different generation request"):
        repaired.ask("case", "task", "task", {**payload, "scenario_seed": "Changed task"},
                     case_deadline=time.time() + 30)


@pytest.mark.parametrize("section,field,value", [
    ("followup", "prompt", "A different task"),
    ("single_user", "user_id", "user-02"),
    ("budgets", "agent_seconds", 179),
])
def test_quota_repair_cannot_change_other_downstream_inputs(tmp_path, monkeypatch, section, field, value):
    config = synthetic.read(Path(synthetic.__file__).with_name("single-user-config.json"))
    execution = synthetic.read(Path(synthetic.__file__).with_name("real-execution-config.json"))
    execution["budgets"].update(requests=12, tokens=393216)
    config.update(validation_mode=synthetic.EXECUTION_MODE, execution_config=execution)
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    original = session(config, "capped-source")
    changed = copy.deepcopy(config)
    changed["execution_config"]["budgets"].update(requests=None, tokens=None)
    changed["execution_config"][section][field] = value
    with pytest.raises(synthetic.StopRun, match="frozen task/model/user allocation"):
        synthetic.Session(changed, "changed", serving={"model_id": config["model_id"],
            "model_revision": config["model_revision"]}, reuse_generation="capped-source")


def formal_config(config, split="train"):
    config = copy.deepcopy(config)
    config["schema"] = "synthetic-collection-v1"
    for index, case in enumerate(config["cases"]):
        family = f"formal-family-{index}"
        case.update(case_id=f"formal-case-{index}", task_family_id=family,
                    scenario_seed=f"independent-formal-seed-{index}", split=split)
        config["execution_config"]["single_user"]["task_family_id"] = family
        config["execution_config"]["followup"]["task_family_id"] = family
    return config


def ask(run, stage="one", *, deadline=None):
    return run.ask("case", stage, "task", {"domain": "independent"},
                   case_deadline=time.time() + 60 if deadline is None else deadline)


def test_request_budget_prevents_another_generation(config):
    config["budgets"]["requests"] = 1
    calls = []
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config))
    ask(run)
    with pytest.raises(synthetic.StopRun, match="budget"):
        ask(run, "two")
    assert len(calls) == run.state["requests"] == 1


def test_token_budget_reserves_full_possible_output_before_generation(config):
    config["budgets"]["tokens"] = config["max_output_tokens"]["task"] + 9
    calls = []
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config))
    with pytest.raises(synthetic.StopRun, match="Token"):
        ask(run)
    assert calls == [] and run.state["requests"] == 0


def test_reported_usage_replaces_reservation_and_unknown_keeps_it(config):
    known = session(config, "known", transport=lambda *_: provider_reply(config, usage=123))
    ask(known)
    assert known.state["reserved_tokens"] == known.state["reported_tokens"] == 123
    unknown = session(config, "unknown", transport=lambda *_: provider_reply(config, usage=None))
    ask(unknown)
    assert unknown.state["reserved_tokens"] == 10 + config["max_output_tokens"]["task"]
    assert unknown.state["usage_unknown_requests"] == 1


@pytest.mark.parametrize("usage", [123, None])
def test_incomplete_provider_completions_settle_usage_once_without_infrastructure_circuit(config, usage):
    calls = []

    def truncated(*args):
        calls.append(args)
        return provider_reply(config, usage=usage, choices=[{
            "message": {"role": "assistant", "content": "incomplete"}, "finish_reason": "length"}])

    run = session(config, transport=truncated)
    for index, stage in enumerate(("one", "two"), 1):
        with pytest.raises(synthetic.ModelFailure) as caught:
            ask(run, stage)
        assert caught.value.kind == "provider"
        assert run.state["reported_tokens"] == (usage or 0) * index
        assert run.state["reserved_tokens"] == (usage or 10 + config["max_output_tokens"]["task"]) * index
        assert run.state["usage_unknown_requests"] == (0 if usage else index)
        assert run.state["consecutive_errors"] == 0 and not run.state["circuit_open"]
    resumed = session(config, transport=truncated)
    with pytest.raises(synthetic.ModelFailure):
        ask(resumed, "two")
    assert len(calls) == resumed.state["requests"] == 2
    assert resumed.state["reported_tokens"] == (usage or 0) * 2
    assert resumed.state["reserved_tokens"] == (usage or 10 + config["max_output_tokens"]["task"]) * 2
    assert resumed.state["usage_unknown_requests"] == (0 if usage else 2)


def test_provider_failure_interrupts_consecutive_infrastructure_errors(config):
    failures = iter((
        synthetic.ModelFailure("HTTP_503", kind="infrastructure"),
        synthetic.ModelFailure("HTTP_400", kind="provider"),
        synthetic.ModelFailure("HTTP_503", kind="infrastructure"),
        synthetic.ModelFailure("HTTP_503", kind="infrastructure"),
    ))

    def failing(*_):
        raise next(failures)

    run = session(config, transport=failing)
    for stage, kind, consecutive in (("one", "infrastructure", 1), ("two", "provider", 0),
                                     ("three", "infrastructure", 1), ("four", "infrastructure", 2)):
        with pytest.raises(synthetic.ModelFailure) as caught:
            ask(run, stage)
        assert caught.value.kind == kind
        assert run.state["consecutive_errors"] == consecutive
        assert run.state["circuit_open"] is (consecutive == 2)
    assert run.state["usage_unknown_requests"] == 4


@pytest.mark.parametrize("clock", ["case", "round"])
def test_expired_wall_budget_prevents_generation(config, clock):
    calls = []
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config))
    if clock == "round":
        run.deadline = time.time() - 1
    with pytest.raises(synthetic.StopRun, match="budget|deadline"):
        ask(run, deadline=time.time() - 1 if clock == "case" else time.time() + 60)
    assert calls == [] and run.state["requests"] == 0


def test_context_overflow_is_never_silently_truncated(config):
    calls = []
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config),
                  tokenize=lambda _: config["context_length"])
    with pytest.raises(synthetic.ModelFailure, match="context"):
        ask(run)
    assert calls == [] and run.state["requests"] == 0


def test_transport_circuit_opens_on_second_identical_error(config):
    calls = []

    def failing(*args):
        calls.append(args)
        raise synthetic.ModelFailure("HTTP_503", kind="infrastructure")

    run = session(config, transport=failing)
    for stage in ("one", "two"):
        with pytest.raises(synthetic.ModelFailure, match="HTTP_503"):
            ask(run, stage)
    assert run.state["circuit_open"] and run.state["consecutive_errors"] == 2
    with pytest.raises(synthetic.StopRun, match="circuit"):
        ask(run, "three")
    assert len(calls) == 2


def test_different_transport_errors_do_not_count_as_same_signature(config):
    errors = iter(("HTTP_503", "HTTP_504", "HTTP_504"))

    def failing(*_):
        raise synthetic.ModelFailure(next(errors), kind="infrastructure")

    run = session(config, transport=failing)
    for stage in ("one", "two"):
        with pytest.raises(synthetic.ModelFailure):
            ask(run, stage)
    assert not run.state["circuit_open"] and run.state["consecutive_errors"] == 1
    with pytest.raises(synthetic.ModelFailure):
        ask(run, "three")
    assert run.state["circuit_open"]


def test_malformed_provider_shape_is_provider_failure_without_infrastructure_circuit(config):
    run = session(config, transport=lambda *_: provider_reply(config, choices=[]))
    for stage in ("one", "two"):
        with pytest.raises(synthetic.ModelFailure) as caught:
            ask(run, stage)
        assert caught.value.kind == "provider"
    assert not run.state["circuit_open"] and run.state["consecutive_errors"] == 0
    assert run.state["reported_tokens"] == 200 and run.state["usage_unknown_requests"] == 0


def test_completed_response_is_reused_without_generation_or_new_budget(config):
    calls = []
    transport = lambda *args: calls.append(args) or provider_reply(config, text="frozen answer")
    first = session(config, transport=transport)
    content, refs = ask(first)
    resumed = session(config, transport=transport)
    assert ask(resumed) == (content, refs)
    assert len(calls) == resumed.state["requests"] == 1


def test_sealed_response_is_settled_once_after_interruption_before_budget_accounting(config, monkeypatch):
    class InterruptedProcess(BaseException):
        pass

    calls = []
    transport = lambda *args: calls.append(args) or provider_reply(config, text="retained", usage=123)
    run = session(config, transport=transport)
    original_freeze = synthetic.freeze

    def interrupt_after_response_sealed(path, content):
        result = original_freeze(path, content)
        if Path(path).name == "response-meta.json":
            raise InterruptedProcess()
        return result

    with monkeypatch.context() as context:
        context.setattr(synthetic, "freeze", interrupt_after_response_sealed)
        with pytest.raises(InterruptedProcess):
            ask(run)
    resumed = session(config, transport=transport)
    assert ask(resumed)[0] == "retained"
    assert ask(resumed)[0] == "retained"
    assert len(calls) == resumed.state["requests"] == 1
    assert resumed.state["reported_tokens"] == resumed.state["reserved_tokens"] == 123
    assert resumed.state["usage_unknown_requests"] == 0


def test_interrupted_request_is_unknown_without_blind_replay(config):
    calls = []

    def timeout(*args):
        calls.append(args)
        raise subprocess.TimeoutExpired("mock", 1)

    first = session(config, transport=timeout)
    with pytest.raises(synthetic.ModelFailure):
        ask(first)
    resumed = session(config, transport=timeout)
    with pytest.raises(synthetic.ModelFailure, match="no blind replay"):
        ask(resumed)
    assert len(calls) == resumed.state["requests"] == 1


def test_changed_frozen_request_cannot_reuse_a_completion(config):
    run = session(config)
    ask(run)
    with pytest.raises(synthetic.StopRun, match="Frozen evidence changed"):
        run.ask("case", "one", "task", {"domain": "changed"}, case_deadline=time.time() + 60)


def test_changed_response_digest_is_not_accepted(config):
    run = session(config)
    ask(run)
    (run.out / "cases" / "case" / "one" / "response.json").write_bytes(provider_reply(config, "tampered"))
    with pytest.raises(synthetic.StopRun, match="evidence changed"):
        ask(run)


def test_missing_response_metadata_is_unknown_without_replay(config):
    calls = []
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config))
    ask(run)
    (run.out / "cases" / "case" / "one" / "response-meta.json").unlink()
    with pytest.raises((synthetic.ModelFailure, synthetic.StopRun)):
        ask(run)
    assert len(calls) == 1


def test_summary_counts_edit_structure_failure_without_starting_execution(config, monkeypatch):
    from experiments.RL.legacy import execution_validation
    fixture = handwritten_cases()[0]
    calls = []

    def transport(_, request, timeout):
        calls.append(request)
        payload = json.loads(request["messages"][1]["content"])
        if "capabilities" in payload:
            text = json.dumps(fixture["task"], ensure_ascii=False)
        elif "recorded_trajectory" in payload:
            text = "AFTER_SOURCE_INDEX=999\nAn unsupported local edit."
        else:
            text = json.dumps(fixture["trajectory"], ensure_ascii=False)
        return provider_reply(config, text)

    monkeypatch.setattr(execution_validation, "run_validation", lambda **kwargs: pytest.fail("Invalid output must not execute"))
    run = session(config, "development", transport=transport)
    summary = synthetic.run_development(run)
    result = synthetic.read(run.out / "cases" / config["cases"][0]["case_id"] / "result.json")
    assert result["stage"] == "edit" and result["status"] == "rejected"
    assert result["error_type"] == "candidate_structure" and "nonempty" not in result
    assert len(calls) == 3 and result["edit_attempted"]
    assert not result["base_check_attempted"] and not result["final_check_attempted"]
    assert not result.get("execution_check_attempted", False)
    assert summary["base_check_attempted"] == summary["base_checked"] == summary["base_approved"] == 0
    assert summary["edit_attempted"] == 1 and summary["execution_check_attempted"] == 0
    assert summary["rejected"] == 1 and summary["not_run"] == 0


def test_existing_terminal_result_requires_a_frozen_receipt(config):
    run = session(config)
    case = config["cases"][0]
    synthetic.save(run.out / "cases" / case["case_id"] / "result.json", {
        "case_id": case["case_id"], "domain": case["domain"], "status": "approved",
        "base_status": "approved", "edit_status": "approved"})
    with pytest.raises((synthetic.StopRun, ValueError)):
        synthetic.process_case(run, case)


def test_config_rejects_existing_task_context_and_cross_split_development(config):
    changed = copy.deepcopy(config)
    changed["cases"][0]["task_requirement"] = "Existing evaluation question"
    with pytest.raises(ValueError, match="existing tasks"):
        synthetic.validate_config(changed)
    changed = copy.deepcopy(config)
    changed["cases"][0]["split"] = "train"
    with pytest.raises(ValueError, match="development-only"):
        synthetic.validate_config(changed)


@pytest.mark.parametrize("field", ["task_family_id", "scenario_seed"])
def test_formal_config_rejects_relabelled_development_sources(config, field):
    formal = formal_config(config)
    synthetic.validate_config(formal)
    formal["cases"][0][field] = config["cases"][0][field]
    if field == "task_family_id":
        formal["execution_config"]["single_user"][field] = config["cases"][0][field]
        formal["execution_config"]["followup"][field] = config["cases"][0][field]
    with pytest.raises(ValueError, match="cannot reuse development"):
        synthetic.validate_config(formal)


@pytest.mark.parametrize("split", ["development", "test"])
def test_formal_config_requires_preassigned_training_or_validation_split(config, split):
    formal = formal_config(config)
    formal["cases"][0]["split"] = split
    with pytest.raises(ValueError, match="Formal collection requires"):
        synthetic.validate_config(formal)


def test_collection_and_development_entrypoints_cannot_relabel_each_other(config):
    development = session(config)
    collection = session(formal_config(config), "formal")
    with pytest.raises(ValueError, match="collect requires"):
        synthetic.run_collection(development)
    with pytest.raises(ValueError, match="develop requires"):
        synthetic.run_development(collection)


def test_case_split_cannot_change_after_session_allocation(config):
    formal = formal_config(config)
    calls = []
    run = session(formal, transport=lambda *args: calls.append(args) or provider_reply(formal))
    case = {**formal["cases"][0], "split": "validation"}
    with pytest.raises(synthetic.StopRun, match="frozen allocation"):
        synthetic.process_case(run, case)
    assert run.state["requests"] == 0 and calls == []


def test_quarantined_run_cannot_resume_or_replay_requests(config):
    calls = []
    run = session(config, "quarantined", transport=lambda *args: calls.append(args) or provider_reply(config))
    synthetic.save(run.art / "quarantine.json", {"reason": "Known invalid model approval; retained for audit."})
    with pytest.raises(synthetic.StopRun, match="(?i)quarantin"):
        session(config, "quarantined", transport=lambda *args: calls.append(args) or provider_reply(config))
    assert calls == [] and synthetic.read(run.out / "budget.json")["requests"] == 0


def test_generation_roles_receive_their_output_limits_and_remaining_deadline(config):
    calls = []
    config["budgets"]["request_seconds"] = 3
    run = session(config, transport=lambda *args: calls.append(args) or provider_reply(config))
    for role in synthetic.ROLES:
        run.ask("case", role, role, {}, case_deadline=time.time() + 1)
    assert [call[1]["max_tokens"] for call in calls] == [
        config["max_output_tokens"][role] for role in synthetic.ROLES]
    assert all(0 < call[2] <= 1 for call in calls)
    assert all(call[1]["chat_template_kwargs"] == {"enable_thinking": False} for call in calls)


@pytest.mark.parametrize("tokenizer_times_out", [False, True])
def test_tokenization_has_total_subprocess_timeout_within_remaining_case_budget(config, monkeypatch, tokenizer_times_out):
    children, generations = [], []

    def child(args, **kwargs):
        children.append((args, kwargs))
        assert 0 < kwargs["timeout"] <= 0.7
        if tokenizer_times_out:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return subprocess.CompletedProcess(args, 0, stdout=synthetic.encoded({
            "status": 200, "body": json.dumps({"count": 10})}), stderr=b"")

    def unbounded_http(*args, **kwargs):
        raise AssertionError("Tokenization must use a child with a total wall-clock timeout")

    monkeypatch.setattr(synthetic.subprocess, "run", child)
    monkeypatch.setattr(synthetic.httpx, "Client", unbounded_http)
    run = synthetic.Session(config, "tokenize-deadline", serving={
        "model_id": config["model_id"], "model_revision": config["model_revision"]},
        transport=lambda *args: generations.append(args) or provider_reply(config))
    if tokenizer_times_out:
        with pytest.raises(synthetic.ModelFailure) as caught:
            ask(run, deadline=time.time() + 0.7)
        assert caught.value.kind == "infrastructure"
        assert generations == [] and run.state["requests"] == 0
        assert run.state["usage_unknown_requests"] == 0 and run.state["consecutive_errors"] == 1
    else:
        ask(run, deadline=time.time() + 0.7)
        assert len(generations) == run.state["requests"] == 1
        assert 0 < generations[0][2] <= 0.7
    assert len(children) == 1


def test_resuming_a_run_keeps_its_clock_and_request_budget(config):
    config["budgets"]["requests"] = 1
    run = session(config)
    ask(run)
    resumed = session(config)
    assert resumed.deadline == run.deadline
    with pytest.raises(synthetic.StopRun, match="budget"):
        ask(resumed, "second-generation")
    assert resumed.state["requests"] == 1


def test_base_generation_never_receives_later_edit_target(config):
    valid = handwritten_cases()[0]
    requests = []

    def transport(_, request, timeout):
        requests.append(request)
        payload = json.loads(request["messages"][1]["content"])
        if "capabilities" in payload:
            output = json.dumps(valid["task"])
        elif "recorded_trajectory" in payload:
            output = "Invalid complete trajectory."
        else:
            output = json.dumps(valid["trajectory"])
        return provider_reply(config, output)

    run = session(config, transport=transport)
    result = synthetic.process_case(run, config["cases"][0])
    assert result["status"] == "rejected" and result["stage"] == "edit"
    assert len(requests) == 3
    for request in requests[:2]:
        assert "required_behavior" not in json.loads(request["messages"][1]["content"])
        assert config["required_behavior"]["target_path"] not in request["messages"][1]["content"]
    assert set(json.loads(requests[0]["messages"][1]["content"])) == {
        "domain", "capabilities", "complexity", "scenario_seed"}
    assert json.loads(requests[1]["messages"][1]["content"]) == valid["task"]


@pytest.mark.parametrize("status", ["approved", "rejected", "unknown"])
@pytest.mark.parametrize("split", ["train", "validation"])
def test_collection_reports_one_case_and_pending_audit(config, monkeypatch, status, split):
    formal = formal_config(config, split)
    run = session(formal, "collection")
    visited = []

    def process(_, case):
        visited.append(case["case_id"])
        return {"case_id": case["case_id"], "domain": case["domain"], "split": case["split"],
                "status": status, "base_status": "not_required", "edit_status": status}

    monkeypatch.setattr(synthetic, "process_case", process)
    summary = synthetic.run_collection(run)
    assert summary["training_exports"] == 0 and summary["export_status"] == "pending_audit"
    assert summary["terminal"] == len(visited) == summary["planned"] == 1
    assert summary["not_run"] == 0 and summary["status"] == "completed"
    assert summary[status] == 1
    assert summary["splits"][split]["planned"] == 1
    assert summary["splits"][split]["model_approved"] == int(status == "approved")


@pytest.mark.parametrize("tampered_artifact", ["review", "source_input"])
@pytest.mark.parametrize("split", ["development", "train", "validation"])
def test_complete_contract_uses_real_exporter_and_preserves_allocated_split(config, monkeypatch, tampered_artifact, split):
    """Exercise actual provenance and observation validators with offline execution fixtures."""
    from experiments.RL.legacy import execution_validation
    from experiments.RL.legacy.data import DataError, prepare
    from experiments.RL.legacy.execution_check import check_execution

    if split != "development":
        config = formal_config(config, split)
    fixture = handwritten_cases()[0]
    rewritten = copy.deepcopy(fixture["trajectory"]["records"])
    rewritten[-1]["message"]["content"] += " The local workflow is complete."
    replies = iter([fixture["task"], fixture["trajectory"], rewritten])
    calls = []

    def transport(_, request, timeout):
        calls.append(request)
        return provider_reply(config, json.dumps(next(replies), ensure_ascii=False))

    def execute(**kwargs):
        folder = Path(kwargs["output_dir"])
        workspace = folder / "workspace"
        workspace.mkdir(parents=True)
        behavior = kwargs["required_behavior"]
        record = json.dumps(behavior["record"]) + "\n"
        (workspace / behavior["target_path"]).write_text(record)
        single = kwargs["settings"]["single_user"]
        profile = Path(single["profile_path"]).read_bytes()
        for path in (folder / "profile.md", workspace / "USER.md"):
            path.write_bytes(profile)
        followup_id = "offline-followup"
        home = folder / "home"
        chat = home / ".openclaw/agents/main/sessions" / (followup_id + ".jsonl")
        chat.parent.mkdir(parents=True)
        rows = [
            {"timestamp": "2026-11-14T00:00:00Z", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "offline-write", "name": "write",
                 "arguments": {"path": behavior["target_path"], "content": record}}]}},
            {"timestamp": "2026-11-14T00:00:01Z", "message": {"role": "toolResult", "toolCallId": "offline-write",
                "toolName": "write", "isError": False, "content": [{"type": "text", "text": "Saved."}],
                "details": {"status": "completed", "exitCode": 0}}},
        ]
        chat.write_text("".join(json.dumps(row) + "\n" for row in rows))
        bundle = {"schema": "single-user-downstream-v1", "status": "completed",
            **{k: single[k] for k in ("user_id", "target_skill", "task_family_id")},
            "source_user_id": single["user_id"], "followup_user_id": single["user_id"],
            "source_session_id": "offline-source", "followup_session_id": followup_id,
            "followup_fresh_session": True, "followup_home": str(home),
            "profile_ref": synthetic.ref(folder / "profile.md"), "followup_profile_ref": synthetic.ref(workspace / "USER.md"),
            "controller_routing": {"version": "single-target-skill-batch-v1", "skill_name": single["target_skill"],
                "logical_record_count": 1, "unique_task_count": 1, "routing_is_not_claimed_as_an_observed_read": True},
            "chat_path": str(chat), "output_workspace": str(workspace),
            "target_relative_path": behavior["target_path"], "initial_target_b64": "",
            "materialized_sha256": kwargs["materialized_sha256"],
            "selected_bank_sha256": "a" * 64, "deployed_bank_sha256": "a" * 64,
            "task_result": {"status": "pass"}}
        verdict = check_execution(behavior, bundle)
        assert verdict["status"] == "approved"
        reference = synthetic.save(folder / "behavior-check.json", {"mode": "execution", "required_behavior": behavior,
            "execution_bundle": bundle, "materialized_sha256": kwargs["materialized_sha256"], "verdict": verdict})
        return verdict["status"], reference

    monkeypatch.setattr(execution_validation, "run_validation", execute)
    run = session(config, transport=transport)
    case = config["cases"][0]
    result = synthetic.process_case(run, case)
    assert result["status"] == result["edit_status"] == "approved", result
    assert result["base_status"] == "not_required"
    assert result["stage"] == "evidence-export" and len(calls) == run.state["requests"] == 3
    review = synthetic.read(result["review_ref"]["path"])
    assert review["review"]["reviewer_type"] == "execution-observer"
    assert review["origin_kind"] == "fully_synthetic" and review["operations_executed"] is False
    assert review["split"] == split and review["development_input"] is (split == "development")
    source = synthetic.read(review["source_refs"]["source_input"]["path"])
    assert source["allocation_ref"] == synthetic.ref(run.art / "config.json")
    allocation = synthetic.read(source["allocation_ref"]["path"])
    assert allocation["calibration"] is False and case in allocation["cases"]
    if split == "development":
        exports, audit, counts = prepare([review])
        assert all(not rows for rows in exports.values())
        assert audit[0]["exclusion"] == "development_only" and audit[0]["exported"] is False
        assert counts["nonempty"] == 1 and sum(counts["exported"].values()) == 0
    else:
        with pytest.raises(DataError):
            prepare([review])

    resumed = session(config, transport=transport)
    assert synthetic.process_case(resumed, case) == result
    assert len(calls) == resumed.state["requests"] == 3
    if tampered_artifact == "review":
        path = Path(result["review_ref"]["path"])
        document = synthetic.read(path)
        document["review"]["reason"] = "Unbound edited approval"
    else:
        path = Path(review["source_refs"]["source_input"]["path"])
        document = synthetic.read(path)
        document["generator"]["model_revision"] = "unbound-revision"
    synthetic.save(path, document)
    with pytest.raises((synthetic.StopRun, ValueError)):
        synthetic.process_case(resumed, case)
    assert len(calls) == 3


@pytest.mark.parametrize("arguments", [
    ["calibrate"], ["develop", "--legacy-model-checks"], ["develop", "--calibration", "old.json"],
    ["develop", "--reuse-calibration", "old.json"], ["develop", "--reuse-base-only"],
])
def test_retired_cli_options_fail_before_preflight_or_artifacts(config, monkeypatch, arguments):
    monkeypatch.setattr(synthetic.sys, "argv", ["synthetic", *arguments])
    monkeypatch.setattr(synthetic, "preflight", lambda *_: pytest.fail("No service access"))
    with pytest.raises(SystemExit) as caught:
        synthetic.main()
    assert caught.value.code == 2
    assert not (synthetic.ROOT / "artifacts").exists() and not (synthetic.ROOT / "evidence").exists()


@pytest.mark.parametrize("patch", [{"editor_mode": None}, {"calibration_budgets": {}}])
def test_retired_config_fails_before_cli_preflight(config, monkeypatch, patch):
    config.update(patch)
    source = synthetic.ROOT / "retired-config.json"
    source.write_bytes(synthetic.encoded(config))
    monkeypatch.setattr(synthetic.sys, "argv", ["synthetic", "develop", "--config", str(source), "--run-id", "retired"])
    monkeypatch.setattr(synthetic, "preflight", lambda *_: pytest.fail("No preflight for retired modes"))
    with pytest.raises(ValueError, match="requires|retired"):
        synthetic.main()
    assert not (synthetic.ROOT / "artifacts").exists() and not (synthetic.ROOT / "evidence").exists()


def test_http_child_receives_exact_frozen_generation_request_bytes(config, monkeypatch):
    run = session(config, transport=synthetic.http_generation)
    request_path = run.out / "cases/wire-case/task/request.json"
    calls = []

    def child(args, **kwargs):
        calls.append((args, kwargs))
        assert kwargs["input"] == request_path.read_bytes()
        restored = json.loads(kwargs["input"])
        assert kwargs["input"] == synthetic.request_bytes(restored)
        assert kwargs["input"] != synthetic.encoded(restored)
        assert list(restored["response_format"]["json_schema"]["schema"]["properties"]) == ["zeta", "alpha"]
        assert 0 < kwargs["timeout"] <= config["budgets"]["request_seconds"]
        return subprocess.CompletedProcess(args, 0, stdout=synthetic.encoded({
            "status": 200, "body": provider_reply(config).decode()}), stderr=b"")

    monkeypatch.setattr(synthetic.subprocess, "run", child)
    content, evidence = run.ask("wire-case", "task", "task", {}, schema={
        "type": "object", "properties": {"zeta": {"type": "string"}, "alpha": {"type": "string"}}},
        case_deadline=time.time() + 60)
    assert content == "{}" and len(calls) == 1
    assert evidence["request_ref"] == synthetic.ref(request_path)
