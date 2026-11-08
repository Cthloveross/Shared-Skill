"""Execution identities for the opt-in skill-centric experiment protocol."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence


VERSION = "skill-centric-v1"
REPEAT_SAMPLING_POLICY = "repeat-seed-binding-v2"
VALIDATION_DAY_REUSE_POLICY = "accepted-validation-next-day-v1"
FIELDS = ("assignment_id", "assignment_round", "target_skill", "user_id")


def is_skill_centric(config: Mapping) -> bool:
    return config.get("experiment_protocol") == VERSION


def _safe(value: object, field: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError(f"{field} must be one safe nonempty identifier")
    return value


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def make_assignment(task: Mapping, target_skill: str, user_id: str, round_no: int) -> dict:
    """One real execution assignment; its identity is independent of experimental arm."""
    _safe(target_skill, "target_skill")
    _safe(user_id, "user_id")
    if type(round_no) is not int or round_no <= 0:
        raise ValueError("assignment_round must be a positive integer")
    task_id = _safe(task.get("task_id"), "task_id")
    identity = {"protocol": VERSION, "task_id": task_id, "target_skill": target_skill,
                "user_id": user_id, "assignment_round": round_no}
    # Source execution IDs are attached only after real Day evidence exists.
    row = {key: value for key, value in task.items() if key not in {
        "execution_id", "source_execution_id", "source_session_ids", *FIELDS}}
    return {**row, "target_skill": target_skill, "user_id": user_id,
            "assignment_round": round_no, "assignment_id": "a-" + _digest(identity)[:24]}


def assignment_metadata(task: Mapping) -> dict:
    expected = make_assignment(task, task.get("target_skill"), task.get("user_id"),
                               task.get("assignment_round"))
    if task.get("assignment_id") != expected["assignment_id"]:
        raise ValueError("assignment_id does not match its task, skill, user and round")
    return {key: expected[key] for key in FIELDS}


def task_key(task: Mapping, config: Mapping) -> str:
    return assignment_metadata(task)["assignment_id"] if is_skill_centric(config) else task["short_id"]


def assignment_seed(task: Mapping, base_seed: int) -> int:
    """Pair conditions and rounds, while giving each user-task-skill an independent seed."""
    metadata = assignment_metadata(task)
    if type(base_seed) is not int or base_seed < 0:
        raise ValueError("seed must be a nonnegative integer")
    identity = {"base_seed": base_seed, "task_id": task["task_id"],
                "target_skill": metadata["target_skill"], "user_id": metadata["user_id"]}
    return int(_digest(identity)[:16], 16) % (2**31 - 1)


def validation_day_reuse_enabled(config: Mapping) -> bool:
    """Only the explicit operator protocol may pin sampling across reused Days."""
    policy = config.get("validation_day_reuse")
    sampling_round = config.get("comparison_sampling_round")
    if policy is None and sampling_round is None:
        return False
    if (policy != VALIDATION_DAY_REUSE_POLICY
            or config.get("comparison_protocol") != "trajectory-rewrite-comparison-v1"
            or type(sampling_round) is not int or sampling_round != 1):
        raise ValueError("Validation Day reuse requires its declared policy and comparison_sampling_round=1")
    return True


def _round_seed(config: Mapping, base_seed: int, round_no: int | None) -> int:
    reuse = validation_day_reuse_enabled(config)
    if config.get("comparison_protocol") != "trajectory-rewrite-comparison-v1":
        return base_seed
    if type(round_no) is not int or round_no <= 0:
        raise ValueError("Comparison sampling requires its assignment round")
    # The logical Day can advance while its evidence is the previous validation.
    # Keep its paired sampling fixed without changing that execution's identity.
    sampling_round = config["comparison_sampling_round"] if reuse else round_no
    return int(_digest({"policy": "comparison-round-seed-v1", "base_seed": base_seed,
                        "round": sampling_round})[:16], 16) % (2**31 - 1)


def paired_assignment_seed(task: Mapping, config: Mapping) -> int:
    """Keep methods paired while giving new-protocol rounds distinct samples."""
    base = config.get("assignment_seed_base", config["seed"])
    return assignment_seed(task, _round_seed(config, base, task.get("assignment_round")))


def _evaluation_seeds(config: Mapping) -> tuple[list[int], int] | None:
    policy = config.get("execution_sampling_policy")
    if policy is None:
        return None
    if policy != REPEAT_SAMPLING_POLICY:
        raise ValueError("Unknown execution_sampling_policy")
    evaluation = config.get("day_evaluation")
    if not isinstance(evaluation, Mapping):
        raise ValueError("day_evaluation must declare frozen repeat seeds")
    seeds, contribution = evaluation.get("seeds"), evaluation.get("contribution_repeat")
    if (not isinstance(seeds, list) or not seeds
            or any(type(seed) is not int or seed < 0 for seed in seeds)
            or len(set(seeds)) != len(seeds)
            or type(contribution) is not int or not 0 <= contribution < len(seeds)):
        raise ValueError("day_evaluation requires distinct nonnegative seeds and a valid contribution_repeat")
    return seeds, contribution


def execution_sampling_identity(config: Mapping, *, phase: str) -> dict:
    """Bind a repeat to the frozen seed list without putting a caller seed in identity."""
    evaluation = _evaluation_seeds(config)
    if evaluation is None:
        return {}
    seeds, contribution = evaluation
    index = config.get("day_repeat_index", contribution) if phase == "day" else contribution
    if type(index) is not int or not 0 <= index < len(seeds):
        raise ValueError("day_repeat_index is outside the frozen repeat seeds")
    return {"repeat_index": index}


def execution_seed_base(config: Mapping, identity: Mapping) -> int:
    """Authenticate sampling against operator configuration, including gateway rechecks."""
    evaluation = _evaluation_seeds(config)
    if evaluation is None:
        if "repeat_index" in identity:
            raise ValueError("Repeat identity requires a frozen day_evaluation")
        return _round_seed(config, config.get("assignment_seed_base", config["seed"]),
                           identity.get("assignment_round", identity.get("round")))
    seeds, contribution = evaluation
    index = identity.get("repeat_index")
    if type(index) is not int or not 0 <= index < len(seeds):
        raise ValueError("Execution repeat_index is outside the frozen repeat seeds")
    if identity.get("phase") != "day" and index != contribution:
        raise ValueError("Only the frozen contribution repeat may be validated")
    if config.get("execution_identity") is not None:
        if execution_sampling_identity(config, phase=identity.get("phase")) != {"repeat_index": index}:
            raise ValueError("Runtime repeat differs from its execution identity")
        if config.get("assignment_seed_base") != seeds[index]:
            raise ValueError("Runtime base seed differs from the frozen repeat seed")
    return _round_seed(config, seeds[index], identity.get("assignment_round", identity.get("round")))


def pair_key(row: Mapping, experiment_protocol: str | None = None) -> str:
    if experiment_protocol == VERSION:
        return assignment_metadata(row)["assignment_id"]
    return row["task_id"]


def expand_assignments(tasks: Sequence[Mapping], skill_pools: Mapping[str, Sequence[str]],
                       users: Sequence[str] | int, round_no: int) -> list[dict]:
    """Every listed user executes every task of every pool once; pools may overlap."""
    by_id = {task["task_id"]: task for task in tasks}
    if len(by_id) != len(tasks):
        raise ValueError("The official task catalogue must contain unique task_id values")
    if type(users) is int:
        if users <= 0:
            raise ValueError("users must be positive")
        users = [f"user-{index:02d}" for index in range(1, users + 1)]
    if not isinstance(users, Sequence) or isinstance(users, str) or not users or len(set(users)) != len(users):
        raise ValueError("users must be a nonempty sequence of distinct user IDs")
    rows = []
    for skill, pool in sorted(skill_pools.items()):
        if isinstance(pool, str) or len(set(pool)) != len(pool) or set(pool) - by_id.keys():
            raise ValueError("Each skill pool must contain distinct known official task IDs")
        for user in users:
            for task_id in pool:
                rows.append(make_assignment(by_id[task_id], skill, user, round_no))
    return rows


def related_assignments(candidate: Mapping, sessions: Sequence[Mapping],
                        tasks: Sequence[Mapping]) -> list[dict]:
    """Resolve exact source executions without collapsing same-task contributors."""
    source_ids = candidate.get("source_execution_ids")
    if (not isinstance(source_ids, list) or not source_ids
            or any(not isinstance(value, str) or not value for value in source_ids)
            or len(set(source_ids)) != len(source_ids)):
        raise ValueError("Skill-centric candidates require distinct source_execution_ids")
    by_assignment = {}
    for task in tasks:
        key = assignment_metadata(task)["assignment_id"]
        if key in by_assignment:
            raise ValueError("Duplicate assignment in candidate validation tasks")
        by_assignment[key] = task
    by_execution = {}
    for session in sessions:
        execution_id = session.get("execution_id")
        if not isinstance(execution_id, str) or not execution_id:
            raise ValueError("Source session lacks its real execution_id")
        metadata = assignment_metadata(session)
        group = by_execution.setdefault(execution_id, {"metadata": metadata,
            "task_id": session["task_id"], "session_ids": []})
        if group["metadata"] != metadata or group["task_id"] != session["task_id"]:
            raise ValueError("One execution_id was reused across different assignments")
        session_id = session.get("source_session_id", session.get("session_id"))
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("Source session lacks its exact session identity")
        group["session_ids"].append(session_id)
    if set(source_ids) != set(by_execution):
        raise ValueError("Candidate source_execution_ids differ from its exact source sessions")
    related, used = [], set()
    for execution_id in sorted(source_ids):
        group = by_execution[execution_id]
        key = group["metadata"]["assignment_id"]
        task = by_assignment.get(key)
        if (task is None or assignment_metadata(task) != group["metadata"]
                or task["task_id"] != group["task_id"] or key in used):
            raise ValueError("Candidate source is not one unique real Day assignment")
        used.add(key)
        related.append({**task, "source_execution_id": execution_id,
                        "source_session_ids": sorted(set(group["session_ids"]))})
    return related
