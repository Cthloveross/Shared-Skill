"""Check completion from tool evidence without seeing assistant completion claims.

Sanitization removes every non-tool message body and the declared terminal state.
This remains a model judgement over simulated data, not deterministic execution.
"""
from __future__ import annotations

import copy

from experiments.RL.legacy.synthetic_schema import (
    _error, _keys, _leaf_pointers, _object, _pointer, _public, _text, validate_trajectory,
)


def request(payload):
    """Build a new session input; never expose the original claimed terminal state."""
    _error(not isinstance(payload, dict) or payload.get("mode") != "base"
           or payload.get("origin_kind") != "fully_synthetic" or payload.get("executed") is not False,
           "Completion-state check requires a synthetic, unexecuted BASE payload")
    validate_trajectory(payload["task"], payload["trajectory"])
    records = copy.deepcopy(payload["trajectory"]["records"])
    for row in records:
        if row["message"]["role"] != "tool":
            row["message"]["content"] = ""
    return {"mode": "completion_state", "task": copy.deepcopy(payload["task"]),
            "trajectory": {"records": records}}


def _locations(sanitized):
    pointers = [pointer for pointer in _leaf_pointers({"task": sanitized["task"]})]
    for position, row in enumerate(sanitized["trajectory"]["records"]):
        message = row["message"]
        root = f"/trajectory/records/{position}/message"
        if message["role"] == "tool":
            pointers.append(root + "/content")
        for index in range(len(message.get("tool_calls", []))):
            pointers.append(f"{root}/tool_calls/{index}/function/arguments")
    return sorted(pointers)


def schema(payload):
    sanitized = request(payload)
    count = len(sanitized["task"]["completion_conditions"])
    pointer = {"type": "string", "enum": _locations(sanitized)}
    branches = []
    for states, minimum in ((["yes", "no"], 1), (["unknown"], 0)):
        branches.append(_object({
            "condition_index": {"type": "integer", "enum": list(range(count))},
            "reason": {"type": "string", "minLength": 1},
            "evidence": {"type": "array", "minItems": minimum,
                         "items": _object({"pointer": copy.deepcopy(pointer)})},
            "satisfied": {"type": "string", "enum": states},
        }))
    return _object({"condition_states": {"type": "array", "minItems": count, "maxItems": count,
                                         "items": {"anyOf": branches}}})


def validate(raw, original_payload):
    """Bind the independent verdict to sanitized data and aggregate without rewriting it."""
    sanitized = request(original_payload)
    _keys(raw, ("condition_states",), label="completion-state verdict")
    _public(raw)
    states = raw["condition_states"]
    count = len(sanitized["task"]["completion_conditions"])
    _error(not isinstance(states, list) or len(states) != count,
           "condition_states must cover every completion condition exactly once")
    allowed, seen, decisions = set(_locations(sanitized)), set(), []
    for item in states:
        _keys(item, ("condition_index", "reason", "satisfied", "evidence"), label="completion state")
        index = item["condition_index"]
        _error(type(index) is not int or index not in range(count) or index in seen,
               "condition_states has a duplicate or invalid condition_index")
        seen.add(index)
        _text(item["reason"], "completion-state reason")
        decision = item["satisfied"]
        _error(decision not in ("yes", "no", "unknown"), "Invalid condition-state satisfied value")
        evidence = item["evidence"]
        _error(not isinstance(evidence, list) or decision != "unknown" and not evidence,
               "A decisive completion-state judgement requires evidence")
        for entry in evidence:
            _keys(entry, ("pointer",), label="completion-state evidence")
            _pointer(sanitized, entry["pointer"])
            _error(entry["pointer"] not in allowed,
                   "Completion-state evidence must be a task leaf, tool result, or call arguments")
        decisions.append(decision)
    if original_payload["trajectory"]["terminal_state"] == "completed" and "no" in decisions:
        return "rejected"
    return "unknown" if "unknown" in decisions else "approved"
