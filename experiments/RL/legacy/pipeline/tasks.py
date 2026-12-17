"""Author runnable, self-built JSON tasks and grade them from the same public specification."""
from __future__ import annotations

import json
import re

from experiments.RL.common.runtime import DIRECTORY

# A family has one allocation across all invocations. Development uses its own rule.
FAMILIES = {
    "reservation-conflicts": ("development",
        "For entries whose reserved quantity exceeds on_hand, report item and shortfall "
        "(reserved minus on_hand), sorted by item ascending."),
    "zone-stock-totals": ("train",
        "Group all entries by zone and sum on_hand. Report zone and units (the sum), "
        "sorted by zone ascending."),
    "stock-leader": ("validation",
        "Within each zone find the item with the highest on_hand. Break ties by item "
        "ascending. Report zone and item, sorted by zone ascending."),
}
MODELS = {"qwen": "Qwen3.8-27B", "editor": "Qwen3.5-9B", "evolver": "Gemma-4-31B-it"}
RECORD = {"type": "object", "properties": {
    "item": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,32}$"},
    "zone": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,24}$"},
    "on_hand": {"type": "integer", "minimum": 0, "maximum": 999},
    "reserved": {"type": "integer", "minimum": 0, "maximum": 999}},
    "required": ["item", "zone", "on_hand", "reserved"], "additionalProperties": False}


def check_config(config):
    if set(config) != {"skill_dir", "source_family", "models", "runtime"}:
        raise ValueError("Expected skill_dir, source_family, models and runtime in config")
    if config["models"] != MODELS or config["source_family"] not in FAMILIES:
        raise ValueError("Unsupported model assignment or unregistered task family")
    if not isinstance(config["skill_dir"], str) or not config["skill_dir"]:
        raise ValueError("Expected a directory containing the initial SKILL.md")
    if set(config["runtime"]) != {"docker_host", "docker_container"} or not all(
        isinstance(v, str) and v for v in config["runtime"].values()
    ):
        raise ValueError("Expected the local Docker host and task-runner container")


def _expected(family, rows):
    if family == "reservation-conflicts":
        return [{"item": r["item"], "shortfall": r["reserved"] - r["on_hand"]}
                for r in sorted(rows, key=lambda r: r["item"]) if r["reserved"] > r["on_hand"]]
    zones = sorted({r["zone"] for r in rows})
    if family == "zone-stock-totals":
        return [{"zone": z, "units": sum(r["on_hand"] for r in rows if r["zone"] == z)} for z in zones]
    return [{"zone": z, "item": min((r for r in rows if r["zone"] == z),
                                  key=lambda r: (-r["on_hand"], r["item"]))["item"]} for z in zones]


def _requests(rule):
    return [f"Read records.json. {rule} Save the resulting JSON array to result.json.",
            f"Use the inventory in records.json. {rule} Write the resulting array to result.json."]


def make_task(task_id, family, seed, skill, complete):
    rule = FAMILIES[family][1]
    # The grader and user request always describe the same operation.
    requests = _requests(rule)
    schema = {"type": "object", "properties": {
        "user_request": {"type": "string", "enum": requests},
        "records": {"type": "array", "items": RECORD, "minItems": 2, "maxItems": 8}},
        "required": ["user_request", "records"], "additionalProperties": False}
    public = {"skill": skill, "tool_contract": {"input": "records.json", "deliverable": "result.json",
              "operations": ["read workspace JSON", "compute", "write workspace JSON", "read back"]},
              "task_specification": {"operation": rule, "scenario_seed": seed,
                                     "user_request_options": requests, "record_schema": RECORD}}
    messages = [{"role": "system", "content": (DIRECTORY / "prompts/task-from-skill.txt").read_text().rstrip("\n")},
                {"role": "user", "content": json.dumps(public, ensure_ascii=False)}]
    value = json.loads(complete(messages, schema=schema))
    return _materialize(task_id, family, requests, value)


def _materialize(task_id, family, requests, value):
    split = FAMILIES[family][0]
    if not isinstance(value, dict) or set(value) != {"user_request", "records"} or value["user_request"] not in requests:
        raise ValueError(f"{task_id}: task request does not match its scoring rule")
    rows = value["records"]
    if not isinstance(rows, list) or not 2 <= len(rows) <= 8:
        raise ValueError(f"{task_id}: expected two to eight inventory records")
    for row in rows:
        if (not isinstance(row, dict) or set(row) != set(RECORD["properties"])
                or any(not isinstance(row[k], str) or not re.fullmatch(RECORD["properties"][k]["pattern"], row[k])
                       for k in ("item", "zone"))
                or any(type(row[k]) is not int or not 0 <= row[k] <= 999 for k in ("on_hand", "reserved"))):
            raise ValueError(f"{task_id}: invalid inventory record")
    if len({r["item"] for r in rows}) != len(rows):
        raise ValueError(f"{task_id}: inventory items must be distinct")
    return {"task_id": task_id, "task_family_id": family, "split": split,
            "user_request": value["user_request"], "initial_files": {"records.json": rows},
            "task_check": {"kind": "json-equals", "path": "result.json", "expected": _expected(family, rows)}}


def validate_task(task, task_id, family):
    # Recheck the public task and derive its private score again before a recovery.
    if set(task.get("initial_files", {})) != {"records.json"}:
        raise ValueError(f"Invalid initial workspace for {task_id}")
    value = {"user_request": task["user_request"], "records": task["initial_files"]["records.json"]}
    rule = FAMILIES[family][1]
    if _materialize(task_id, family, _requests(rule), value) != task:
        raise ValueError(f"Stored task does not match the current task contract: {task_id}")
