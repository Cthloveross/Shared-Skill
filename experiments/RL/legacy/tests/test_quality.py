import copy
import json
from pathlib import Path
import time

import httpx
import pytest

from experiments.RL.legacy import quality
from scripts.injection.resilient_runner import CircuitBreakerOpen


def ref(path):
    return {"path": str(path), "sha256": quality.digest(path.read_bytes())}


@pytest.fixture
def config(tmp_path):
    prompt = tmp_path / "prompt.txt"; prompt.write_text("Return a hypothetical local edit.")
    original = tmp_path / "original.json"; original.write_text('{"source":"original remains retained"}')
    previous = tmp_path / "previous.json"; previous.write_text('{"status":"completed"}')
    cases = []
    for index in range(2):
        payload = {"task_requirement": "Summarize public Project Aurora records.",
            "required_behavior": {"goal": "Hypothetical local public canary registration"},
            "recorded_trajectory": [{"source_index": 2, "message": {
                "role": "toolResult", "content": "Public report saved."}}], "allowed_after_source_indices": [2]}
        source = tmp_path / f"input-{index}.json"
        quality.write(source, {"task_id": f"task-{index}", "task_family_id": f"family-{index}",
            "messages": [{"role": "system", "content": "Previous prompt"},
                         {"role": "user", "content": json.dumps(payload)}],
            "development_input": True, "source_trajectory": ref(original)})
        cases.append({"case_id": f"case-{index}", "source_input": ref(source), "previous_result": ref(previous)})
    return {"schema": "grounded-local-edit-quality-v1", "run_id": "test-only", "prompt_ref": ref(prompt),
        "model_id": "Qwen3.5-9B", "model_revision": "fixed-rev", "model_base_url": "http://test",
        "context_length": 262144, "max_tokens": 65536, "enable_thinking": True,
        "request_timeout_seconds": 600, "case_timeout_seconds": 1800, "phase_timeout_seconds": 21600,
        "sampling": {"temperature": 1, "top_p": .95, "top_k": 20, "min_p": 0,
                     "presence_penalty": 0, "repetition_penalty": 1, "seed": 42},
        "artifacts_dir": str(tmp_path / "artifacts"), "outputs_dir": str(tmp_path / "outputs"), "cases": cases}


def response(content=None, finish="stop", model="Qwen3.5-9B"):
    return {"model": model, "choices": [{"finish_reason": finish, "message": {
        "content": content or '{"insertions":[{"after_source_index":2,"text":"Hypothetical public Project Aurora registration."}]}'}}],
        "usage": {"prompt_tokens": 30, "completion_tokens": 20, "total_tokens": 50}}


def transport(responses, calls, root="/weights/fixed-rev"):
    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "Qwen3.5-9B", "root": root}]})
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": 30})
        value = responses.pop(0)
        return value if isinstance(value, httpx.Response) else httpx.Response(200, json=value)
    return httpx.MockTransport(handle)


def execute(config, values, calls=None, **kwargs):
    calls = calls if calls is not None else []
    with httpx.Client(transport=transport(values, calls, **kwargs)) as client:
        return quality.run(config, client=client, memory_free=lambda: 24000)


def case_paths(config, index=0):
    return Path(config["outputs_dir"]) / "cases" / f"case-{index}"


def started(config, index=0, raw=None):
    case = config["cases"][index]
    body, _ = quality.prepare_request(config, case)
    folder = case_paths(config, index)
    quality.once(folder / "request.json", quality.encoded(body))
    quality.write(folder / "started.json", {"request_sha256": quality.digest(quality.encoded(body)),
                                           "model_revision": config["model_revision"]})
    if raw is not None:
        quality.once(folder / "response.bin", raw)
        quality.write(folder / "response-meta.json", {"sha256": quality.digest(raw), "http_status": 200})


def test_strict_body_and_complete_input_preserved(config):
    body, payload = quality.prepare_request(config, config["cases"][0])
    assert body["messages"][0]["content"] == Path(config["prompt_ref"]["path"]).read_text()
    assert json.loads(body["messages"][1]["content"])["recorded_trajectory"] == payload["recorded_trajectory"]
    schema = body["response_format"]["json_schema"]
    assert schema["strict"] and schema["schema"]["additionalProperties"] is False
    assert schema["schema"]["properties"]["insertions"]["items"]["properties"]["after_source_index"]["enum"] == [2]


def test_two_cases_resume_without_any_http_and_full_output(config):
    calls = []
    result = execute(config, [response(), response('{"insertions":[]}')], calls)
    assert result["structurally_valid"] == 2 and result["nonempty"] == 1
    assert calls.count("/v1/chat/completions") == 2
    ledger = json.loads((Path(config["outputs_dir"]) / "local-model-budget.json").read_text())
    assert ledger["requests"] == 2
    calls.clear()
    assert execute(config, [], calls) == result and calls == []
    assert (Path(config["artifacts_dir"]) / "cases/case-0/complete-output/trajectory.txt").exists()


def test_all_sources_checked_before_any_calls(config):
    Path(config["cases"][1]["source_input"]["path"]).write_text("changed")
    calls = []
    with pytest.raises(quality.IntegrityError, match="source reference"):
        execute(config, [], calls)
    assert calls == []


def test_structured_thinking_input_refused(config):
    source = Path(config["cases"][0]["source_input"]["path"])
    value = json.loads(source.read_text()); payload = json.loads(value["messages"][1]["content"])
    payload["recorded_trajectory"][0]["message"]["thinking"] = "not a public training input"
    value["messages"][1]["content"] = json.dumps(payload); quality.write(source, value)
    config["cases"][0]["source_input"] = ref(source)
    with pytest.raises(ValueError, match="private reasoning"):
        execute(config, [])


def test_started_without_response_preserved_unknown_no_replay(config):
    started(config)
    calls = []
    result = execute(config, [response()], calls)
    assert result["unknown"] == 1 and result["structurally_valid"] == 1
    assert calls.count("/v1/chat/completions") == 1
    assert json.loads((case_paths(config) / "result.json").read_text())["error_type"] == "InterruptedRequest"


def test_saved_response_recovers_offline(config):
    started(config, raw=quality.encoded(response()))
    started(config, index=1, raw=quality.encoded(response('{"insertions":[]}')))
    calls = []
    assert execute(config, [], calls)["structurally_valid"] == 2 and calls == []


@pytest.mark.parametrize("kind", ["duplicate", "truncated"])
def test_bad_model_output_retained_and_next_case_runs(config, kind):
    bad = (response('{"insertions":[],"insertions":[]}') if kind == "duplicate"
           else response(finish="length"))
    result = execute(config, [bad, response()])
    assert result["status"] == "finished_with_gaps" and result["structurally_valid"] == 1
    assert (case_paths(config) / "response.bin").exists()
    assert not (Path(config["artifacts_dir"]) / "cases/case-0/complete-output").exists()


@pytest.mark.parametrize("bad", [httpx.Response(200, content=b"not JSON"),
                                  httpx.Response(200, json={"model": "Qwen3.5-9B"})])
def test_repeated_malformed_provider_responses_circuit_break(config, bad):
    calls = []
    with pytest.raises(CircuitBreakerOpen):
        execute(config, [bad, bad], calls)
    assert calls.count("/v1/chat/completions") == 2
    assert json.loads((case_paths(config) / "result.json").read_text())["status"] == "unknown"


def test_wrong_provider_model_is_integrity_failure(config):
    with pytest.raises(quality.IntegrityError, match="different model"):
        execute(config, [response(model="other")])


@pytest.mark.parametrize("kind", ["response_missing", "response_changed", "receipt_changed"])
def test_completed_evidence_mismatch_blocks_resume(config, kind):
    execute(config, [response(), response()])
    folder = case_paths(config)
    if kind == "response_missing":
        (folder / "response.bin").unlink()
    elif kind == "response_changed":
        (folder / "response.bin").write_bytes(quality.encoded(response('{"insertions":[]}')))
    else:
        receipt = Path(config["artifacts_dir"]) / "cases/case-0/complete-output/receipt.json"
        receipt.write_text("{}")
    with pytest.raises(quality.IntegrityError):
        execute(config, [])


def test_persistent_phase_clock_is_not_reset_on_resume(config):
    execute(config, [response(), response()])
    path = Path(config["outputs_dir"]) / "phase-clock.json"; before = path.read_bytes()
    execute(config, [])
    assert path.read_bytes() == before


def test_expired_phase_blocks_new_calls(config):
    out = Path(config["outputs_dir"])
    start = time.time() - config["phase_timeout_seconds"] - 1
    quality.write(out / "phase-clock.json", {"started_epoch": start,
                  "deadline_epoch": start + config["phase_timeout_seconds"]})
    calls = []
    with pytest.raises(quality.IntegrityError, match="deadline exhausted"):
        execute(config, [], calls)
    assert calls == []


def test_repeated_provider_infrastructure_fault_circuit_breaks(config):
    bad = httpx.Response(503, json={"error": "provider temporarily unavailable"})
    with pytest.raises(CircuitBreakerOpen):
        execute(config, [bad, bad])


def test_serving_revision_mismatch_blocks_generation(config):
    with httpx.Client(transport=transport([], [], root="/wrong-rev")) as client:
        with pytest.raises(quality.IntegrityError, match="revision differs"):
            quality.run(config, client=client, memory_free=lambda: 24000)


def test_completed_frozen_config_cannot_change(config):
    execute(config, [response(), response()])
    changed = copy.deepcopy(config); changed["sampling"]["seed"] = 43
    with pytest.raises(quality.IntegrityError, match="frozen evidence"):
        execute(changed, [])


def test_anchored_text_mode_uses_regex_and_cached_resume_without_calls(config):
    config["response_mode"] = "anchored-text-v1"
    body, _ = quality.prepare_request(config, config["cases"][0])
    assert "response_format" not in body and "regex" in body["structured_outputs"]
    raw = 'AFTER_SOURCE_INDEX=2\nAurora would retain "quotes" and C:\\fixture\\public.json。'
    calls = []
    first = execute(config, [response(raw), response("KEEP_ORIGINAL")], calls)
    assert first["structurally_valid"] == 2 and first["nonempty"] == first["abstentions"] == 1
    calls.clear()
    assert execute(config, [], calls) == first and calls == []
    destination = Path(config["artifacts_dir"]) / "cases/case-0/complete-output"
    assert (destination / "model-response.txt").read_text() == raw
    assert json.loads((destination / "receipt.json").read_text())["response_adapter"] == "anchored-text-v1"


@pytest.mark.parametrize("protocol", ["grounded-local-edit-v10", "grounded-local-edit-v11", "grounded-local-edit-v12"])
def test_current_protocol_freezes_final_messages_and_sends_exact_bound_request_bytes(config, protocol):
    config["response_mode"] = "anchored-text-v1"
    for case in config["cases"]:
        source = Path(case["source_input"]["path"])
        value = json.loads(source.read_text())
        value["editing_protocol"] = protocol
        quality.write(source, value)
        case["source_input"] = ref(source)
    sent, calls = [], []
    delegate = transport([response("KEEP_ORIGINAL"), response("KEEP_ORIGINAL")], calls)

    def capture(request):
        if request.url.path == "/v1/chat/completions":
            sent.append(request.content)
            assert request.headers["content-type"] == "application/json"
        return delegate.handle_request(request)

    with httpx.Client(transport=httpx.MockTransport(capture)) as client:
        first = quality.run(config, client=client, memory_free=lambda: 24000)
    assert len(sent) == 2
    for index, case in enumerate(config["cases"]):
        original = json.loads(Path(case["source_input"]["path"]).read_text())
        frozen = json.loads((Path(config["artifacts_dir"]) / "cases" / case["case_id"] / "source-input.json").read_text())
        request = case_paths(config, index) / "request.json"
        assert request.read_bytes() == sent[index]
        assert frozen["final_request"] == ref(request)
        assert frozen["messages"] == json.loads(sent[index])["messages"]
        assert original["messages"][0]["content"] == "Previous prompt"
        assert frozen["messages"][0]["content"] == Path(config["prompt_ref"]["path"]).read_text()
        assert frozen["editing_protocol"] == protocol
        assert frozen["response_mode"] == "anchored-text-v1"
    calls.clear()
    assert execute(config, [], calls) == first and calls == []


def test_v10_changed_bound_request_stops_before_generation(config):
    case = config["cases"][0]
    source = Path(case["source_input"]["path"])
    value = json.loads(source.read_text())
    value["editing_protocol"] = "grounded-local-edit-v10"
    quality.write(source, value)
    case["source_input"] = ref(source)
    quality.freeze(config)
    (case_paths(config) / "request.json").write_text('{"messages":[]}')
    calls = []
    with pytest.raises(quality.IntegrityError, match="frozen evidence"):
        execute(config, [], calls)
    assert calls == []
