"""Shared repository paths, result storage and runtime settings for RL experiments."""

from __future__ import annotations

import json
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parents[1]
ROOT = DIRECTORY.parents[1]


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temporary.replace(path)


def runtime(config, service):
    return {
        **config["runtime"],
        "experiment_root": str(ROOT),
        "runtime_dir": str(ROOT / "runtime/rl-real-execution"),
        "shared_runtime_dir": str(ROOT / "runtime/wildclawbench"),
        "model_id": service.model_id,
        "llm_model": service.model_id,
        "model_revision": service.revision,
        "model_base_url": service.base_url,
        "context_length": 32768,
        "model_context_window": 32768,
        "required_interfaces": ["text", "tools"],
        "max_tokens": 4096,
        "llm_max_tokens": 4096,
        "temperature": 0,
        "llm_temperature": 0,
        "top_p": 0.95,
        "top_k": 20,
        "min_p": 0,
        "presence_penalty": 0,
        "repetition_penalty": 1,
        "seed": 42,
        "enable_thinking": False,
        "reasoning_effort": "medium",
        "agent_timeout_seconds": 180,
        "command_timeout_seconds": 240,
        "gateway_request_timeout_seconds": 180,
        "native_llm_request_timeout_seconds": 180,
    }


def _usage(evidence):
    from .models import summarize_model_usage

    totals = summarize_model_usage(evidence)
    for path in evidence.glob("**/usage.json"):
        if "logs" in path.relative_to(evidence).parts:
            continue
        record = json.loads(path.read_text())
        for key in totals:
            totals[key] += record.get(key, 0)
    return totals
