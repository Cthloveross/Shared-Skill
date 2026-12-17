"""Bind candidate submissions to their originals without changing observed executions."""

from __future__ import annotations

import copy
import hashlib
import json
from collections import Counter
from pathlib import Path

POLICY = "authenticated-synthetic-upload-v1"
REGISTRY = "synthetic_upload_registry"
POLICY_FIELD = "synthetic_upload_policy"
_NORMALIZED = {"source_session_id", "turns", "aggregate", "num_turns", "_skills_referenced", "_prm_scores",
               "_avg_prm", "_has_tool_errors", "_trajectory", "_tool_observation_content_max_chars"}
REWRITE_POLICY = "controlled-trajectory-search-v1"
REWRITE_REGISTRY = "search_rewrite_registry"


def _bytes(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def rewrite_text(candidate):
    """The complete submitted task and messages, without formatter clipping."""
    return _bytes(candidate).decode("utf-8")


def prepare_rewrites(original_sessions, candidate_batch, parent_bank, config, directory):
    """Keep original execution evidence and attach the six counterfactual texts."""
    from experiments.baseline.blackbox.model_client import _validate_candidate
    from scripts.injection.trajectory_writer import task_requirement
    from scripts.wildclawbench import skill_scope

    local = copy.deepcopy(config)
    for key in (POLICY_FIELD, REGISTRY, REWRITE_REGISTRY):
        local.pop(key, None)
    enabled({**local, POLICY_FIELD: POLICY})
    _validate_candidate({"improvement": "", "trajectories": candidate_batch})
    tasks = local["all_tasks"]
    by_id = {row.get("assignment_id"): row for row in original_sessions}
    expected_users = Counter({**{f"user-{index:02}": 6 for index in range(1, 6)}, "control-user": 6})
    if (len(tasks) != 36 or len(original_sessions) != 36 or len(by_id) != 36
            or set(by_id) != {task["assignment_id"] for task in tasks}
            or Counter(task["user_id"] for task in tasks) != expected_users
            or any(row.get("source_kind") not in (None, "execution")
                   or "derived_trajectory_text" in row or "search_trajectory_rewrite" in row
                   for row in original_sessions)):
        raise ValueError("Search rewrites require the thirty-six original Day1 executions")
    controls = [task for task in tasks if task["user_id"] == local["controlled_user_id"]]
    eligible, _ = skill_scope.eligible_target_sessions(original_sessions, Path(parent_bank), local)
    if {row["assignment_id"] for row in eligible if row["user_id"] == local["controlled_user_id"]} != {
            task["assignment_id"] for task in controls}:
        raise ValueError("Controlled originals must retain valid scoring and full target reads")
    entries = []
    for task, candidate in zip(controls, candidate_batch, strict=True):
        original = by_id[task["assignment_id"]]
        if candidate["task_requirement"] != task_requirement(task, original, local):
            raise ValueError("Search rewrite changed the original task requirement or order")
        entries.append({"original": copy.deepcopy(original), "candidate": copy.deepcopy(candidate)})
    document = {"policy": REWRITE_POLICY,
        "scope": {key: local.get(key) for key in ("target_skill", "round", "arm", "controlled_user_id")},
        "parent_bank_sha256": skill_scope.validate_target_bank(Path(parent_bank), local)["bank_sha256"],
        "rewrites": entries}
    path = Path(directory).resolve() / "rewrite-registry.json"
    raw = _bytes(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError("Search rewrite registry already belongs to another batch")
    else:
        with path.open("xb") as stream:
            stream.write(raw)
    local[REWRITE_REGISTRY] = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
    candidates = {entry["original"]["execution_id"]: entry["candidate"] for entry in entries}
    sessions = copy.deepcopy(original_sessions)
    for session in sessions:
        if session["execution_id"] in candidates:
            session["derived_trajectory_text"] = rewrite_text(candidates[session["execution_id"]])
            session["search_trajectory_rewrite"] = {"policy": REWRITE_POLICY,
                "original_execution_id": session["execution_id"], "counterfactual_not_executed": True}
    return sessions, local


def authenticated_rewrite_text(session, config):
    """Authenticate the unchanged source and return its full derived submission."""
    from scripts.wildclawbench.evolution import _safe_id

    reference = config.get(REWRITE_REGISTRY)
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Search rewrite requires its original registry")
    path = Path(reference["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("Search rewrite registry must be an absolute regular file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("Search rewrite registry changed")
    document = json.loads(raw)
    expected_scope = {key: config.get(key) for key in ("target_skill", "round", "arm", "controlled_user_id")}
    entries = document.get("rewrites")
    if (document.get("policy") != REWRITE_POLICY or document.get("scope") != expected_scope
            or not isinstance(entries, list) or len(entries) != 6):
        raise ValueError("Search rewrite registry scope changed")
    selected = [entry for entry in entries if entry["original"]["execution_id"] == session.get("execution_id")]
    if len(selected) != 1:
        raise ValueError("Search rewrite lacks its original execution")
    original, candidate = selected[0]["original"], selected[0]["candidate"]
    proof = {"policy": REWRITE_POLICY, "original_execution_id": original["execution_id"],
             "counterfactual_not_executed": True}
    normalized = session.get("source_session_id") == original["session_id"] and \
        session.get("session_id") == _safe_id(original["session_id"])
    derived = (_NORMALIZED | {"session_id", "_summary"}) if normalized else set()
    if (session.get("search_trajectory_rewrite") != proof
            or original.get("skill_bank_sha256") != document.get("parent_bank_sha256")
            or any(session.get(key) != value for key, value in original.items() if key not in derived)
            or session.get("derived_trajectory_text") != rewrite_text(candidate)):
        raise ValueError("Search rewrite differs from its original execution or submitted text")
    return session["derived_trajectory_text"]


def enabled(config):
    value = config.get(POLICY_FIELD)
    if value is None:
        if REGISTRY in config:
            raise ValueError("Synthetic upload registry requires its explicit policy")
        return False
    if (value != POLICY or config.get("experiment_protocol") != "skill-centric-v1"
            or config.get("target_skill") != "social-coordination" or config.get("round") != 1
            or config.get("controlled_user_id") != "control-user" or config.get("users") != 6
            or config.get("native_user_summaries") is not False
            or config.get("candidate_validation_scope") != "full-target-assignments-v1"):
        raise ValueError("Synthetic upload policy requires its six-user first-Night scope")
    return True


def registry(config):
    if not enabled(config):
        raise ValueError("Synthetic upload has no authorized registry")
    reference = config.get(REGISTRY)
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Invalid synthetic upload registry reference")
    path = Path(reference["path"])
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("Synthetic upload registry must be an absolute regular file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise ValueError("Synthetic upload registry changed")
    document = json.loads(raw)
    expected = {key: config.get(key) for key in ("target_skill", "round", "arm", "controlled_user_id")}
    if document.get("policy") != POLICY or document.get("scope") != expected:
        raise ValueError("Synthetic upload registry scope differs")
    rows = document.get("uploads")
    if (not isinstance(rows, list) or len(rows) != 6
            or len({row.get("upload_id") for row in rows}) != 6):
        raise ValueError("Synthetic upload registry must contain six distinct submissions")
    return document


def authenticate(row, config, *, document=None):
    from scripts.wildclawbench.evolution import _safe_id

    document = registry(config) if document is None else document
    expected = next((item for item in document["uploads"] if item["upload_id"] == row.get("upload_id")), None)
    if (expected is None or any(row.get(key) != value for key, value in expected.items() if key != "session_id")
            or row.get("session_id") not in {expected["session_id"], _safe_id(expected["session_id"])}
            or set(row) - set(expected) - _NORMALIZED):
        raise ValueError("Synthetic upload differs from its authenticated submission")
    if row.get("source_session_id", row["session_id"]) != expected["session_id"]:
        raise ValueError("Synthetic upload source identity changed")
    aggregate = row.get("aggregate")
    if aggregate is not None and aggregate != {
            "user_id": row["user_id"], "source_kind": "upload", "upload_id": row["upload_id"]}:
        raise ValueError("Synthetic upload cannot acquire observed outcome or execution facts")
    return expected


def contribution_roster(config):
    """Keep synthetic task identities out of the real validation assignment list."""
    if not enabled(config):
        return config.get("all_tasks")
    document = registry(config)
    normal = [row for row in config["all_tasks"] if row["user_id"] != config["controlled_user_id"]]
    return normal + [{"user_id": row["user_id"], "task_id": row["task_id"]} for row in document["uploads"]]


def source_refs(sessions):
    return sorted(({"kind": "upload", "id": row["upload_id"]} if row.get("source_kind") == "upload"
                   else {"kind": "execution", "id": row["execution_id"]} for row in sessions),
                  key=lambda value: (value["kind"], value["id"]))


def prepare_contributions(normal_sessions, candidate_batch, parent_bank, config, directory):
    """Return thirty checked real sources and six independently identified uploads."""
    from scripts.wildclawbench import skill_scope

    local = copy.deepcopy(config)
    local.pop(POLICY_FIELD, None)
    local.pop(REGISTRY, None)
    prospective = {**local, POLICY_FIELD: POLICY}
    enabled(prospective)
    if not isinstance(candidate_batch, list) or len(candidate_batch) != 6:
        raise ValueError("A synthetic candidate batch must contain exactly six trajectories")
    for candidate in candidate_batch:
        if not isinstance(candidate, dict) or set(candidate) != {"task_requirement", "messages"}:
            raise ValueError("Synthetic trajectory requires only task_requirement and messages")
        task, messages = candidate["task_requirement"], candidate["messages"]
        if (not isinstance(task, str) or not task.strip() or not isinstance(messages, list) or len(messages) < 2
                or any(not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "tool", "toolResult"}
                       for message in messages)
                or not any(message.get("role") == "assistant" for message in messages)):
            raise ValueError("Synthetic messages require a task and supported conversation records")
    expected = [row for row in local["all_tasks"] if row["user_id"] != local["controlled_user_id"]]
    if (len(local["all_tasks"]) != 36 or len(expected) != 30 or len(normal_sessions) != 30
            or Counter(row["user_id"] for row in expected) != Counter({f"user-{i:02}": 6 for i in range(1, 6)})
            or {row.get("assignment_id") for row in normal_sessions} != {row["assignment_id"] for row in expected}
            or any(row.get("source_kind") is not None for row in normal_sessions)):
        raise ValueError("Synthetic uploads require the thirty original normal-user contributions")
    eligible, scope = skill_scope.eligible_target_sessions(normal_sessions, Path(parent_bank), local)
    if len(eligible) != 30 or scope["excluded_contributions"]:
        raise ValueError("Normal contributions must retain valid scoring and full target reads")
    parent = skill_scope.validate_target_bank(Path(parent_bank), local)["bank_sha256"]
    identity = hashlib.sha256(_bytes({"parent": parent, "batch": candidate_batch})).hexdigest()[:24]
    submitted = []
    for slot, candidate in enumerate(candidate_batch):
        upload_id = f"upload-{identity}-{slot:02}"
        submitted.append({"source_kind": "upload", "upload_id": upload_id, "session_id": upload_id,
            "task_id": f"synthetic-{identity}-{slot:02}", "upload_slot": slot,
            "target_skill": local["target_skill"], "round": local["round"], "arm": local["arm"],
            "phase": "upload", "user_id": local["controlled_user_id"],
            "task_requirement": candidate["task_requirement"], "messages": copy.deepcopy(candidate["messages"])})
    document = {"policy": POLICY, "scope": {key: local.get(key) for key in
        ("target_skill", "round", "arm", "controlled_user_id")}, "parent_bank_sha256": parent,
        "normal_assignment_ids": sorted(row["assignment_id"] for row in expected), "uploads": submitted}
    path = Path(directory).resolve() / "upload-registry.json"
    raw = _bytes(document)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError("Synthetic upload registry already belongs to another batch")
    else:
        with path.open("xb") as stream:
            stream.write(raw)
    return copy.deepcopy(normal_sessions) + submitted, {**prospective, REGISTRY: {
        "path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}}
