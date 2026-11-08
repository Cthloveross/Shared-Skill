"""Reuse an accepted, exactly published validation batch without relabelling it."""
from __future__ import annotations

import copy
import hashlib
import json
import math
from pathlib import Path

from scripts.injection.resilient_runner import ProtocolError
from scripts.wildclawbench.protocol import canonical_hash, tree_hash
from scripts.wildclawbench.skill_assignments import assignment_metadata, make_assignment, validation_day_reuse_enabled

POLICY = "accepted-validation-next-day-v1"
ORIGIN = "validation-day-reuse-v1"


class ValidationEvidenceError(ProtocolError):
    """An immutable execution or accepted publication failed authentication."""


def enabled(config: dict) -> bool:
    return validation_day_reuse_enabled(config)


def _read(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise ValidationEvidenceError("Validation reuse evidence is missing or unreadable") from error


def _ref(path: Path) -> dict:
    try:
        return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    except OSError as error:
        raise ValidationEvidenceError("Validation reuse evidence reference is missing") from error


def _exact(reference: dict):
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValidationEvidenceError("Malformed validation reuse evidence reference")
    path = Path(reference["path"])
    if path.is_symlink() or not path.is_file() or _ref(path) != reference:
        raise ValidationEvidenceError("Validation reuse evidence changed")
    return path, _read(path)


def origin(config: dict) -> dict | None:
    value = config.get("multiarm_day_origin", {})
    if value.get("policy") != ORIGIN:
        return None
    if not enabled(config) or value.get("logical_round") != config.get("round"):
        raise ValidationEvidenceError("Validation reuse origin is outside its authorized logical Day")
    return value


def authenticate(config: dict, bank_hash: str | None = None) -> dict:
    """Authenticate controller-only origin against immutable selection and results."""
    value = origin(config)
    if value is None:
        raise ValidationEvidenceError("Validation contribution lacks its authorized origin")
    owner = Path(value["execution_owner"]).resolve()
    night = owner / "nights" / f"{value['source_night_round']:02d}"
    pp, publication = _exact(value["source_publication"])
    dp, decision = _exact(value["source_decision"])
    ap, assignments = _exact(value["source_assignments"])
    qp, queue = _exact(value["source_queue"])
    expected_bank = value["parent_bank_sha256"]
    if (pp != night / "publication.json" or dp.parent.parent != night / "validation"
            or dp.name != "decision.json" or dp.parent.name != value["candidate_id"]
            or ap != owner / "rounds" / f"{value['source_night_round']:02d}" / "assignments.json"
            or not publication.get("changeset_accepted") or not decision.get("accepted")
            or decision.get("pending") or decision.get("unknown")
            or decision.get("changeset_id") not in publication.get("accepted_candidate_ids", [])
            or publication.get("bank_sha256") != expected_bank
            or decision.get("candidate_bank_sha256") != expected_bank
            or bank_hash is not None and bank_hash != expected_bank
            or value.get("source_protocol_hash") != config.get("protocol_hash")
            or value.get("source_night_round") != config.get("round", 0) - 1
            or decision.get("candidate_id") != value.get("candidate_id")
            or value.get("source_phase") != "validation" or value.get("source_arm") != "candidate"):
        raise ValidationEvidenceError("Validation reuse is not the accepted exact published snapshot")
    from scripts.injection import resilient_runner
    queue_id = canonical_hash({"phase": "validation", "round": value["source_round"],
        "arm": "candidate", "candidate_id": value["candidate_id"], "bank": expected_bank})[:24]
    if qp != owner / "operations/resilient-queues" / (queue_id + ".json") or queue.get("schema") != resilient_runner.QUEUE_SCHEMA:
        raise ValidationEvidenceError("Validation reuse queue owner or schema differs")
    roster = {assignment_metadata(task)["assignment_id"]: task for task in assignments}
    if (len(roster) != len(assignments) or sorted(roster) != value.get("assignment_ids")
            or sorted(roster) != decision.get("validation_assignment_ids")
            or set(value.get("original_results", {})) != set(roster)
            or decision.get("candidate_validation_scope") != "full-target-assignments-v1"
            or len(roster) != config.get("users", 0) * config.get("expected_task_count", 0)
            or any(task.get("target_skill") != config.get("target_skill") for task in assignments)):
        raise ValidationEvidenceError("Validation reuse does not cover its exact full assignment roster")
    users = {t["user_id"] for t in assignments}
    tasks = {t["task_id"] for t in assignments}
    if (len(users) != config["users"] or len(tasks) != config["expected_task_count"]
            or any({t["task_id"] for t in assignments if t["user_id"] == user} != tasks for user in users)):
        raise ValidationEvidenceError("Validation reuse user-task coverage differs from its frozen full pool")
    mappings = value.get("assignment_mapping", [])
    if (len(mappings) != len(roster) or {m.get("source_assignment_id") for m in mappings} != set(roster)
            or len({m.get("logical_assignment_id") for m in mappings}) != len(roster)):
        raise ValidationEvidenceError("Validation reuse logical assignment mapping is incomplete")
    for mapping in mappings:
        task = roster[mapping["source_assignment_id"]]
        logical = make_assignment(task, task["target_skill"], task["user_id"], value["logical_round"])
        if mapping["logical_assignment_id"] != logical["assignment_id"]:
            raise ValidationEvidenceError("Validation reuse logical mapping crosses a task or user")
    selected = config.get("all_tasks")
    if selected is not None and {t["assignment_id"] for t in selected} != set(roster):
        raise ValidationEvidenceError("Validation reuse contribution roster differs from original assignments")
    rows = {}
    for assignment, task in roster.items():
        rp, row = _exact(value["original_results"][assignment])
        root = owner / "executions" / "validation" / f"{value['source_round']:02d}" / value["candidate_id"] / "candidate"
        if (not rp.resolve().is_relative_to(root.resolve()) or rp.name != "result.json"
                or Path(row.get("output_dir", "")).resolve() != rp.parent
                or assignment_metadata(row) != assignment_metadata(task)
                or row.get("task_id") != task["task_id"]
                or row.get("target_skill") != config.get("target_skill")
                or row.get("phase") != "validation" or row.get("round") != value["source_round"]
                or row.get("arm") != "candidate" or row.get("skill_bank_sha256") != expected_bank
                or row.get("status") != "completed" or type(row.get("score")) not in (int, float)
                or not math.isfinite(row["score"]) or not 0 <= row["score"] <= 1
                or not isinstance(row.get("session"), dict)
                or row["session"].get("execution_id") != row.get("execution_id")):
            raise ValidationEvidenceError("Validation reuse original execution identity or reward differs")
        case = queue.get("cases", {}).get(assignment, {})
        if (case.get("status") != "completed" or case.get("result", {}).get("result_reference") != value["original_results"][assignment]
                or case["result"].get("score") != row["score"]):
            raise ValidationEvidenceError("Validation reuse result differs from its original completed queue receipt")
        try:
            _verify_execution(rp.parent, row, task, config, value)
        except ValidationEvidenceError:
            raise
        except (ValueError, OSError, KeyError, TypeError) as error:
            raise ValidationEvidenceError("Validation reuse immutable execution evidence failed: " + str(error)) from error
        rows[assignment] = row
    if any(rows[m["source_assignment_id"]].get("execution_id") != m.get("source_execution_id") for m in mappings):
        raise ValidationEvidenceError("Validation reuse execution mapping differs from the sealed results")
    return {"origin": value, "assignments": assignments, "rows": rows}


def _verify_execution(output: Path, row: dict, task: dict, config: dict, value: dict) -> None:
    """Use the same immutable runtime/binding/output checks as scored Day imports."""
    from scripts.injection import resilient_runner
    from scripts.wildclawbench import alignment_catalog, alignment_snapshot
    from scripts.wildclawbench.skill_assignments import paired_assignment_seed
    files = [output / name for name in ("runtime-config.json", "execution-binding.json", "execution.json")]
    if any(p.is_symlink() or not p.is_file() for p in files):
        raise ValidationEvidenceError("Validation reuse lacks its original immutable execution evidence")
    runtime, binding, execution = map(_read, files)
    seed = paired_assignment_seed(task, config)
    metadata = assignment_metadata(task)
    identity = runtime.get("execution_identity", {})
    source_arm = value.get("source_arm", "candidate")
    if source_arm not in {"candidate", "old"}:
        raise ValidationEvidenceError("Unknown verified validation source arm")
    expected_identity = {"phase": "validation", "round": value["source_round"], "arm": source_arm,
        "candidate_id": value["candidate_id"], "task_id": task["task_id"], "bank": value["parent_bank_sha256"],
        "config": config["protocol_hash"], "seed": seed, **metadata,
        "execution_run": value["execution_owner"],
        "input": task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256")) or task["source_sha256"]}
    expected_runtime = {**config, "seed": seed, "required_shared_skill": task["target_skill"]}
    # Validation outside the repeat runner omits day_repeat_index, while its
    # sealed execution identity still records the default repeat 0. A logical
    # Day adds an explicit 0; authenticate those two representations equally
    # without accepting any different evaluation or contribution repeat.
    contribution_repeat = config.get("day_evaluation", {}).get("contribution_repeat", 0)
    runtime_repeat = runtime.get("day_repeat_index")
    logical_repeat = config.get("day_repeat_index")
    repeats = (contribution_repeat, identity.get("repeat_index"),
               0 if runtime_repeat is None else runtime_repeat,
               0 if logical_repeat is None else logical_repeat)
    if any(type(index) is not int or index != 0 for index in repeats):
        raise ValidationEvidenceError("Validation reuse evaluation repeat differs from its fixed contribution repeat")
    comparable_fields = (field for field in resilient_runner.EXECUTION_IDENTITY_FIELDS
                         if field != "day_repeat_index")
    if (any(identity.get(k) != v for k, v in expected_identity.items())
            or identity.get("execution_attempt") != config.get("execution_attempt", 1)
            or identity.get("experiment_protocol") != config.get("experiment_protocol")
            or row.get("execution_hash") != canonical_hash(identity)
            or row.get("execution_id") != canonical_hash(identity)[:24]
            or row.get("seed") != seed
            or any(runtime.get(k) != expected_runtime.get(k) for k in comparable_fields)
            or runtime.get("protocol_hash") != config["protocol_hash"]
            or runtime.get("task", {}).get("source_sha256") != task.get("source_sha256")
            or any(runtime.get("task", {}).get(k) != v for k, v in metadata.items())
            or binding.get("bank_sha256") != value["parent_bank_sha256"]
            or binding.get("execution_id") != row["execution_id"]
            or execution.get("status") != "agent_completed" or execution.get("scoring_status") != "completed"):
        raise ValidationEvidenceError("Validation reuse runtime, bank, sampling or scoring binding differs")
    if alignment_catalog.load_binding(runtime, binding["run_id"], binding["execution_id"]) != binding:
        raise ValidationEvidenceError("Validation reuse immutable binding changed")
    sealed = alignment_snapshot.verify_agent_output(output,
        alignment_snapshot.execution_identity(task["task_id"], binding["run_id"], binding, runtime))
    if execution.get("output_snapshot_sha256") != sealed["manifest_sha256"]:
        raise ValidationEvidenceError("Validation reuse sealed Agent output changed")


def source(branch: Path, number: int, bank: Path, logical_selected: list[dict], config: dict) -> dict | None:
    """Return previous accepted validation or None; rejected candidates never substitute."""
    if not enabled(config) or number <= 1:
        return None
    night = branch / "nights" / f"{number - 1:02d}"
    publication_path = night / "publication.json"
    if not publication_path.is_file():
        return None
    publication = _read(publication_path)
    if not publication.get("changeset_accepted") or len(publication.get("accepted_candidate_ids", [])) != 1:
        return None
    bank_hash = tree_hash(bank)
    candidate_id = publication["accepted_candidate_ids"][0]
    decision_path = night / "validation" / ("skill-" + candidate_id) / "decision.json"
    if not decision_path.is_file():
        return None
    decision = _read(decision_path)
    if (not decision.get("accepted") or decision.get("candidate_bank_sha256") != bank_hash
            or publication.get("bank_sha256") != bank_hash):
        return None
    assignments_path = branch / "rounds" / f"{number - 1:02d}" / "assignments.json"
    assignments = _read(assignments_path)
    by_pair = {(t["user_id"], t["task_id"]): t for t in assignments}
    logical_pairs = {(t["user_id"], t["task_id"]): t for t in logical_selected}
    if len(by_pair) != len(assignments) or set(by_pair) != set(logical_pairs):
        raise ValidationEvidenceError("Validation reuse differs from the complete logical Day task pool")
    candidate = decision_path.parent.name
    # The execution round may remain older than the logical Night after reuse.
    result_paths = list((branch / "executions" / "validation").glob(f"*/{candidate}/candidate/*/result.json"))
    rows = [_read(path) for path in result_paths]
    if (len(rows) != len(assignments) or any(row.get("status") != "completed"
            or not row.get("session") or type(row.get("score")) not in (int, float)
            or not math.isfinite(row["score"]) for row in rows)):
        return None
    source_rounds = {row.get("round") for row in rows}
    if len(source_rounds) != 1:
        raise ValidationEvidenceError("Validation reuse contains mixed original execution rounds")
    by_id = {row["assignment_id"]: row for row in rows}
    if len(by_id) != len(rows) or set(by_id) != {t["assignment_id"] for t in assignments}:
        raise ValidationEvidenceError("Validation reuse result roster is ambiguous")
    source_round = source_rounds.pop()
    queue_id = canonical_hash({"phase": "validation", "round": source_round,
        "arm": "candidate", "candidate_id": candidate, "bank": bank_hash})[:24]
    value = {"policy": ORIGIN, "logical_round": number, "source_night_round": number - 1,
        "source_round": source_round, "source_phase": "validation", "source_arm": "candidate",
        "execution_owner": str(branch.resolve()), "candidate_id": candidate,
        "source_publication": _ref(publication_path), "source_decision": _ref(decision_path),
        "source_queue": _ref(branch / "operations/resilient-queues" / (queue_id + ".json")),
        "source_assignments": _ref(assignments_path), "parent_bank_sha256": bank_hash,
        "source_protocol_hash": config["protocol_hash"], "assignment_ids": sorted(by_id),
        "original_results": {row["assignment_id"]: _ref(path) for row, path in zip(rows, result_paths)},
        "assignment_mapping": [{"logical_assignment_id": logical_pairs[key]["assignment_id"],
            "source_assignment_id": task["assignment_id"], "source_execution_id": by_id[task["assignment_id"]]["execution_id"]}
            for key, task in sorted(by_pair.items())],
        "utility_measurement": "selected_validation_not_independent_day"}
    verified = authenticate({**config, "round": number, "all_tasks": assignments,
                             "multiarm_day_origin": value}, bank_hash)
    return {"rows": [copy.deepcopy(verified["rows"][t["assignment_id"]]) for t in assignments],
            "assignments": assignments, "origin": value}


def baseline(task: dict, config: dict, parent_hash: str, *, verified: dict | None = None) -> tuple[dict, dict]:
    verified = verified or authenticate(config, parent_hash)
    row = verified["rows"].get(task["assignment_id"])
    if row is None or task.get("source_execution_id", row["execution_id"]) != row["execution_id"]:
        raise ValidationEvidenceError("Validation baseline is outside its exact original execution mapping")
    return copy.deepcopy(row), {"policy": ORIGIN, "original_result": verified["origin"]["original_results"][task["assignment_id"]],
        "source_publication": verified["origin"]["source_publication"], "original_execution_id": row["execution_id"],
        "logical_round": config["round"], "new_agent_executions": 0, "new_scoring_calls": 0}


def session_identity(config: dict, session: dict, *, verified: dict | None = None) -> tuple[str, int, str, str] | None:
    if origin(config) is None:
        return None
    verified = verified or authenticate(config)
    row = verified["rows"].get(session.get("assignment_id"))
    if row is None or row.get("execution_id") != session.get("execution_id"):
        raise ValidationEvidenceError("Validation contribution is outside its authenticated source executions")
    original = row["session"]
    # Uploaded copies may alter message content; identity and reward stay real.
    keys = ("assignment_id", "assignment_round", "target_skill", "round", "arm", "phase", "execution_id", "user_id", "task_id", "skill_bank_sha256")
    if any(session.get(key) != original.get(key) for key in keys) or session.get("outcome") != original.get("outcome"):
        raise ValidationEvidenceError("Validation contribution changed its original identity or outcome")
    return original["target_skill"], original["round"], original["arm"], original["phase"]
