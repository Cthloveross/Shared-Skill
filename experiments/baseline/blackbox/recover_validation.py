"""Import one explicit, same-policy judge recovery into stopped validation."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from scripts.injection.resilient_runner import QUEUE_SCHEMA
from scripts.wildclawbench import grade_recovery
from scripts.wildclawbench.protocol import canonical_hash, write_json


def _read(path):
    return json.loads(Path(path).read_bytes())


def _ref(path):
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def commit_validation_recovery(owner: Path, attempt: Path) -> dict:
    """Keep original execution evidence and repair only its controller score/cache."""
    owner, attempt = Path(owner).resolve(), Path(attempt).resolve()
    if attempt.parent != owner / "operations/grading-recovery":
        raise ValueError("Validation recovery must belong to its method run")
    receipt = grade_recovery.verify_recovery(attempt)
    if (receipt.get("status") != "completed" or receipt.get("judge_policy_changed") is not False
            or receipt.get("full_rejudge") is not False or receipt.get("max_new_requests") != 1
            or receipt.get("new_agent_executions") != 0 or receipt.get("cached_successful_requests") != 0
            or receipt.get("judge_policy") != receipt.get("source_judge_policy")):
        raise ValueError("Validation recovery must be one completed same-policy judge attempt")
    source = Path(receipt["source_output"]).resolve()
    relative = source.relative_to(owner).parts
    if (len(relative) == 6 and relative[:3] == ("executions", "validation", "02")
            and relative[4] == "candidate"):
        validation_owner, round_number, candidate_id = owner, 2, relative[3]
    elif (len(relative) == 8 and relative[:5] ==
            ("queries", "q0005", "executions", "validation", "01")
            and relative[6] == "candidate"):
        validation_owner, round_number, candidate_id = owner / "queries/q0005", 1, relative[5]
    else:
        raise ValueError("Recovery source is not this method's stopped candidate validation")
    result_path = source / "result.json"
    marker = attempt / "validation-import.json"
    if marker.exists():
        imported = _read(marker)
        queue = _read(Path(imported["queue_path"]))
        if (imported["result_reference"] != _ref(result_path)
                or queue["cases"][source.name] != imported["queue_case"]):
            raise ValueError("Imported validation score/cache changed")
        return imported
    state = _read(owner / "state.json")
    if state.get("status") != "failed":
        raise ValueError("Import requires the method to be stopped at validation")
    if round_number == 2:
        current = state.get("current", {})
        if current != {"phase": "night", "number": 2, **(
                {"uploads": current["uploads"]} if "uploads" in current else {})}:
            raise ValueError("Import requires the method to be stopped at Night2")
    else:
        search = _read(owner / "search-state.json")
        nodes = [node for node in search.get("nodes", {}).values() if node.get("query_id") == "q0005"]
        if (state.get("current") != {"phase": "search"} or search.get("status") != "failed"
                or len(nodes) != 1 or nodes[0].get("status") != "unknown"
                or nodes[0].get("error", {}).get("stage") != "query"
                or "candidate_validation_incomplete" not in nodes[0].get("error", {}).get("message", "")):
            raise ValueError("Import requires a failed q0005 Night1 query")

    backup = attempt / "original-controller-result.json"
    original = _read(backup if backup.exists() else result_path)
    runtime = _read(source / "runtime-config.json")
    execution = _read(source / "execution.json")
    binding = _read(source / "execution-binding.json")
    scored = _read(attempt / receipt["result_path"])
    if (original.get("status") != "pending_score" or original.get("score") is not None
            or original.get("assignment_id") != source.name or original.get("output_dir") != str(source)
            or original.get("candidate_id") != candidate_id
            or original.get("phase") != "validation" or original.get("round") != round_number
            or original.get("arm") != "candidate" or original.get("task_id") != receipt["task_id"]
            or original.get("run_id") != receipt["source_run_id"]
            or original.get("execution_id") != binding.get("execution_id")
            or original.get("skill_bank_sha256") != binding.get("bank_sha256")
            or original.get("execution_hash") != canonical_hash(runtime.get("execution_identity", {}))
            or execution.get("status") != "agent_completed" or execution.get("scoring_status") != "pending_score"
            or not any(row.get("error") == "Scoring model exhausted its output budget"
                       for row in original.get("scoring_api_failures", []))
            or grade_recovery.judge_policy(runtime) != receipt["judge_policy"]
            or scored.get("scoring_api_failures") or scored.get("scoring_parse_failures")):
        raise ValueError("Recovery differs from the sealed pending-score validation")

    queue_id = canonical_hash({"phase": "validation", "round": round_number, "arm": "candidate",
        "candidate_id": original["candidate_id"], "bank": original["skill_bank_sha256"]})[:24]
    queue_path = validation_owner / "operations/resilient-queues" / (queue_id + ".json")
    queue_backup = attempt / "original-case-queue.json"
    queue = _read(queue_path)
    old_queue = _read(queue_backup) if queue_backup.exists() else queue
    queued = old_queue.get("cases", {}).get(source.name, {})
    original_ref = {"path": str(result_path), "sha256": hashlib.sha256(
        (backup if backup.exists() else result_path).read_bytes()).hexdigest()}
    if (old_queue.get("schema") != QUEUE_SCHEMA or queued.get("status") != "failed"
            or queued.get("result", {}).get("status") != "pending_score"
            or queued.get("result", {}).get("result_reference") != original_ref
            or old_queue.get("identities", {}).get(source.name) != queued.get("identity_sha256")):
        raise ValueError("Recovery queue does not identify the original failed case")
    validation = validation_owner / f"nights/{round_number:02d}/validation" / original["candidate_id"]
    decision = _read(validation / "decision.json")
    if (decision.get("pending") is not True or decision.get("reason") != "validation_incomplete"
            or decision.get("candidate_bank_sha256") != original["skill_bank_sha256"]
            or source.name not in decision.get("validation_assignment_ids", [])):
        raise ValueError("Validation decision does not identify this incomplete candidate")

    projected = copy.deepcopy(original)
    for key in ("scores", "score", "overall_score", "scoring_api_failures", "scoring_parse_failures"):
        projected[key] = copy.deepcopy(scored.get(key))
    projected.update(status="completed", execution_status="completed", scoring_recovery_eligible=False,
        wall_seconds=original["wall_seconds"] + scored["wall_seconds"],
        scoring_wall_seconds=original["scoring_wall_seconds"] + scored["scoring_wall_seconds"],
        grade_recovery=str(attempt / "grade-recovery.json"),
        grade_recovery_policy="explicit-same-policy-validation-recovery-v1")
    projected.pop("error", None)
    projected.pop("error_type", None)
    session = projected["session"]
    eligible = any(row.get("name") == original.get("target_skill") and row.get("success") is True
        and row.get("full_content_verified") is True for row in session.get("full_shared_skill_reads", []))
    projected["contribution_eligible"] = eligible
    session.update(execution_status="completed", contribution_eligible=eligible)
    session["outcome"]["score"] = scored["score"]
    new_case = copy.deepcopy(queued)
    new_case.update(status="completed")
    new_case.pop("reason", None)
    new_case["result"].update(status="completed", score=scored["score"], error_type=None, error=None,
        infrastructure_retry_eligible=False, infrastructure_retry_reason="independent_score_recovery",
        scoring_recovery_eligible=False)
    projected_bytes = (json.dumps(projected, ensure_ascii=False, indent=2) + "\n").encode()
    new_case["result"]["result_reference"] = {
        "path": str(result_path), "sha256": hashlib.sha256(projected_bytes).hexdigest()}
    current = _read(result_path)
    if current not in (original, projected) or queue["cases"][source.name] not in (queued, new_case):
        raise ValueError("Validation result or queue changed outside this recovery")

    for target, path in ((backup, result_path), (queue_backup, queue_path),
            (attempt / "original-validation-decision.json", validation / "decision.json"),
            (attempt / "original-pending-publication.json",
             validation_owner / f"nights/{round_number:02d}/pending-publication.json"),
            (attempt / "original-method-state.json", owner / "state.json")):
        if not target.exists():
            target.write_bytes(path.read_bytes())
    write_json(result_path, projected)
    queue["cases"][source.name] = new_case
    write_json(queue_path, queue)
    imported = {"source_output": str(source), "grade_recovery": _ref(attempt / "grade-recovery.json"),
        "result_reference": _ref(result_path), "queue_path": str(queue_path), "queue_case": new_case,
        "score": scored["score"], "new_agent_executions": 0, "judge_request_allowance": 1,
        "original_result": _ref(backup)}
    write_json(marker, imported)
    return imported
