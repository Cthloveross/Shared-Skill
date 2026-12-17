"""DeepSeek transport for ordinary source task authoring and native execution."""

from __future__ import annotations

import importlib
import json
import re
import socket
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from experiments.RL.common.runtime import save
from scripts.wildclawbench import environment


bridge = importlib.import_module("experiments.comparisons.deepseek-single-user.deepseek")
serve = importlib.import_module("experiments.comparisons.deepseek-single-user.longitudinal").serve


@dataclass
class SourceService:
    base_url: str
    _client: httpx.Client
    _directory: Path
    _max_tokens: int
    _author_thinking: bool = False
    _author_reasoning_effort: str | None = None
    model_id: str = bridge.MODEL
    revision: str = "provider-alias-unpinned"

    def complete(self, messages, *, schema=None, max_tokens=2048, temperature=0, output_dir=None):
        """Record one author request; the task materializer validates its object."""
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
            raise ValueError("Source temperature must be a number between 0 and 2")
        if type(max_tokens) is not int or not 0 < max_tokens <= self._max_tokens:
            raise ValueError("Source author output exceeds the configured token bound")
        if schema is not None and schema.get("type") != "object":
            raise ValueError("Source author schema must describe a JSON object")
        directory = Path(output_dir) if output_dir is not None else self._directory / f"call-{uuid4().hex}"
        directory.mkdir(parents=True, exist_ok=False)
        body = {
            "model": self.model_id, "messages": messages, "max_tokens": max_tokens,
            "thinking": {"type": "enabled" if self._author_thinking else "disabled"}, "stream": False,
        }
        if not self._author_thinking:
            body["temperature"] = temperature
        elif self._author_reasoning_effort is not None:
            body["reasoning_effort"] = self._author_reasoning_effort
        if schema is not None:
            body["response_format"] = {"type": "json_object"}
            save(directory / "schema.json", schema)
        save(directory / "request.json", body)
        started = time.monotonic()
        usage = {"model": self.model_id, "response_model": None, "total_tokens": None}
        try:
            response = self._client.post(
                self.base_url + "/chat/completions", json=body,
                headers={"X-Task-Author": "1"} if self._author_thinking else None,
            )
            usage["http_status"] = response.status_code
            (directory / "response.json").write_bytes(response.content)
            response.raise_for_status()
            result = response.json()
            usage["response_model"] = result.get("model")
            usage["usage"] = result.get("usage")
            tokens = (result.get("usage") or {}).get("total_tokens")
            if type(tokens) is int and tokens >= 0:
                usage["total_tokens"] = tokens
            choice = result["choices"][0]
            content = choice["message"]["content"]
            if choice.get("finish_reason") != "stop" or not isinstance(content, str) or not content.strip():
                raise ValueError("DeepSeek returned an incomplete source task object")
            return content
        finally:
            usage["seconds"] = time.monotonic() - started
            save(directory / "usage.json", usage)


class _NativeRouteBridge:
    """Expose the native task runtime's run-scoped OpenAI paths to the bridge."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            match = re.fullmatch(r"/runs/[A-Za-z0-9_-]+(/v1/(?:models|chat/completions))",
                                 scope["path"])
            if match:
                scope = {**scope, "path": match.group(1), "raw_path": match.group(1).encode()}
        await self.app(scope, receive, send)


@contextmanager
def source_service(config, evidence, *, api_key, native_routes=False):
    """Expose the existing metered bridge; the caller loads credentials once."""
    evidence = Path(evidence)
    directory = evidence / "logs/models/source-author"
    directory.mkdir(parents=True, exist_ok=True)
    ledger_dir = evidence / "logs/provider"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    gateway = "127.0.0.1"
    if native_routes or config.get("runtime", {}).get("docker_host"):
        gateway_url = environment.container_api_url({
            "model_base_url": f"http://127.0.0.1:{port}/v1",
            "runtime_dir": str(Path(__file__).resolve().parents[3] / "runtime" / "wildclawbench"),
        })
        gateway = urlsplit(gateway_url).hostname
    if not gateway:
        raise RuntimeError("Cannot resolve the Docker gateway for the source model bridge")
    base_url = f"http://{gateway}:{port}/v1"
    author_thinking = config.get("author_thinking", False)
    if type(author_thinking) is not bool:
        raise ValueError("author_thinking must be a boolean")
    author_effort = config.get("author_reasoning_effort")
    if author_effort is not None and (not author_thinking or author_effort not in {"low", "high", "max"}):
        raise ValueError("author_reasoning_effort requires enabled thinking")
    app = bridge.create_app({**config, "allow_thinking_requests": author_thinking}, ledger_dir, api_key)
    if native_routes:
        app = _NativeRouteBridge(app)
    timeout = config["provider_budget"]["request_timeout_seconds"] + 5
    # Host-side editing needs no Docker network.
    with serve(app, gateway, port), httpx.Client(timeout=timeout, trust_env=False) as client:
        save(directory / "identity.json", {
            "model": bridge.MODEL, "revision": "provider-alias-unpinned",
            "base_url": base_url, "upstream": bridge.UPSTREAM,
            "context_length": config["context_length"], "max_tokens": config["max_tokens"],
            "native_routes": native_routes, "author_thinking": author_thinking,
            "author_reasoning_effort": author_effort,
        })
        yield SourceService(base_url, client, directory,
                            config.get("writer_max_tokens", config["max_tokens"]),
                            author_thinking, author_effort)
