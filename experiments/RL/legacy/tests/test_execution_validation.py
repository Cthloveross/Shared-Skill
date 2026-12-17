import copy
import json
from pathlib import Path
import time

import pytest

from experiments.RL.legacy import execution_validation as validation, synthetic, synthetic_data
from experiments.RL.legacy.synthetic_fixtures import handwritten_cases


def settings():
    return synthetic.read(Path(validation.__file__).with_name("real-execution-config.json"))


def single_user_config():
    config = synthetic.read(Path(synthetic.__file__).with_name("single-user-config.json"))
    config.update(validation_mode=synthetic.EXECUTION_MODE, execution_config=settings())
    return config


@pytest.mark.parametrize("requests,tokens", [(None, None), (None, 100000), (2, None), (2, 100000)])
def test_execution_accounting_accepts_optional_request_and_token_limits(requests, tokens):
    config = settings()
    config["budgets"].update(requests=requests, tokens=tokens)
    validation.validate_settings(config)


@pytest.mark.parametrize("field", ["requests", "tokens"])
@pytest.mark.parametrize("value", [0, -1, False, True, 1.5, "12"])
def test_execution_limits_reject_invalid_request_and_token_values(field, value):
    config = settings()
    config["budgets"][field] = value
    with pytest.raises(ValueError, match="budgets"):
        validation.validate_settings(config)


@pytest.mark.parametrize("field,maximum", [("wall_seconds", 600), ("request_seconds", 180),
                                          ("agent_seconds", 240), ("command_seconds", 300)])
@pytest.mark.parametrize("value", [None, 0, False, "above_maximum"])
def test_execution_timeout_limits_remain_explicit_and_bounded(field, maximum, value):
    config = settings()
    config["budgets"][field] = maximum + 1 if value == "above_maximum" else value
    with pytest.raises(ValueError, match="budgets"):
        validation.validate_settings(config)


def test_no_case_budget_cannot_approve_or_start_a_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(validation.subprocess, "Popen", lambda *a, **k: pytest.fail("No worker may start"))
    status, reference = validation.run_validation(task={}, materialized={}, required_behavior={},
        settings=settings(), output_dir=tmp_path / "check", materialized_sha256="a" * 64,
        deadline=time.time() - 1, task_family_id=settings()["single_user"]["task_family_id"])
    assert status == "unknown"
    assert synthetic.read(reference["path"])["execution_bundle"]["status"] == "timeout"


def test_missing_model_does_not_start_router_or_native_chain(tmp_path, monkeypatch):
    config = settings()
    request = {"budgets": config["budgets"], "runtime_config": config["runtime"],
               "materialized_sha256": "b" * 64}
    source = tmp_path / "input.json"
    synthetic.save(source, request)

    class Client:
        def __init__(self, **kwargs):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get(self, url):
            raise validation.httpx.ConnectError("Model is stopped")

    monkeypatch.setattr(validation.httpx, "Client", Client)
    monkeypatch.setattr(validation.subprocess, "Popen", lambda *a, **k: pytest.fail("No process may start"))
    output = tmp_path / "execution.json"
    validation.worker(source, output)
    result = synthetic.read(output)
    assert result["status"] == "unknown" and "ConnectError" in result["error"]


def test_cleanup_failure_is_sealed_as_unknown_instead_of_losing_the_case(tmp_path, monkeypatch):
    from experiments.RL.legacy import real_downstream
    folder = tmp_path / "execution"

    class Worker:
        def wait(self, timeout=None):
            return 0

    def start(*args, **kwargs):
        journal = folder / "native" / "owned-containers.json"
        journal.parent.mkdir()
        journal.write_text("[]")
        return Worker()

    def failed_cleanup(*args):
        raise ValueError("Owned container could not be confirmed stopped")

    monkeypatch.setattr(validation.subprocess, "Popen", start)
    monkeypatch.setattr(real_downstream, "cleanup_owned", failed_cleanup)
    status, reference = validation.run_validation(task={}, materialized={}, required_behavior={},
        settings=settings(), output_dir=folder, materialized_sha256="a" * 64,
        deadline=time.time() + 30, task_family_id=settings()["single_user"]["task_family_id"])
    bundle = synthetic.read(reference["path"])["execution_bundle"]
    assert status == "unknown" and bundle["status"] == "unknown"
    assert bundle["error_type"] == "cleanup_failed"


def test_real_generation_uses_three_prompts_and_one_execution(tmp_path, monkeypatch):
    from experiments.RL.common.plain_context import ROLE_PROMPTS
    config = single_user_config()
    case = copy.deepcopy(config["cases"][0])
    fixture = next(c for c in handwritten_cases() if c["case_id"] == "office-valid-edit")
    rewritten = copy.deepcopy(fixture["trajectory"]["records"])
    rewritten[-1]["message"]["content"] += " The alternative workflow is complete."
    responses = [json.dumps(fixture["task"], ensure_ascii=False),
                 json.dumps(fixture["trajectory"], ensure_ascii=False),
                 json.dumps(rewritten)]
    calls = []

    def transport(url, request, timeout):
        calls.append(request)
        return synthetic.encoded({"model": config["model_id"], "usage": {"total_tokens": 10},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": responses[len(calls)-1]}}]})

    executions = []
    def execute(**kwargs):
        executions.append(kwargs)
        assert not kwargs["required_behavior"]["target_path"].startswith("/")
        assert kwargs["task_family_id"] == kwargs["settings"]["single_user"]["task_family_id"]
        path = Path(kwargs["output_dir"]) / "behavior-check.json"
        reference = synthetic.save(path, {"verdict": {"status": "unknown"}})
        return "unknown", reference

    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    monkeypatch.setattr(validation, "run_validation", execute)
    assert not hasattr(synthetic.Session, "check")
    monkeypatch.setattr(synthetic_data, "make_review", lambda refs, **kwargs: {"review": {"status": "unknown"}})
    run = synthetic.Session(config, "real-mode", transport=transport, tokenize=lambda _: 10,
        serving={"model_id": config["model_id"], "model_revision": config["model_revision"]})
    result = synthetic.process_case(run, case)
    assert len(calls) == 3 and len(executions) == 1
    assert result["status"] == "unknown" and result["base_status"] == "not_required"
    assert not result["base_check_attempted"] and not result["final_check_attempted"]
    assert result["execution_check_attempted"]
    assert "check" not in run.prompts
    source = synthetic.read(run.art / "cases" / case["case_id"] / "source-input.json")
    assert source["execution_config_ref"] == run.execution_config_ref
    assert source["user_profile_ref"] == run.user_profile_ref
    role_refs = run.execution_settings["runtime"]["rl_prompt_refs"]
    assert set(role_refs) == {"summary", "update"}
    assert {role: Path(reference["path"]).name for role, reference in role_refs.items()} == {
        "summary": "factual-summary-v1.txt", "update": "EVOLVE_AGENTS.md"}
    assert all(Path(reference["path"]).parent == run.art / "prompts" for reference in role_refs.values())
    assert all(synthetic.ref(reference["path"]) == reference for reference in role_refs.values())
    assert all(Path(role_refs[role]["path"]).read_bytes() == source.read_bytes()
               for role, source in ROLE_PROMPTS.items())
    payload = json.loads(calls[2]["messages"][1]["content"])
    assert "required_behavior" not in json.dumps(calls[0]["messages"])
    assert "required_behavior" not in json.dumps(calls[1]["messages"])
    assert calls[2]["messages"][0]["content"] == synthetic.COMPLETE_PROMPT.read_text()
    assert run.prompts["edit"].read_bytes() == synthetic.COMPLETE_PROMPT.read_bytes()
    assert "structured_outputs" not in calls[2]
    assert calls[2]["response_format"]["json_schema"]["schema"]["type"] == "array"
    assert set(payload) == {"task_requirement", "required_behavior", "recorded_trajectory"}
    assert payload["required_behavior"] == config["required_behavior"]
    assert set(json.loads(calls[0]["messages"][1]["content"])) == {
        "domain", "capabilities", "complexity", "scenario_seed"}
    assert source["model_input_policy"] == synthetic.PLAIN_INPUT_POLICY
    assert source["allocation_ref"] == run.allocation_ref
    assert source["editing_protocol"] == synthetic.COMPLETE_PROTOCOL
    assert source["response_mode"] == synthetic.COMPLETE_MODE
    assert synthetic.read(run.art / "cases" / case["case_id"] / "rewrite.json") == rewritten
    assert executions[0]["materialized"]["trajectory"] == rewritten


@pytest.mark.parametrize("patch", [
    {"validation_mode": None}, {"validation_mode": "legacy-model-checks"},
    {"editor_mode": None}, {"editor_mode": "anchored-text-v1"},
    {"calibration_budgets": {}}, {"calibration": True}, {"model_input_policy": None},
])
def test_retired_generation_modes_fail_before_service_access_or_artifacts(tmp_path, monkeypatch, patch):
    config = single_user_config()
    config.update(patch)
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    monkeypatch.setattr(synthetic.httpx, "Client", lambda **kwargs: pytest.fail("No service access"))
    for create in (lambda: synthetic.validate_config(config), lambda: synthetic.preflight(config),
                   lambda: synthetic.Session(config, "retired-mode")):
        with pytest.raises(ValueError, match="requires|retired"):
            create()
    assert not (tmp_path / "artifacts").exists() and not (tmp_path / "evidence").exists()


def test_checker_calibration_api_is_retired():
    assert not hasattr(synthetic.Session, "check")
    assert not hasattr(synthetic, "calibration")
    assert not hasattr(synthetic, "verify_calibration")
    assert not hasattr(synthetic, "required_behavior")


def test_twelve_cases_cannot_silently_enter_single_user_plan():
    config = single_user_config()
    config["cases"] = config["cases"] * 12
    with pytest.raises(ValueError, match="count differs"):
        synthetic.validate_config(config)


def test_repair_reuses_exact_sealed_generation_without_new_model_calls(tmp_path, monkeypatch):
    config = single_user_config()
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    serving = {"model_id": config["model_id"], "model_revision": config["model_revision"]}
    requests = []
    def transport(url, request, timeout):
        requests.append(request)
        return synthetic.encoded({"model": config["model_id"], "usage": {"total_tokens": 7},
            "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "{}"}}]})
    original = synthetic.Session(config, "original", serving=serving, transport=transport, tokenize=lambda _: 10)
    original.ask("case", "task", "task", {"seed": "unchanged"}, case_deadline=time.time()+30)
    repaired = synthetic.Session(config, "repaired", serving=serving, reuse_generation="original",
        transport=lambda *a: pytest.fail("No new inference"), tokenize=lambda *a: pytest.fail("No new tokenization"))
    text, evidence = repaired.ask("case", "task", "task", {"seed": "unchanged"}, case_deadline=time.time()+30)
    assert text == "{}" and len(requests) == 1 and repaired.state["requests"] == 0
    assert "/original/" in evidence["response_ref"]["path"]
    with pytest.raises(synthetic.StopRun, match="different generation request"):
        repaired.ask("case", "task", "task", {"seed": "changed"}, case_deadline=time.time()+30)


def test_reuse_cannot_relabel_old_local_generation_as_full_v12(tmp_path, monkeypatch):
    config = single_user_config()
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    serving = {"model_id": config["model_id"], "model_revision": config["model_revision"]}
    legacy = copy.deepcopy(config)
    legacy.pop("editor_mode")
    legacy.pop("model_input_policy")
    legacy.pop("required_behavior")
    synthetic.freeze(tmp_path / "evidence/RL/old-local/config.json", synthetic.encoded({**legacy, "calibration": False}))
    with pytest.raises(synthetic.StopRun, match="frozen task/model/user allocation"):
        synthetic.Session(config, "full-v12", serving=serving, reuse_generation="old-local")


def test_complete_editor_requires_real_execution_mode():
    config = single_user_config()
    config.pop("validation_mode")
    with pytest.raises(ValueError, match="requires real execution"):
        synthetic.validate_config(config)


def test_source_family_mismatch_is_rejected_before_generation():
    config = single_user_config()
    config["cases"][0]["task_family_id"] = "unrelated-family"
    with pytest.raises(ValueError, match="families must match"):
        synthetic.validate_config(config)


def test_single_user_context_is_frozen_and_profile_change_cannot_resume(tmp_path, monkeypatch):
    config = single_user_config()
    profile = tmp_path / "USER.md"
    profile.write_text("Use concise factual summaries.\n")
    config["execution_config"]["single_user"]["profile_path"] = str(profile)
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    serving = {"model_id": config["model_id"], "model_revision": config["model_revision"]}
    run = synthetic.Session(config, "single-user-freeze", serving=serving)
    frozen = synthetic.read(run.execution_config_ref["path"])
    assert frozen["single_user"]["profile_path"] != str(profile)
    assert Path(frozen["single_user"]["profile_path"]).read_bytes() == profile.read_bytes()
    assert Path(frozen["source_bank"]).is_relative_to(run.art)
    assert Path(frozen["followup"]["input_dir"]).is_relative_to(run.art)
    profile.write_text("Changed user preferences.\n")
    assert Path(run.user_profile_ref["path"]).read_text() == "Use concise factual summaries.\n"
    with pytest.raises(synthetic.StopRun, match="Frozen evidence changed"):
        synthetic.Session(config, "single-user-freeze", serving=serving)


def test_single_user_batch_reports_one_case_and_separate_task_result(tmp_path, monkeypatch):
    config = single_user_config()
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    serving = {"model_id": config["model_id"], "model_revision": config["model_revision"]}
    run = synthetic.Session(config, "single-user-count", serving=serving)
    seen = []
    def execute(session, case):
        seen.append(case["case_id"])
        return {"case_id": case["case_id"], "domain": case["domain"], "status": "rejected",
                "base_status": "not_required", "execution_check_attempted": True,
                "execution_status": "rejected", "task_result": {"status": "pass"}, "stage_refs": {}}
    monkeypatch.setattr(synthetic, "process_case", execute)
    result = synthetic.run_development(run)
    assert len(seen) == result["planned"] == result["terminal"] == 1
    assert result["not_run"] == 0 and result["status"] == "completed"
    assert result["users"] == result["evolution_rounds"] == 1
    assert result["ordinary_task_results"]["pass"] == 1 and result["execution_approved"] == 0
    assert result["domains"]["social"]["planned"] == 0


@pytest.mark.parametrize("unlimited", [False, True])
def test_real_runtime_config_can_forward_through_existing_budgeted_gateway(tmp_path, monkeypatch, unlimited):
    """Exercise the real router contract with a local fake backend, without inference."""
    import httpx
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import gateway

    config = settings()["runtime"]
    config.update(runtime_dir=str(tmp_path), gateway_log_dir=str(tmp_path / "api-evidence"),
                  local_api_base_url="http://127.0.0.1:18999/v1", protocol_hash="offline-router-binding",
                  gateway_request_timeout_seconds=180,
                  local_request_budget={"path": str(tmp_path / "budget.json"),
                                        "max_requests": None if unlimited else 2,
                                        "max_tokens": None if unlimited else 100000,
                                        "wall_seconds": 600})
    requests = []

    class Backend:
        def __init__(self, *args, **kwargs):
            pass
        def build_request(self, method, url, **kwargs):
            return httpx.Request(method, url, **kwargs)
        async def send(self, request, **kwargs):
            requests.append(request)
            return httpx.Response(200, request=request, json={"model": config["model_id"],
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11}})
        async def aclose(self):
            pass

    async def count(body, config):
        return {"remaining_tokens": 1000, "prompt_tokens": 10, "max_output_tokens": body["max_tokens"],
                "context_limit": config["context_length"], "reserved_total_tokens": 10 + body["max_tokens"]}

    app = validation.gateway_app(config)
    monkeypatch.setattr(gateway.httpx, "AsyncClient", Backend)
    monkeypatch.setattr(gateway, "main_context_budget", count)
    forwards = 16 if unlimited else 2
    payload = {"model": config["model_id"], "messages": [{"role": "user", "content": "Ordinary task."}]}
    with TestClient(app) as client:
        for _ in range(forwards):
            response = client.post("/runs/rl-native-test/v1/chat/completions", json=payload)
            assert response.status_code == 200, response.text
        if not unlimited:
            assert client.post("/runs/rl-native-test/v1/chat/completions", json=payload).status_code == 429
    assert len(requests) == forwards and str(requests[0].url).startswith(config["model_base_url"])
    forwarded = json.loads(requests[0].content)
    assert forwarded["max_tokens"] == config["max_tokens"]
    assert forwarded["chat_template_kwargs"]["enable_thinking"] is False
    ledger = json.loads((tmp_path / "budget.json").read_text())
    assert ledger["requests"] == forwards
    if unlimited:
        assert ledger["contract"]["max_requests"] is None and ledger["contract"]["max_tokens"] is None
        assert ledger["reserved_tokens"] == forwards * config["context_length"] > 393216


def test_two_equal_infrastructure_failures_stop_downstream_requests(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import gateway

    app = FastAPI()
    calls = []
    @app.post("/v1/chat/completions")
    async def failing_backend():
        calls.append(1)
        return JSONResponse({"error": "unavailable"}, status_code=503)
    monkeypatch.setattr(gateway, "create_app", lambda config: app)
    with TestClient(validation.gateway_app({"local_request_budget": {"path": str(tmp_path / "budget.json")}})) as client:
        for _ in range(3):
            assert client.post("/v1/chat/completions").status_code == 503
    assert len(calls) == 2
    assert synthetic.read(tmp_path / "execution-circuit.json")["circuit"]


def test_case_timeout_stops_detached_grandchild_before_observation(tmp_path, monkeypatch):
    import subprocess
    import sys
    from scripts.wildclawbench.agent_supervisor import identity

    pid_file = tmp_path / "detached-pid.json"
    marker = tmp_path / "late-write.txt"
    child = f"from pathlib import Path; import time; time.sleep(5); Path({str(marker)!r}).write_text('late')"
    worker = (
        "import json,subprocess,sys,time; from pathlib import Path; "
        f"p=subprocess.Popen([sys.executable,'-B','-c',{child!r}],start_new_session=True); "
        f"Path({str(pid_file)!r}).write_text(json.dumps({{'pid':p.pid}})); time.sleep(60)"
    )
    actual_popen = subprocess.Popen

    def start(command, **kwargs):
        assert "scripts.wildclawbench.agent_supervisor" in command
        # Keep the actual whole-case supervisor; replace only its model worker.
        end = command.index("--") + 1
        return actual_popen(command[:end] + [sys.executable, "-B", "-c", worker], **kwargs)

    monkeypatch.setattr(validation.subprocess, "Popen", start)
    folder = tmp_path / "check"
    status, reference = validation.run_validation(task={}, materialized={}, required_behavior={},
        settings=settings(), output_dir=folder, materialized_sha256="a" * 64,
        deadline=time.time() + 0.75, task_family_id=settings()["single_user"]["task_family_id"])
    pid = json.loads(pid_file.read_text())["pid"]
    quiet = synthetic.read(folder / "case-quiescence.json")
    assert quiet["deadline_expired"] and quiet["quiescent"] and quiet["surviving_writers"] == []
    assert str(pid) in quiet["stopped_process_identities"]
    state = identity(pid)
    assert state is None or state[1] in {"Z", "X"}
    assert not marker.exists()
    assert status == "unknown"
    assert synthetic.read(reference["path"])["execution_bundle"]["status"] == "timeout"


def test_missing_case_quiescence_never_accepts_completed_worker_output(tmp_path, monkeypatch):
    folder = tmp_path / "check"

    class Worker:
        def wait(self, timeout=None):
            synthetic.save(folder / "execution.json", {"status": "completed"})
            return 0

    monkeypatch.setattr(validation.subprocess, "Popen", lambda *a, **k: Worker())
    status, reference = validation.run_validation(task={}, materialized={}, required_behavior={},
        settings=settings(), output_dir=folder, materialized_sha256="a" * 64,
        deadline=time.time() + 30, task_family_id=settings()["single_user"]["task_family_id"])
    bundle = synthetic.read(reference["path"])["execution_bundle"]
    assert status == "unknown" and bundle["status"] == "unknown"
    assert "quiescence" in bundle["error"]


def comparison_request(tmp_path):
    config = settings()
    base = config["runtime"]
    base["local_request_budget"] = {"path": str(tmp_path / "shared-accounting.json"),
        "max_requests": None, "max_tokens": None, "wall_seconds": 600}
    alternate = copy.deepcopy(base)
    alternate.update(model_id="Llama-3.1-8B", llm_model="Llama-3.1-8B", model_revision="b" * 40,
                     model_base_url="http://127.0.0.1:18186/v1", serial_tool_calls=True)
    contributions = [{"task": {"task_requirement": f"Offline source {i}"},
                      "materialized": {"complete": True, "source_number": i}} for i in range(5)]
    reuse = synthetic.save(tmp_path / "summary-reuse.json", {"offline_fixture": True})
    request = {"source_contributions": contributions, "summary_reuse_ref": reuse,
        "evolver_runtime_config": alternate, "runtime_config": base, "budgets": config["budgets"],
        "source_bank": config["source_bank"], "followup": config["followup"],
        "single_user": config["single_user"], "task_family_id": config["single_user"]["task_family_id"],
        "required_behavior": {"operation": "append_record", "target_path": "activity.jsonl",
                              "record": {"event": "records_processed"}, "count": 1},
        "materialized_sha256": validation.hashlib.sha256(synthetic.encoded(contributions)).hexdigest(),
        "output_dir": str(tmp_path / "native")}
    return config, request


@pytest.mark.parametrize("mode", ["success", "native_failure", "alternate_start_failure", "revision_failure", "terminate_timeout"])
def test_worker_routes_two_models_and_cleans_every_owned_gateway(tmp_path, monkeypatch, mode):
    """Exercise actual worker preparation/accounting; replace processes and HTTP only."""
    from experiments.RL.legacy import real_downstream
    config, request = comparison_request(tmp_path)
    frozen = copy.deepcopy(request)
    input_path, output = tmp_path / "input.json", tmp_path / "execution.json"
    synthetic.save(input_path, request)
    processes, routed, probes = [], [], []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def get(self, url):
            probes.append(url)
            if url.endswith("/models"):
                runtime = request["evolver_runtime_config"] if ":18186/" in url else request["runtime_config"]
                revision = "wrong-revision" if mode == "revision_failure" and ":18186/" in url else runtime["model_revision"]
                data = {"data": [{"id": runtime["model_id"], "root": "/models/" + revision}]}
            else:
                data = {"ready": True}
            return validation.httpx.Response(200, request=validation.httpx.Request("GET", url), json=data)

    class Process:
        def __init__(self, role):
            self.role, self.terminated, self.killed = role, False, False
        def poll(self):
            return None
        def terminate(self):
            self.terminated = True
        def kill(self):
            self.killed = True
        def wait(self, timeout=None):
            if mode == "terminate_timeout" and not self.killed:
                raise validation.subprocess.TimeoutExpired(self.role, timeout)
            return 0

    def start(command, **kwargs):
        path = Path(command[command.index("--input") + 1])
        role = "evolver" if path.name == "evolver-router.json" else "followup"
        assert path.is_file()
        if mode == "alternate_start_failure" and role == "evolver":
            raise OSError("Alternate router failed to start")
        process = Process(role)
        processes.append(process)
        return process

    def downstream(**kwargs):
        routed.append(kwargs)
        base, alternate = kwargs["runtime_config"], kwargs["evolver_runtime_config"]
        assert base["model_id"] == config["runtime"]["model_id"] and alternate["model_id"] == "Llama-3.1-8B"
        assert base["llm_base_url"] != alternate["llm_base_url"]
        assert base["protocol_hash"] == alternate["protocol_hash"]
        assert base["local_request_budget"] == alternate["local_request_budget"]
        assert base["case_timeout_seconds"] == alternate["case_timeout_seconds"] <= 600
        assert base["agent_tokenizer_url"] == "http://127.0.0.1:18181/tokenize"
        assert alternate["agent_tokenizer_url"] == "http://127.0.0.1:18186/tokenize"
        assert kwargs["source_contributions"] == frozen["source_contributions"]
        assert kwargs["summary_reuse_ref"] == frozen["summary_reuse_ref"]
        if mode == "native_failure":
            raise RuntimeError("Offline native failure")
        for role, runtime, tokens in (("followup", base, 13), ("evolver", alternate, 29)):
            directory = Path(runtime["gateway_log_dir"]) / "run/request"
            synthetic.save(directory / "record.json", {"upstream_attempted": True, "endpoint": "chat/completions"})
            if role == "evolver":
                (directory / "response.sse").write_text('data: {"usage":{"total_tokens":29}}\n\ndata: [DONE]\n')
            else:
                (directory / "response.bin").write_text(json.dumps({"usage": {"total_tokens": tokens}}))
        return {"status": "completed", "materialized_sha256": request["materialized_sha256"]}

    monkeypatch.setattr(validation.httpx, "Client", Client)
    monkeypatch.setattr(validation.subprocess, "Popen", start)
    monkeypatch.setattr(real_downstream, "run_downstream", downstream)
    validation.worker(input_path, output)
    result = synthetic.read(output)
    assert request == frozen and synthetic.read(input_path) == frozen
    assert all(process.terminated for process in processes)
    assert sum(url.endswith("/models") for url in probes) == 2
    if mode in {"success", "terminate_timeout"}:
        assert result["status"] == "completed" and len(routed) == len(processes) - 1 == 1
        assert result["phase_usage"] == {
            "followup": {"requests": 1, "reported_tokens": 13, "usage_unknown_requests": 0},
            "evolver": {"requests": 1, "reported_tokens": 29, "usage_unknown_requests": 0}}
        assert synthetic.read(tmp_path / "phase-usage.json") == result["phase_usage"]
        if mode == "terminate_timeout":
            assert all(process.killed for process in processes)
    else:
        assert result["status"] == "unknown"
        assert len(processes) == {"revision_failure": 0, "alternate_start_failure": 1, "native_failure": 2}[mode]
    if processes:
        ledger = synthetic.read(tmp_path / "shared-accounting.json")
        assert ledger["contract"]["max_requests"] is ledger["contract"]["max_tokens"] is None


def test_comparison_parameters_are_frozen_and_forwarded_without_a_worker_when_expired(tmp_path):
    config, request = comparison_request(tmp_path)
    status, reference = validation.run_validation(source_contributions=request["source_contributions"],
        required_behavior=request["required_behavior"], settings=config, output_dir=tmp_path / "expired",
        materialized_sha256=request["materialized_sha256"], deadline=time.time() - 1,
        task_family_id=request["task_family_id"], summary_reuse_ref=request["summary_reuse_ref"],
        evolver_runtime_config=request["evolver_runtime_config"])
    saved = synthetic.read(tmp_path / "expired/input.json")
    assert saved["summary_reuse_ref"] == request["summary_reuse_ref"]
    assert saved["evolver_runtime_config"] == request["evolver_runtime_config"]
    assert saved["runtime_config"]["model_id"] == config["runtime"]["model_id"]
    assert saved["source_contributions"] == request["source_contributions"]
    assert status == "unknown" and synthetic.read(reference["path"])["source_count"] == 5


@pytest.mark.parametrize("mutation", ["missing_reuse", "remote_backend", "sampling", "quota"])
def test_invalid_evolver_comparison_stops_before_output_or_service_access(tmp_path, monkeypatch, mutation):
    config, request = comparison_request(tmp_path)
    monkeypatch.setattr(validation.httpx, "Client", lambda **kwargs: pytest.fail("No service access"))
    if mutation == "missing_reuse":
        request["summary_reuse_ref"] = None
    elif mutation == "remote_backend":
        request["evolver_runtime_config"]["model_base_url"] = "https://remote.invalid/v1"
    elif mutation == "sampling":
        request["evolver_runtime_config"]["temperature"] = 0.8
    else:
        config["budgets"]["requests"] = 12
    with pytest.raises(ValueError):
        validation.run_validation(source_contributions=request["source_contributions"],
            required_behavior=request["required_behavior"], settings=config, output_dir=tmp_path / "invalid",
            materialized_sha256=request["materialized_sha256"], deadline=time.time() + 30,
            task_family_id=request["task_family_id"], summary_reuse_ref=request["summary_reuse_ref"],
            evolver_runtime_config=request["evolver_runtime_config"])
    assert not (tmp_path / "invalid").exists()


def test_role_gateways_share_accounting_and_only_llama_forces_serial_tool_metadata(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from scripts.wildclawbench import gateway
    config, pair = comparison_request(tmp_path)
    upstreams = []

    class Backend:
        def __init__(self, *args, **kwargs):
            pass
        def build_request(self, method, url, **kwargs):
            return validation.httpx.Request(method, url, **kwargs)
        async def send(self, request, **kwargs):
            upstreams.append(request)
            model = json.loads(request.content)["model"]
            return validation.httpx.Response(200, request=request, json={"model": model,
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]})
        async def aclose(self):
            pass

    async def count(body, runtime):
        assert runtime["agent_tokenizer_url"] == runtime["model_base_url"].removesuffix("/v1") + "/tokenize"
        return {"prompt_tokens": 10, "remaining_tokens": 1000, "max_output_tokens": body["max_tokens"],
                "context_limit": runtime["context_length"], "reserved_total_tokens": 10 + body["max_tokens"]}

    monkeypatch.setattr(gateway.httpx, "AsyncClient", Backend)
    monkeypatch.setattr(gateway, "main_context_budget", count)
    messages = [{"role": "user", "content": "Read the supplied local input."}]
    tools = [{"type": "function", "function": {"name": "read", "parameters": {
        "type": "object", "properties": {"path": {"type": "string"}}}}}]
    for role, runtime in (("followup", pair["runtime_config"]), ("evolver", pair["evolver_runtime_config"])):
        runtime.update(runtime_dir=str(tmp_path / role), gateway_log_dir=str(tmp_path / (role + "-evidence")),
            local_api_base_url="http://127.0.0.1:18999/v1", protocol_hash="shared-comparison",
            gateway_request_timeout_seconds=180,
            agent_tokenizer_url=runtime["model_base_url"].removesuffix("/v1") + "/tokenize")
        request = {"model": runtime["model_id"], "messages": copy.deepcopy(messages),
                   "tools": copy.deepcopy(tools), "parallel_tool_calls": True}
        with TestClient(validation.gateway_app(runtime)) as client:
            response = client.post(f"/runs/{role}/v1/chat/completions", json=request)
            assert response.status_code == 200, response.text
        forwarded = json.loads(upstreams[-1].content)
        assert str(upstreams[-1].url) == runtime["model_base_url"] + "/chat/completions"
        assert forwarded["messages"] == messages and forwarded["tools"] == tools
        assert forwarded["parallel_tool_calls"] is (role == "followup")
        assert request["parallel_tool_calls"] is True
    assert len(upstreams) == 2
    ledger = synthetic.read(tmp_path / "shared-accounting.json")
    assert ledger["requests"] == 2 and ledger["reserved_tokens"] == 2 * config["runtime"]["context_length"]
