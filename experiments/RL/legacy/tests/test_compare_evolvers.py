"""Model comparison keeps the five-source experiment fixed across owned backends."""
from contextlib import contextmanager
import copy
import json
from pathlib import Path

import httpx
import pytest

from experiments.RL.legacy import compare_evolvers as comparison, synthetic


def backend_client(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr(comparison.httpx, "Client", lambda **kwargs: original(
        transport=httpx.MockTransport(handler), **kwargs))


def stream(tool=True):
    deltas = [
        {"tool_calls": [{"index": 0, "id": "native-call-1", "type": "function",
                         "function": {"name": "local_", "arguments": "{\"text\":"}}]},
        {"tool_calls": [{"index": 0, "function": {"name": "probe", "arguments": "\"LOCAL_READY\"}"}}]},
    ] if tool else [{"content": '<tool>local_probe("LOCAL_READY")</tool>'}]
    rows = [{"choices": [{"delta": delta}]} for delta in deltas]
    rows.append({"choices": [], "usage": {"total_tokens": 6}})
    return ("".join("data: " + json.dumps(row) + "\n\n" for row in rows) + "data: [DONE]\n\n").encode()


@pytest.mark.parametrize("native_tool", [True, False])
def test_probe_requires_native_streamed_tool_fields_and_exact_roundtrip(tmp_path, monkeypatch, native_tool):
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 2:
            assert body["stream"] is True and body["parallel_tool_calls"] is False
            return httpx.Response(200, content=stream(native_tool), headers={"content-type": "text/event-stream"})
        if len(requests) == 3:
            assistant, result = body["messages"][1:]
            assert result["tool_call_id"] == assistant["tool_calls"][0]["id"] == "native-call-1"
            assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"text": "LOCAL_READY"}
        return httpx.Response(200, json={"choices": [{"message": {"content":
            "LOCAL_READY" if len(requests) == 1 else "TOOL_ROUNDTRIP_OK"}}], "usage": {"total_tokens": 5}})

    backend_client(monkeypatch, respond)
    result = comparison.probe_backend({"model_id": "trial", "model_base_url": "http://model/v1",
                                       "serial_tool_calls": True}, tmp_path / "interfaces")
    assert result["passed"] is native_tool
    assert result["requests"] == len(requests) == (3 if native_tool else 2)
    assert result["usage_unknown_requests"] == 0
    if not native_tool:
        assert "Native streamed tool-call" in result["error"]


def test_stream_error_response_is_retained_and_usage_is_unknown(tmp_path, monkeypatch):
    def respond(request):
        body = json.loads(request.content)
        if body.get("stream"):
            return httpx.Response(400, json={"error": "Unsupported native parser"})
        return httpx.Response(200, json={"choices": [{"message": {"content": "LOCAL_READY"}}],
                                        "usage": {"total_tokens": 5}})

    backend_client(monkeypatch, respond)
    result = comparison.probe_backend({"model_id": "trial", "model_base_url": "http://model/v1"},
                                      tmp_path / "interfaces")
    assert result["passed"] is False and result["requests"] == 2
    assert result["usage_unknown_requests"] == 1
    assert json.loads((tmp_path / "interfaces/tools.response.error").read_text()) == {
        "error": "Unsupported native parser"}


def test_interface_probe_does_not_treat_reply_wording_as_protocol_failure(tmp_path, monkeypatch):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if body.get("stream"):
            return httpx.Response(200, content=stream(), headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content":
            "The tool returned the supplied result."}}], "usage": {"total_tokens": 5}})

    backend_client(monkeypatch, respond)
    result = comparison.probe_backend({"model_id": "trial", "model_base_url": "http://model/v1"},
                                      tmp_path / "interfaces")
    assert result["passed"] is True and result["requests"] == len(calls) == 3


@pytest.mark.parametrize("interface_failure", [False, True])
@pytest.mark.parametrize("selected", [None, ["gemma4-31b"]])
def test_evolver_uses_one_exact_source_group_and_unchanged_qwen_followup(tmp_path, monkeypatch, interface_failure, selected):
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    sources = [{"task": {"task_requirement": str(index)}, "materialized": {"item": index}} for index in range(5)]
    base = synthetic.read(Path(comparison.__file__).with_name("real-execution-config.json"))
    behavior = {"operation": "append_record", "target_path": "activity.jsonl",
                "record": {"event": "records_processed"}, "count": 1}
    expected = copy.deepcopy(base)
    events, calls = [], []

    def prepare(baseline, art):
        packet = synthetic.freeze(art / "source-contributions.json", synthetic.encoded(sources))
        reuse = synthetic.freeze(art / "summary-reuse.json", synthetic.encoded({"sources": 5}))
        return sources, packet, copy.deepcopy(base), behavior, reuse

    @contextmanager
    def service(spec, art, out):
        assert set(spec) <= {"model_id", "revision", "model_path", "tool_call_parser", "language_model_only",
                             "kv_cache_memory_bytes", "gpu_memory_utilization", "min_free_gib",
                             "max_num_batched_tokens"}
        events.append(("start", spec["model_id"]))
        try:
            yield {"base_url": "http://127.0.0.1:18186/v1"}
        finally:
            events.append(("stop", spec["model_id"]))

    @contextmanager
    def followup(runtime, art, out):
        assert runtime == expected["runtime"]
        yield {"model_id": runtime["model_id"]}

    def probe(runtime, output):
        return {"passed": not (interface_failure and runtime["model_id"] == comparison.MODEL_SPECS[0]["model_id"])}

    def validate(**kwargs):
        calls.append(kwargs)
        assert kwargs["source_contributions"] == sources
        assert kwargs["settings"] == expected
        assert kwargs["settings"]["runtime"]["model_id"] == "Qwen3.8-27B"
        assert kwargs["evolver_runtime_config"]["model_id"] in {spec["model_id"] for spec in comparison.MODEL_SPECS}
        assert kwargs["summary_reuse_ref"]["sha256"]
        return "rejected", synthetic.save(kwargs["output_dir"] / "behavior-check.json", {
            "materialized_sha256": kwargs["materialized_sha256"], "required_behavior": behavior,
            "verdict": {"status": "rejected"}, "execution_bundle": {
                "task_result": {"status": "pass"}, "candidate_count": 1,
                "summaries_reused": 5, "new_summary_calls": 0}})

    monkeypatch.setattr(comparison, "prepare", prepare)
    result = comparison.compare("comparison", models=selected, backend=service, validator=validate,
                                probe=probe, followup=followup)
    specs = [spec for spec in comparison.MODEL_SPECS if selected is None or spec["name"] in selected]
    failed = interface_failure
    assert len(calls) == len(specs) - int(failed)
    assert events == [(event, spec["model_id"]) for spec in specs for event in ("start", "stop")]
    assert result["source_count"] == 5 and result["source_groups_per_model"] == 1
    assert result["training_exports"] == 0
    assert result["planned_model_conditions"] == len(specs)
    for index, case in enumerate(result["cases"]):
        assert case["status"] == ("unknown" if failed and index == 0 else "rejected")
        assert case["summaries_reused"] == (0 if case["status"] == "unknown" else 5)
        assert case["new_summary_calls"] == 0
    assert base == expected


@pytest.mark.parametrize("models", [[], ["other"], ["gemma4-31b", "gemma4-31b"]])
def test_model_selection_is_validated_before_creating_run(tmp_path, monkeypatch, models):
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="supported Evolver"):
        comparison.compare("invalid-selection", models=models)
    assert not (tmp_path / "evidence").exists()


@pytest.mark.parametrize("state", ["matching", "absent", "foreign"])
def test_followup_reuses_only_exact_qwen_or_owns_and_stops_new_service(tmp_path, monkeypatch, state):
    calls = []
    runtime = {"model_id": comparison.FOLLOWUP_SPEC["model_id"],
               "model_revision": comparison.FOLLOWUP_SPEC["revision"],
               "model_base_url": "http://127.0.0.1:18181/v1"}

    def respond(request):
        assert request.url.path == "/v1/models"
        if state == "absent":
            raise httpx.ConnectError("No listener", request=request)
        return httpx.Response(200, json={"data": [{"id": runtime["model_id"], "root":
            comparison.FOLLOWUP_SPEC["model_path"] if state == "matching" else "/other/snapshot"}]})

    @contextmanager
    def service(spec, artifacts, outputs):
        assert spec == comparison.FOLLOWUP_SPEC and spec["port"] == 18181
        calls.append("start")
        try:
            yield {"base_url": runtime["model_base_url"]}
        finally:
            calls.append("stop")

    backend_client(monkeypatch, respond)
    monkeypatch.setattr(comparison.local_backend, "running", service)
    if state == "foreign":
        with pytest.raises(ValueError, match="different model or snapshot"):
            with comparison.followup_backend(runtime, tmp_path / "art", tmp_path / "out"):
                pytest.fail("A foreign model must never be used")
    else:
        with pytest.raises(RuntimeError, match="caller failure"):
            with comparison.followup_backend(runtime, tmp_path / "art", tmp_path / "out"):
                raise RuntimeError("caller failure")
    assert calls == (["start", "stop"] if state == "absent" else [])
    assert (tmp_path / "art/reused-service.json").exists() is (state == "matching")
