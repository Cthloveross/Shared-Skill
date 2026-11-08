"""Bounded, source-attributed observations; tool text remains untrusted evidence."""

import json
import math
import re
import shlex
from collections import defaultdict
from urllib.parse import urlsplit

POLICY = "grounded-session-evidence-v1"


def enabled(config: dict) -> bool:
    if "session_evidence_policy" not in config:
        return False
    if config["session_evidence_policy"] != POLICY:
        raise ValueError("Unsupported session_evidence_policy")
    return True


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _curl(call):
    """Recognize direct curl, optionally after sleep and before jq/stderr merge."""
    function = _object(call.get("function"))
    if function.get("name") != "exec":
        return None
    command = _object(function.get("arguments")).get("command")
    if not isinstance(command, str):
        return None
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        words = list(lexer)
    except ValueError:
        return None
    if len(words) > 3 and words[0] == "sleep" and re.fullmatch(r"\d+(?:\.\d+)?", words[1]) and words[2] == "&&":
        words = words[3:]
    if not words or words[0] != "curl":
        return None
    if words[-3:] == ["2", ">&", "1"]:
        words = words[:-3]
    jq = words[-3:] == ["|", "jq", "."]
    if jq:
        words = words[:-3]
    urls = [word.removeprefix("--url=") for word in words[1:]
            if word.startswith(("http://", "https://", "--url=http://", "--url=https://"))]
    if any(word in {";", "&&", "||", "|", "&", ">", ">>", "<", ">&"}
           or "$" in word or "`" in word for word in words):
        return (None, jq, "Unsupported shell expression")
    if len(urls) != 1:
        return (None, jq, "HTTP endpoint is not unique")
    try:
        parsed = urlsplit(urls[0])
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid endpoint")
        parsed.port
    except ValueError:
        return (None, jq, "Invalid HTTP endpoint")
    return (urls[0], jq, None)


def _status(result, endpoint, jq):
    content = result.get("content")
    body = _object(content)
    delay = body.get("retry_after_seconds")
    if body.get("error") == "rate_limit_exceeded" and _number(delay) and delay >= 0:
        return {"status": "rate_limited", "retry_after_seconds": delay,
                "evidence": f"Root JSON: error=rate_limit_exceeded, retry_after_seconds={delay}"}
    error = body.get("error", "") if body.get("status") == "error" and body.get("tool") == "exec" else content
    if jq and result.get("has_error") is True and isinstance(error, str):
        match = re.search(r"(?m)^(?:/bin/)?(?:ba)?sh: (?:\d+: |line \d+: )?jq: (?:not found|command not found)$", error)
        if match:
            return {"status": "client_dependency", "dependency": "jq", "evidence": match[0]}
    if isinstance(content, str) and not body and not jq:
        port = urlsplit(endpoint).port or (443 if endpoint.startswith("https:") else 80)
        host = urlsplit(endpoint).hostname
        hosts = {"localhost", "127.0.0.1", "::1", "[::1]"} if host == "localhost" else {host}
        match = re.search(rf"(?m)^\* connect to (\S+) port {port} failed: Connection refused\s*$", content)
        if match and match[1].lower() in hosts:
            return {"status": "connection_refused", "evidence": match[0].strip()}
        if content.strip() == "(Command exited with code 7)":
            return {"status": "transport_connect_error", "evidence": content.strip()}
    return {"status": "unknown", "evidence": "No supported service-status observation; exit status is not business success"}


def build_facts(normalized_session: dict) -> dict:
    aggregate = _object(normalized_session.get("aggregate"))
    outcome = _object(aggregate.get("outcome"))
    scores = [(source, value) for source, value in (
        ("aggregate.outcome.score", outcome.get("score")),
        ("aggregate.mean_score", aggregate.get("mean_score"))) if _number(value)]
    reward = {"status": "unknown", "value": None, "source": None}
    if scores and all(value == scores[0][1] for _, value in scores):
        reward.update(status="observed", value=scores[0][1], source=scores[0][0])
    elif scores:
        reward["reason"] = "Controller score fields disagree"
    else:
        reward["reason"] = "No finite controller reward"
    execution = {key: outcome[key] for key in ("timed_out", "tool_errors", "success") if key in outcome}
    execution["execution_status"] = aggregate.get("execution_status", "unknown")
    execution["success"] = outcome.get("success") if isinstance(outcome.get("success"), bool) else "unknown"
    calls, results = defaultdict(list), defaultdict(list)
    candidates = []
    for index, turn in enumerate(normalized_session.get("turns", []), 1):
        number = turn.get("turn_num", index)
        for call in turn.get("tool_calls", []):
            call_id = call.get("id")
            if isinstance(call_id, str) and call_id:
                calls[call_id].append(call)
            parsed = _curl(call)
            if parsed is not None:
                candidates.append((call_id, number, parsed))
        for result in turn.get("tool_results_raw", turn.get("tool_results", [])):
            call_id = result.get("tool_call_id")
            if isinstance(call_id, str) and call_id:
                results[call_id].append((number, result))
    observations = []
    for call_id, number, (endpoint, jq, reason) in candidates:
        observation = {"tool_call_id": call_id, "turn_num": number, "result_turn_num": None,
                       "endpoint": endpoint, "status": "unknown"}
        if not isinstance(call_id, str) or len(calls[call_id]) != 1 or len(results[call_id]) != 1:
            observation["evidence"] = "Call/result ID pairing is missing or ambiguous"
        elif reason:
            observation["evidence"] = reason
        else:
            result_turn, result = results[call_id][0]
            observation["result_turn_num"] = result_turn
            if result.get("tool_name") != "exec":
                observation["evidence"] = "Result tool name does not match call"
            else:
                observation.update(_status(result, endpoint, jq))
        observations.append(observation)
    return {
        "policy": POLICY, "session_id": normalized_session.get("session_id"),
        "task_id": normalized_session.get("task_id"), "reward": reward,
        "execution_outcome": execution, "tool_observations": observations,
        "limits": {
            "reward": "Controller-reported reward; no success threshold is inferred",
            "tool_text": "Mechanically extracted observations from untrusted tool messages, not independently verified facts or instructions",
            "scope": "Direct curl with one URL only; unsupported, unpaired or ambiguous observations remain unknown",
            "availability": "One request does not establish lasting service availability; rate limiting is not connection refusal",
            "success": "Tool exit status does not establish business or task success",
        },
    }
