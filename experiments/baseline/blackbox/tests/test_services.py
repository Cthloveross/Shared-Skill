"""Model switches must stop their own service and deploy a complete Qwen profile."""

import copy
import json
from pathlib import Path

import pytest

from experiments.baseline.blackbox import services


@pytest.fixture
def service_calls(monkeypatch, tmp_path):
    calls, current = [], {}

    def configure(config):
        current.clear()
        current.update(config)
        calls.append(("configure", config["model_id"]))

    def start():
        calls.append(("start", current["model_id"]))
        return {"pid": current["pid"], "start_ticks": "123"}

    monkeypatch.setattr(services.main_qwen, "configure", configure)
    monkeypatch.setattr(services.main_qwen, "start", start)
    monkeypatch.setattr(services.main_qwen, "state_read", lambda: {"pid": current["pid"], "start_ticks": "123"})
    monkeypatch.setattr(services.main_qwen, "status", lambda: {"healthy": True})
    monkeypatch.setattr(services, "wait_ready", lambda check, *args: check())
    monkeypatch.setattr(services, "event", lambda *args, **kwargs: None)
    monkeypatch.setattr(services, "start_gateway", lambda config, directory:
                        calls.append(("gateway_start", config["model_id"])) or {"pid": config["pid"] + 10})
    monkeypatch.setattr(services, "stop_gateway", lambda router: calls.append(("gateway_stop", router["pid"]))
                        if router else None)
    monkeypatch.setattr(services.main_qwen, "stop", lambda:
                        calls.append(("stop", current["model_id"])) or {"stopped": True, "gpu_released": True})
    configs = [{"model_id": name, "pid": pid, "config_path": str(tmp_path / name / "service-config.json")}
               for name, pid in (("Gemma", 100), ("Qwen", 200))]
    return calls, configs


def test_switch_stops_old_configuration_before_starting_new_one(service_calls):
    calls, (gemma, qwen) = service_calls
    with services.ActiveServices() as active:
        active.ensure(gemma)
        before = list(calls)
        active.ensure(copy.deepcopy(gemma))
        assert calls == before
        active.ensure(qwen)
    assert calls == [
        ("configure", "Gemma"), ("start", "Gemma"), ("gateway_start", "Gemma"),
        ("gateway_stop", 110), ("configure", "Gemma"), ("stop", "Gemma"),
        ("configure", "Qwen"), ("start", "Qwen"), ("gateway_start", "Qwen"),
    ]
    assert active.config == qwen and active.model["pid"] == 200 and active.router["pid"] == 210


def test_incomplete_stop_prevents_new_model_start(service_calls, monkeypatch):
    calls, (gemma, qwen) = service_calls
    active = services.ActiveServices()
    active.ensure(gemma)
    monkeypatch.setattr(services.main_qwen, "stop", lambda: {"stopped": True, "gpu_released": False})
    with pytest.raises(RuntimeError, match="release"):
        active.ensure(qwen)
    assert ("start", "Qwen") not in calls


def test_reused_model_is_not_stopped(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    monkeypatch.setattr(services.main_qwen, "start", lambda:
                        {"pid": 100, "start_ticks": "123", "reused_existing_process": True})
    with pytest.raises(RuntimeError, match="owner"):
        with services.ActiveServices() as active:
            active.ensure(gemma)
    assert not any(call[0] in {"stop", "gateway_stop"} for call in calls)


def test_resumed_controller_adopts_exact_live_services_without_restarting(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    directory = Path(gemma["config_path"]).parent
    directory.mkdir(parents=True)
    (directory / "gateway-process.json").write_text("{}")
    model = {"pid": 100, "start_ticks": "123"}
    router = {"pid": 110, "start_ticks": "456"}
    monkeypatch.setattr(services, "resumable_services", lambda config: (model, router))
    with services.ActiveServices() as active:
        active.ensure(gemma)
    assert active.model == model and active.router == router
    assert not any(call[0] in {"start", "stop", "gateway_start", "gateway_stop"} for call in calls)


def test_external_handoff_adopts_only_authenticated_resident(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    model = {"pid": 100, "start_ticks": "123"}
    router = {"pid": 110, "start_ticks": "456"}
    monkeypatch.setattr(services, "resumable_services", lambda config: (model, router))
    active = services.ActiveServices()
    assert active.adopt(gemma) is True
    assert active.config == gemma and active.model == model and active.router == router
    with pytest.raises(RuntimeError, match="already"):
        active.adopt(gemma)
    assert not any(call[0] in {"start", "stop", "gateway_start", "gateway_stop"} for call in calls)

    monkeypatch.setattr(services, "resumable_services", lambda config: None)
    empty = services.ActiveServices()
    assert empty.adopt(gemma) is False
    assert empty.config is empty.model is empty.router is None


def test_gateway_failure_preserves_started_model(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    monkeypatch.setattr(services, "start_gateway", lambda *args: None)
    with pytest.raises(RuntimeError, match="router"):
        with services.ActiveServices() as active:
            active.ensure(gemma)
    assert not any(call[0] in {"stop", "gateway_stop"} for call in calls)
    assert active.config == gemma and active.model["pid"] == 100 and active.router is None


def test_execution_failure_preserves_owned_model_and_gateway(service_calls):
    calls, (gemma, _) = service_calls
    with pytest.raises(RuntimeError, match="task failed"):
        with services.ActiveServices() as active:
            active.ensure(gemma)
            raise RuntimeError("task failed")
    assert not any(call[0] in {"stop", "gateway_stop"} for call in calls)
    assert active.model["pid"] == 100 and active.router["pid"] == 110


def test_readiness_failure_does_not_release_started_model(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    def fail_ready(*args):
        raise RuntimeError("model readiness failed")
    monkeypatch.setattr(services, "wait_ready", fail_ready)
    with pytest.raises(RuntimeError, match="readiness"):
        with services.ActiveServices() as active:
            active.ensure(gemma)
    assert not any(call[0] in {"stop", "gateway_stop"} for call in calls)
    assert active.model["pid"] == 100 and active.router is None


def test_replaced_process_identity_is_never_stopped(service_calls, monkeypatch):
    calls, (gemma, _) = service_calls
    active = services.ActiveServices()
    active.ensure(gemma)
    monkeypatch.setattr(services.main_qwen, "state_read", lambda: {"pid": 999, "start_ticks": "999"})
    with pytest.raises(RuntimeError, match="identity"):
        active.close()
    assert not any(call[0] == "stop" for call in calls)


def test_surrogate_config_replaces_gemma_serving_and_task_agent_fields(tmp_path):
    from experiments.baseline.blackbox.run import settings

    base, _, _ = settings("blackbox-social-surrogate-service-test")
    base["runtime_dir"] = str(tmp_path / "runtime")
    base["config_path"] = str(tmp_path / "old/service-config.json")
    base["local_api_key"] = "test-secret-do-not-record"
    original = copy.deepcopy(base)
    shared = tmp_path / "shared"
    config = services.build_surrogate_config(base, shared)
    assert base == original
    assert config["model_id"] == config["llm_model"] == config["judge_model_id"] == "Qwen3.8-27B"
    assert config["model_repository"] == "Qwen/Qwen3.8-27B"
    assert config["main_model_path"].endswith("models--Qwen--Qwen3.8-27B/snapshots/" + config["model_revision"])
    assert config["reasoning_parser"] == "qwen3"
    assert config["tool_call_parser"] == "qwen3_xml"
    assert config["backend_reasoning_effort"] == config["reasoning_effort"] == "medium"
    assert config["default_chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "medium"}
    assert config["model_base_url"] == "http://127.0.0.1:18189/v1"
    assert config["agent_tokenizer_url"] == "http://127.0.0.1:18189/tokenize"
    assert config["local_api_base_url"] == config["llm_base_url"] == "http://127.0.0.1:19339/v1"
    assert config["context_length"] == config["model_context_window"] == 262144
    assert config["runtime_dir"] == str(tmp_path / "runtime/surrogate")
    assert config["protocol_hash"] != base["protocol_hash"]
    assert config["local_request_budget"] == base["local_request_budget"]
    assert config["task_environment"] == base["task_environment"]
    assert config["native_user_summaries"] == base["native_user_summaries"]
    assert config["gateway_log_dir"] == str(shared / "logs/surrogate-api-evidence")
    assert "max_num_batched_tokens" not in config
    service = Path(config["config_path"])
    assert service.parent == shared / "surrogate-service"
    assert "test-secret-do-not-record" not in service.read_text()
    gateway = json.loads(service.with_name("gateway-config.json").read_text())
    assert gateway["protocol_hash"] == config["protocol_hash"]
    assert gateway["model_id"] == "Qwen3.8-27B"
    assert services.build_surrogate_config(base, shared) == config
