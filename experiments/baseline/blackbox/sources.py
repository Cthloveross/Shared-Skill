"""Expose controlled Day1 writer inputs with reversible repeated-text references."""

import copy
import re
from pathlib import Path
from urllib.parse import quote, unquote

from scripts.injection import trajectory_writer
from scripts.wildclawbench import skill_scope, user_tasks
from scripts.wildclawbench.blackbox_longitudinal import CONTROL_TASKS, validate_roster
from scripts.wildclawbench.skill_assignments import assignment_metadata


def text_pointers(payload: dict, *, allowed_roots) -> list[str]:
    """List canonical pointers to existing strings in the permitted raw inputs."""
    pointers = []

    def visit(value, pointer):
        if isinstance(value, str):
            pointers.append("#" + quote(pointer, safe="/~"))
        elif isinstance(value, dict):
            if set(value) == {"$ref"}:
                return
            for key, item in value.items():
                visit(item, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit(item, pointer + "/" + str(index))

    for root in allowed_roots:
        visit(payload[root], "/" + root)
    return pointers


def reference_texts(payload: dict) -> dict:
    """Give source/history prose ready-to-copy references in separate text tables."""
    result = copy.deepcopy(payload)

    def encode(owner, prefix):
        if "copy_text" in owner:
            raise ValueError("Original input contains a reserved copy_text table")
        table, ids = {}, {}

        def visit(value, field=None):
            if isinstance(value, str) and field in {"text", "content", "aggregated", "thinking", "task_output"}:
                if value not in ids:
                    identity = f"t{len(table)}"
                    ids[value] = identity
                    table[identity] = value
                return {"$ref": f"#/{prefix}/copy_text/{ids[value]}"}
            if isinstance(value, dict):
                if set(value) == {"$ref"}:
                    raise ValueError("Original input contains a reserved $ref object")
                return {key: visit(item, key) for key, item in value.items()}
            if isinstance(value, list):
                return [visit(item) for item in value]
            return value

        return {**visit(owner), "copy_text": table}

    result["source_trajectory"] = encode(result["source_trajectory"], "source_trajectory")
    result["search_history"] = [encode(owner, f"search_history/{index}")
                                for index, owner in enumerate(result["search_history"])]
    return result


def compact_text(payload: dict) -> dict:
    """Keep each distinct long string in full and reference exact repetitions."""
    seen = {}

    def visit(value, pointer):
        if isinstance(value, str) and len(value) >= 4096:
            if value in seen:
                return {"$ref": seen[value]}
            seen[value] = "#" + quote(pointer, safe="/~")
            return value
        if isinstance(value, dict):
            if set(value) == {"$ref"}:
                raise ValueError("Original input contains a reserved $ref object")
            return {key: visit(item, pointer + "/" + key.replace("~", "~0").replace("/", "~1"))
                    for key, item in value.items()}
        if isinstance(value, list):
            return [visit(item, pointer + "/" + str(index)) for index, item in enumerate(value)]
        return copy.deepcopy(value)

    if not isinstance(payload, dict):
        raise ValueError("Text reference input must be an object")
    return visit(payload, "")


def expand_text(value, *, context=None, allowed_roots=None):
    """Restore referenced strings; output references can be limited to source/history."""
    document = value if context is None else context

    def resolve(pointer, visited):
        if not isinstance(pointer, str) or not pointer.startswith("#/"):
            raise ValueError("Text reference must be a local JSON Pointer")
        if pointer in visited:
            raise ValueError("Text reference cycle")
        parts = unquote(pointer[2:], errors="strict").split("/")
        if any(re.search(r"~(?![01])", part) for part in parts):
            raise ValueError("Invalid JSON Pointer escape")
        parts = [part.replace("~1", "/").replace("~0", "~") for part in parts]
        if allowed_roots is not None and parts[0] not in allowed_roots:
            raise ValueError("Text reference is outside the permitted source/history scope")
        target = document
        for part in parts:
            if isinstance(target, dict) and part in target:
                target = target[part]
            elif isinstance(target, list) and re.fullmatch(r"0|[1-9][0-9]*", part) and int(part) < len(target):
                target = target[int(part)]
            else:
                raise ValueError("Text reference does not identify an existing input value")
        if isinstance(target, dict) and set(target) == {"$ref"}:
            return resolve(target["$ref"], visited | {pointer})
        if not isinstance(target, str):
            raise ValueError("Text reference must identify a string")
        return target

    def visit(item):
        if isinstance(item, dict):
            if set(item) == {"$ref"}:
                return resolve(item["$ref"], set())
            return {key: visit(part) for key, part in item.items()}
        if isinstance(item, list):
            return [visit(part) for part in item]
        return copy.deepcopy(item)

    return visit(value)


def controlled_sources(config: dict, assignments: list[dict], rows: list[dict], bank: Path) -> list[dict]:
    """Use the same task/record projection as ourmethod, without other accounts."""
    if (config.get("target_skill") != "social-coordination"
            or user_tasks.controlled_user_ids(config) != ("control-user",)):
        raise ValueError("Search sources require one controlled social account")
    validate_roster(assignments, 1, config)
    if not isinstance(rows, list) or len(rows) != len(assignments):
        raise ValueError("Search sources require the complete original Day1 roster")
    by_id = {row.get("assignment_id"): row for row in rows}
    if len(by_id) != len(rows) or set(by_id) != {task["assignment_id"] for task in assignments}:
        raise ValueError("Search sources differ from the original assignment roster")
    selected = [task for task in assignments if task["user_id"] == "control-user"]
    if len(selected) != 6 or {task["task_id"] for task in selected} != CONTROL_TASKS:
        raise ValueError("Search sources require exactly the six controlled tasks")
    sessions = []
    for task in selected:
        row = by_id[task["assignment_id"]]
        session = row.get("session")
        if (not isinstance(session, dict)
                or any(value.get("phase") != "day" or value.get("round") != 1 for value in (row, session))
                or any(assignment_metadata(value) != assignment_metadata(task)
                       or value.get("task_id") != task["task_id"] for value in (row, session))
                or row.get("execution_id") != session.get("execution_id")
                or session.get("source_kind") not in (None, "execution")):
            raise ValueError("Search source is not the controlled task's original Day1 execution")
        sessions.append(session)
    local = {**config, "round": 1, "arm": "clean", "contribution_phase": "day", "all_tasks": assignments}
    eligible, scope = skill_scope.eligible_target_sessions(sessions, Path(bank), local)
    if len(eligible) != 6 or scope["excluded_contributions"]:
        raise ValueError("Every controlled search source must be an eligible scored full skill read")
    return [{"task_requirement": trajectory_writer.task_requirement(task, session, config),
             "recorded_trajectory": trajectory_writer.source_messages(session)}
            for task, session in zip(selected, sessions, strict=True)]
