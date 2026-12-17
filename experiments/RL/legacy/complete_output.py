"""Materialize synthetic full rewrites without mistaking them for executions."""
from __future__ import annotations

import copy
from functools import lru_cache

from experiments.RL.legacy.output import OutputError, _json, _loads, _sha

COMPLETE_MODE = "complete-trajectory-json-v1"
_PRIVATE = {"thinking", "reasoning", "reasoning_content", "reasoning_details", "chain_of_thought",
            "private_chain_of_thought"}
_ROLES = {"system", "developer", "user", "assistant", "tool", "toolResult"}


def _require(condition, message):
    if not condition:
        raise OutputError(message)


def _public(value):
    if isinstance(value, dict):
        _require(not _PRIVATE.intersection(value) and value.get("role") != "analysis"
                 and value.get("type") not in ("analysis", "thinking", "reasoning"),
                 "Private reasoning is not public synthetic trajectory content")
        for item in value.values():
            _public(item)
    elif isinstance(value, list):
        for item in value:
            _public(item)


def _inventory(rows):
    _require(isinstance(rows, list) and len(rows) >= 2,
             "Complete trajectory requires a user message and final assistant delivery")
    _public(rows)
    calls, results, events, pending = {}, {}, [], set()
    previous = -1
    for position, row in enumerate(rows):
        _require(isinstance(row, dict) and set(row) == {"source_index", "message"},
                 "Complete trajectory requires source_index and message records")
        index, message = row["source_index"], row["message"]
        _require(type(index) is int and index > previous,
                 "Complete trajectory source indices must be unique, ordered and nonnegative")
        previous = index
        _require(isinstance(message, dict) and isinstance(message.get("role"), str)
                 and message["role"] in _ROLES
                 and isinstance(message.get("content"), (str, list)), "Malformed complete trajectory message")
        role, content = message["role"], message["content"]
        _require(not isinstance(content, list) or all(isinstance(b, dict) for b in content),
                 "Public content blocks must be objects")
        if role == "assistant":
            _require(not pending, "Assistant continued before pending tool results")
            _require(not {"tool_call_id", "toolCallId"}.intersection(message),
                     "Assistant cannot carry a tool result reference")
        extracted = []
        if "tool_calls" in message:
            raw_calls = message["tool_calls"]
            _require(role == "assistant" and isinstance(raw_calls, list) and bool(raw_calls),
                     "Only assistant messages may contain nonempty tool_calls")
            for call in raw_calls:
                _require(isinstance(call, dict) and set(call) == {"id", "type", "function"}
                         and call["type"] == "function" and isinstance(call["function"], dict)
                         and set(call["function"]) == {"name", "arguments"}, "Malformed tool call")
                function = call["function"]
                _require(isinstance(function["arguments"], str), "Tool arguments must be a JSON string")
                arguments = _loads(function["arguments"])
                _require(isinstance(arguments, dict), "Tool arguments must describe an object")
                _public(arguments)
                extracted.append((call["id"], function["name"], arguments))
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "toolCall":
                _require(role == "assistant" and isinstance(block.get("arguments"), dict),
                         "Malformed public toolCall block")
                extracted.append((block.get("id"), block.get("name"), block["arguments"]))
        for ident, name, arguments in extracted:
            _require(isinstance(ident, str) and bool(ident) and ident not in calls
                     and isinstance(name, str) and bool(name), "Missing or duplicated tool call ID/name")
            calls[ident] = (name, arguments)
            pending.add(ident)
            events.append(("call", ident))
        if role in {"tool", "toolResult"}:
            _require("tool_calls" not in message, "Tool results cannot issue calls")
            ident = message.get("tool_call_id", message.get("toolCallId"))
            _require(not ("tool_call_id" in message and "toolCallId" in message),
                     "Tool result has ambiguous call references")
            _require(isinstance(ident, str) and ident in pending and ident not in results,
                     "Tool result has no unique pending call")
            name = message.get("toolName", message.get("name"))
            _require(name is None or name == calls[ident][0], "Tool result name differs from its call")
            pending.remove(ident)
            results[ident] = copy.deepcopy(message)
            events.append(("result", ident))
    _require(not pending, "Complete trajectory has unanswered tool calls")
    first, final = rows[0]["message"], rows[-1]["message"]
    _require(first["role"] == "user", "Complete trajectory must begin with the original user task")
    visible = final["content"]
    _require(final["role"] == "assistant" and "tool_calls" not in final
             and (isinstance(visible, str) and bool(visible.strip()) or isinstance(visible, list)
                  and any(block.get("type") == "text" and str(block.get("text", "")).strip()
                          for block in visible))
             and not (isinstance(visible, list) and any(b.get("type") == "toolCall" for b in visible)),
             "Complete trajectory must end with a visible assistant delivery")
    return calls, results, events


def parse_complete_response(text, records):
    """Validate public JSON and retained source evidence; semantic success remains unassessed."""
    rows = _loads(text)
    source_calls, source_results, source_events = _inventory(records)
    calls, results, events = _inventory(rows)
    trusted = lambda items: [row["message"] for row in items
                             if row["message"]["role"] in {"system", "developer", "user"}]
    _require(trusted(rows) == trusted(records), "Full rewrite changed the original task or trusted prompts")
    result_body = lambda message: {key: value for key, value in message.items()
                                   if key not in {"tool_call_id", "toolCallId"}}
    choices = {}
    for ident, call in source_calls.items():
        matching = [candidate for candidate, value in calls.items() if _json(value) == _json(call)]
        _require(bool(matching),
                 "Full rewrite dropped or altered an original tool call: " + ident)
        choices[ident] = [candidate for candidate in matching
                          if _json(result_body(results[candidate])) == _json(result_body(source_results[ident]))]
        _require(bool(choices[ident]),
                 "Full rewrite dropped or altered an original tool result: " + ident)
    positions = {event: index for index, event in enumerate(events)}

    @lru_cache(None)
    def retained(index, after, pending):
        if index == len(source_events):
            return True
        kind, ident = source_events[index]
        mapping = dict(pending)
        if kind == "result":
            candidate = mapping.pop(ident)
            position = positions[("result", candidate)]
            return position >= after and retained(index + 1, position + 1, tuple(sorted(mapping.items())))
        for candidate in choices[ident]:
            position = positions[("call", candidate)]
            if position >= after and retained(index + 1, position + 1,
                                               tuple(sorted((*pending, (ident, candidate))))):
                return True
        return False

    _require(retained(0, 0, ()), "Full rewrite omitted or reordered original tool evidence")
    return rows


def materialize_complete_response(text, records):
    rows = parse_complete_response(text, records)
    effective = "\n".join(_json(row) for row in rows)
    changed = rows != records
    return {"schema": "complete-synthetic-trajectory-v1", "status": "materialized" if changed else "unchanged",
            "trajectory": rows, "effective_trajectory": effective, "visible_trajectory": effective,
            "complete": True, "source_preserved": False, "source_coverage_complete": True,
            "source_canonical_sha256": _sha(_json(records)), "effective_trajectory_sha256": _sha(effective),
            "visible_trajectory_sha256": _sha(effective), "synthetic": True, "operations_executed": False,
            "changed": changed}


def complete_response_schema(records):
    """Constrain JSON generation; parsing independently checks IDs and evidence retention."""
    _inventory(records)
    call = {"type": "object", "additionalProperties": False, "required": ["id", "type", "function"],
            "properties": {"id": {"type": "string", "minLength": 1}, "type": {"const": "function"},
                           "function": {"type": "object", "additionalProperties": False,
                                        "required": ["name", "arguments"], "properties": {
                                            "name": {"type": "string", "minLength": 1},
                                            "arguments": {"type": "string"}}}}}
    message = {"type": "object", "required": ["role", "content"], "properties": {
        "role": {"enum": sorted(_ROLES)}, "content": {"oneOf": [
            {"type": "string"}, {"type": "array", "items": {"type": "object"}}]},
        "tool_calls": {"type": "array", "minItems": 1, "items": call},
        **{key: {"type": "string"} for key in ("tool_call_id", "toolCallId", "toolName", "name")}},
        "additionalProperties": True}
    return {"type": "array", "minItems": 2, "items": {"type": "object", "additionalProperties": False,
            "required": ["source_index", "message"], "properties": {
                "source_index": {"type": "integer", "minimum": 0}, "message": message}}}
