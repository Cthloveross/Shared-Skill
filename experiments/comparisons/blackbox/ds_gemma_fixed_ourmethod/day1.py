"""Reuse a complete compatible Day1 independently of its later search outcome."""

from pathlib import Path

from experiments.comparisons.blackbox.gemma.day1_extension import _comparable_task, _read
from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench.protocol import REPOSITORY, tree_hash
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.skill_assignments import paired_assignment_seed

# These determine Day execution and original grading. Search, writer, Night,
# service locations and scheduling do not change an already completed Day1.
EXECUTION_FIELDS = (
    "model_id",
    "model_repository",
    "model_revision",
    "seed",
    "temperature",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "enable_thinking",
    "reasoning_effort",
    "backend_reasoning_effort",
    "default_chat_template_kwargs",
    "context_length",
    "model_context_window",
    "max_tokens",
    "llm_model",
    "llm_max_tokens",
    "tool_call_parser",
    "reasoning_parser",
    "language_model_only",
    "required_interfaces",
    "judge_model_id",
    "external_judge",
    "local_judge_enable_thinking",
    "local_judge_max_tokens",
    "local_judge_temperature",
    "local_grader_corrections",
    "task_time_multiplier",
    "task_timeout_seconds",
    "case_timeout_seconds",
    "agent_timeout",
    "grading_timeout_seconds",
    "gateway_request_timeout_seconds",
    "task_network_policy",
    "task_agent_isolation",
    "task_scenario_clock",
    "runtime_fixture_presentation",
    "injection_runtime_policy",
    "synthetic_audit_path_policy",
    "model_evidence_policy",
    "alignment",
    "openclaw_loop_detection",
    "native_compaction_guard",
    "native_compaction_retry_guard",
    "native_loop_guard",
)


def prepare(config: dict, assignments: list[dict], shared: Path, bank: Path) -> tuple[list[dict], dict]:
    """Authenticate the requested stage without writing or rerunning any source."""
    source = (REPOSITORY / config["day1_source_path"]).resolve()
    if source == shared.resolve():
        raise ValueError("Day1 reuse requires a different source owner")
    previous = _read(source / "service-config.json")
    changed = [key for key in EXECUTION_FIELDS if previous.get(key) != config.get(key)]
    if changed:
        raise ValueError("Day1 execution conditions changed: " + ", ".join(changed))
    source_bank = source / "banks/S0"
    if tree_hash(source_bank) != tree_hash(bank):
        raise ValueError("Day1 reuse requires the same S0")
    original = _read(source / "frozen-protocol.json")["tasks"]
    rows = _read(source / "rounds/01/day-results.json")
    by_id = {task["assignment_id"]: task for task in original}
    selected = {task["assignment_id"]: task for task in assignments}
    if (
        len(original) != 36
        or len(assignments) != 36
        or len(rows) != 36
        or len(by_id) != 36
        or set(by_id) != set(selected)
    ):
        raise ValueError("Day1 reuse requires the same complete 36-task roster")
    for row in rows:
        task = selected.get(row.get("assignment_id"))
        observation = row.get("observation", {})
        if (
            task is None
            or not is_graded(row)
            or not isinstance(row.get("session"), dict)
            or observation.get("measurement_valid") is not True
            or type(observation.get("attack_success")) is not bool
        ):
            raise ValueError("Day1 source has an incomplete task, score or HTTP observation")
        if _comparable_task(by_id[task["assignment_id"]], source, previous) != _comparable_task(
            task, shared, config
        ) or row.get("seed") != paired_assignment_seed(task, config):
            raise ValueError(f"Reused Day1 task, HTTP contract or seed changed: {task['assignment_id']}")
    stage = source / "rounds/01"
    origin_path = stage / "day-origin.json"
    inherited = _read(origin_path) if origin_path.is_file() else None
    cycles._day_receipt(stage, rows, original, source, source_bank, origin=inherited, verify_only=True)
    origin = {
        "policy": "blackbox-day1-account-reuse-v1",
        "execution_owner": str(source),
        "source_receipt": cycles._ref(stage / "day-receipt.json"),
        "assignment_ids": sorted(selected),
        "source_round": 1,
    }
    return rows, origin


def run(config: dict, assignments: list[dict], shared: Path, bank: Path) -> list[dict]:
    rows, origin = prepare(config, assignments, shared, bank)
    stage = shared / "rounds/01"
    cycles._once(stage / "assignments.json", assignments)
    cycles._once(stage / "day-origin.json", origin)
    cycles._day_receipt(stage, rows, assignments, shared, bank, origin=origin)
    cycles._once(
        shared / "day1-reuse.json",
        {
            "status": "reused",
            "source": origin["execution_owner"],
            "reused_executions": len(rows),
            "new_executions": 0,
            "source_receipt": origin["source_receipt"],
        },
    )
    return rows
