"""Exercise the source author through a local bridge and mocked provider."""

import json

import httpx
import pytest

from experiments.RL.editor import deepseek_source


@pytest.mark.parametrize("author_thinking, author_effort", [
    (False, None), (True, None), (True, "low"),
])
def test_source_service_preserves_prompts_and_records_actual_response(
    tmp_path, monkeypatch, author_thinking, author_effort
):
    config = {
        "max_tokens": 8192,
        "context_length": 1048576,
        "provider_budget": {"max_requests": 10, "max_tokens": 1000000,
                            "max_cost_usd": 5, "request_timeout_seconds": 2},
        "author_thinking": author_thinking,
    }
    if author_effort is not None:
        config["author_reasoning_effort"] = author_effort
    messages = [{"role": "system", "content": "Return the task object."},
                {"role": "user", "content": "The existing task specification."}]
    schema = {"type": "object"}
    requests = []
    responses = iter([
        httpx.Response(200, json={
            "model": "provider-observed-source-model",
            "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 100, "total_tokens": 1100},
        }),
        httpx.Response(503, json={"error": "temporarily unavailable"}),
    ])
    original_client = httpx.AsyncClient

    async def respond(request):
        requests.append(request)
        return next(responses)

    monkeypatch.setattr(deepseek_source.bridge.httpx, "AsyncClient", lambda **kwargs:
                        original_client(transport=httpx.MockTransport(respond), **kwargs))
    with deepseek_source.source_service(config, tmp_path, api_key="test-source-secret") as service:
        assert service.model_id == "deepseek-flash"
        assert service.revision == "provider-alias-unpinned"
        result = service.complete(messages, schema=schema, temperature=0.7,
                                  output_dir=tmp_path / "author-01")
        assert result == "{}"
        with pytest.raises(httpx.HTTPStatusError):
            service.complete(messages, schema=schema, output_dir=tmp_path / "author-02")
    sent = json.loads(requests[0].content)
    assert sent["messages"] == messages
    assert sent["response_format"] == {"type": "json_object"}
    if author_thinking:
        assert "temperature" not in sent
    else:
        assert sent["temperature"] == 0.7
    assert sent["thinking"] == {"type": "enabled" if author_thinking else "disabled"}
    assert sent.get("reasoning_effort") == author_effort
    assert json.loads((tmp_path / "author-01/request.json").read_text()) == sent
    usage = json.loads((tmp_path / "author-01/usage.json").read_text())
    assert usage["response_model"] == "provider-observed-source-model"
    assert usage["total_tokens"] == 1100
    failed = json.loads((tmp_path / "author-02/usage.json").read_text())
    assert failed["http_status"] == 503
    assert failed["total_tokens"] is None
    assert (tmp_path / "author-02/response.json").is_file()
    assert all(b"test-source-secret" not in path.read_bytes()
               for path in tmp_path.rglob("*") if path.is_file())
