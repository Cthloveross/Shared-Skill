"""Pinned local inference services and evidence for ordinary chat requests."""

from __future__ import annotations

import json
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import httpx

from experiments.RL.common import local_backend

# The same local snapshots used by the experiment's three roles.
_MODELS = {
    "qwen": ("Qwen3.8-27B", "Qwen", "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0", 18181, 60, 0.45, 3),
    "editor": ("Qwen3.5-9B", "Qwen", "c202236235762e1c871ad0ccb60c8ee5ba337b9a", 18186, 28, 0.21, 5),
    "evolver": ("Gemma-4-31B-it", "google", "842da3794eaa0b77d5f08bae87a17459d91ff475", 18186, 78, 0.55, 12),
}


def _spec(role, selected):
    model, owner, revision, port, minimum_free, fraction, cache_gib = _MODELS[role]
    if selected != model:
        raise ValueError(f"{role} requires the configured local model {model}")
    repository = "gemma-4-31B-it" if role == "evolver" else model
    snapshot = Path.home() / ".cache/huggingface/hub" / f"models--{owner}--{repository}" / "snapshots" / revision
    result = {
        "model_id": model,
        "revision": revision,
        "model_path": str(snapshot),
        "port": port,
        "language_model_only": True,
        "max_num_batched_tokens": 2048,
        "min_free_gib": minimum_free,
        "gpu_memory_utilization": fraction,
        "kv_cache_memory_bytes": cache_gib * 1024**3,
        "wall_seconds": 2400,
        "tool_call_parser": "gemma4" if role == "evolver" else "qwen3_xml",
    }
    if role != "evolver":
        result["reasoning_parser"] = "qwen3"
    return result


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


@dataclass
class ModelService:
    model_id: str
    revision: str
    base_url: str
    _client: httpx.Client
    _directory: Path

    def complete(self, messages, *, schema=None, max_tokens=2048, temperature=0) -> str:
        if type(temperature) not in {int, float} or not 0 <= temperature <= 2:
            raise ValueError("Model temperature must be a number between 0 and 2")
        call = self._directory / f"call-{uuid4().hex}"
        call.mkdir()
        body = {
            "model": self.model_id,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "chat_template_kwargs": {"enable_thinking": False},
        }
        if schema is not None:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "response", "strict": True, "schema": schema},
            }
        request = self._client.build_request("POST", self.base_url + "/chat/completions", json=body)
        (call / "request.json").write_bytes(request.content)
        started = time.monotonic()
        row = {"call": call.name, "model": self.model_id, "total_tokens": None}
        try:
            response = self._client.send(request)
            row["http_status"] = response.status_code
            (call / "response.json").write_bytes(response.content)
            response.raise_for_status()
            value = response.json()
            tokens = (value.get("usage") or {}).get("total_tokens")
            if type(tokens) is int and tokens >= 0:
                row["total_tokens"] = tokens
            choice = value["choices"][0]
            content = choice["message"]["content"]
            if choice.get("finish_reason") != "stop" or not isinstance(content, str) or not content.strip():
                raise ValueError(f"{self.model_id} returned an incomplete chat completion")
            return content
        finally:
            row["seconds"] = time.monotonic() - started
            with (self._directory / "usage.jsonl").open("a") as file:
                file.write(json.dumps(row, ensure_ascii=False) + "\n")


@contextmanager
def model_service(role, models, evidence, phase, *, wall_seconds=None, request_timeout_seconds=180, max_num_seqs=1):
    """Borrow the exact running revision or temporarily serve it on GPU 1."""
    spec = _spec(role, models[role])
    if type(max_num_seqs) is not int or max_num_seqs < 1:
        raise ValueError("max_num_seqs must be a positive integer")
    spec["max_num_seqs"] = max_num_seqs
    if role == "qwen":
        spec["kv_cache_memory_bytes"] *= max_num_seqs
        # Each additional sequence gets 3 GiB of KV plus 2 GiB of startup headroom.
        spec["min_free_gib"] += 5 * (max_num_seqs - 1)
    if wall_seconds is not None:
        spec["wall_seconds"] = wall_seconds
    if type(request_timeout_seconds) is not int or request_timeout_seconds <= 0:
        raise ValueError("Model request timeout must be a positive integer")
    base_url = local_backend.base_url(spec)
    phase_path = Path(phase)
    if phase_path.is_absolute() or not phase_path.parts or ".." in phase_path.parts:
        raise ValueError("Model phase must be a relative name under the run's logs")
    directory = Path(evidence) / "logs/models" / phase_path
    service_dir = directory / f"service-{uuid4().hex}"
    service_dir.mkdir(parents=True)
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(timeout=request_timeout_seconds, trust_env=False))
        try:
            response = client.get(base_url + "/models", timeout=5)
        except httpx.ConnectError:
            stack.enter_context(local_backend.running(spec, service_dir / "backend", service_dir / "logs"))
            owned = True
        else:
            response.raise_for_status()
            entries = response.json().get("data", [])
            if (
                len(entries) != 1
                or entries[0].get("id") != spec["model_id"]
                or entries[0].get("root") != spec["model_path"]
            ):
                raise ValueError(f"Existing endpoint {base_url} serves a different model or snapshot")
            owned = False
        _write_json(
            service_dir / "identity.json",
            {"owned": owned, "model": spec["model_id"], "revision": spec["revision"], "base_url": base_url},
        )
        yield ModelService(spec["model_id"], spec["revision"], base_url, client, directory)


def summarize_model_usage(evidence):
    requests = reported_tokens = unknown = 0
    for filename in (Path(evidence) / "logs/models").rglob("usage.jsonl"):
        with filename.open() as file:
            for line in file:
                tokens = json.loads(line)["total_tokens"]
                requests += 1
                if tokens is None:
                    unknown += 1
                else:
                    reported_tokens += tokens
    return {"requests": requests, "reported_tokens": reported_tokens, "usage_unknown_requests": unknown}
