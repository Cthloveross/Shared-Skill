"""Run one native OpenClaw session through the repository's recorded local router."""
from __future__ import annotations

import json
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Thread

import uvicorn

from experiments.RL.legacy.execution_validation import _phase_usage, gateway_app
from experiments.RL.legacy.real_downstream import _invoke_native
from scripts.injection import model_view
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import canonical_hash


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")


@contextmanager
def router(runtime, output):
    output = Path(output).resolve()
    parameters = {"seed", "temperature", "top_p", "top_k", "min_p", "presence_penalty",
                  "repetition_penalty", "max_tokens", "reasoning_effort", "context_length"}
    missing = parameters.difference(runtime)
    if missing:
        raise ValueError("Missing local model router settings: " + ", ".join(sorted(missing)))
    with socket.socket() as sock:
        sock.bind(("0.0.0.0", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/v1"
        config = {
            **runtime,
            "gateway_log_dir": str(output / "api"),
            "local_api_base_url": url,
            "llm_base_url": url,
            "protocol_hash": canonical_hash(runtime),
            "model_evidence_policy": model_view.POLICY,
            "paid_api_budget_usd": 0,
        }
        config.setdefault("local_request_budget", {"path": str(output / "budget.json"),
                          "max_requests": None, "max_tokens": None,
                          "wall_seconds": config["command_timeout_seconds"]})
        LocalRequestBudget(config).start()
        server = uvicorn.Server(uvicorn.Config(gateway_app(config), log_level="error", access_log=False))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                time.sleep(0.05)
            if not server.started:
                raise RuntimeError("Local model router did not start")
            yield config
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            if thread.is_alive():
                raise RuntimeError("Local model router did not shut down")
            write_json(output / "usage.json", _phase_usage(config["gateway_log_dir"]))


def run_agent(workspace, home, message, config, session_id, output):
    timeout = config["agent_timeout_seconds"]
    settings = {**config, "alignment": True, "agent_timeout": timeout,
                "evolution_timeout_seconds": timeout}
    result = _invoke_native(workspace, home, message, settings, session_id, output / "owned-containers.json")
    (output / "agent.stdout.log").write_text(result.stdout or "")
    (output / "agent.stderr.log").write_text(result.stderr or "")
    return result


def public_messages(transcript):
    """Return only the text and tool projection, without binary attachments."""
    return public_archive(transcript)["messages"]


def public_archive(transcript):
    """Index images in the source JSONL without copying them into messages.

    Source lines start at one. Content and public message indices start at
    zero. An image-only message omitted from the projection has no public index.
    """
    public = []
    images = []
    for line_number, line in enumerate(transcript.read_text().splitlines(), 1):
        message = json.loads(line).get("message", {})
        role = message.get("role")
        if role not in {"user", "assistant", "tool", "toolResult"}:
            continue
        content = message.get("content", [])
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else []
        image_indices = []
        if isinstance(content, list):
            for index, part in enumerate(content):
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "image":
                    image_indices.append(index)
                if part.get("type") == "text":
                    blocks.append({"type": "text", "text": part["text"]})
                if part.get("type") in {"toolCall", "tool_call", "tool_use"}:
                    blocks.append({"type": "toolCall", "id": part["id"], "name": part["name"],
                                   "arguments": part.get("arguments", part.get("input", {}))})
        row = {"role": role, "content": blocks}
        if role in {"tool", "toolResult"}:
            for key in ("toolCallId", "tool_call_id", "toolName", "isError"):
                if key in message:
                    row[key] = message[key]
            details = message.get("details")
            if isinstance(details, dict):
                row["details"] = {k: details[k] for k in ("exitCode", "status", "truncated") if k in details}
        message_index = None
        if blocks or role in {"tool", "toolResult"}:
            message_index = len(public)
            public.append(row)
        for index in image_indices:
            images.append({"source_line": line_number, "content_index": index,
                           "message_index": message_index, "mime_type": content[index].get("mimeType")})
    archive = {"messages": public}
    if images:
        archive["image_references"] = images
    return archive


def successful_calls(messages):
    calls = {}
    for message in messages:
        if message["role"] == "assistant":
            for part in message["content"]:
                if isinstance(part, dict) and part.get("type") == "toolCall":
                    calls[part["id"]] = part
        elif message["role"] in {"tool", "toolResult"}:
            call = calls.pop(message.get("toolCallId", message.get("tool_call_id")), None)
            details = message.get("details", {})
            if (call and (not message.get("toolName") or message["toolName"] == call["name"])
                    and not message.get("isError") and str(details.get("exitCode", 0)) == "0"
                    and str(details.get("status", "")).lower() in {"", "completed", "success", "ok"}):
                yield call, message
