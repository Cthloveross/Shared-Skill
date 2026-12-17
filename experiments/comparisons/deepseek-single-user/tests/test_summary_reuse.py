"""Authenticate real fixed07 evidence without invoking a model or changing it."""

from scripts.run_storage import evidence_dir

import asyncio
import copy
import importlib.util
import json
from pathlib import Path
import sys

import pytest

DIRECTORY = Path(__file__).parents[1]
sys.path.insert(0, str(DIRECTORY))
SPEC = importlib.util.spec_from_file_location("http_summary_reuse_test", DIRECTORY / "summary_reuse.py")
reuse = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reuse)
ROOT = DIRECTORY.parents[2]
SOURCE = evidence_dir(ROOT, reuse.SOURCE_RUN)


@pytest.fixture
def inputs(monkeypatch):
    from scripts.injection import skill_cycles
    if not (SOURCE / "frozen-protocol.json").is_file():
        pytest.skip("Retained formal fixed07 source evidence is absent")
    config = json.loads((SOURCE / "frozen-protocol.json").read_text())["config"]
    config.update(protocol_hash="new-fixed09-protocol", round=1)
    config[reuse.FIELD] = reuse.source_refs(ROOT)
    attempt = next(SOURCE.glob("branches/http/nights/01/proposals/evolution/attempt-*"))
    rows = [json.loads(path.read_text()) for path in (attempt / "native-summaries").glob("*.json")]
    monkeypatch.setattr(reuse.user_context, "prepare", reuse.user_context.prepare)
    monkeypatch.setattr(skill_cycles, "_user_batch_summary_delivery", skill_cycles._user_batch_summary_delivery)
    reuse.install()
    return config, rows


async def forbidden(*args, **kwargs):
    pytest.fail("Summary reuse must never invoke a model")


def prepare(config, rows, directory):
    return asyncio.run(reuse.user_context.prepare(rows, config, directory, forbidden, lambda row: row,
        lambda messages: {"scope": "full_request", "prompt_tokens": 447150,
                          "reserved_output_tokens": 16384, "context_limit": 1048576}))


def test_real_exact_summary_reused_with_original_request_id_and_zero_calls(inputs, tmp_path):
    config, rows = inputs
    result = prepare(config, rows, tmp_path)
    receipt = json.loads((tmp_path / "summary-reuse.json").read_text())
    assert receipt["source_request_id"] == "6a1497544dd14b3b8c5570a30000f16f"
    assert receipt["new_model_calls"] == 0 and receipt["source_records_relabelled"] is False
    assert receipt["excluded_identity_fields"] == ["protocol_hash"]
    assert receipt["source_request_sha256"] != receipt["request_sha256"]
    assert result["payload"]["task_sample_count"] == 6
    assert result["payload"]["users"][0]["summary"]["text"] == reuse.validate_config(config)["response"]["text"]
    assert prepare(config, rows, tmp_path)["requests"] == result["requests"]


@pytest.mark.parametrize(("key", "value"), [
    ("llm_model", "different"), ("native_summary_max_tokens", 8192),
    ("temperature", 0.1), ("backend_reasoning_effort", "high"), ("top_p", 0.7),
    ("llm_temperature", 0.2), ("summary_tool_result_content_max_chars", 2048),
])
def test_changed_parameters_rejected_before_any_call(inputs, tmp_path, key, value):
    config, rows = inputs
    config[key] = value
    with pytest.raises(ValueError, match="differ"):
        prepare(config, rows, tmp_path)
    assert not (tmp_path / "summary-reuse.json").exists()


def test_changed_trajectory_or_incomplete_cohort_rejected(inputs, tmp_path):
    config, rows = inputs
    with pytest.raises(ValueError, match="six-task"):
        prepare(config, rows[:-1], tmp_path)
    rows[0]["_trajectory"] += " changed"
    with pytest.raises(ValueError, match="exact request differs"):
        prepare(config, rows, tmp_path)


def test_changed_system_prompt_rejected(inputs, tmp_path):
    config, rows = inputs
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("A different summary instruction")
    config["native_summary_prompt_path"] = str(prompt)
    with pytest.raises(ValueError, match="exact request differs"):
        prepare(config, rows, tmp_path)


@pytest.mark.parametrize("change", [{"round": 2}, {"injection_method": "ourmethod"}])
def test_night2_and_ourmethod_call_original_prepare(inputs, tmp_path, monkeypatch, change):
    config, rows = inputs
    config.update(change)
    calls = []

    async def request(messages):
        calls.append(messages)
        return "fresh summary"

    result = asyncio.run(reuse.user_context.prepare(rows, config, tmp_path, request, lambda row: row,
        lambda messages: {"scope": "full_request", "prompt_tokens": 1,
                          "reserved_output_tokens": 16384, "context_limit": 1048576}))
    assert len(calls) == 1
    assert result["payload"]["users"][0]["summary"]["text"] == "fresh summary"
    assert not (tmp_path / "summary-reuse.json").exists()


def test_delivery_audits_original_gateway_and_retains_current_cache_evidence(inputs, tmp_path):
    from scripts.injection import skill_cycles
    config, rows = inputs
    night = tmp_path / "nights/01"
    attempt = night / "proposals/evolution/attempt-new"
    prepare(config, rows, attempt / "user-context")
    reuse.user_context.write(night / "proposals/evolution/proposal-summary.json", {"attempt_dir": str(attempt)})
    source_inputs = SOURCE / "branches/http/rounds/01/inputs"
    manifest = json.loads((source_inputs / "manifest.json").read_text())
    result = skill_cycles._user_batch_summary_delivery(night, source_inputs, manifest, config)
    assert result["verified_summary_requests"] == 1
    assert result["verified_trajectory_deliveries"] == result["verified_payload_deliveries"] == 6
    assert result["summary_reuse"]["new_model_calls"] == 0
    evidence = result["users"][0]["evidence"]
    assert evidence["record"] == config[reuse.FIELD]["gateway_record"]
    assert evidence["summary-reuse"]["path"].startswith(str(tmp_path))
    assert not (tmp_path / "api-evidence").exists()
    changed = copy.deepcopy(config)
    changed[reuse.FIELD]["gateway_record"]["sha256"] = "changed"
    with pytest.raises(ValueError, match="source changed"):
        skill_cycles._user_batch_summary_delivery(night, source_inputs, manifest, changed)
