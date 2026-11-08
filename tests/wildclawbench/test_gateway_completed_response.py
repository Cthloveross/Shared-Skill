"""Exact successful auxiliary calls can be reused without inference or double accounting."""

import hashlib
import json
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.wildclawbench import gateway
from scripts.wildclawbench.protocol import load_config
from scripts.wildclawbench.reports import backend_usage


class Backend:
    generations = 0

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    def build_request(self, method, url, **kwargs):
        return httpx.Request(method, url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.send(self.build_request("POST", url, **kwargs))

    async def send(self, request, **kwargs):
        if request.url.path.endswith("/tokenize"):
            return httpx.Response(200, request=request, json={"count": 20, "max_model_len": 131072})
        type(self).generations += 1
        return httpx.Response(200, request=request, json={
            "model": "fake", "choices": [{"message": {"role": "assistant", "content": "saved answer"},
                                          "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 5, "total_tokens": 25},
        })

    async def aclose(self):
        pass


@pytest.fixture
def fixture(tmp_path):
    config = {**load_config(), "runtime_dir": str(tmp_path / "runtime"), "external_judge": False,
              "execution_plan": "skill-map-discovery-v1",
              "local_request_budget": {"path": str(tmp_path / "budget.json"), "max_requests": 10,
                                       "max_tokens": 1310720},
              "media_request_budget": {"path": str(tmp_path / "media.json"), "max_requests": 1}}
    Backend.generations = 0

    def post(run="case-a", **extra):
        body = {"model": config["model_id"], "messages": [{"role": "user", "content": "inspect image"}], **extra}
        # Recreate the app to exercise durable evidence, rather than in-memory caching.
        with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, "AsyncClient", Backend):
            return client.post(f"/runs/{run}/v1/chat/completions", json=body)

    return tmp_path, post


def test_reuse_after_restart_preserves_response_and_counts_one_generation(fixture):
    root, post = fixture
    first, second = post(), post()
    assert first.status_code == second.status_code == 200
    assert second.content == first.content
    assert Backend.generations == 1
    assert json.loads((root / "budget.json").read_text())["requests"] == 1
    directory = root / "runtime/api-evidence/case-a"
    records = [json.loads(p.read_text()) for p in directory.glob("*/record.json")]
    cached = next(r for r in records if r.get("cached_from"))
    assert cached["upstream_attempted"] is False
    assert cached["cached_usage"]["total_tokens"] == 0
    assert second.headers["x-sharedskill-cached-from"] == cached["cached_from"]
    assert (directory / cached["request_id"] / "cached-response.bin").read_bytes() == first.content
    assert not (directory / cached["request_id"] / "response.bin").exists()
    usage = backend_usage(directory)
    assert usage["request_count"] == usage["measured_request_count"] == 1
    assert usage["total_tokens"] == 25


def test_different_case_or_context_does_not_reuse(fixture):
    _, post = fixture
    assert post().status_code == 200
    assert post("case-b").status_code == 200
    assert post(messages=[{"role": "user", "content": "different image"}]).status_code == 200
    assert Backend.generations == 3


def test_run_names_with_same_sanitized_path_cannot_share_cached_result(fixture):
    _, post = fixture
    assert post("case!a").status_code == 200
    response = post("casea")
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "main_request_replay_blocked"
    assert Backend.generations == 1


@pytest.mark.parametrize("damage", ["running", "error", "missing-response", "damaged-response",
                                    "streamed-source", "unfinished-choice", "missing-binding", "corrupt-record"])
def test_incomplete_or_unbound_evidence_stays_blocked(fixture, damage):
    root, post = fixture
    assert post().status_code == 200
    record_path = next((root / "runtime/api-evidence/case-a").glob("*/record.json"))
    record = json.loads(record_path.read_text())
    source = record_path.parent
    if damage in {"running", "error"}:
        record["status"] = damage
    elif damage == "missing-binding":
        record.pop("input_run_id")
    elif damage == "missing-response":
        (source / "response.bin").unlink()
    elif damage == "damaged-response":
        (source / "response.bin").write_text('{"choices": []}')
    elif damage == "streamed-source":
        body = json.loads((source / "request.json").read_text())
        (source / "request.json").write_text(json.dumps({**body, "stream": True}))
    elif damage == "unfinished-choice":
        response = json.loads((source / "response.bin").read_text())
        response["choices"][0]["finish_reason"] = None
        data = json.dumps(response).encode()
        (source / "response.bin").write_bytes(data)
        record["response_sha256"] = hashlib.sha256(data).hexdigest()
    record_path.write_text(json.dumps([] if damage == "corrupt-record" else record))
    assert post().status_code == 409
    assert Backend.generations == 1
    assert json.loads((root / "budget.json").read_text())["requests"] == 1


def test_stream_transport_is_not_replayed(fixture):
    _, post = fixture
    assert post().status_code == 200
    assert post(stream=True).status_code == 409
    assert Backend.generations == 1


def test_summary_chunks_reuse_completed_response_after_restart(tmp_path):
    config = {**load_config(), "runtime_dir": str(tmp_path / "runtime"), "external_judge": False,
              "execution_plan": "skill-map-discovery-v1", "required_interfaces": ["text", "tools"],
              "summary_repair": {"version": "bounded-summary-v1", "enable_thinking": False,
                                 "max_prompt_bytes": 100000, "max_output_tokens": 4096},
              "local_request_budget": {"path": str(tmp_path / "budget.json"), "max_requests": 10,
                                       "max_tokens": 1310720}}
    Backend.generations = 0
    responses = []
    for _ in range(2):
        with TestClient(gateway.create_app(config)) as client, patch.object(gateway.httpx, "AsyncClient", Backend):
            responses.append(client.post("/runs/night-test/v1/chat/completions",
                headers={"X-SharedSkill-Purpose": "native-summary"},
                json={"model": config["model_id"], "messages": [{"role": "user", "content": "chunk 1"}]}))
    assert all(r.status_code == 200 for r in responses)
    assert responses[0].content == responses[1].content
    assert Backend.generations == 1
    assert json.loads((tmp_path / "budget.json").read_text())["requests"] == 1
    records = [json.loads(p.read_text()) for p in (tmp_path / "runtime/api-evidence/night-test").glob("*/record.json")]
    assert all(r["purpose"] == "native_summary" for r in records)
    assert sum(bool(r.get("cached_from")) for r in records) == 1
