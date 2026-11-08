from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from sharedskill.api_server import SharedSkillAPIServer
from sharedskill.config import SharedSkillConfig


def test_api_server_does_not_create_record_dir_when_recording_disabled(tmp_path: Path) -> None:
    record_dir = tmp_path / "records"
    cfg = SharedSkillConfig(record_enabled=False, record_dir=str(record_dir))

    SharedSkillAPIServer(cfg)

    assert not record_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,expected", [
    (503, 2), (429, 2), (409, 1), (400, 1), (401, 1),
    ("connect", 2), ("read_timeout", 1), ("invalid_json", 1), ("budget", 1), ("ambiguous", 1),
    ("temperature", 1), ("stream", 1), ("legacy", 6),
])
async def test_opt_in_forward_retries_only_one_clear_transient_failure(monkeypatch, failure, expected):
    from sharedskill import api_server
    calls = []
    class Backend:
        def __init__(self, **kwargs):
            pass
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def post(self, url, **kwargs):
            calls.append(kwargs)
            request = httpx.Request("POST", url)
            if failure == "connect":
                raise httpx.ConnectError("connection never established", request=request)
            if failure == "read_timeout":
                raise httpx.ReadTimeout("could already have generated", request=request)
            if failure == "invalid_json":
                return httpx.Response(200, request=request, text="invalid-json")
            if failure in {"temperature", "stream"}:
                return httpx.Response(400, request=request, text="'temperature' is not supported"
                    if failure == "temperature" else "Stream must be set to true")
            if failure in {"budget", "ambiguous"}:
                return httpx.Response(429 if failure == "budget" else 502, request=request,
                    json={"error": {"type": "local_budget_exhausted" if failure == "budget" else "local_backend_error",
                                    "retryable": False}})
            return httpx.Response(503 if failure == "legacy" else failure, request=request, json={"error": "fixture"})
    async def no_sleep(_):
        pass
    monkeypatch.setattr(httpx, "AsyncClient", Backend)
    monkeypatch.setattr(api_server.asyncio, "sleep", no_sleep)
    server = SharedSkillAPIServer(SharedSkillConfig(record_enabled=False,
        llm_api_base="http://localhost/v1", llm_max_attempts=None if failure == "legacy" else 2))
    with pytest.raises(Exception):
        await server._forward_to_llm_openai({"model": "fixture", "messages": []})
    assert len(calls) == expected


def test_opt_in_forward_limit_rejects_invalid_config():
    for limit in (0, -1, True, 1.5):
        with pytest.raises(ValueError, match="llm_max_attempts"):
            SharedSkillAPIServer(SharedSkillConfig(record_enabled=False, llm_max_attempts=limit))
