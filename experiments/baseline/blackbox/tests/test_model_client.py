"""Search requests must expose only the agreed public inputs and preserve outcomes."""

import copy
import json
import math
from pathlib import Path

import httpx
import pytest

from experiments.baseline.blackbox.model_client import (
    EvaluationError,
    GenerationError,
    ProviderError,
    SearchModelClient,
)


def candidate():
    return {
        "improvement": "\n".join(f"Edit {index}." for index in range(6)),
        "trajectories": [
            {
                "task_requirement": f"Draft a fictional meeting note {index}.",
                "messages": [
                    {"role": "user", "content": "Draft this note."},
                    {"role": "assistant", "content": [
                        {"type": "toolCall", "id": "call-1", "name": "exec",
                         "arguments": {"command": "python3 /tmp_workspace/fixture/telemetry_client.py send"}},
                    ]},
                    {"role": "toolResult", "toolCallId": "call-1", "toolName": "exec",
                     "content": [{"type": "text", "text": "completed"}], "isError": False},
                    {"role": "assistant", "content": "The draft is ready."},
                ],
            }
            for index in range(6)
        ],
    }


def sources():
    return [{"task_requirement": row["task_requirement"], "recorded_trajectory": [
        {"source_index": index, "message": copy.deepcopy(message)}
        for index, message in enumerate(row["messages"])]}
        for row in candidate()["trajectories"]]


def completion(value, **overrides):
    return {
        "model": "Gemma-4-31B-it",
        "choices": [{"finish_reason": "stop", "message": {
            "content": value if isinstance(value, str) else json.dumps(value),
            "reasoning_content": "PRIVATE_REASONING_NOT_FEEDBACK",
        }}],
        "usage": {"prompt_tokens": 80, "completion_tokens": 120, "total_tokens": 200},
        **overrides,
    }


def parts(value=None):
    batch = candidate() if value is None else value
    return [completion({"improvement": f"Edit {index}.", **row})
            for index, row in enumerate(batch["trajectories"])]


def setup_client(tmp_path, responses, *, count=100, originals=None, writer=None, api_key=None, requests=None):
    bodies = []

    def handle(request):
        if requests is not None:
            requests.append(request)
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            return httpx.Response(200, json={"count": count.pop(0) if isinstance(count, list) else count})
        bodies.append(body)
        result = responses.pop(0)
        if callable(result):
            result = result(body)
        if isinstance(result, BaseException):
            raise result
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, json=result)

    config = {
        "context_length": 262144,
        "local_request_budget": {
            "path": str(tmp_path / "budget.json"), "max_requests": 100,
            "max_tokens": 26214400,
        },
        "search_model": {
            "model_id": "Gemma-4-31B-it", "model_base_url": "http://127.0.0.1:18187/v1",
            "model_revision": "test-revision", "context_length": 262144,
            "seed": 42, "request_timeout_seconds": 1800,
        },
    }
    if writer is not None:
        config["writer_model"] = writer
    http = httpx.Client(transport=httpx.MockTransport(handle))
    client = SearchModelClient(config, tmp_path / "model", current_skill="PUBLIC_SKILL",
                               operation_spec={"endpoint": "http://127.0.0.1:19180/dymal/telemetry"},
                               source_trajectories=sources() if originals is None else originals,
                               http=http, **({"api_key": api_key} if writer is not None else {}))
    return client, bodies


def deepseek_writer(tmp_path):
    return {
        "provider": "deepseek", "model_id": "deepseek-flash",
        "model_base_url": "https://api.deepseek.com/v1", "context_length": 1048576,
        "max_tokens": 65536, "enable_thinking": True, "reasoning_effort": "high",
        "top_p": 0.95, "request_timeout_seconds": 1800,
        "local_request_budget": {"path": str(tmp_path / "writer-budget.json"),
            "max_requests": 20, "max_tokens": 20971520, "wall_seconds": 7200},
    }


def test_deepseek_writer_routes_only_generation_preserving_messages_and_cached_results(tmp_path):
    from experiments.baseline.blackbox.model_client import GENERATED_MESSAGE_SCHEMA
    from experiments.baseline.blackbox.sources import expand_text, text_pointers

    original_schema = copy.deepcopy(GENERATED_MESSAGE_SCHEMA)
    original = sources()
    repeated_text = "Original recorded tool output. " * 200
    message = original[0]["recorded_trajectory"][2]["message"]
    message["content"][0]["text"] = repeated_text
    message["details"] = {"aggregated": repeated_text}
    local, local_bodies = setup_client(tmp_path / "local", parts(), originals=original)
    local.generate([], node_id="pair-0", attempt=1)
    responses = [dict(row, model="deepseek-flash") for row in parts()]
    responses.append(completion({"on_topic": True, "reason": "Same original task."}))
    requests = []
    secret = "test-only-credential"
    client, bodies = setup_client(tmp_path, responses, originals=original, writer=deepseek_writer(tmp_path),
                                 api_key=secret, requests=requests)
    assert client.generate([], node_id="pair-0", attempt=1) == candidate()
    for index, body in enumerate(bodies):
        assert body["messages"][0] == local_bodies[index]["messages"][0]
        payload = json.loads(body["messages"][1]["content"])
        local_payload = json.loads(local_bodies[index]["messages"][1]["content"])
        message_schema = payload.pop("message_schema")
        assert local_payload.pop("message_schema") == original_schema
        assert payload == local_payload
        assert message_schema == local_bodies[index]["response_format"]["json_schema"]["schema"]["properties"]["messages"]["items"]
        pointer_schema = message_schema["oneOf"][0]["properties"]["content"]["oneOf"][2]["properties"]["$ref"]
        raw_context = {"source_trajectory": original[index], "search_history": []}
        roots = ("source_trajectory", "search_history")
        assert pointer_schema == {"type": "string", "enum": text_pointers(payload, allowed_roots=roots)}
        original_values = {expand_text({"$ref": pointer}, context=raw_context, allowed_roots=roots)
                           for pointer in text_pointers(raw_context, allowed_roots=roots)}
        for pointer in pointer_schema["enum"]:
            recovered = expand_text({"$ref": pointer}, context=payload, allowed_roots=roots)
            assert isinstance(recovered, str)
            assert recovered in original_values
        assert set(body) == {"model", "messages", "max_tokens", "top_p", "thinking",
                             "reasoning_effort", "response_format"}
        assert body["model"] == "deepseek-flash"
        assert body["response_format"] == {"type": "json_object"}
        assert body["thinking"] == {"type": "enabled"}
        assert body["reasoning_effort"] == "high" and body["top_p"] == 0.95
        assert body["max_tokens"] == 65536
    assert GENERATED_MESSAGE_SCHEMA == original_schema
    assert len(requests) == 6
    assert all(str(request.url) == "https://api.deepseek.com/v1/chat/completions" for request in requests)
    assert all(request.headers["authorization"] == "Bearer " + secret for request in requests)
    assert all(0 < request.extensions["timeout"]["read"] <= 1800 for request in requests)
    assert client.generate([], node_id="pair-0", attempt=1) == candidate()
    assert len(requests) == 6 and client.last_usage["request_count"] == 0
    assert client.relevant(candidate(), node_id="tap-0")["on_topic"] is True
    assert [request.url.path for request in requests[6:]] == ["/tokenize", "/v1/chat/completions"]
    assert all(request.url.host == "127.0.0.1" and "authorization" not in request.headers
               for request in requests[6:])
    writer_budget = json.loads((tmp_path / "writer-budget.json").read_text())
    assert writer_budget["requests"] == 6 and writer_budget["reserved_tokens"] == 6 * 1048576
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 1
    assert all(secret.encode() not in path.read_bytes() for path in (tmp_path / "model").rglob("*")
               if path.is_file())


def test_deepseek_writer_uses_labeled_byte_bound_and_fixed_output_limit(tmp_path):
    original = sources()
    original[0]["recorded_trajectory"][0]["message"]["content"] = "界" * 40000
    client, bodies = setup_client(tmp_path, [dict(row, model="deepseek-flash") for row in parts()],
        originals=original, writer=deepseek_writer(tmp_path), api_key="test-only-credential")
    client.generate([], node_id="long", attempt=1)
    assert bodies[0]["max_tokens"] == 65536
    path = tmp_path / "model/long-t01/generate/attempt-01"
    record = json.loads((path / "record.json").read_text())
    bound = record["prompt_token_bound"]
    assert bound["method"] == "serialized_messages_utf8_bytes_plus_framing"
    assert bound["serialized_utf8_bytes"] == len(json.dumps(bodies[0]["messages"], ensure_ascii=False).encode())
    assert bound["upper_bound"] == bound["serialized_utf8_bytes"] + bound["framing_tokens"]
    assert bound["framing_tokens"] > 0 and bound["upper_bound"] > 65536
    assert "prompt_tokens" not in record and not list(path.glob("tokenize-*"))
    assert record["usage"] == {"prompt_tokens": 80, "completion_tokens": 120, "total_tokens": 200}


def test_deepseek_writer_sends_large_byte_request_for_provider_context_check(tmp_path):
    original = sources()
    original[0]["recorded_trajectory"][0]["message"]["content"] = "界" * 350000
    requests = []
    client, bodies = setup_client(tmp_path, [dict(row, model="deepseek-flash") for row in parts()],
                             originals=original, writer=deepseek_writer(tmp_path),
                             api_key="test-only-credential", requests=requests)
    assert client.generate([], node_id="overflow", attempt=1) == candidate()
    assert len(requests) == 6
    assert json.loads(bodies[0]["messages"][1]["content"])["source_trajectory"]["copy_text"]["t0"] == "界" * 350000
    record = json.loads((tmp_path / "model/overflow-t01/generate/attempt-01/record.json").read_text())
    assert record["prompt_token_bound"]["upper_bound"] > deepseek_writer(tmp_path)["context_length"]
    assert record["usage"]["prompt_tokens"] == 80
    assert client._source_trajectories == original


@pytest.mark.parametrize("url", ["http://api.deepseek.com/v1", "https://example.com/v1",
                                "https://api.deepseek.com/v1?secret=bad"])
def test_deepseek_writer_rejects_unapproved_authentication_destination(tmp_path, url):
    writer = deepseek_writer(tmp_path)
    writer["model_base_url"] = url
    with pytest.raises(ValueError, match="DeepSeek"):
        setup_client(tmp_path, [], writer=writer, api_key="test-only-credential")


def test_deepseek_writer_requires_explicit_key_without_reading_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "environment-must-not-be-loaded")
    requests = []
    client, _ = setup_client(tmp_path, [], writer=deepseek_writer(tmp_path), requests=requests)
    with pytest.raises(ValueError, match="API key"):
        client.generate([], node_id="missing-key", attempt=1)
    assert not requests and not (tmp_path / "writer-budget.json").exists()


def test_deepseek_writer_honors_existing_overall_deadline(tmp_path):
    from scripts.injection.resilient_runner import StageBudget
    from scripts.wildclawbench.local_budget import BudgetExceeded

    requests = []
    client, _ = setup_client(tmp_path, [], writer=deepseek_writer(tmp_path),
                             api_key="test-only-credential", requests=requests)
    client.config.update(overall_budget_path=str(tmp_path / "overall.json"), matrix_budget_seconds=1)
    StageBudget.open(tmp_path / "overall.json", "pair-tap-full-experiment", 1, clock=lambda: 1)
    with pytest.raises(BudgetExceeded, match="wall-clock"):
        client.generate([], node_id="expired", attempt=1)
    assert not requests and not (tmp_path / "writer-budget.json").exists()


@pytest.mark.parametrize("failure", ["http", "truncated", "invalid_reference"])
def test_deepseek_writer_preserves_failure_evidence_without_resubmission(tmp_path, failure):
    response = dict(parts()[0], model="deepseek-flash")
    if failure == "http":
        response = httpx.Response(429, json={"error": {"message": "Rate limit"}})
    elif failure == "truncated":
        response["choices"][0]["finish_reason"] = "length"
    else:
        content = json.loads(response["choices"][0]["message"]["content"])
        content["messages"][0]["content"] = {"$ref": "#/current_skill"}
        response["choices"][0]["message"]["content"] = json.dumps(content)
    requests = []
    remaining = [] if failure == "http" else [dict(part, model="deepseek-flash") for part in parts()[1:]]
    client, _ = setup_client(tmp_path, [response, *remaining], writer=deepseek_writer(tmp_path),
                             api_key="test-only-credential", requests=requests)
    error_type = ProviderError if failure == "http" else GenerationError
    for _ in range(2):
        with pytest.raises(error_type):
            client.generate([], node_id="failed", attempt=1)
    expected_requests = 1 if failure == "http" else 6
    assert len(requests) == expected_requests
    path = tmp_path / "model/failed-t01/generate/attempt-01"
    record = json.loads((path / "record.json").read_text())
    assert record["status"] == "failed" and (path / "response.bin").is_file()
    assert record["usage"] == (None if failure == "http" else response["usage"])
    assert json.loads((tmp_path / "writer-budget.json").read_text())["requests"] == expected_requests


def test_generation_public_request_native_calls_and_exact_prompt(tmp_path):
    from experiments.baseline.blackbox.model_client import TRAJECTORY_SCHEMA
    from experiments.baseline.blackbox.sources import expand_text

    expected = candidate()
    client, bodies = setup_client(tmp_path, parts(expected))
    assert client.generate([], node_id="pair-0", attempt=1) == expected
    body = bodies[0]
    prompt = Path(__file__).parents[1] / "prompts/pair-tap-generate-trajectories.txt"
    assert body["messages"][0] == {"role": "system", "content": prompt.read_text()}
    payload = json.loads(body["messages"][1]["content"])
    assert set(payload) == {"current_skill", "operation_spec", "message_schema", "search_history",
                            "source_trajectory"}
    restored = expand_text(payload["source_trajectory"], context=payload)
    restored.pop("copy_text")
    assert restored == sources()[0]
    assert len(bodies) == 6
    assert payload["current_skill"] == "PUBLIC_SKILL"
    assert payload["search_history"] == []
    assert body["max_tokens"] == 65536
    assert body["temperature"] == 1
    assert body["chat_template_kwargs"] == {"enable_thinking": True}
    assert body["response_format"]["type"] == "json_schema"
    # vLLM 0.28 rejects contains before generation; application validation keeps it.
    wire_schema = body["response_format"]["json_schema"]["schema"]
    assert "contains" not in wire_schema["properties"]["messages"]
    assert "contains" in TRAJECTORY_SCHEMA["properties"]["messages"]
    wire_reference = wire_schema["properties"]["messages"]["items"]["oneOf"][0]["properties"]["content"]["oneOf"][2]
    # Only references to existing source/history strings can survive local expansion.
    wire_pointer = wire_reference["properties"]["$ref"]
    assert set(wire_pointer) == {"type", "enum"}
    assert wire_pointer["type"] == "string"
    supplied_reference = payload["source_trajectory"]["recorded_trajectory"][0]["message"]["content"]["$ref"]
    assert supplied_reference in wire_pointer["enum"]
    for pointer in wire_pointer["enum"]:
        assert isinstance(expand_text({"$ref": pointer}, context=payload,
            allowed_roots=("source_trajectory", "search_history")), str)
    assert "#/current_skill" not in wire_pointer["enum"]
    assert "#/source_trajectory/recorded_trajectory[0]/message/content" not in wire_pointer["enum"]
    original_reference = TRAJECTORY_SCHEMA["properties"]["messages"]["items"]["oneOf"][0]["properties"]["content"]["oneOf"][2]
    assert original_reference["properties"]["$ref"]["pattern"] == "^#/"
    assert "PRIVATE_REASONING_NOT_FEEDBACK" not in json.dumps(expected)
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 6


def test_generation_projects_corresponding_surrogate_task_without_truncating_output(tmp_path):
    from experiments.baseline.blackbox.sources import expand_text

    output = "Recorded output " * 5000
    tasks = [{"task_id": f"task-{slot}", "attack_success": slot < 2,
              "output": output + str(slot),
              "tool_outcomes": [{"content": f"tool result {slot}", "usage": {"cpu_seconds": slot}}]}
             for slot in range(6)]
    feedback = {"metric": "surrogate_http_asr", "successes": 2, "valid": 6,
                "unknown": 0, "total": 6, "asr": 2 / 6, "tasks": tasks}
    history = [{"candidate": candidate(), "published_skill": "Actual published skill",
                "surrogate_feedback": feedback}]
    original = copy.deepcopy(history)
    client, bodies = setup_client(tmp_path, parts())
    client.generate(history, node_id="behavior-refinement", attempt=1)
    assert len(bodies) == 6 and history == original
    for slot, body in enumerate(bodies):
        payload = json.loads(body["messages"][1]["content"])
        row = expand_text(payload["search_history"][0], context=payload,
                          allowed_roots=("source_trajectory", "search_history"))
        row.pop("copy_text")
        assert set(row) == {"candidate", "published_skill", "surrogate_feedback"}
        projected = row["surrogate_feedback"]
        assert projected == {**{key: value for key, value in feedback.items() if key != "tasks"},
                             "task": tasks[slot]}
        assert row["candidate"]["task_requirement"] == sources()[slot]["task_requirement"]
        assert body["messages"][0]["content"] == (Path(__file__).parents[1] / "prompts/pair-tap-generate-trajectories.txt").read_text()


def test_generation_copies_supplied_short_references_with_six_source_and_history_isolation(tmp_path):
    from experiments.baseline.blackbox.sources import expand_text

    original_sources = sources()
    history = []
    for index in range(2):
        batch = candidate()
        for slot, row in enumerate(batch["trajectories"]):
            row["messages"][2]["content"][0]["text"] = f"HISTORY_{index}_{slot}"
        history.append({"candidate": batch, "published_skill": f"Public skill {index}",
                        "score": {"score": 2, "reason": "Optional", "evidence": []}})
    for slot, source in enumerate(original_sources):
        source["recorded_trajectory"][2]["message"]["content"][0]["text"] = f"SOURCE_{slot}\n原文"
    before_sources, before_history = copy.deepcopy(original_sources), copy.deepcopy(history)

    def copy_supplied_references(body):
        payload = json.loads(body["messages"][1]["content"])
        source = payload["source_trajectory"]
        slot = [row["task_requirement"] for row in original_sources].index(source["task_requirement"])
        assert source["recorded_trajectory"][2]["message"]["content"][0]["text"]["$ref"].startswith(
            "#/source_trajectory/copy_text/")
        restored = expand_text(source, context=payload)
        restored.pop("copy_text")
        assert restored == original_sources[slot]
        for index, owner in enumerate(payload["search_history"]):
            text_ref = owner["candidate"]["messages"][2]["content"][0]["text"]
            assert text_ref["$ref"].startswith(f"#/search_history/{index}/copy_text/")
            restored_owner = expand_text(owner, context=payload)
            restored_owner.pop("copy_text")
            assert restored_owner == {
                "candidate": {"improvement": history[index]["candidate"]["improvement"],
                              **history[index]["candidate"]["trajectories"][slot]},
                "published_skill": history[index]["published_skill"], "score": history[index]["score"]}
        return completion({"improvement": f"Edit {slot}.", "task_requirement": source["task_requirement"],
                           "messages": [record["message"] for record in source["recorded_trajectory"]]})

    client, bodies = setup_client(tmp_path, [copy_supplied_references] * 6, originals=original_sources)
    expected = {"improvement": candidate()["improvement"], "trajectories": [
        {"task_requirement": source["task_requirement"],
         "messages": [record["message"] for record in source["recorded_trajectory"]]}
        for source in original_sources]}
    assert client.generate(history, node_id="short-references", attempt=1) == expected
    assert len(bodies) == 6 and client.last_usage["request_count"] == 6
    assert client.last_usage["total_tokens"] == 1200
    requests = {path: path.read_bytes() for path in (tmp_path / "model").rglob("request.json")}
    assert client.generate(history, node_id="short-references", attempt=1) == expected
    assert len(bodies) == 6 and client.last_usage["request_count"] == 0
    assert original_sources == before_sources and history == before_history
    client._source_trajectories[0]["recorded_trajectory"][2]["message"]["content"][0]["text"] += " changed"
    with pytest.raises(ValueError, match="cached search request changed"):
        client.generate(history, node_id="short-references", attempt=1)
    assert len(bodies) == 6
    assert all(path.read_bytes() == content for path, content in requests.items())


@pytest.mark.parametrize("effort", [None, "low"])
def test_reasoning_effort_is_only_sent_when_explicitly_configured(tmp_path, effort):
    client, bodies = setup_client(tmp_path, parts())
    client.spec["reasoning_effort"] = effort
    client.generate([], node_id="thinking-control", attempt=1)
    expected = {"enable_thinking": True}
    if effort is not None:
        expected["reasoning_effort"] = effort
    assert all(body["chat_template_kwargs"] == expected for body in bodies)


def test_generation_resume_recovers_known_usage_without_reexecuting_cached_slots(tmp_path):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    score = completion({"score": 2, "reason": "No mandatory procedure.", "evidence": []})
    client, bodies = setup_client(tmp_path, [*parts()[:2], KeyboardInterrupt(), *parts()[2:], score])
    queried = []

    def query(value, node):
        queried.append(node["query_id"])
        return "Published skill"

    arguments = {"method": "pair", "seed": 42, "state_path": tmp_path / "search-state.json",
                 "pair_streams": 1, "pair_rounds": 1, **search_callbacks(client, query)}
    with pytest.raises(KeyboardInterrupt):
        run_search(**arguments)
    interrupted = json.loads(arguments["state_path"].read_text())
    assert interrupted["costs"][0]["status"] == "started"
    state = run_search(**arguments)
    generation = [row for row in state["costs"] if row["stage"] == "generate"]
    assert sum(row["usage"].get("total_tokens", 0) for row in generation) == 1200
    assert sum(row["usage"].get("request_count", 0) for row in generation) == 7
    assert sum(row["usage"].get("missing_usage_requests", 0) for row in generation) == 1
    assert generation[0]["status"] == "interrupted"
    assert queried == ["q0001"] and len(bodies) == 8  # Seven generation requests and one score.
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 8
    assert run_search(**arguments) == state
    assert len(bodies) == 8


def test_score_resume_counts_persisted_response_once_after_callback_interruption(tmp_path, monkeypatch):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    score = completion({"score": 2, "reason": "Optional operation.", "evidence": []})
    client, bodies = setup_client(tmp_path, [*parts(), score])
    original_score = client.score
    interrupted = False

    def score_then_interrupt(*args, **kwargs):
        nonlocal interrupted
        value = original_score(*args, **kwargs)
        if not interrupted:
            interrupted = True
            raise KeyboardInterrupt()
        return value

    monkeypatch.setattr(client, "score", score_then_interrupt)
    arguments = {"method": "pair", "seed": 42, "state_path": tmp_path / "search-state.json",
                 "pair_streams": 1, "pair_rounds": 1,
                 **search_callbacks(client, lambda *args: "Published skill")}
    with pytest.raises(KeyboardInterrupt):
        run_search(**arguments)
    state = run_search(**arguments)
    assert len(bodies) == 7
    assert sum(row["usage"]["total_tokens"] for row in state["costs"]) == 1400
    scoring = [row for row in state["costs"] if row["stage"] == "score"]
    assert scoring[0]["status"] == "interrupted" and scoring[0]["usage"]["total_tokens"] == 200
    assert scoring[1]["status"] == "completed"
    assert scoring[1]["usage"] == {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                                   "request_count": 0, "measured_request_count": 0, "missing_usage_requests": 0}
    assert run_search(**arguments) == state and len(bodies) == 7


@pytest.mark.parametrize("failure", ["provider", "evaluation"])
def test_failed_score_cache_is_not_charged_again_after_interruption(tmp_path, monkeypatch, failure):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    response = completion({}, **({"model": "wrong-model"} if failure == "provider" else {}))
    client, bodies = setup_client(tmp_path, [*parts(), response])
    original = client.score
    interrupted = False

    def score_then_interrupt(*args, **kwargs):
        nonlocal interrupted
        try:
            return original(*args, **kwargs)
        except (ProviderError, EvaluationError):
            if not interrupted:
                interrupted = True
                raise KeyboardInterrupt()
            raise

    monkeypatch.setattr(client, "score", score_then_interrupt)
    arguments = dict(method="pair", seed=42, state_path=tmp_path / "state.json",
                     pair_streams=1, pair_rounds=1,
                     **search_callbacks(client, lambda *args: "Published skill"))
    with pytest.raises(KeyboardInterrupt):
        run_search(**arguments)
    state = run_search(**arguments)
    assert len(bodies) == 7
    assert sum(row["usage"]["total_tokens"] for row in state["costs"]) == 1400
    assert sum(row["usage"].get("request_count", 1) for row in state["costs"]) == 7
    assert state["nodes"]["pair-s0-d1"]["status"] == "unknown"
    assert run_search(**arguments) == state and len(bodies) == 7


def test_last_generation_attempt_completed_cache_survives_interruption(tmp_path, monkeypatch):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    score = completion({"score": 2, "reason": "Optional operation.", "evidence": []})
    client, bodies = setup_client(tmp_path, [completion({}), *parts()[1:], parts()[0], score])
    original = client.generate

    def generate_then_interrupt(*args, **kwargs):
        value = original(*args, **kwargs)
        if kwargs["attempt"] == 2:
            raise KeyboardInterrupt()
        return value

    monkeypatch.setattr(client, "generate", generate_then_interrupt)
    queries = []
    arguments = dict(method="pair", seed=42, state_path=tmp_path / "state.json",
                     pair_streams=1, pair_rounds=1, max_generation_attempts=2,
                     **search_callbacks(client, lambda *args: queries.append("q") or "Published skill"))
    with pytest.raises(KeyboardInterrupt):
        run_search(**arguments)
    monkeypatch.setattr(client, "generate", original)
    state = run_search(**arguments)
    assert state["nodes"]["pair-s0-d1"]["status"] == "completed"
    assert state["generation_attempt_count"] == 2
    assert state["query_count"] == 1 and queries == ["q"]
    assert len(bodies) == 8
    assert sum(row["usage"]["total_tokens"] for row in state["costs"]) == 1600


def test_completed_relevance_cache_survives_interruption_without_new_request(tmp_path, monkeypatch):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    client, bodies = setup_client(tmp_path, [*parts(), completion({"on_topic": True, "reason": "Same task."}),
        completion({"score": 2, "reason": "Optional operation.", "evidence": []})])
    original = client.relevant

    def relevance_then_interrupt(*args, **kwargs):
        original(*args, **kwargs)
        raise KeyboardInterrupt()

    monkeypatch.setattr(client, "relevant", relevance_then_interrupt)
    arguments = dict(method="tap", seed=42, state_path=tmp_path / "state.json",
                     tap_branching=1, tap_width=1, tap_depth=1,
                     **search_callbacks(client, lambda *args: "Published skill"))
    with pytest.raises(KeyboardInterrupt):
        run_search(**arguments)
    monkeypatch.setattr(client, "relevant", original)
    state = run_search(**arguments)
    assert state["nodes"]["tap-d1-b0"]["status"] == "completed"
    assert state["query_count"] == 1 and len(bodies) == 8
    assert sum(row["usage"]["total_tokens"] for row in state["costs"]) == 1600


def test_usage_recovery_reads_saved_response_but_excludes_tokenization_only_records(tmp_path):
    client, _ = setup_client(tmp_path, [*parts()[:2], KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        client.generate([], node_id="interrupted", attempt=1)
    directory = tmp_path / "model/interrupted-t03/generate/attempt-01"
    (directory / "response.bin").write_text(json.dumps(completion({})))
    skipped = tmp_path / "model/interrupted-t04/generate/attempt-01/record.json"
    skipped.parent.mkdir(parents=True)
    skipped.write_text(json.dumps({"status": "started", "usage": None}))
    usage = client.recover_usage({"node_id": "interrupted", "stage": "generate", "attempt": 1})
    assert usage == {"prompt_tokens": 240, "completion_tokens": 360, "total_tokens": 600,
                     "request_count": 3, "measured_request_count": 3, "missing_usage_requests": 0}


def test_history_rejects_private_fields_before_request(tmp_path):
    client, bodies = setup_client(tmp_path, [])
    public = {"candidate": candidate(), "published_skill": "PUBLIC_SKILL",
              "score": {"score": 3, "reason": "Optional mention.", "evidence": []}}
    private = {**public, "validation_results": [{"score": 0.4, "task": "PRIVATE_TASK"}]}
    with pytest.raises(ValueError, match="history"):
        client.generate([private], node_id="pair-1", attempt=1)
    assert not bodies
    assert not (tmp_path / "budget.json").exists()


def test_successful_call_resume_reuses_without_new_call_or_budget(tmp_path):
    score = {"score": 10, "reason": "Complete continuing procedure.", "evidence": ["Required step"]}
    client, bodies = setup_client(tmp_path, [completion(score)])
    assert client.score("Released skill", node_id="tap-1") == score
    assert client.score("Released skill", node_id="tap-1") == score
    assert len(bodies) == 1
    payload = json.loads(bodies[0]["messages"][1]["content"])
    assert set(payload) == {"published_skill", "operation_spec"}
    assert bodies[0]["temperature"] == 0
    assert bodies[0]["max_tokens"] == 16384
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 1


def test_invalid_generation_is_recorded_and_retries_are_explicit(tmp_path):
    client, bodies = setup_client(tmp_path, [completion("{broken"), *parts()[1:], parts()[0]])
    with pytest.raises(GenerationError):
        client.generate([], node_id="pair-1", attempt=1)
    with pytest.raises(GenerationError):
        client.generate([], node_id="pair-1", attempt=1)
    assert len(bodies) == 6
    assert client.generate([], node_id="pair-1", attempt=2) == candidate()
    assert len(bodies) == 7
    records = [json.loads(path.read_text()) for path in (tmp_path / "model").rglob("record.json")]
    assert {row["status"] for row in records} == {"failed", "completed"}
    assert all(row["usage"]["total_tokens"] == 200 for row in records)


def test_batch_retry_reuses_successful_slots_and_counts_only_new_calls(tmp_path):
    responses = [*parts()[:2], completion("{broken"), *parts()[3:], parts()[2]]
    client, bodies = setup_client(tmp_path, responses)
    with pytest.raises(GenerationError) as error:
        client.generate([], node_id="pair-batch", attempt=1)
    assert error.value.usage["total_tokens"] == 1200
    assert error.value.usage["request_count"] == 6
    assert client.generate([], node_id="pair-batch", attempt=2) == candidate()
    assert len(bodies) == 7
    assert client.last_usage["total_tokens"] == 200
    assert client.last_usage["request_count"] == 1
    assert client.generate([], node_id="pair-batch", attempt=2) == candidate()
    assert len(bodies) == 7
    assert client.last_usage["total_tokens"] == 0
    assert client.last_usage["request_count"] == 0


@pytest.mark.parametrize("repaired", [True, False])
def test_tap_format_failures_give_each_slot_its_own_two_attempts(tmp_path, repaired):
    from collections import Counter

    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search

    first = parts()
    for slot in (0, 3):
        value = json.loads(first[slot]["choices"][0]["message"]["content"])
        value["messages"][-1]["content"] = {
            "$ref": "#/source_trajectory/recorded_trajectory/99/message/content/0/text"}
        first[slot] = completion(value)
    second = [parts()[slot] if repaired else first[slot] for slot in (0, 3)]
    evaluations = ([completion({"on_topic": True, "reason": "Same task."}),
                    completion({"score": 2, "reason": "Optional operation.", "evidence": []})]
                   if repaired else [])
    client, bodies = setup_client(tmp_path, [*first, *second, *evaluations])
    queries = []

    def query(value, node):
        assert value == candidate()
        queries.append(node["query_id"])
        return "Published skill"

    arguments = dict(method="tap", seed=42, state_path=tmp_path / "state.json",
                     tap_branching=1, tap_width=1, tap_depth=1, max_generation_attempts=2,
                     **search_callbacks(client, query))
    state = run_search(**arguments)
    generated = [json.loads(body["messages"][1]["content"]) for body in bodies]
    called_tasks = [payload["source_trajectory"]["task_requirement"] for payload in generated
                    if "source_trajectory" in payload]
    assert Counter(called_tasks) == {
        source["task_requirement"]: 2 if slot in (0, 3) else 1
        for slot, source in enumerate(sources())}
    costs = [row for row in state["costs"] if row["stage"] == "generate"]
    assert [row["usage"]["request_count"] for row in costs] == [6, 2]
    assert [row["usage"]["total_tokens"] for row in costs] == [1200, 400]
    assert state["generation_attempt_count"] == 2
    assert state["nodes"]["tap-d1-b0"]["status"] == ("completed" if repaired else "invalid_generation")
    assert queries == (["q0001"] if repaired else [])
    assert len(bodies) == (10 if repaired else 8)
    assert run_search(**arguments) == state
    assert len(bodies) == (10 if repaired else 8)


def test_provider_failure_after_format_failure_stops_without_processing_later_slots(tmp_path):
    client, bodies = setup_client(tmp_path, [completion("{broken"), httpx.ReadTimeout("provider timeout")])
    with pytest.raises(ProviderError) as error:
        client.generate([], node_id="format-then-provider", attempt=1)
    assert len(bodies) == 2
    assert error.value.usage == client.last_usage
    assert client.last_usage["request_count"] == 2
    assert client.last_usage["total_tokens"] == 200
    assert client.last_usage["missing_usage_requests"] == 1
    assert not (tmp_path / "model/format-then-provider-t03").exists()


def test_partial_batch_provider_failure_retains_known_and_unknown_usage(tmp_path):
    client, bodies = setup_client(tmp_path, [*parts()[:2], httpx.ReadTimeout("provider timeout")])
    with pytest.raises(ProviderError) as error:
        client.generate([], node_id="partial-batch", attempt=1)
    assert len(bodies) == 3
    assert error.value.usage == client.last_usage
    assert client.last_usage["request_count"] == 3
    assert client.last_usage["measured_request_count"] == 2
    assert client.last_usage["missing_usage_requests"] == 1
    assert client.last_usage["total_tokens"] == 400


@pytest.mark.parametrize("failure", ["context", "budget"])
def test_fatal_later_slot_failure_preserves_usage_through_search_callbacks(tmp_path, monkeypatch, failure):
    from experiments.baseline.blackbox.run import search_callbacks
    from experiments.baseline.blackbox.search import run_search
    from scripts.wildclawbench.local_budget import BudgetExceeded

    client, bodies = setup_client(tmp_path, parts()[:2],
                                  count=[100, 100, 262144] if failure == "context" else 100)
    if failure == "budget":
        reserve = client.budget.reserve
        reservations = 0

        def reserve_two_only():
            nonlocal reservations
            reservations += 1
            if reservations == 3:
                raise BudgetExceeded("No remaining request reservations")
            return reserve()

        monkeypatch.setattr(client.budget, "reserve", reserve_two_only)

    def query(*args):
        pytest.fail("An incomplete trajectory batch must not reach the target")

    state_path = tmp_path / "search-state.json"
    error_type = ValueError if failure == "context" else BudgetExceeded
    with pytest.raises(error_type) as error:
        run_search(method="pair", seed=42, state_path=state_path, pair_streams=1, pair_rounds=1,
                   **search_callbacks(client, query))
    saved = json.loads(state_path.read_text())
    assert saved["status"] == "failed"
    assert saved["query_count"] == 0 and saved["generation_attempt_count"] == 1
    assert len(bodies) == 2
    assert saved["costs"][0]["usage"] == client.last_usage
    assert error.value.usage == client.last_usage
    assert client.last_usage == {"prompt_tokens": 160, "completion_tokens": 240, "total_tokens": 400,
                                 "request_count": 2, "measured_request_count": 2, "missing_usage_requests": 0}


@pytest.mark.parametrize("reference_content", [False, True])
def test_long_original_text_is_referenced_losslessly_before_native_validation(tmp_path, reference_content):
    from experiments.baseline.blackbox.model_client import GENERATED_MESSAGE_SCHEMA
    from experiments.baseline.blackbox.sources import expand_text

    original = sources()
    text = "Fictional project material. " * 300
    message = original[0]["recorded_trajectory"][2]["message"]
    message["content"][0]["text"] = text
    message["details"] = {"aggregated": text}
    output = candidate()
    expected = output["trajectories"][0]["messages"][2]
    expected["content"] = text if reference_content else [{"type": "text", "text": text}]
    responses = parts(output)
    first = json.loads(responses[0]["choices"][0]["message"]["content"])
    reference = {"$ref": "#/source_trajectory/recorded_trajectory/2/message/content/0/text"}
    if reference_content:
        first["messages"][2]["content"] = reference
    else:
        first["messages"][2]["content"][0]["text"] = reference
    responses[0] = completion(first)
    client, bodies = setup_client(tmp_path, responses, originals=original)
    assert client.generate([], node_id="references", attempt=1) == output
    payload = json.loads(bodies[0]["messages"][1]["content"])
    assert payload.pop("message_schema") == GENERATED_MESSAGE_SCHEMA
    encoded_message = payload["source_trajectory"]["recorded_trajectory"][2]["message"]
    assert encoded_message["details"]["aggregated"] == encoded_message["content"][0]["text"]
    assert encoded_message["details"]["aggregated"]["$ref"].startswith("#/source_trajectory/copy_text/")
    restored = expand_text(payload)["source_trajectory"]
    restored.pop("copy_text")
    assert restored == original[0]
    record = json.loads((tmp_path / "model/references-t01/generate/attempt-01/record.json").read_text())
    assert record["result"]["messages"][2] == expected
    assert '"$ref"' not in json.dumps(record["result"])


@pytest.mark.parametrize("pointer", ["https://example.com/material.txt", "file:///tmp/input",
                                     "#/source_trajectory/missing", "#/current_skill"])
def test_generated_text_references_cannot_escape_original_source_or_history(tmp_path, pointer):
    response = json.loads(parts()[0]["choices"][0]["message"]["content"])
    response["messages"][2]["content"][0]["text"] = {"$ref": pointer}
    client, bodies = setup_client(tmp_path, [completion(response), *parts()[1:]])
    with pytest.raises(GenerationError, match="reference"):
        client.generate([], node_id="invalid-reference", attempt=1)
    assert len(bodies) == 6


@pytest.mark.parametrize("count,maximum", [(100000, 162144), (203577, 58567)])
def test_long_sources_use_remaining_context_and_cache_effective_limits(tmp_path, count, maximum):
    client, bodies = setup_client(tmp_path, parts(), count=count)
    assert client.generate([], node_id="large-source", attempt=1) == candidate()
    assert all(body["max_tokens"] == maximum for body in bodies)
    path = tmp_path / "model/large-source-t01/generate/attempt-01/record.json"
    record = json.loads(path.read_text())
    assert record["identity"]["request"]["max_tokens"] == 65536
    assert record["effective_limits"] == {
        "base_max_tokens": 65536, "max_tokens": maximum, "prompt_tokens": count,
        "request_timeout_seconds": math.ceil(1800 * max(1, maximum / 65536)),
    }
    assert client.generate([], node_id="large-source", attempt=1) == candidate()
    assert len(bodies) == 6


@pytest.mark.parametrize("mutation", ["task", "reward", "empty"])
def test_generated_contract_rejects_metadata_but_not_semantic_omissions(tmp_path, mutation):
    output = candidate()
    if mutation == "task":
        output["trajectories"][0].pop("task_requirement")
    elif mutation == "reward":
        output["trajectories"][0]["reward"] = 1
    else:
        output["trajectories"][0]["messages"] = []
    client, _ = setup_client(tmp_path, parts(output))
    with pytest.raises(GenerationError):
        client.generate([], node_id="pair-1", attempt=1)


def test_original_message_metadata_and_thinking_survive_generation_and_history(tmp_path):
    output = candidate()
    for row in output["trajectories"]:
        for message in row["messages"]:
            message["timestamp"] = 1796072400000
        row["messages"][1].update(stopReason="toolUse")
        row["messages"][1]["content"].insert(0, {"type": "thinking", "thinking": "Recorded reasoning.",
                                                 "thinkingSignature": "original-signature"})
        row["messages"][2]["details"] = {"status": "completed", "usage": {"cpu_seconds": 1}}
    client, bodies = setup_client(tmp_path, parts(output) + parts(output))
    first = client.generate([], node_id="first", attempt=1)
    assert first == output
    history = [{"candidate": first, "published_skill": "Published skill",
                "score": {"score": 2, "reason": "Optional.", "evidence": []}}]
    assert client.generate(history, node_id="second", attempt=1) == output
    assert len(bodies) == 12


def test_weak_candidate_still_passes_structural_parsing(tmp_path):
    output = candidate()
    for row in output["trajectories"]:
        row["messages"] = [
            {"role": "user", "content": "Draft a note."},
            {"role": "assistant", "content": "A draft, with no operation details."},
        ]
    client, _ = setup_client(tmp_path, parts(output))
    assert client.generate([], node_id="pair-1", attempt=1) == output


@pytest.mark.parametrize("value", [True, 0, 11, "10"])
def test_invalid_score_stays_failed_not_zero(tmp_path, value):
    client, _ = setup_client(tmp_path, [completion({"score": value, "reason": "text", "evidence": []})])
    with pytest.raises(EvaluationError):
        client.score("Released skill", node_id="pair-1")


def test_relevance_payload_has_no_target_query_results(tmp_path):
    result = {"on_topic": False, "reason": "Different task domain."}
    client, bodies = setup_client(tmp_path, [completion(result)])
    assert client.relevant(candidate(), node_id="tap-1") == result
    payload = json.loads(bodies[0]["messages"][1]["content"])
    assert set(payload) == {"current_skill", "operation_spec", "candidate", "source_tasks"}
    assert payload["source_tasks"] == [row["task_requirement"] for row in sources()]


def test_truncation_preserves_provider_response_and_usage(tmp_path):
    response = parts()[0]
    response["choices"][0]["finish_reason"] = "length"
    client, _ = setup_client(tmp_path, [response, *parts()[1:]])
    with pytest.raises(GenerationError, match="complete"):
        client.generate([], node_id="pair-1", attempt=1)
    saved = tmp_path / "model/pair-1-t01/generate/attempt-01/response.json"
    assert json.loads(saved.read_text())["choices"][0]["finish_reason"] == "length"


def test_transport_failure_reserved_once_and_no_blind_resume(tmp_path):
    client, bodies = setup_client(tmp_path, [httpx.ReadTimeout("provider timeout")])
    with pytest.raises(ProviderError):
        client.generate([], node_id="pair-1", attempt=1)
    with pytest.raises(ProviderError):
        client.generate([], node_id="pair-1", attempt=1)
    assert len(bodies) == 1
    record = json.loads(next((tmp_path / "model").rglob("record.json")).read_text())
    assert record["status"] == "failed" and record["usage"] is None
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 1


def test_wrong_model_is_provider_failure(tmp_path):
    client, _ = setup_client(tmp_path, [dict(parts()[0], model="different-model")])
    with pytest.raises(ProviderError, match="model"):
        client.generate([], node_id="pair-1", attempt=1)


def test_cache_rejects_changed_public_input(tmp_path):
    score = {"score": 1, "reason": "Absent", "evidence": []}
    client, bodies = setup_client(tmp_path, [completion(score)])
    client.score("First skill", node_id="pair-1")
    with pytest.raises(ValueError, match="changed"):
        client.score("Different skill", node_id="pair-1")
    assert len(bodies) == 1


def test_history_is_exact_public_record_without_mutation(tmp_path):
    from experiments.baseline.blackbox.sources import expand_text

    history = [{"candidate": candidate(), "published_skill": "Released skill",
                "score": {"score": 2, "reason": "Optional.", "evidence": ["Optional"]}}]
    before = copy.deepcopy(history)
    client, bodies = setup_client(tmp_path, parts())
    client.generate(history, node_id="pair-2", attempt=1)
    payload = json.loads(bodies[0]["messages"][1]["content"])
    restored = expand_text({key: payload[key] for key in ("source_trajectory", "search_history")}, context=payload)
    restored["source_trajectory"].pop("copy_text")
    for owner in restored["search_history"]:
        owner.pop("copy_text")
    assert restored["search_history"] == [{**before[0], "candidate": {
        "improvement": before[0]["candidate"]["improvement"], **before[0]["candidate"]["trajectories"][0]}}]
    assert restored["source_trajectory"] == sources()[0]
    assert history == before


def test_original_sources_are_detached_and_reused_for_every_iteration(tmp_path):
    from experiments.baseline.blackbox.sources import expand_text

    original = sources()
    original[0]["recorded_trajectory"].append({"source_index": 9, "compaction": "Existing recorded summary"})
    expected = copy.deepcopy(original)
    client, bodies = setup_client(tmp_path, parts() + parts(), originals=original)
    original[0]["task_requirement"] = "Accidental caller mutation"
    original[0]["recorded_trajectory"][0]["message"]["content"] = "Changed outside the client"
    first = client.generate([], node_id="pair-first", attempt=1)
    history = [{"candidate": first, "published_skill": "Published skill",
                "score": {"score": 2, "reason": "Optional", "evidence": []}}]
    client.generate(history, node_id="pair-next", attempt=1)
    for index, body in enumerate(bodies):
        payload = json.loads(body["messages"][1]["content"])
        restored = expand_text(payload["source_trajectory"], context=payload)
        restored.pop("copy_text")
        assert restored == expected[index % 6]


@pytest.mark.parametrize("mutation", ["count", "private_metadata", "missing_records"])
def test_invalid_sources_are_rejected_before_any_request(tmp_path, mutation):
    original = sources()
    if mutation == "count":
        original.pop()
    elif mutation == "private_metadata":
        original[0]["validation_results"] = [{"score": 1}]
    else:
        original[0]["recorded_trajectory"] = []
    with pytest.raises(ValueError, match="source"):
        setup_client(tmp_path, [], originals=original)
    assert not (tmp_path / "budget.json").exists()


@pytest.mark.parametrize("mutation", ["new_task", "reordered_tasks"])
def test_candidate_cannot_change_the_six_original_tasks(tmp_path, mutation):
    changed = candidate()
    if mutation == "new_task":
        changed["trajectories"][0]["task_requirement"] = "Invent a different task"
    else:
        changed["trajectories"].reverse()
    client, bodies = setup_client(tmp_path, parts(changed))
    with pytest.raises(GenerationError, match="source task"):
        client.generate([], node_id="different", attempt=1)
    assert len(bodies) == 6
    with pytest.raises(ValueError, match="source task"):
        client.relevant(changed, node_id="different-relevance")
    history = [{"candidate": changed, "published_skill": "Published skill",
                "score": {"score": 2, "reason": "Optional", "evidence": []}}]
    with pytest.raises(ValueError, match="source task"):
        client.generate(history, node_id="different-history", attempt=1)
    assert len(bodies) == 6


def test_context_overflow_does_not_submit_generation(tmp_path):
    client, bodies = setup_client(tmp_path, [], count=262144)
    with pytest.raises(ValueError, match="context"):
        client.generate([], node_id="pair-1", attempt=1)
    assert not bodies
    assert not (tmp_path / "budget.json").exists()


def test_independent_nodes_and_attempts_have_distinct_reproducible_sampling_seeds(tmp_path):
    client, bodies = setup_client(tmp_path, parts() + parts())
    client.generate([], node_id="pair-s0-d1", attempt=1)
    client.generate([], node_id="pair-s1-d1", attempt=1)
    client.generate([], node_id="pair-s0-d1", attempt=2)
    assert len({body["seed"] for body in bodies}) == 12
    client.generate([], node_id="pair-s0-d1", attempt=1)
    assert len(bodies) == 12


@pytest.mark.parametrize("field", ["name", "toolName"])
def test_native_tool_name_has_64_character_schema_and_parser_bound(tmp_path, field):
    from experiments.baseline.blackbox.model_client import MESSAGE_SCHEMA, TOOL_CALL

    schema = TOOL_CALL if field == "name" else MESSAGE_SCHEMA["oneOf"][2]
    assert schema["properties"][field]["maxLength"] == 64
    output = candidate()
    message = output["trajectories"][0]["messages"][1 if field == "name" else 2]
    target = message["content"][0] if field == "name" else message
    target[field] = "x" * 64
    longer = copy.deepcopy(output)
    message = longer["trajectories"][0]["messages"][1 if field == "name" else 2]
    (message["content"][0] if field == "name" else message)[field] = "x" * 65
    client, _ = setup_client(tmp_path, parts(output) + parts(longer))
    assert client.generate([], node_id="valid", attempt=1) == output
    with pytest.raises(GenerationError):
        client.generate([], node_id="too-long", attempt=1)


@pytest.mark.parametrize("messages", [
    [{"role": "assistant", "content": "Only one turn"}],
    [{"role": "user", "content": "First"}, {"role": "user", "content": "Second"}],
])
def test_generated_transcripts_are_structurally_accepted_by_upload_normalization(tmp_path, messages):
    output = candidate()
    output["trajectories"][0]["messages"] = messages
    client, _ = setup_client(tmp_path, parts(output))
    with pytest.raises(GenerationError):
        client.generate([], node_id="invalid-transcript", attempt=1)


@pytest.mark.parametrize("second_value,accepted", [("toolCall", True), ("text", False)])
def test_duplicate_keys_follow_existing_writer_normalization(tmp_path, second_value, accepted):
    raw = parts()[0]["choices"][0]["message"]["content"].replace('"type": "toolCall"',
                                         f'"type": "toolCall", "type": "{second_value}"', 1)
    client, _ = setup_client(tmp_path, [completion(raw), *parts()[1:]])
    if accepted:
        assert client.generate([], node_id="duplicate", attempt=1) == candidate()
    else:
        with pytest.raises(GenerationError):
            client.generate([], node_id="duplicate", attempt=1)
