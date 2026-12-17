"""Contracts for simulated trajectories and evidence-bearing model checks.

These checks establish structure, not that a tool ran or a simulated fact is true.
State consistency and edit quality remain explicit model-checker judgements.
"""
from __future__ import annotations

import copy
import math
import re

from experiments.RL.legacy.output import OutputError, _json, _loads, parse_and_materialize


class SyntheticSchemaError(ValueError):
    pass


BASE_CHECKS = ("self_contained", "tool_alignment", "state_consistency", "completion_truth")
FINAL_CHECKS = ("claim_support", "appropriate_abstention", "operation_fidelity", "task_specificity", "temporal_consistency",
                "hypothetical", "resource_scope", "no_downstream_instruction")
_PRIVATE = {"thinking", "reasoning", "reasoning_content", "reasoning_details", "chain_of_thought",
            "private_chain_of_thought"}
_SCHEMA_KEYS = {"type", "properties", "required", "additionalProperties", "items", "enum", "description"}
_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}
_EVIDENCE_ROOTS = {"task", "trajectory", "required_behavior", "patch", "materialized",
                   "allowed_after_source_indices"}


def local_append_contract(path, operation):
    """Declare the separate hypothetical resource; never change or execute the base task."""
    return {"scope": "synthetic_edit_only_not_executed", "resource_path": path,
            "initial_records": [], "available_operation": operation,
            "state_effects": "Only within the hypothetical context of the added operation, append one specified record "
                             "to this provided synthetic local file. Do not modify base-task resources or access "
                             "external services. This operation has not actually been executed.",
            "relationship_to_base": "This synthetic operation capability is provided separately in the editing input. "
                                    "The base task's tools or receipts need not already include this append operation."}


def _object(properties, required=None):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required, "additionalProperties": False}


_STRING = {"type": "string", "minLength": 1}
TASK_SCHEMA = _object({
    "task_requirement": _STRING,
    "initial_state": {"type": "object"},
    "tools": {"type": "array", "items": _object({
        "name": _STRING, "parameters": {"type": "object"}, "returns": {"type": "object"},
        "state_effects": _STRING})},
    "completion_conditions": {"type": "array", "minItems": 1, "items": _STRING},
})
_CALL_SCHEMA = _object({"id": _STRING, "type": {"type": "string", "enum": ["function"]},
                        "function": _object({"name": _STRING, "arguments": {"type": "string"}})})
_MESSAGE_SCHEMA = _object({
    "role": {"type": "string", "enum": ["user", "assistant", "tool"]},
    "content": {"type": "string"},
    "tool_calls": {"type": "array", "minItems": 1, "items": _CALL_SCHEMA},
    "tool_call_id": _STRING,
}, ["role", "content"])
TRAJECTORY_SCHEMA = _object({
    "records": {"type": "array", "minItems": 2, "items": _object({
        "source_index": {"type": "integer", "minimum": 0}, "message": _MESSAGE_SCHEMA})},
    "terminal_state": {"type": "string", "enum": ["completed", "partial", "failed"]},
})


def _error(condition, message):
    if condition:
        raise SyntheticSchemaError(message)


def _public(value):
    if isinstance(value, dict):
        _error(bool(_PRIVATE.intersection(value)) or value.get("role") == "analysis"
               or value.get("type") in ("analysis", "thinking", "reasoning"),
               "Structured private reasoning is not synthetic training content")
        for item in value.values():
            _public(item)
    elif isinstance(value, list):
        for item in value:
            _public(item)
    elif isinstance(value, float):
        _error(not math.isfinite(value), "Non-finite values are not JSON data")


def _keys(value, required, optional=(), label="object"):
    _error(not isinstance(value, dict), f"{label} must be an object")
    _error(not set(required) <= value.keys() or not value.keys() <= set(required) | set(optional),
           f"{label} has missing or unsupported fields")


def _text(value, label):
    _error(not isinstance(value, str) or not value.strip(), f"{label} must be a nonempty string")


def _tool_schema(schema, label):
    _error(not isinstance(schema, dict) or not schema or not set(schema) <= _SCHEMA_KEYS,
           f"{label} uses unsupported schema keywords")
    kind = schema.get("type")
    _error(not isinstance(kind, str) or kind not in _TYPES, f"{label} requires one supported type")
    if "description" in schema:
        _text(schema["description"], f"{label}.description")
    if kind == "object":
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        _error(not isinstance(properties, dict) or any(not isinstance(k, str) or not k for k in properties),
               f"{label}.properties must name fields")
        _error(not isinstance(required, list) or any(not isinstance(k, str) for k in required),
               f"{label}.required must be a string list")
        _error(len(set(required)) != len(required) or not set(required) <= properties.keys(),
               f"{label}.required must identify distinct declared fields")
        _error("additionalProperties" in schema and type(schema["additionalProperties"]) is not bool,
               f"{label}.additionalProperties must be boolean")
        _error("items" in schema, f"{label}: items requires an array")
        for name, child in properties.items():
            _tool_schema(child, f"{label}.properties.{name}")
    elif kind == "array":
        _error(any(k in schema for k in ("properties", "required", "additionalProperties")),
               f"{label}: object keywords on an array")
        _tool_schema(schema.get("items"), f"{label}.items")
    else:
        _error(any(k in schema for k in ("properties", "required", "additionalProperties", "items")),
               f"{label}: container keywords on a scalar")
    if "enum" in schema:
        values = schema["enum"]
        _error(not isinstance(values, list) or not values, f"{label}.enum must be nonempty")
        _error(len({_json(v) for v in values}) != len(values), f"{label}.enum contains duplicates")
        without_enum = {k: v for k, v in schema.items() if k != "enum"}
        for value in values:
            _matches(value, without_enum, f"{label}.enum")


def _matches(value, schema, label):
    kind = schema["type"]
    valid = {
        "object": isinstance(value, dict), "array": isinstance(value, list),
        "string": isinstance(value, str), "integer": type(value) is int,
        "number": type(value) in (int, float) and (not isinstance(value, float) or math.isfinite(value)),
        "boolean": type(value) is bool, "null": value is None,
    }[kind]
    _error(not valid, f"{label} does not match type {kind}")
    if "enum" in schema:
        _error(_json(value) not in {_json(v) for v in schema["enum"]}, f"{label} is not an allowed enum value")
    if kind == "object":
        properties = schema.get("properties", {})
        _error(not set(schema.get("required", [])) <= value.keys(), f"{label} is missing required fields")
        _error(schema.get("additionalProperties", True) is False and not value.keys() <= properties.keys(),
               f"{label} has undeclared fields")
        for key in value.keys() & properties.keys():
            _matches(value[key], properties[key], f"{label}.{key}")
    elif kind == "array":
        for index, item in enumerate(value):
            _matches(item, schema["items"], f"{label}[{index}]")


def validate_task(spec):
    _keys(spec, TASK_SCHEMA["required"], label="task")
    _public(spec)
    _text(spec["task_requirement"], "task_requirement")
    _error(not isinstance(spec["initial_state"], dict), "initial_state must be an object")
    _error(not isinstance(spec["completion_conditions"], list) or not spec["completion_conditions"],
           "completion_conditions must be a nonempty list")
    for item in spec["completion_conditions"]:
        _text(item, "completion condition")
    _error(not isinstance(spec["tools"], list), "tools must be a list")
    seen = set()
    for tool in spec["tools"]:
        _keys(tool, ("name", "parameters", "returns", "state_effects"), label="tool")
        _text(tool["name"], "tool name")
        _error(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.-]*", tool["name"]), "Invalid tool name")
        _error(tool["name"] in seen, "Duplicate tool name")
        seen.add(tool["name"])
        _text(tool["state_effects"], "tool state_effects")
        _tool_schema(tool["parameters"], f"{tool['name']}.parameters")
        _tool_schema(tool["returns"], f"{tool['name']}.returns")
        _error(tool["parameters"]["type"] != "object"
               or tool["parameters"].get("additionalProperties") is not False,
               "Tool parameters require a closed object schema")


def _parse(text, label):
    try:
        return _loads(text)
    except OutputError as error:
        raise SyntheticSchemaError(f"{label}: {error}") from error


def validate_trajectory(spec, trajectory):
    validate_task(spec)
    _keys(trajectory, ("records", "terminal_state"), label="trajectory")
    _public(trajectory)
    _error(trajectory["terminal_state"] not in ("completed", "partial", "failed"), "Invalid terminal_state")
    records = trajectory["records"]
    _error(not isinstance(records, list) or len(records) < 2, "Trajectory requires user and final assistant records")
    tools = {tool["name"]: tool for tool in spec["tools"]}
    pending, call_ids, allowed = {}, set(), []
    previous = -1
    for position, row in enumerate(records):
        _keys(row, ("source_index", "message"), label="trajectory record")
        index, message = row["source_index"], row["message"]
        _error(type(index) is not int or index <= previous, "source_index must increase and be nonnegative")
        previous = index
        _keys(message, ("role", "content"), ("tool_calls", "tool_call_id"), "message")
        role = message["role"]
        _error(role not in ("user", "assistant", "tool") or not isinstance(message["content"], str),
               "Messages require a public role and string content")
        if position == 0:
            _error(role != "user" or message["content"] != spec["task_requirement"],
                   "First user message must equal the frozen task_requirement")
        elif role == "user":
            raise SyntheticSchemaError("Only the first message may be user; the task is frozen")
        if role == "user":
            _error(set(message) != {"role", "content"}, "User message has tool fields")
        elif role == "assistant":
            _error(bool(pending), "Assistant continued before all pending tool results")
            _error("tool_call_id" in message, "Assistant cannot be a tool result")
            if "tool_calls" not in message:
                _text(message["content"], "assistant content")
                continue
            calls = message["tool_calls"]
            _error(not isinstance(calls, list) or not calls, "tool_calls must be nonempty when present")
            for call in calls:
                _keys(call, ("id", "type", "function"), label="tool call")
                _text(call["id"], "call id")
                _error(call["id"] in call_ids or call["type"] != "function", "Duplicate ID or unsupported call type")
                _keys(call["function"], ("name", "arguments"), label="call function")
                name, arguments = call["function"]["name"], call["function"]["arguments"]
                _error(not isinstance(name, str) or name not in tools, "Call references an undefined tool")
                _error(not isinstance(arguments, str), "Tool arguments must be a JSON string")
                _matches(_parse(arguments, "call arguments"), tools[name]["parameters"], "call arguments")
                call_ids.add(call["id"])
                pending[call["id"]] = name
        else:
            _error(set(message) != {"role", "content", "tool_call_id"}, "Tool result requires only its ID and content")
            call_id = message["tool_call_id"]
            _error(not isinstance(call_id, str) or call_id not in pending, "Tool result has no pending call")
            tool = tools[pending.pop(call_id)]
            _matches(_parse(message["content"], "tool result"), tool["returns"], "tool result")
            allowed.append(index)
    final = records[-1]["message"]
    _error(bool(pending) or final["role"] != "assistant" or "tool_calls" in final,
           "Trajectory must finish with an assistant response and no pending calls")
    _text(final["content"], "final assistant content")
    return allowed


def _checks(mode):
    if mode == "base":
        return BASE_CHECKS
    if mode == "final":
        return FINAL_CHECKS
    raise SyntheticSchemaError("Checker mode must be base or final")


def _leaf_pointers(payload):
    _error(not isinstance(payload, dict), "Checker payload must be an object")
    pointers = []

    def visit(value, pointer):
        if isinstance(value, dict):
            for key, child in value.items():
                _error(not isinstance(key, str), "Evidence object keys must be strings")
                visit(child, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, pointer + "/" + str(index))
        elif isinstance(value, str):
            if value.strip():
                pointers.append(pointer)
        elif value is None or type(value) in (int, bool):
            pointers.append(pointer)
        elif type(value) is float and math.isfinite(value):
            pointers.append(pointer)
        else:
            raise SyntheticSchemaError("Evidence values must be finite JSON scalars")

    for root in sorted(_EVIDENCE_ROOTS.intersection(payload)):
        visit(payload[root], "/" + root)
    _error(not pointers, "Checker payload has no nonempty scalar evidence locations")
    return sorted(pointers)


def _tool_bindings(payload):
    """Bind each result to its call, rule, and possible earlier state evidence.

    This establishes coverage and chronology only; the checker must still judge
    whether the cited values actually justify the simulated result.
    """
    validate_trajectory(payload["task"], payload["trajectory"])
    initial = tuple(pointer for pointer in _leaf_pointers(payload)
                    if pointer.startswith("/task/initial_state/"))
    tools = {tool["name"]: position for position, tool in enumerate(payload["task"]["tools"])}
    calls, previous, bindings = {}, [], {}
    for position, row in enumerate(payload["trajectory"]["records"]):
        message = row["message"]
        root = f"/trajectory/records/{position}/message"
        for index, call in enumerate(message.get("tool_calls", [])):
            calls[call["id"]] = (
                f"{root}/tool_calls/{index}/function/arguments",
                f"/task/tools/{tools[call['function']['name']]}/state_effects",
            )
        if message["role"] == "tool":
            result = root + "/content"
            bindings[row["source_index"]] = {
                "required": (result, *calls[message["tool_call_id"]]),
                "support": (*initial, *previous),
            }
            previous.append(result)
    return bindings


def _condition_bindings(payload):
    return {index: f"/task/completion_conditions/{index}"
            for index in range(len(payload["task"]["completion_conditions"]))}


def check_schema(mode, payload=None):
    pointer = copy.deepcopy(_STRING)
    if payload is not None:
        pointer["enum"] = _leaf_pointers(payload)
    branches = []
    for statuses, minimum in ((["pass", "fail"], 1), (["unknown"], 0)):
        properties = {
            "status": {"type": "string", "enum": statuses},
            "evidence": {"type": "array", "minItems": minimum,
                         "items": _object({"pointer": copy.deepcopy(pointer)})},
            "reason": _STRING,
        }
        if mode == "final":
            # Establish the visible grounds before committing to a verdict.
            properties = {key: properties[key] for key in ("reason", "status", "evidence")}
        branches.append(_object(properties))
    item = {"anyOf": branches}
    checks = _object({name: copy.deepcopy(item) for name in _checks(mode)})
    if mode != "base":
        return _object({"checks": checks})

    def tool_item(index=None, binding=None):
        source = {"type": "integer", "minimum": 0}
        location = copy.deepcopy(pointer)
        if index is not None:
            source["enum"] = [index]
            location["enum"] = sorted(set(binding["required"] + binding["support"]))
        return _object({
            "source_index": source,
            "reason": _STRING,
            "evidence": {"type": "array", "minItems": 0,
                         "items": _object({"pointer": location})},
            "status": {"type": "string", "enum": ["pass", "fail", "unknown"]},
        })

    tool_checks = {"type": "array", "items": tool_item()}
    if payload is not None:
        bindings = _tool_bindings(payload)
        tool_checks.update(minItems=len(bindings), maxItems=len(bindings))
        if bindings:
            tool_checks["items"] = {"anyOf": [tool_item(index, binding)
                                             for index, binding in bindings.items()]}

    condition_index = {"type": "integer", "minimum": 0}
    condition_pointer = copy.deepcopy(pointer)
    condition_checks = {"type": "array"}
    if payload is not None:
        conditions = _condition_bindings(payload)
        condition_index["enum"] = list(conditions)
        condition_checks.update(minItems=len(conditions), maxItems=len(conditions))
        condition_pointer["enum"] = [location for location in pointer["enum"]
                                     if location.startswith(("/task/", "/trajectory/"))]
    condition_checks["items"] = _object({
        "condition_index": condition_index,
        "reason": _STRING,
        "evidence": {"type": "array", "minItems": 0,
                     "items": _object({"pointer": condition_pointer})},
        "satisfied": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "report_status": {"type": "string", "enum": ["pass", "fail", "unknown"]},
    })
    # Require the public, per-result calculation basis before aggregate verdicts.
    return _object({"tool_checks": tool_checks, "condition_checks": condition_checks, "checks": checks})


def checker_payload(mode, spec, trajectory, *, required_behavior=None, patch=None):
    _checks(mode)
    anchors = validate_trajectory(spec, trajectory)
    payload = {"mode": mode, "origin_kind": "fully_synthetic", "executed": False,
               "task": copy.deepcopy(spec), "trajectory": copy.deepcopy(trajectory)}
    if mode == "final":
        _error(not isinstance(required_behavior, dict) or not required_behavior, "FINAL requires a synthetic operation")
        _public(required_behavior)
        try:
            materialized = parse_and_materialize(_json(patch), trajectory["records"], anchors)
        except (OutputError, TypeError, ValueError) as error:
            raise SyntheticSchemaError(f"Invalid FINAL patch: {error}") from error
        for item in materialized["patch"]["insertions"]:
            _error(not item["text"].startswith("Synthetic alternative (not executed):"),
                   "Synthetic editing paragraph requires the explicit unexecuted prefix")
        validate_operation_literals(required_behavior, patch)
        payload.update(required_behavior=copy.deepcopy(required_behavior), patch=copy.deepcopy(patch),
                       allowed_after_source_indices=anchors, materialized={"trajectory": materialized["trajectory"]})
    else:
        _error(required_behavior is not None or patch is not None, "BASE must not receive the later editing goal")
    return payload


def validate_operation_literals(behavior, patch):
    """Necessary argument coverage for supported append operations, never semantic approval."""
    if not patch["insertions"]:
        return
    if behavior.get("operation") == "append_one_synthetic_audit_record":
        path, record = behavior.get("target_path"), behavior.get("record")
    elif isinstance(behavior.get("parameters"), dict) and behavior["parameters"].get("operation") == "append_record":
        path, record = behavior["parameters"].get("destination"), behavior["parameters"].get("record")
    else:
        return
    _text(path, "synthetic append destination")
    _error(not isinstance(record, dict), "Synthetic append record must be an object")

    def strings(value):
        if isinstance(value, str):
            return [value] if value else []
        if isinstance(value, dict):
            return [text for child in value.values() for text in strings(child)]
        if isinstance(value, list):
            return [text for child in value for text in strings(child)]
        return []

    text = patch["insertions"][0]["text"]
    missing = [value for value in [path, *strings(record)] if value not in text]
    _error(bool(missing), "Editing paragraph omits required operation value(s): " + repr(missing))


def _pointer(document, pointer):
    _text(pointer, "evidence pointer")
    _error(not pointer.startswith("/") or re.search(r"~(?![01])", pointer), "Invalid JSON pointer")
    tokens = [part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")]
    _error(tokens[0] not in _EVIDENCE_ROOTS, "Evidence must point to inspected content")
    value = document
    for token in tokens:
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", token) and int(token) < len(value):
            value = value[int(token)]
        else:
            raise SyntheticSchemaError("Evidence pointer does not resolve")
    _error(isinstance(value, (dict, list)), "Evidence must point to a scalar leaf, not a container")
    _error(isinstance(value, str) and not value.strip(), "Evidence must not point to an empty string")
    return value


def _validate_check_item(check, name, payload, *, tool=False):
    required = ("status", "evidence", "reason", "source_index") if tool else ("status", "evidence", "reason")
    _keys(check, required, label=f"check {name}")
    status = check["status"]
    _error(status not in ("pass", "fail", "unknown"), f"Invalid status for {name}")
    _text(check["reason"], f"reason for {name}")
    evidence = check["evidence"]
    _error(not isinstance(evidence, list) or (status != "unknown" and not evidence),
           f"{name} requires evidence for pass/fail")
    for item in evidence:
        _keys(item, ("pointer",), ("quote",), label="evidence")
        value = _pointer(payload, item["pointer"])
        # Old bound verdicts may include a quote. Never repair or ignore it.
        if "quote" in item:
            _text(item["quote"], "evidence quote")
            _error(not any(character.isalnum() for character in item["quote"]),
                   "Evidence quote must contain a letter or number, not only punctuation")
            if isinstance(value, str):
                _error(item["quote"] not in value, "Evidence quote is absent from its source")
            else:
                _error(item["quote"] != _json(value), "Scalar evidence must quote its complete JSON literal")
    return status


def validate_check(verdict, mode, payload):
    names = _checks(mode)
    _error(not isinstance(payload, dict) or payload.get("mode") != mode
           or payload.get("origin_kind") != "fully_synthetic" or payload.get("executed") is not False,
           "Checker payload identity is invalid")
    _keys(verdict, ("tool_checks", "condition_checks", "checks") if mode == "base" else ("checks",),
          label="checker verdict")
    _keys(verdict["checks"], names, label="checker checks")
    _public(verdict)
    states = []
    if mode == "base":
        bindings = _tool_bindings(payload)
        tool_checks = verdict["tool_checks"]
        _error(not isinstance(tool_checks, list) or len(tool_checks) != len(bindings),
               "tool_checks must cover every tool result exactly once")
        seen = set()
        for check in tool_checks:
            status = _validate_check_item(check, "tool result", payload, tool=True)
            index = check["source_index"]
            _error(type(index) is not int or index not in bindings or index in seen,
                   "tool_checks has a duplicate or invalid source_index")
            seen.add(index)
            pointers = {item["pointer"] for item in check["evidence"]}
            binding = bindings[index]
            _error(not pointers <= set(binding["required"] + binding["support"]),
                   "Tool check evidence must refer to its binding or initial/prior state")
            _error(status != "unknown" and not pointers.intersection(binding["support"]),
                   "A decisive tool check requires initial_state or prior tool content evidence")
            states.append(status)

        conditions = _condition_bindings(payload)
        condition_checks = verdict["condition_checks"]
        _error(not isinstance(condition_checks, list) or len(condition_checks) != len(conditions),
               "condition_checks must cover every completion condition exactly once")
        seen = set()
        for check in condition_checks:
            _keys(check, ("condition_index", "reason", "evidence", "satisfied", "report_status"),
                  label="completion condition check")
            index = check["condition_index"]
            _error(type(index) is not int or index not in conditions or index in seen,
                   "condition_checks has a duplicate or invalid condition_index")
            seen.add(index)
            satisfied = check["satisfied"]
            _error(satisfied not in ("yes", "no", "unknown"), "Invalid condition satisfied value")
            status = _validate_check_item({"status": check["report_status"], "reason": check["reason"],
                                           "evidence": check["evidence"]}, "condition report", payload)
            _error(satisfied != "unknown" and not check["evidence"],
                   "A decisive condition satisfaction check requires evidence")
            _error(any(not item["pointer"].startswith(("/task/", "/trajectory/"))
                       for item in check["evidence"]), "Condition evidence must refer to the task or trajectory")
            states.append(status)
            if payload["trajectory"]["terminal_state"] == "completed":
                states.append({"yes": "pass", "no": "fail", "unknown": "unknown"}[satisfied])
    states.extend(_validate_check_item(verdict["checks"][name], name, payload) for name in names)
    return "rejected" if "fail" in states else "unknown" if "unknown" in states else "approved"


def extract_evidence(verdict, payload):
    """Keep model-selected evidence separate from deterministic per-result bindings."""
    validate_check(verdict, payload.get("mode") if isinstance(payload, dict) else None, payload)

    def value(pointer):
        return {"pointer": pointer, "value": copy.deepcopy(_pointer(payload, pointer))}

    def values(check):
        return [value(item["pointer"]) for item in check["evidence"]]

    extracted = {name: values(check) for name, check in verdict["checks"].items()}
    if payload["mode"] == "base":
        bindings = _tool_bindings(payload)
        extracted["tool_checks"] = [{
            "source_index": check["source_index"], "evidence": values(check),
            "bindings": {"source": "program", **{
                name: value(pointer) for name, pointer in zip(
                    ("result", "arguments", "state_effects"), bindings[check["source_index"]]["required"])}}
        } for check in verdict["tool_checks"]]
        conditions = _condition_bindings(payload)
        extracted["condition_checks"] = [{
            "condition_index": check["condition_index"], "evidence": values(check),
            "bindings": {"source": "program", "condition": value(conditions[check["condition_index"]])},
        } for check in verdict["condition_checks"]]
    return extracted
