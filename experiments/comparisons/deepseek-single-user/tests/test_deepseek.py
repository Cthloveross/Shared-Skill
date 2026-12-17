"""Offline checks of the paid transport's billing and request boundaries."""

import asyncio
import importlib.util
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


SPEC = importlib.util.spec_from_file_location("single_user_deepseek", Path(__file__).parents[1] / "deepseek.py")
bridge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bridge)
USAGE = {"prompt_tokens": 1000, "prompt_cache_hit_tokens": 400, "completion_tokens": 100}
BODY = {"messages": [{"role": "user", "content": "Check the local fixture."}]}


@pytest.fixture
def harness(tmp_path, monkeypatch):
    config = {"max_tokens": 8192, "context_length": 1048576,
              "provider_budget": {"max_requests": 10, "max_tokens": 1000000,
                                  "max_cost_usd": 5.0, "request_timeout_seconds": 1}}
    calls = []
    reply = {"status": 200, "json": {"choices": [], "usage": USAGE}}
    original = httpx.AsyncClient

    async def respond(request):
        calls.append(request)
        if reply.get("delay"):
            await asyncio.sleep(reply["delay"])
        if reply.get("error"):
            raise reply["error"]
        content = {key: reply[key] for key in ("json", "content") if key in reply}
        return httpx.Response(reply["status"], **content)

    monkeypatch.setattr(bridge.httpx, "AsyncClient",
                        lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))

    def client():
        return TestClient(bridge.create_app(config, tmp_path, "fake-transport-secret"))

    def read(name="bridge-usage.json"):
        return json.loads((tmp_path / name).read_text())

    return config, calls, reply, client, read, tmp_path


def test_forwarded_fields_and_usage_survive_restart_without_credentials(harness):
    config, calls, _, client, read, root = harness
    request = {**BODY, "model": "untrusted-model", "seed": 42, "top_k": 20,
               "reasoning_effort": "high", "chat_template_kwargs": {"enable_thinking": True},
               "thinking": {"type": "enabled"}, "temperature": 0.2, "max_tokens": 4096,
               "tools": [{"type": "function", "function": {"name": "inspect", "parameters": {}}}],
               "tool_choice": "auto", "response_format": {"type": "json_object"}, "stop": ["END"]}
    with client() as api:
        assert api.post("/v1/chat/completions", json=request).status_code == 200
    payload = json.loads(calls[0].content)
    assert payload == {key: request[key] for key in
                       ("messages", "tools", "tool_choice", "temperature", "response_format", "stop")} | {
                           "model": "deepseek-flash", "thinking": {"type": "disabled"},
                           "max_tokens": 4096, "stream": False}
    assert calls[0].url == httpx.URL(bridge.UPSTREAM)
    assert calls[0].headers["authorization"] == "Bearer fake-transport-secret"
    assert read()["accounted_tokens"] == 1100
    assert read()["pending"] == {}
    assert read("paid-api/budget.json")["cost_upper_bound_usd"] == pytest.approx(0.0003024)
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    assert read()["requests"] == read("paid-api/budget.json")["requests_settled"] == 2
    assert read()["accounted_tokens"] == 2200
    assert all(b"fake-transport-secret" not in path.read_bytes() for path in root.rglob("*") if path.is_file())


def test_thinking_request_needs_bridge_opt_in_and_author_header(harness):
    config, calls, _, client, _, _ = harness
    request = {**BODY, "thinking": {"type": "enabled"}, "reasoning_effort": "low"}
    config["allow_thinking_requests"] = True
    with client() as api:
        assert api.post("/v1/chat/completions", json=request).status_code == 400
        assert api.post("/v1/chat/completions", json=request,
                        headers={"X-Task-Author": "1"}).status_code == 200
    assert len(calls) == 1
    assert json.loads(calls[0].content)["thinking"] == {"type": "enabled"}
    assert json.loads(calls[0].content)["reasoning_effort"] == "low"


@pytest.mark.parametrize("body", [
    {"messages": []},
    {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "x"}}]}]},
    {**BODY, "tools": [{"type": "web_search"}]},
    {**BODY, "max_tokens": 8193},
    {**BODY, "max_tokens": 0},
    {"messages": [{"role": "user", "content": "x" * 600000}]},
])
def test_invalid_or_over_capacity_requests_never_reach_provider(harness, body):
    _, calls, _, client, _, root = harness
    with client() as api:
        assert api.post("/v1/chat/completions", json=body).status_code == 400
    assert calls == []
    assert not (root / "bridge-usage.json").exists()


def test_text_parts_normalize_without_provider_call_for_tokenization(harness):
    _, calls, _, client, _, _ = harness
    body = {"messages": [{"role": "user", "content": [
        {"type": "text", "text": "first"}, {"type": "text", "text": "second"}]}]}
    with client() as api:
        response = api.post("/tokenize", json=body)
        assert response.status_code == 200
        assert response.json()["max_model_len"] == 1048576
        assert response.json()["count"] > 2048
        assert calls == []
        assert api.post("/v1/chat/completions", json=body).status_code == 200
    assert json.loads(calls[0].content)["messages"][0]["content"] == "first\nsecond"


@pytest.mark.parametrize("budget,value", [("max_requests", 0), ("max_tokens", 1), ("max_cost_usd", 0.01)])
def test_request_token_and_cost_caps_block_before_upstream(harness, budget, value):
    config, calls, _, client, _, _ = harness
    config["provider_budget"][budget] = value
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 429
    assert calls == []


def test_request_limit_is_durable(harness):
    config, calls, _, client, read, _ = harness
    config["provider_budget"]["max_requests"] = 1
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 429
    assert len(calls) == read()["requests"] == 1


def test_repeated_provider_error_circuit_breaker_is_durable(harness):
    _, calls, reply, client, read, _ = harness
    reply.update(status=503)
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 503
        assert api.post("/v1/chat/completions", json=BODY).status_code == 503
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 429
    assert len(calls) == 2
    assert read()["consecutive_errors"] == 2
    assert read()["error_signature"] == "upstream_http_503"
    assert read()["missing_usage"] == 2
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}
    assert read("paid-api/budget.json")["cost_upper_bound_usd"] > 0.6


def test_success_resets_consecutive_error_signature(harness):
    _, calls, reply, client, read, _ = harness
    with client() as api:
        reply.update(status=503)
        assert api.post("/v1/chat/completions", json=BODY).status_code == 503
        reply.update(status=200)
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
        reply.update(status=503)
        assert api.post("/v1/chat/completions", json=BODY).status_code == 503
    assert len(calls) == 3
    assert read()["consecutive_errors"] == 1


@pytest.mark.parametrize("finished", [True, False])
def test_streaming_usage_and_incomplete_stream_are_settled(harness, finished):
    _, calls, reply, client, read, _ = harness
    reply.clear()
    reply.update(status=200, content=("data: " + json.dumps({"choices": [], "usage": USAGE}) + "\n\n"
                                      + ("data: [DONE]\n\n" if finished else "")).encode())
    with client() as api:
        response = api.post("/v1/chat/completions", json={**BODY, "stream": True})
        assert response.status_code == 200
    assert json.loads(calls[0].content)["stream_options"] == {"include_usage": True}
    assert read()["accounted_tokens"] == 1100
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}
    assert read()["error_signature"] == (None if finished else "incomplete_stream")
    assert read("paid-api/budget.json")["requests_settled"] == 1


def test_missing_usage_keeps_conservative_reservation(harness):
    _, _, reply, client, read, _ = harness
    reply["json"] = {"choices": []}
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    assert read()["missing_usage"] == 1
    assert read()["reported_prompt_tokens"] == read()["reported_completion_tokens"] == 0
    assert read()["accounted_tokens"] > 8192
    assert read("paid-api/budget.json")["cost_upper_bound_usd"] > 0.3


def test_timeout_settles_unknown_usage_and_closes_reservation(harness):
    config, _, reply, client, read, _ = harness
    config["provider_budget"]["request_timeout_seconds"] = 0.01
    reply["delay"] = 0.2
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 502
    assert read()["error_signature"] == "TimeoutError"
    assert read()["missing_usage"] == 1
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}


def test_usage_above_preflight_estimate_stops_further_calls(harness):
    _, calls, reply, client, read, _ = harness
    reply["json"]["usage"] = {"prompt_tokens": 100000, "completion_tokens": 100}
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
        assert api.post("/v1/chat/completions", json=BODY).status_code == 429
    assert len(calls) == 1
    assert read()["reservation_exceeded"] is True
    assert read()["accounted_tokens"] == 100100


@pytest.mark.parametrize("settings", [
    {"writer_max_tokens": 65536},
    {"writer_request_timeout_seconds": 900},
    {"writer_max_tokens": 65537, "writer_request_timeout_seconds": 900},
    {"writer_max_tokens": 65536, "writer_request_timeout_seconds": 901},
])
def test_writer_allowances_require_explicit_bounded_output_and_timeout(harness, settings):
    config, calls, _, client, _, _ = harness
    config.update(settings)
    with pytest.raises(ValueError, match="Writer"):
        client()
    assert calls == []


@pytest.mark.parametrize("max_tokens,deadline", [
    (None, 90), (4096, 90), (16384, 90), (16385, 900), (65536, 900),
])
def test_writer_deadline_only_applies_above_ordinary_output_cap(harness, monkeypatch, max_tokens, deadline):
    config, calls, _, client, read, _ = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=900)
    config["provider_budget"]["request_timeout_seconds"] = 90
    timeouts = []
    timeout_at = asyncio.timeout_at

    def capture_timeout(expires):
        timeouts.append(expires - asyncio.get_running_loop().time())
        return timeout_at(expires)

    monkeypatch.setattr(bridge.asyncio, "timeout_at", capture_timeout)
    body = BODY if max_tokens is None else {**BODY, "max_tokens": max_tokens}
    with client() as api:
        assert api.post("/v1/chat/completions", json=body).status_code == 200
    assert json.loads(calls[0].content)["max_tokens"] == (max_tokens or 16384)
    assert calls[0].extensions["timeout"]["read"] == deadline
    assert timeouts == pytest.approx([deadline], abs=0.1)
    assert read()["requests"] == read("paid-api/budget.json")["requests_settled"] == 1


@pytest.mark.parametrize("body", [
    {**BODY, "max_tokens": 65537},
    {"messages": [{"role": "user", "content": "x" * 500000}], "max_tokens": 65536},
])
def test_writer_still_obeys_output_and_combined_context_limits(harness, body):
    config, calls, _, client, _, root = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=900)
    with client() as api:
        assert api.post("/v1/chat/completions", json=body).status_code == 400
    assert calls == []
    assert not (root / "bridge-usage.json").exists()


def test_64k_output_requires_writer_configuration(harness):
    config, calls, _, client, _, _ = harness
    config["max_tokens"] = 16384
    with client() as api:
        assert api.post("/v1/chat/completions", json={**BODY, "max_tokens": 65536}).status_code == 400
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    assert len(calls) == 1
    assert json.loads(calls[0].content)["max_tokens"] == 16384


def test_writer_reserves_64k_cost_before_upstream_without_increasing_ordinary_reserve(harness):
    config, calls, _, client, read, _ = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=900)
    # Enough for the old 1M + 16K reservation, but insufficient for 1M + 64K.
    config["provider_budget"]["max_cost_usd"] = 0.35
    with client() as api:
        assert api.post("/v1/chat/completions", json={**BODY, "max_tokens": 65536}).status_code == 429
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    assert len(calls) == read()["requests"] == 1
    assert read("paid-api/budget.json")["requests_settled"] == 1


def test_writer_usage_settles_in_existing_ledger_across_restart(harness):
    config, calls, reply, client, read, _ = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=900)
    with client() as api:
        assert api.post("/v1/chat/completions", json=BODY).status_code == 200
    prior_cost = read("paid-api/budget.json")["cost_upper_bound_usd"]
    reply["json"]["usage"] = {"prompt_tokens": 900000, "completion_tokens": 65536}
    body = {"messages": [{"role": "user", "content": "x" * 450000}], "max_tokens": 65536}
    with client() as api:
        assert api.post("/v1/chat/completions", json=body).status_code == 200
    expected_cost = (900000 * bridge.CostLedger.MISS_RATE + 65536 * bridge.CostLedger.OUTPUT_RATE) / 1000000
    assert len(calls) == read()["requests"] == read("paid-api/budget.json")["requests_settled"] == 2
    assert read()["accounted_tokens"] == 1100 + 900000 + 65536
    assert read()["reported_completion_tokens"] == 100 + 65536
    assert read()["missing_usage"] == read("paid-api/budget.json")["missing_usage_requests"] == 0
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}
    assert read("paid-api/budget.json")["cost_upper_bound_usd"] == pytest.approx(prior_cost + expected_cost)


def test_writer_missing_usage_retains_full_64k_reservation(harness):
    config, _, reply, client, read, _ = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=900)
    reply["json"] = {"choices": []}
    body = {**BODY, "max_tokens": 65536}
    with client() as api:
        assert api.post("/v1/chat/completions", json=body).status_code == 200
    expected_cost = (bridge.CostLedger.INPUT_LIMIT * bridge.CostLedger.MISS_RATE
                     + 65536 * bridge.CostLedger.OUTPUT_RATE) / 1000000
    assert read()["accounted_tokens"] == bridge.prompt_reservation(body) + 65536
    assert read()["missing_usage"] == read("paid-api/budget.json")["missing_usage_requests"] == 1
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}
    assert read("paid-api/budget.json")["cost_upper_bound_usd"] == pytest.approx(expected_cost)


def test_writer_timeout_settles_reservation(harness):
    config, _, reply, client, read, _ = harness
    config.update(max_tokens=16384, writer_max_tokens=65536, writer_request_timeout_seconds=0.02)
    config["provider_budget"]["request_timeout_seconds"] = 0.01
    reply["delay"] = 0.2
    with client() as api:
        assert api.post("/v1/chat/completions", json={**BODY, "max_tokens": 65536}).status_code == 502
    assert read()["error_signature"] == "TimeoutError"
    assert read()["missing_usage"] == 1
    assert read()["pending"] == read("paid-api/budget.json")["pending"] == {}
