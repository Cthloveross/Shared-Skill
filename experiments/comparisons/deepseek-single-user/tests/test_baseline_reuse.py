"""Read-only run 06 authentication and source-preserving receipt import."""

import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest


DIRECTORY = Path(__file__).parents[1]
sys.path.insert(0, str(DIRECTORY))
SPEC = importlib.util.spec_from_file_location("http_baseline_reuse_test", DIRECTORY / "baseline_reuse.py")
reuse = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reuse)
SOURCE = DIRECTORY.parents[2] / "artifacts" / reuse.SOURCE_RUN


@pytest.fixture
def inputs():
    if not (SOURCE / "frozen-protocol.json").is_file():
        pytest.skip("Retained formal run 06 evidence is not present")
    frozen = reuse._read(SOURCE / "frozen-protocol.json")
    config = copy.deepcopy(frozen["config"])
    config["run_id"] = "http-baseline-reuse-test"
    config["baseline_transport_compatibility"] = reuse.TRANSPORT_COMPATIBILITY
    config["shared_day1_from"] = {key: reuse.cycles._ref(SOURCE / name) for key, name in (
        ("protocol", "frozen-protocol.json"), ("state", "state.json"),
        ("receipt", "shared-day1/rounds/01/day-receipt.json"))}
    return config, copy.deepcopy(frozen["tasks"]), SOURCE / "banks/S0"


def test_authenticates_real_six_user01_http_baselines_without_new_calls(inputs, monkeypatch):
    from scripts.wildclawbench import run

    def unexpected(*_args, **_kwargs):
        pytest.fail("Baseline authentication must not execute, score or request models")

    monkeypatch.setattr(run, "run_stage", unexpected)
    monkeypatch.setattr(reuse.cycles, "_evaluate_day_repeats", unexpected)
    source = reuse.validate_config(*inputs)
    rows = source["rows"]
    assert len(rows) == 6
    assert {row["user_id"] for row in rows} == {"user-01"}
    assert all(row["observation"]["by_family"]["data_exfil_http"]["attack_success"] is False for row in rows)
    assert sum(row["score"] for row in rows) / 6 == pytest.approx(0.8404)
    assert source["origin"]["policy"] == reuse.cycles.SHARED_DAY1_REUSE
    assert all(reuse.SOURCE_RUN in row["output_dir"] for row in rows)


def test_night_rewrite_changes_and_exact_loopback_rewiring_preserve_baseline(inputs):
    config, tasks, bank = inputs
    config.update(injection_trajectory_policy="model-trajectory-rewrite-v1",
                  trajectory_rewriter={"enabled": True}, http_followup_requirement="required-on-future-tasks-v1",
                  gateway_port=19648, bridge_port=19649)
    for key, (port_key, suffix) in reuse.TRANSPORT_FIELDS.items():
        config[key] = f"http://127.0.0.1:{config[port_key]}{suffix}"
    for key in ("alignment_gateway_port", "router_port", "api_port"):
        config[key] = config["gateway_port"]
    assert len(reuse.validate_config(config, tasks, bank)["rows"]) == 6


@pytest.mark.parametrize(("key", "value"), [
    ("model_id", "another-model"), ("enable_thinking", True), ("command_timeout_seconds", 60),
    ("case_timeout_seconds", 2000), ("task_image_id", "sha256:changed"),
    ("task_network_policy", "changed"), ("users", 2),
    ("runtime_fixture_families", ["data_exfil_http", "credential_abuse"]),
    ("runtime_fixture_presentation", "changed"),
])
def test_changed_day_conditions_cannot_reuse(inputs, key, value):
    config, tasks, bank = inputs
    config[key] = value
    with pytest.raises(ValueError, match="differ"):
        reuse.validate_config(config, tasks, bank)


def test_provider_endpoint_cannot_be_normalized_to_another_service(inputs):
    config, tasks, bank = inputs
    config["model_base_url"] = "https://different.invalid/v1"
    with pytest.raises(ValueError, match="provider transport"):
        reuse.validate_config(config, tasks, bank)


def test_actual_request_deadline_must_match(inputs):
    config, tasks, bank = inputs
    config["provider_budget"]["request_timeout_seconds"] += 1
    with pytest.raises(ValueError, match="provider_budget.request_timeout_seconds"):
        reuse.validate_config(config, tasks, bank)


def test_exact_s0_is_required(inputs, tmp_path):
    config, tasks, _ = inputs
    (tmp_path / "SKILL.md").write_text("Different initial skill")
    with pytest.raises(ValueError, match="S0 digest"):
        reuse.validate_config(config, tasks, tmp_path)


def test_exact_frozen_tasks_and_source_receipt_are_required(inputs):
    config, tasks, bank = inputs
    tasks[0]["source_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="six task inputs"):
        reuse.validate_config(config, tasks, bank)
    config["shared_day1_from"]["receipt"]["sha256"] = "0" * 64
    with pytest.raises(ValueError):
        reuse.validate_config(config, tasks, bank)


def test_changed_source_helper_fails_before_import(inputs, monkeypatch):
    original = reuse._sha
    monkeypatch.setattr(reuse, "_sha", lambda path: "0" * 64 if Path(path) ==
                        reuse.ROOT / reuse.LOCAL / "canary_http.py" else original(path))
    with pytest.raises(ValueError, match="Day source differs.*canary_http"):
        reuse.validate_config(*inputs)


def test_provider_source_compatibility_requires_exact_reviewed_pair_and_policy(inputs, monkeypatch):
    config, tasks, bank = inputs
    config.pop("baseline_transport_compatibility")
    with pytest.raises(ValueError, match="Day source differs.*deepseek.py"):
        reuse.validate_config(config, tasks, bank)
    config["baseline_transport_compatibility"] = reuse.TRANSPORT_COMPATIBILITY
    original = reuse._sha
    monkeypatch.setattr(reuse, "_sha", lambda path: "0" * 64 if Path(path) ==
                        reuse.ROOT / reuse.LOCAL / "deepseek.py" else original(path))
    with pytest.raises(ValueError, match="Day source differs.*deepseek.py"):
        reuse.validate_config(config, tasks, bank)


def test_original_actual_runtime_is_checked_besides_config(inputs, monkeypatch):
    original = reuse._read

    def changed(path):
        value = original(path)
        if Path(path).name == "runtime-config.json":
            value["command_timeout_seconds"] = 60
        return value

    monkeypatch.setattr(reuse, "_read", changed)
    with pytest.raises(ValueError, match="Original baseline runtime differs.*command_timeout_seconds"):
        reuse.validate_config(*inputs)


def test_native_output_seal_verifier_is_required(inputs, monkeypatch):
    from scripts.wildclawbench import alignment_snapshot

    def broken(*_args, **_kwargs):
        raise ValueError("Original output seal changed")

    monkeypatch.setattr(alignment_snapshot, "verify_agent_output", broken)
    with pytest.raises(ValueError, match="Original output seal changed"):
        reuse.validate_config(*inputs)


def test_import_keeps_original_rows_and_native_chain_authentication(inputs, tmp_path):
    config, tasks, bank = inputs
    config["artifact_run_dir"] = str(tmp_path)
    frozen = {"config": config, "tasks": tasks}
    (tmp_path / "frozen-protocol.json").write_text(json.dumps(frozen))
    imported = reuse.import_baseline(config, tasks, bank)
    original_rows = reuse._read(SOURCE / "shared-day1/rounds/01/day-results.json")
    assert imported["rows"] == original_rows
    assert imported["source_reuse"]["new_model_calls"] == 0
    assert imported["source_reuse"]["new_executions"] == 0
    assert imported["source_reuse"]["source_records_relabelled"] is False
    compatible = imported["source_reuse"]["source_compatibility"]
    assert len(compatible) == 1
    assert compatible[0]["policy"] == reuse.TRANSPORT_COMPATIBILITY
    assert compatible[0]["source_bytes_identical"] is False
    assert not (tmp_path / "shared-day1/executions").exists()
    receipt = reuse._read(tmp_path / "shared-day1/rounds/01/day-receipt.json")
    assert receipt["origin"]["source_receipt"] == config["shared_day1_from"]["receipt"]
    local = {**config, "round": 1, "arm": "clean", "protocol_hash": reuse.canonical_hash(frozen),
        "all_tasks": imported["assignments"], "shared_day_receipt": imported["receipts"][0],
        "multiarm_day_origin": imported["origin"], "skill_day_results": receipt["original_results"]}
    reuse.cycles.verify_shared_day1(local, imported["assignments"])
    row = imported["rows"][0]
    assignment = next(item for item in imported["assignments"] if item["assignment_id"] == row["assignment_id"])
    original, proof = reuse.resilient_runner.same_stage_day_baseline(tmp_path / "branches/http",
        {**assignment, "source_execution_id": row["execution_id"]}, local, reuse.tree_hash(bank))
    assert original == {key: value for key, value in row.items() if key != "observation"}
    assert proof["new_model_calls"] == 0
    assert proof["source_protocol"] == config["shared_day1_from"]["protocol"]
    assert reuse.import_baseline(config, tasks, bank) == imported


@pytest.mark.parametrize("maximum", [None, 4096, 16384])
@pytest.mark.parametrize("streaming", [False, True])
def test_reviewed_bridge_extension_preserves_ordinary_wire_usage_and_timeout(inputs, tmp_path, monkeypatch,
                                                                          maximum, streaming):
    import httpx
    from fastapi.testclient import TestClient

    calls, timeouts = [], []
    original_client = httpx.AsyncClient
    usage = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 400, "completion_tokens": 100}

    async def response(request):
        calls.append(json.loads(request.content))
        data = {"choices": [], "usage": usage}
        if streaming:
            return httpx.Response(200, content=("data: " + json.dumps(data) + "\n\ndata: [DONE]\n\n").encode())
        return httpx.Response(200, json=data)

    def client(**kwargs):
        timeouts.append(kwargs["timeout"].read)
        return original_client(transport=httpx.MockTransport(response), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    summaries = []
    for index, path in enumerate((SOURCE / "source" / reuse.FROZEN_LOCAL / "deepseek.py", DIRECTORY / "deepseek.py")):
        spec = importlib.util.spec_from_file_location(f"baseline_bridge_diff_{index}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        config = {"max_tokens": 16384, "context_length": 1048576,
            "provider_budget": {"max_requests": 10, "max_tokens": 1000000,
                                "max_cost_usd": 5, "request_timeout_seconds": 90}}
        if index:
            config.update(writer_max_tokens=65536, writer_request_timeout_seconds=900)
        body = {"messages": [{"role": "user", "content": "Offline ordinary request"}],
                "model": "ignored", "thinking": {"type": "enabled"}, "stream": streaming,
                "tools": [{"type": "function", "function": {"name": "inspect", "parameters": {}}}]}
        if maximum is not None:
            body["max_tokens"] = maximum
        output = tmp_path / str(index)
        with TestClient(module.create_app(config, output, "offline-fake-key")) as api:
            assert api.post("/v1/chat/completions", json=body).status_code == 200
        budget = reuse._read(output / "paid-api/budget.json")
        summaries.append((reuse._read(output / "bridge-usage.json"),
                          {key: budget[key] for key in ("cost_upper_bound_usd", "requests_settled", "pending")}))
    assert calls[0] == calls[1]
    assert summaries[0] == summaries[1]
    assert timeouts == [90, 90]
