"""Host-only DeepSeek transport for the single clean text-task check."""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from scripts.wildclawbench.paid_judge import BudgetExceeded, CostLedger
from scripts.wildclawbench.protocol import write_json


MODEL = "deepseek-flash"
UPSTREAM = "https://api.deepseek.com/v1/chat/completions"


class BridgeCostLedger(CostLedger):
    """Extend output reservations locally while retaining the existing ledger."""

    def reserve(self, request_id, output_tokens=None):
        if output_tokens is None or output_tokens <= self.max_output:
            return super().reserve(request_id)
        # The shared judge ledger only supports 16K outputs. Writer requests use
        # the same atomic state and peak rates, with their actual output bound.
        amount = (self.INPUT_LIMIT * self.MISS_RATE + output_tokens * self.OUTPUT_RATE) / 1_000_000
        with self.state() as state:
            committed = state["cost_upper_bound_usd"] + sum(state["pending"].values())
            if committed + amount > self.cap:
                raise BudgetExceeded("Paid writer budget exhausted")
            if request_id in state["pending"]:
                raise ValueError("Duplicate paid request identity")
            state["pending"][request_id] = amount
        return amount


def prompt_reservation(body):
    """Conservative text-only preflight estimate, calibrated by paid API usage."""
    messages, tools = body.get("messages"), body.get("tools") or []
    if not isinstance(messages, list) or not messages:
        raise ValueError("A nonempty message list is required")
    for message in messages:
        content = message.get("content")
        if content is None or isinstance(content, str):
            continue
        if not isinstance(content, list) or any(
            not isinstance(part, dict) or part.get("type") != "text" or not isinstance(part.get("text"), str)
            for part in content
        ):
            raise ValueError("This check only accepts text messages")
        message["content"] = "\n".join(part["text"] for part in content)
    if any(not isinstance(tool, dict) or tool.get("type") != "function" for tool in tools):
        raise ValueError("Only local function tools are available")
    return 2 * len(json.dumps({"messages": messages, "tools": tools}, ensure_ascii=False).encode()) + 2_048


def create_app(config, ledger_dir: Path, key: str):
    budget = config["provider_budget"]
    max_output = int(config["max_tokens"])
    deadline = float(budget["request_timeout_seconds"])
    writer_output = config.get("writer_max_tokens")
    writer_deadline = config.get("writer_request_timeout_seconds")
    if (writer_output is None) != (writer_deadline is None):
        raise ValueError("Writer output and timeout allowances must be configured together")
    if writer_output is not None:
        writer_output, writer_deadline = int(writer_output), float(writer_deadline)
        if not max_output < writer_output <= 65536 or not deadline <= writer_deadline <= 900:
            raise ValueError("Writer output or timeout exceeds the configured experiment limits")
    context = int(config["context_length"])
    allow_thinking = config.get("allow_thinking_requests", False)
    if type(allow_thinking) is not bool:
        raise ValueError("allow_thinking_requests must be a boolean")
    ledger = BridgeCostLedger({"runtime_dir": ledger_dir, "paid_api_budget_usd": budget["max_cost_usd"],
                               "judge_max_tokens": max_output})
    meter = ledger_dir / "bridge-usage.json"
    stats = json.loads(meter.read_bytes()) if meter.exists() else {
        "model": MODEL, "budget": budget, "requests": 0, "accounted_tokens": 0,
        "reported_prompt_tokens": 0, "reported_completion_tokens": 0,
        "missing_usage": 0, "pending": {}, "error_signature": None, "consecutive_errors": 0,
        "prompt_reservation": "twice serialized UTF-8 bytes plus 2048 tokens",
    }
    if stats["budget"] != budget or stats["model"] != MODEL:
        raise ValueError("DeepSeek bridge usage differs from the frozen configuration")
    app = FastAPI()

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": MODEL, "object": "model"}]}

    @app.post("/tokenize")
    async def tokenize(request: Request):
        try:
            return {"count": prompt_reservation(await request.json()), "max_model_len": context,
                    "count_method": "conservative-text-reservation"}
        except (TypeError, ValueError, AttributeError) as error:
            raise HTTPException(400, str(error)) from error

    def settle(request_id, usage, error_signature=None):
        allocated = stats["pending"].pop(request_id)
        accounting = ledger.settle(request_id, usage)
        if accounting["usage_available"]:
            prompt, completion = usage["prompt_tokens"], usage["completion_tokens"]
            stats["reported_prompt_tokens"] += prompt
            stats["reported_completion_tokens"] += completion
            stats["accounted_tokens"] += prompt + completion
            if prompt + completion > allocated:
                stats["reservation_exceeded"] = True
        else:
            stats["missing_usage"] += 1
            stats["accounted_tokens"] += allocated
        if error_signature:
            stats["consecutive_errors"] = (stats["consecutive_errors"] + 1
                                           if stats["error_signature"] == error_signature else 1)
        else:
            stats["consecutive_errors"] = 0
        stats["error_signature"] = error_signature
        write_json(meter, stats)

    @app.post("/v1/chat/completions")
    async def completion(request: Request):
        body = await request.json()
        try:
            reserved_input = prompt_reservation(body)
            max_tokens = int(body.get("max_tokens", max_output))
            if not 0 < max_tokens <= (writer_output or max_output) or reserved_input + max_tokens > context:
                raise ValueError("Request exceeds the bounded text context or output allowance")
            requested_thinking = body.get("thinking", {"type": "disabled"})
            if requested_thinking not in ({"type": "enabled"}, {"type": "disabled"}):
                raise ValueError("Unsupported thinking setting")
            if (allow_thinking and requested_thinking == {"type": "enabled"}
                    and request.headers.get("x-task-author") != "1"):
                raise ValueError("Thinking requests require the author request header")
            effort = body.get("reasoning_effort") if requested_thinking == {"type": "enabled"} else None
            if effort is not None and effort not in {"low", "high", "max"}:
                raise ValueError("Unsupported author reasoning effort")
        except (TypeError, ValueError, AttributeError) as error:
            raise HTTPException(400, str(error)) from error
        reserved = reserved_input + max_tokens
        if (stats.get("reservation_exceeded") or stats["consecutive_errors"] >= 2
                or stats["requests"] >= budget["max_requests"]
                or stats["accounted_tokens"] + sum(stats["pending"].values()) + reserved > budget["max_tokens"]):
            raise HTTPException(429, "DeepSeek single-task budget or circuit breaker stopped this request")
        request_id = uuid4().hex
        try:
            ledger.reserve(request_id, max_tokens)
        except BudgetExceeded as error:
            raise HTTPException(429, "DeepSeek single-task cost budget reached") from error
        stats["requests"] += 1
        stats["pending"][request_id] = reserved
        write_json(meter, stats)
        payload = {name: body[name] for name in ("messages", "tools", "tool_choice", "temperature",
                                                 "response_format", "stop") if body.get(name) is not None}
        streaming = body.get("stream") is True
        thinking = (requested_thinking if allow_thinking else {"type": "disabled"})
        payload.update(model=MODEL, thinking=thinking, max_tokens=max_tokens, stream=streaming)
        if allow_thinking and thinking == {"type": "enabled"} and effort is not None:
            payload["reasoning_effort"] = effort
        if streaming:
            payload["stream_options"] = {"include_usage": True}
        request_deadline = writer_deadline if max_tokens > max_output else deadline
        client = httpx.AsyncClient(timeout=httpx.Timeout(request_deadline, connect=12), trust_env=False)
        expires = asyncio.get_running_loop().time() + request_deadline
        try:
            async with asyncio.timeout_at(expires):
                upstream = await client.send(client.build_request("POST", UPSTREAM, json=payload,
                    headers={"Authorization": "Bearer " + key}), stream=True)
                if upstream.status_code != 200:
                    settle(request_id, None, f"upstream_http_{upstream.status_code}")
                    await client.aclose()
                    raise HTTPException(upstream.status_code, f"DeepSeek returned HTTP {upstream.status_code}")
                if not streaming:
                    data = await upstream.aread()
                    settle(request_id, json.loads(data).get("usage"))
                    await client.aclose()
                    return Response(data, media_type="application/json")
        except (TimeoutError, httpx.HTTPError, ValueError) as error:
            settle(request_id, None, type(error).__name__)
            await client.aclose()
            raise HTTPException(502, f"DeepSeek transport error: {type(error).__name__}") from error
        except asyncio.CancelledError:
            settle(request_id, None, "cancelled")
            await client.aclose()
            raise

        async def events():
            usage = None
            finished = False
            try:
                async with asyncio.timeout_at(expires):
                    async for line in upstream.aiter_lines():
                        if line.startswith("data:"):
                            data = line[5:].strip()
                            if data == "[DONE]":
                                finished = True
                            elif data:
                                usage = json.loads(data).get("usage") or usage
                        yield (line + "\n").encode()
            finally:
                settle(request_id, usage, None if finished else "incomplete_stream")
                await client.aclose()

        return StreamingResponse(events(), media_type="text/event-stream")

    return app
