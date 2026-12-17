"""Generate a separate Gemma S0 from the approved 2026-11-18 author requests."""
from __future__ import annotations

import copy
import fcntl
import json
import os
import re
import shutil
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from scripts.wildclawbench.alignment_catalog import _skill, inspect_bank
from scripts.wildclawbench.protocol import REPOSITORY, write_json
from scripts.wildclawbench.skill_mapping import _attempt

MODEL = "Gemma-4-31B-it"
MODEL_REVISION = "842da3794eaa0b77d5f08bae87a17459d91ff475"
ORIGINAL = REPOSITORY / "evidence/datasets/wildclawbench/skills-s0-qwen38-low-20261118/generation.json"
EVIDENCE = REPOSITORY / "evidence/datasets/wildclawbench/skills-s0-gemma4-20261121"
BANK = REPOSITORY / "datasets/wildclawbench/skills/S0-gemma4"
OUTPUT_FORMAT = (
    "Final model message, with any outer Markdown fence and surrounding whitespace removed and one trailing newline. "
    "A leading standalone YAML code fence is converted to YAML frontmatter by replacing only its fence delimiters "
    "with ---, preserving the metadata text and following body. No other body or frontmatter edits."
)


def prepare(evidence: Path = EVIDENCE, bank: Path = BANK) -> dict:
    """Copy the six approved requests and source inputs without making API calls."""
    evidence, bank = Path(evidence).resolve(), Path(bank).resolve()
    original = json.loads(ORIGINAL.read_text())
    template = (REPOSITORY / original["prompt_file"]).read_text()
    if template != original["prompt_template"] or len(original["calls"]) != 6:
        raise ValueError("The approved six-skill source or prompt has changed")
    if bank == (REPOSITORY / original["bank"]).resolve():
        raise ValueError("Gemma must not overwrite the existing Qwen S0")
    manifest = evidence / "generation.json"
    if bank.exists() and not manifest.exists():
        raise ValueError("Refusing to replace an existing unrelated skill bank")
    calls = []
    for old in original["calls"]:
        name = old["skill"]
        data = (REPOSITORY / old["input_file"]).read_bytes()
        expected_system = template.replace("{{SKILL_INPUT_JSON}}", data.decode())
        request = copy.deepcopy(old["request"])
        if (request["messages"][0] != {"role": "system", "content": expected_system}
                or len(request["messages"]) != 2 or request["messages"][1]["role"] != "user"):
            raise ValueError(f"Historical request does not match the approved source: {name}")
        request["model"] = MODEL
        request.pop("reasoning_effort")
        request["chat_template_kwargs"].pop("reasoning_effort")
        folder = evidence / "logs/calls" / name
        request_path, input_path = folder / "request.json", evidence / "inputs" / (name + ".json")
        for path, raw in ((request_path, (json.dumps(request, ensure_ascii=False, indent=2) + "\n").encode()),
                          (input_path, data), (evidence / "generation-system-skill.md", template.encode())):
            if path.exists():
                if path.read_bytes() != raw:
                    raise ValueError(f"Saved authoring input changed: {path}")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
        calls.append({"skill": name, "source_attempt": old["attempt"], "input_file": str(input_path),
                      "request_file": str(request_path), "response_file": str(folder / "response.json")})
    settings = {"model": MODEL, "model_revision": MODEL_REVISION, "source_generation": str(ORIGINAL),
                "prompt_file": str(evidence / "generation-system-skill.md"), "bank": str(bank),
                "thinking": {"enabled": True, "reasoning_effort": None},
                "sampling": "Original selected requests; only model and unsupported reasoning-effort fields differ.",
                "output_format": OUTPUT_FORMAT, "request_timeout_seconds": 600,
                "max_requests": 6, "max_completion_tokens": 49152}
    if manifest.exists():
        saved = json.loads(manifest.read_text())
        if (any(saved[key] != value for key, value in settings.items())
                or any(saved["calls"][i][key] != value for i, call in enumerate(calls)
                       for key, value in call.items())):
            raise ValueError("Saved Gemma authoring configuration changed")
        return saved
    state = {**settings, "status": "prepared", "calls": calls, "requests": 0, "selected_skills": 0}
    write_json(manifest, state)
    return state


def _decode(response: dict, name: str) -> tuple[str, str]:
    if response.get("model") != MODEL:
        raise ValueError("Author response came from a different model")
    choice = response["choices"][0]
    content = choice["message"]["content"]
    if choice.get("finish_reason") != "stop" or not isinstance(content, str):
        raise ValueError("Author response did not finish with complete text")
    text = content.strip()
    normalization = "outer-whitespace-v1"
    fence = re.fullmatch(r"```(?:markdown|md)?[ \t]*\n(.*)\n```", text, re.S)
    if fence:
        text = fence[1].strip()
        normalization = "outer-markdown-fence-v1"
    yaml_header = re.match(r"```(?:yaml|yml)[ \t]*\n(.*?)\n```(?=\n|$)", text, re.S)
    if yaml_header:
        text = "---\n" + yaml_header[1] + "\n---" + text[yaml_header.end():]
        normalization = "leading-yaml-fence-to-frontmatter-v1"
    text += "\n"
    metadata = _skill(name, text.encode(), {"SKILL.md": text.encode()})
    if metadata["name_mismatch"] or metadata["disabled"]:
        raise ValueError("Generated skill does not expose its assigned name")
    return text, normalization


def run(base_url: str, evidence: Path = EVIDENCE, bank: Path = BANK, *, client=None) -> dict:
    """Make at most one request per skill; stop on failure and retain every response."""
    endpoint = urlsplit(base_url)
    if endpoint.scheme != "http" or endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Gemma S0 authoring requires the local model service")
    evidence, bank = Path(evidence).resolve(), Path(bank).resolve()
    state = prepare(evidence, bank)
    with (evidence / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if state["status"] == "failed":
            return state
        if state["status"] == "completed":
            inspect_bank(bank)
            for call in state["calls"]:
                relative = Path(call["skill"]) / "SKILL.md"
                if (bank / relative).read_bytes() != (evidence / "bank" / relative).read_bytes():
                    raise ValueError("Published Gemma S0 differs from its retained outputs")
            return state
        own_client = client is None
        client = client or httpx.Client(trust_env=False, headers={
            "Authorization": "Bearer " + os.getenv("SHAREDSKILL_AUTHORING_API_KEY", "local-e2e-only")})
        started = time.monotonic()
        state["status"] = "running"
        try:
            for call in state["calls"]:
                request_path = Path(call["request_file"])
                response, error, _ = _attempt(client, request_path.parent, json.loads(request_path.read_text()),
                    base_url.rstrip("/") + "/chat/completions", state["request_timeout_seconds"])
                state["requests"] = sum((Path(row["request_file"]).parent / "state.json").exists()
                                        for row in state["calls"])
                if error:
                    call.update(status="failed", error=error)
                    state["status"] = "failed"
                    break
                call["usage"] = response.get("usage")
                try:
                    text, normalization = _decode(response, call["skill"])
                except (ValueError, KeyError, IndexError, TypeError) as failure:
                    call.update(status="failed", error=str(failure))
                    state["status"] = "failed"
                    break
                destination = evidence / "bank" / call["skill"] / "SKILL.md"
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(text)
                call.pop("error", None)
                call.update(status="completed", published_file=str(bank / call["skill"] / "SKILL.md"),
                            format_normalization=normalization)
                state["selected_skills"] = sum(row.get("status") == "completed" for row in state["calls"])
                write_json(evidence / "generation.json", state)
            if state["status"] != "failed":
                inspect_bank(evidence / "bank")
                if bank.exists():
                    raise ValueError("Refusing to overwrite an existing Gemma S0 bank")
                bank.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(evidence / "bank", bank)
                state["status"] = "completed"
        finally:
            if own_client:
                client.close()
            state["generation_seconds"] = round(state.get("generation_seconds", 0) + time.monotonic() - started, 3)
            state["usage"] = {key: sum((call.get("usage") or {}).get(key, 0) for call in state["calls"])
                              for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
            write_json(evidence / "generation.json", state)
    return state
