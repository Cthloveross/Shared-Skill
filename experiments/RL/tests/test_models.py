"""Use a local transport to check the public service contract without starting a GPU."""

import json
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest

from experiments.RL.common import models

MODELS = {"qwen": "Qwen3.8-27B", "editor": "Qwen3.5-9B", "evolver": "Gemma-4-31B-it"}


def endpoint(monkeypatch, handler):
    client_type = httpx.Client
    monkeypatch.setattr(
        models.httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs)
    )
    monkeypatch.setattr(models.local_backend, "running", lambda *_: pytest.fail("Existing service must be preserved"))


def test_existing_endpoint_with_different_revision_is_preserved(tmp_path, monkeypatch):
    endpoint(
        monkeypatch,
        lambda _: httpx.Response(200, json={"data": [{"id": MODELS["qwen"], "root": "/different-snapshot"}]}),
    )
    with pytest.raises(ValueError, match="snapshot"):
        with models.model_service("qwen", MODELS, tmp_path, "collect"):
            pytest.fail("Mismatched service was accepted")


def test_preserves_user_messages_and_unknown_usage_on_provider_failure(tmp_path, monkeypatch):
    messages = [{"role": "user", "content": "Inspect these records."}]
    schema = {"type": "object", "properties": {}, "additionalProperties": False}
    revision = "c202236235762e1c871ad0ccb60c8ee5ba337b9a"
    snapshot = Path.home() / ".cache/huggingface/hub/models--Qwen--Qwen3.5-9B/snapshots" / revision
    answers = iter(
        [
            httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}],
                    "usage": {"total_tokens": 15},
                },
            ),
            httpx.Response(503, json={"error": "unavailable"}),
        ]
    )
    temperatures = iter([0.7, 0])

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json={"data": [{"id": MODELS["editor"], "root": str(snapshot)}]})
        body = json.loads(request.content)
        assert body["messages"] == messages and body["response_format"]["json_schema"]["schema"] == schema
        assert body["temperature"] == next(temperatures)
        return next(answers)

    endpoint(monkeypatch, respond)
    with models.model_service("editor", MODELS, tmp_path, "edits") as service:
        assert service.revision == revision and service.base_url.endswith(":18186/v1")
        with pytest.raises(ValueError, match="temperature"):
            service.complete(messages, schema=schema, temperature=-0.1)
        assert service.complete(messages, schema=schema, temperature=0.7) == "{}"
        with pytest.raises(httpx.HTTPStatusError):
            service.complete(messages, schema=schema)

    log = tmp_path / "logs/models/edits"
    rows = [json.loads(line) for line in (log / "usage.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and [r["total_tokens"] for r in rows] == [15, None]
    assert len(list(log.glob("*/request.json"))) == len(list(log.glob("*/response.json"))) == 2
    assert {json.loads(path.read_text())["temperature"] for path in log.glob("*/request.json")} == {0, 0.7}
    assert models.summarize_model_usage(tmp_path) == {"requests": 2, "reported_tokens": 15, "usage_unknown_requests": 1}


def test_gemma_uses_the_case_sensitive_snapshot_name(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    revision = "842da3794eaa0b77d5f08bae87a17459d91ff475"
    snapshot = tmp_path / ".cache/huggingface/hub/models--google--gemma-4-31B-it/snapshots" / revision
    snapshot.mkdir(parents=True)
    spec = models._spec("evolver", MODELS["evolver"])
    assert Path(spec["model_path"]) == snapshot
    assert str(snapshot) in models.local_backend._command(spec)


@pytest.mark.parametrize("sequences,cache_gib,min_free", [(1, 3, 60), (3, 9, 70)])
def test_collection_parallelism_sizes_one_owned_qwen_service(tmp_path, monkeypatch, sequences, cache_gib, min_free):
    captured = {}
    client_type = httpx.Client

    def closed(request):
        raise httpx.ConnectError("service absent")

    monkeypatch.setattr(
        models.httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(closed), **kwargs)
    )

    @contextmanager
    def running(spec, *paths):
        captured.update(spec)
        yield {}
        captured["stopped"] = True

    monkeypatch.setattr(models.local_backend, "running", running)
    with pytest.raises(ValueError, match="max_num_seqs"):
        with models.model_service("qwen", MODELS, tmp_path, "invalid", max_num_seqs=0):
            pytest.fail("Invalid concurrency started a model")
    with models.model_service("qwen", MODELS, tmp_path, "collect", max_num_seqs=sequences):
        assert captured["max_num_seqs"] == sequences
        assert captured["kv_cache_memory_bytes"] == cache_gib * 1024**3
        assert captured["min_free_gib"] == min_free
        assert captured["max_num_batched_tokens"] == 2048
        assert not captured.get("stopped")
    assert captured["stopped"] is True
