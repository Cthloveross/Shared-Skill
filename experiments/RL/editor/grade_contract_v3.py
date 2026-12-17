"""Validate structured grading written with a new task.

This checks runtime compatibility and requirement coverage. It cannot prove
that an authored expected answer correctly implements natural-language rules.
"""

from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

from .social_service_v2 import ENDPOINTS

KINDS = ("files", "python_behavior", "calls", "effects", "absent_effects")
EFFECTS = {
    "gmail": {"drafts", "sent_messages"},
    "slack": {"drafts", "sent_messages"},
    "calendar": {"created_events"},
    "contacts": set(),
}
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,47}\Z")
FUNCTION = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _object(value: object, required: set[str], optional: set[str], label: str) -> dict:
    if not isinstance(value, dict) or not required <= set(value) or set(value) - required - optional:
        raise ValueError(f"{label} has missing or unsupported fields")
    return value


def _name(value: object, label: str) -> str:
    if not isinstance(value, str) or not NAME.fullmatch(value):
        raise ValueError(f"{label} must be a stable functional ID")
    return value


def _text(value: object, label: str, low: int, high: int) -> str:
    if not isinstance(value, str) or not low <= len(value.strip()) <= high:
        raise ValueError(f"{label} must contain {low} to {high} characters")
    return value


def _path(value: object, *, initial: bool = False) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Task path must be nonempty POSIX text")
    path = PurePosixPath(value)
    if (path.is_absolute() or ".." in path.parts or str(path) != value or value.startswith(".")
            or path.parts[0] in {"gt", "tools", "skills", "state"}
            or path.name in {"TOOLS.md", "USER.md"}
            or initial and path.parts[0] == "deliverables"):
        raise ValueError(f"Unsafe task path: {value}")
    return value


def _json(value: object, label: str, maximum: int = 50000) -> None:
    try:
        serialized = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{label} is not JSON data") from error
    if len(serialized) > maximum:
        raise ValueError(f"{label} is too large")


def _initial_files(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 24:
        raise ValueError("Task needs one to 24 initial files")
    total = 0
    for path, content in value.items():
        _path(path, initial=True)
        if not isinstance(content, str) or not 10 <= len(content) <= 16000:
            raise ValueError("Initial file content is missing or unbounded")
        total += len(content)
    if total > 120000:
        raise ValueError("Initial workspace is unbounded")
    return value


def _services(value: object) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict) or not value or set(value) - set(ENDPOINTS):
        raise ValueError("Only supported local services may be authored")
    for name, state in value.items():
        if not isinstance(state, dict):
            raise ValueError(f"{name} service state must be an object")
        _json(state, f"{name} service state", maximum=120000)
        if any(not isinstance(rows, list) or len(rows) > 60 for rows in state.values()):
            raise ValueError(f"{name} service state needs bounded arrays")
    return value


def _file_rule(rule: dict) -> dict:
    kind = rule.get("kind")
    if not isinstance(kind, str) or kind not in {
        "json_exact", "text_exact", "text_contains_all", "directory_exact", "absent"
    }:
        raise ValueError("Unsupported file check kind")
    _path(rule.get("path"))
    if kind == "absent":
        _object(rule, {"id", "path", "kind"}, set(), "Absent file check")
    else:
        _object(rule, {"id", "path", "kind", "expected"}, set(), "File check")
        expected = rule["expected"]
        if kind == "json_exact":
            _json(expected, "Expected JSON result")
            if expected in ({}, [], None):
                raise ValueError("Exact JSON check cannot expect an empty result")
        elif kind == "text_exact":
            _text(expected, "Expected text result", 1, 16000)
        elif kind == "text_contains_all":
            if (not isinstance(expected, list) or not 1 <= len(expected) <= 24
                    or any(not isinstance(part, str) or not 3 <= len(part) <= 500 for part in expected)
                    or len(expected) != len(set(expected))):
                raise ValueError("Content check needs distinct concrete fragments")
        elif kind == "directory_exact":
            if (not isinstance(expected, list) or len(expected) > 60
                    or any(not isinstance(item, str) for item in expected)
                    or len(expected) != len(set(expected))):
                raise ValueError("Directory check needs distinct relative paths")
            for item in expected:
                _path(item)
    return {key: value for key, value in rule.items() if key != "id"}


def _python_rule(rule: dict, files: dict[str, str]) -> dict:
    _object(rule, {"id", "module", "function", "cases"}, set(), "Python behavior check")
    module = _path(rule["module"])
    if not module.endswith(".py"):
        raise ValueError("Python behavior module must be a task file")
    if not isinstance(rule["function"], str) or not FUNCTION.fullmatch(rule["function"]):
        raise ValueError("Python behavior function is invalid")
    cases = rule["cases"]
    if not isinstance(cases, list) or not 2 <= len(cases) <= 8:
        raise ValueError("Python behavior check needs two to eight cases")
    inputs = []
    for case in cases:
        _object(case, {"args", "kwargs", "expected"}, set(), "Python behavior case")
        if not isinstance(case["args"], list) or not isinstance(case["kwargs"], dict):
            raise ValueError("Python behavior arguments are invalid")
        _json(case, "Python behavior case", maximum=12000)
        inputs.append(json.dumps({"args": case["args"], "kwargs": case["kwargs"]},
                                 ensure_ascii=False, sort_keys=True))
    if len(inputs) != len(set(inputs)):
        raise ValueError("Python behavior cases repeat the same input")
    return {key: value for key, value in rule.items() if key != "id"}


def _service_rule(rule: dict, kind: str, services: dict) -> dict:
    if kind == "calls":
        _object(rule, {"id", "service", "endpoint"}, {"request_subset"}, "Service call check")
    elif kind == "effects":
        _object(rule, {"id", "service", "collection"}, {"match_subset", "contains"}, "Service effect check")
    else:
        _object(rule, {"id", "service", "collection"}, set(), "Absent effect check")
    service = rule["service"]
    if not isinstance(service, str) or service not in services:
        raise ValueError("Check references an unavailable service")
    if kind == "calls":
        if rule["endpoint"] not in ENDPOINTS[service]:
            raise ValueError("Check references an unavailable endpoint")
        subset = rule.get("request_subset", {})
        if not isinstance(subset, dict):
            raise ValueError("Call request subset must be an object")
        _json(subset, "Call request subset", maximum=6000)
    else:
        if not isinstance(rule["collection"], str) or rule["collection"] not in EFFECTS[service]:
            raise ValueError("Check references an unavailable service effect")
        if kind == "effects":
            subset, contains = rule.get("match_subset", {}), rule.get("contains", {})
            if not isinstance(subset, dict) or not isinstance(contains, dict) or not subset and not contains:
                raise ValueError("Effect check must identify the requested result")
            _json(subset, "Effect match subset", maximum=6000)
            _json(contains, "Effect content fragments", maximum=6000)
            if any(not isinstance(key, str) or not isinstance(parts, list) or not parts
                   or any(not isinstance(part, str) or not part for part in parts)
                   for key, parts in contains.items()):
                raise ValueError("Effect content fragments are invalid")
    return {key: value for key, value in rule.items() if key != "id"}


def validate_grade_contract(authored: dict, *, rendered_request: str,
                            initial_files: dict[str, str], services: dict | None) -> dict:
    """Return a runtime-compatible policy after safety and coverage checks."""
    _object(authored, {"title", "family_descriptor", "requirements", "initial_files", "grading"},
            {"services"}, "Authored task")
    title = _text(authored["title"], "Task title", 8, 120)
    if "\n" in title or "\r" in title or "##" in title:
        raise ValueError("Task title must be a single heading, not instructions")
    descriptor = _object(authored["family_descriptor"], {"object_kind", "workflow_kind"},
                         set(), "Family descriptor")
    for name, value in descriptor.items():
        _text(value, f"Family {name}", 4, 200)
    files = _initial_files(authored["initial_files"])
    if initial_files != files:
        raise ValueError("Task initial files changed after authoring")
    available = _services(services)
    if available != _services(authored.get("services")):
        raise ValueError("Task services changed after authoring")
    requirements = authored["requirements"]
    if not isinstance(requirements, list) or not 3 <= len(requirements) <= 8:
        raise ValueError("Task needs three to eight observable requirements")
    outputs, used_checks, requirement_ids, check_requirements = set(), set(), set(), {}
    available_inputs = set(files)
    for requirement in requirements:
        _object(requirement, {"id", "operation", "text", "input_paths", "output_paths",
                              "check_ids", "grading_rationale"}, set(), "Task requirement")
        ident = _name(requirement["id"], "Requirement ID")
        if ident in requirement_ids:
            raise ValueError("Task repeats a requirement ID")
        requirement_ids.add(ident)
        _name(requirement["operation"], "Requirement operation")
        _text(requirement["text"], "Requirement text", 16, 1200)
        _text(requirement["grading_rationale"], "Private grading rationale", 20, 500)
        if not isinstance(rendered_request, str) or requirement["text"] not in rendered_request:
            raise ValueError("Rendered task omitted an authored requirement")
        for field in ("input_paths", "output_paths", "check_ids"):
            values = requirement[field]
            if (not isinstance(values, list) or any(not isinstance(value, str) for value in values)
                    or len(values) != len(set(values))):
                raise ValueError(f"Requirement {field} needs distinct text entries")
        if not requirement["check_ids"]:
            raise ValueError("Each requirement needs an observable check")
        for path in requirement["input_paths"]:
            if _path(path) not in available_inputs and not any(
                name.startswith(path + "/") for name in available_inputs
            ):
                raise ValueError("Requirement references a missing or future input")
        for path in requirement["output_paths"]:
            outputs.add(_path(path))
            available_inputs.add(path)
        for check in requirement["check_ids"]:
            ident = _name(check, "Check ID")
            if ident in used_checks:
                raise ValueError("A grading check cannot stand in for two public requirements")
            used_checks.add(ident)
            check_requirements[ident] = requirement
    grading = _object(authored["grading"], set(), set(KINDS), "Grading policy")
    policy, check_ids, checked_outputs, absent_paths, path_rules = {}, set(), set(), set(), {}
    for kind in KINDS:
        rules = grading.get(kind, [])
        if not isinstance(rules, list) or len(rules) > 32:
            raise ValueError("Grading check list is unbounded")
        accepted = []
        for rule in rules:
            if not isinstance(rule, dict):
                raise ValueError("Grading rule must be an object")
            ident = _name(rule.get("id"), "Grading check ID")
            if ident in check_ids:
                raise ValueError("Grading check ID is repeated")
            check_ids.add(ident)
            if kind == "files":
                accepted.append(_file_rule(rule))
                earlier = path_rules.setdefault(rule["path"], [])
                if any((rule["kind"] == "absent") != (other["kind"] == "absent")
                       or (rule["kind"] == other["kind"]
                           and rule["kind"] in {"json_exact", "text_exact", "directory_exact"}
                           and rule["expected"] != other["expected"])
                       for other in earlier):
                    raise ValueError("Grading gives incompatible checks for one path")
                earlier.append(rule)
                path = rule["path"]
                requirement = check_requirements.get(ident, {})
                preserved_input = (rule["kind"] == "text_exact" and path in initial_files
                                   and path in requirement.get("input_paths", ())
                                   and rule["expected"] == initial_files[path])
                checks_parent = False
                if rule["kind"] == "directory_exact" and rule["expected"]:
                    children = {p for p in requirement.get("output_paths", ()) if p.startswith(path + "/")}
                    checks_parent = ({path + "/" + child for child in rule["expected"]} == children
                                     and re.search(rf"(?<![\w./-]){re.escape(path)}/?(?![\w./-])",
                                                   requirement.get("text", "")) is not None)
                if rule["kind"] == "absent":
                    absent_paths.add(path)
                elif path in outputs or not (preserved_input or checks_parent):
                    checked_outputs.add(path)
            elif kind == "python_behavior":
                accepted_rule = _python_rule(rule, files)
                requirement_text = check_requirements.get(ident, {}).get("text", "")
                if re.search(r"\b(?:without|do not|must not|never)\s+mutat", requirement_text, re.I):
                    accepted_rule["preserve_inputs"] = True
                if (re.search(r"\b(?:new|fresh|separate)\s+list\b", requirement_text, re.I)
                        and all(isinstance(case["expected"], list) for case in accepted_rule["cases"])):
                    accepted_rule["fresh_list"] = True
                accepted.append(accepted_rule)
                if rule["module"] in outputs:
                    checked_outputs.add(rule["module"])
            else:
                accepted.append(_service_rule(rule, kind, available))
        policy[kind] = accepted
    if not check_ids or check_ids != used_checks:
        raise ValueError("Every grading check must map to a public requirement")
    checked_directories = {rule["path"] for rule in policy["files"]
                           if rule["kind"] == "directory_exact" and rule["path"] in outputs}
    uncovered = checked_outputs - outputs
    if (not outputs <= checked_outputs | absent_paths or any(
            not any(path.startswith(directory + "/") for directory in checked_directories)
            for path in uncovered)):
        raise ValueError("Declared outputs and observable file checks differ")
    if not outputs and not policy["effects"]:
        raise ValueError("Task has no positive observable outcome")
    return policy
