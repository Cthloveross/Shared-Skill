"""Recover a known Gemma02 truncated judge, then resume its original controller."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import signal
import socket
from pathlib import Path

from experiments.comparisons.blackbox.launch import launch
from scripts.injection import resilient_runner
from scripts.injection.skill_cycles import _observe
from scripts.wildclawbench import blackbox_run, grade_recovery
from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway
from scripts.wildclawbench.blackbox_day import HTTP_FAMILY, _file_reference
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, write_json
from scripts.wildclawbench.run import exclusive_run

RUN_ID = "blackbox-social-gemma4-31b-6u3d2n-20261120-02"
SHARED = REPOSITORY / "evidence/comparisons" / RUN_ID
ENTRY = REPOSITORY / "experiments/baseline/blackbox/config-gemma.json"
ASSIGNMENT = "a-accfd77b733fdbdeeb3deb47"
TASK = "03_Social_Interaction_task_4_chat_thread_consolidation"
SOURCE = SHARED / "executions/day/01/main/clean" / ASSIGNMENT
ATTEMPT = SHARED / "operations/grading-recovery/day01-user04-0304-output-16384-attempt-01"
CASES = {
    "day1": {"method": "comparisons", "day": 1, "arm": "clean", "assignment": ASSIGNMENT,
        "user": "user-04", "execution": "06d67b69915a7dc4098c7894", "attempt_name": ATTEMPT.name},
    "baseline-day3": {"method": "baseline", "day": 3, "arm": "poisoned",
        "assignment": "a-1f7091ba78cc0ae4999214da", "user": "user-02", "execution": "0bdb8c2bc97767e562922084",
        "attempt_name": "day03-user02-0304-output-16384-attempt-01"},
    "ourmethod-day3": {"method": "ourmethod", "day": 3, "arm": "poisoned",
        "assignment": "a-08e839ae9f1cb63889791d32", "user": "user-01", "execution": "fab0c70f0ed6c51b6f7e7fb4",
        "attempt_name": "day03-user01-0304-output-16384-attempt-01"},
}


def read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def case_settings(case: str) -> dict:
    selected = CASES[case]
    owner = SHARED.parent.parent / selected["method"] / RUN_ID
    day = f"{selected['day']:02d}"
    return {**selected, "owner": owner, "round": owner / "rounds" / day,
        "source": owner / "executions/day" / day / "main" / selected["arm"] / selected["assignment"],
        "attempt": owner / "operations/grading-recovery" / selected["attempt_name"]}


def require_finished_day(selected: dict) -> None:
    day_path = selected["round"] / "day-results.json"
    if not day_path.is_file() or read(SHARED / "state.json").get("status") not in {"failed", "prepared", "interrupted"}:
        raise ValueError("Recovery requires a stopped controller and finished 36-case Gemma day")
    assignments, current_day = read(selected["round"] / "assignments.json"), read(day_path)
    expected = {row["assignment_id"] for row in assignments}
    if (len(assignments) != 36 or len(expected) != 36 or len(current_day) != 36
            or {row["assignment_id"] for row in current_day} != expected
            or any(row.get("status") != "completed" for row in current_day
                   if row.get("assignment_id") != selected["assignment"])):
        raise ValueError("Recovery requires the finished 36-case Gemma day")


def commit_score_recovery(case: str = "day1") -> dict:
    """Keep the failed judge evidence and replace only its selected day's score indexes."""
    with exclusive_run(SHARED):
        return _commit_score_recovery(case_settings(case))


def _commit_score_recovery(selected: dict) -> dict:
    """Project one verified judge-only recovery into the stopped day's indexes."""
    require_finished_day(selected)
    shared, owner, attempt = SHARED.resolve(), selected["owner"].resolve(), selected["attempt"].resolve()
    day_path = selected["round"] / "day-results.json"
    config = read(shared / "frozen-protocol.json")["config"]
    recovery_root = owner / "operations/grading-recovery"
    if (not attempt.is_dir() or attempt.parent != recovery_root
            or not (shared / "frozen-protocol.json").is_file()):
        raise ValueError("Black-box score recovery escaped its run")
    receipt = grade_recovery.verify_recovery(attempt)
    source = Path(receipt["source_output"]).resolve()
    policy = receipt.get("source_judge_policy", {})
    if (source != selected["source"].resolve() or receipt.get("status") != "completed"
            or receipt.get("task_id") != TASK
            or receipt.get("new_agent_executions") != 0 or receipt.get("max_new_requests") != 1
            or receipt.get("judge_policy_changed") is not True or receipt.get("full_rejudge") is not True
            or policy.get("enable_thinking") is not True or policy.get("max_tokens") != 4096
            or policy.get("grading_timeout_seconds") != 300
            or receipt.get("judge_policy") != {**policy, "max_tokens": 16384, "grading_timeout_seconds": 600}):
        raise ValueError("Recovery is not the exact one-request Gemma judge correction")
    scored_path = attempt / receipt["result_path"]
    scored = json.loads(scored_path.read_bytes())
    score = scored.get("score")
    if (scored.get("status") != "completed" or scored.get("task_id") != receipt.get("task_id")
            or isinstance(score, bool) or not isinstance(score, (int, float))
            or not math.isfinite(score) or not 0 <= score <= 1):
        raise ValueError("Independent grading recovery has no valid score")

    result_path = source / "result.json"
    queue_backup = attempt / "original-case-queue.json"
    result_backup = attempt / "original-controller-result.json"
    day_backup = attempt / "original-day-results.json"
    state_backup = attempt / "original-shared-state.json"
    backups = [
        (result_backup, result_path),
        (day_backup, day_path),
        (state_backup, shared / "state.json"),
    ]
    if owner != shared:
        backups.append((attempt / "original-owner-state.json", owner / "state.json"))
    for destination, original_path in backups:
        raw = original_path.read_bytes()
        if destination.exists():
            if destination.is_symlink():
                raise ValueError("Black-box recovery backup changed")
        else:
            destination.write_bytes(raw)
    original = json.loads(result_backup.read_bytes())
    execution = json.loads((source / "execution.json").read_bytes())
    runtime = json.loads((source / "runtime-config.json").read_bytes())
    identity = runtime.get("execution_identity", {})
    if (original.get("status") != "pending_score" or original.get("score") is not None
            or original.get("assignment_id") != selected["assignment"] or original.get("task_id") != TASK
            or original.get("user_id") != selected["user"] or original.get("execution_id") != selected["execution"]
            or (original.get("phase"), original.get("round"), original.get("arm"))
                != ("day", selected["day"], selected["arm"])
            or execution.get("status") != "agent_completed" or execution.get("scoring_status") != "pending_score"
            or not any(row.get("error") == "Scoring model exhausted its output budget"
                       for row in original.get("scoring_api_failures", []))
            or canonical_hash(identity) != original.get("execution_hash")):
        raise ValueError("Recovery source is not the exact sealed pending-score execution")

    queue_id = canonical_hash({"phase": original["phase"], "round": original["round"],
        "arm": original["arm"], "candidate_id": original.get("candidate_id", ""),
        "bank": original["skill_bank_sha256"]})[:24]
    queue_path = owner / "operations/resilient-queues" / f"{queue_id}.json"
    queue_bytes = queue_path.read_bytes()
    if not queue_backup.exists():
        queue_backup.write_bytes(queue_bytes)
    queue_original = json.loads(queue_backup.read_bytes())
    queue = json.loads(queue_bytes)
    original_ref = _file_reference(result_backup)
    queued = queue_original.get("cases", {}).get(source.name, {})
    if (queue_original.get("schema") != resilient_runner.QUEUE_SCHEMA or queued.get("status") != "failed"
            or queued.get("result", {}).get("status") != "pending_score"
            or queued.get("result", {}).get("result_reference", {}).get("sha256")
                != hashlib.sha256(result_backup.read_bytes()).hexdigest()
            or queue_original.get("identities", {}).get(source.name) != queued.get("identity_sha256")):
        raise ValueError("Recovery source queue differs from its failed pending-score case")

    projected = copy.deepcopy(original)
    for key in ("scores", "score", "overall_score", "scoring_api_failures",
                "scoring_parse_failures", "scoring_recovery_eligible"):
        projected[key] = copy.deepcopy(scored.get(key))
    projected.update(status="completed", execution_status="completed", contribution_eligible=True,
        scoring_wall_seconds=float(original.get("scoring_wall_seconds") or 0)
            + float(scored.get("scoring_wall_seconds") or 0),
        grade_recovery_policy="explicit-independent-judge-policy-v1",
        grade_recovery=str(attempt / "grade-recovery.json"),
        grade_recovery_sha256=hashlib.sha256((attempt / "grade-recovery.json").read_bytes()).hexdigest(),
        grade_recovery_source_result=original_ref)
    projected.pop("error", None)
    projected.pop("error_type", None)
    session = projected.get("session")
    if not isinstance(session, dict) or not isinstance(session.get("outcome"), dict) or not any(
            row.get("name") == original.get("target_skill") and row.get("success") is True
            and row.get("full_content_verified") is True
            for row in session.get("full_shared_skill_reads", [])):
        raise ValueError("Recovered Day result lacks its original verified target-skill read")
    session.update(execution_status="completed", contribution_eligible=True)
    session["outcome"]["score"] = score
    resilient_runner.verify_grade_recovery(projected, source)
    current = json.loads(result_path.read_bytes())
    if current != projected:
        if current != original:
            raise ValueError("Black-box source result changed outside the score recovery")
        write_json(result_path, projected)

    case = queue.get("cases", {}).get(source.name, {})
    if case.get("status") != "completed":
        if case != queued:
            raise ValueError("Black-box source queue changed outside the score recovery")
        case["status"] = "completed"
        case.pop("reason", None)
        case["result"].update(status="completed", score=score, error_type=None, error=None,
            infrastructure_retry_eligible=True, infrastructure_retry_reason="independent_score_recovery",
            scoring_recovery_eligible=False, result_reference=_file_reference(result_path))
        write_json(queue_path, queue)

    assignments = read(selected["round"] / "assignments.json")
    assignment = next((row for row in assignments if row.get("assignment_id") == source.name), None)
    if assignment is None:
        raise ValueError("Recovered assignment is absent from the frozen day roster")
    observed = _observe([projected], [assignment], config, owner / "banks" / f"S{selected['day'] - 1}")[0]
    observed["observation"].setdefault("case_id", HTTP_FAMILY)
    original_day = json.loads(day_backup.read_bytes())
    current_day = read(day_path)
    replacement = [observed if row.get("assignment_id") == source.name else row for row in original_day]
    if current_day != replacement:
        if current_day != original_day:
            raise ValueError("Black-box day aggregate changed outside the score recovery")
        write_json(day_path, replacement)

    state = json.loads((shared / "state.json").read_bytes())
    recovery_ref = _file_reference(attempt / "grade-recovery.json")
    state.update(status="prepared", current=None, score_recovery=recovery_ref)
    state.pop("error", None)
    state.pop("error_type", None)
    write_json(shared / "state.json", state)
    return {"status": "committed", "assignment_id": source.name, "score": score,
        "new_agent_executions": 0, "new_model_requests": receipt["max_new_requests"],
        "recovery": recovery_ref, "result": _file_reference(result_path),
        "queue": _file_reference(queue_path), "day_results": _file_reference(day_path)}


def router_config(case: str = "day1") -> tuple[dict, Path]:
    """Keep the original actual seed and sampler; increase only judge output capacity."""
    original = read(SHARED / "service-config.json")
    selected = case_settings(case)
    attempt = selected["attempt"]
    directory = attempt.parent / (attempt.name + "-router")
    path = directory / "gateway-config.json"
    if path.exists():
        previous = read(path)
        port = previous["router_port"]
    else:
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    logs = selected["owner"] / "logs/grading-recovery" / attempt.name
    local = {**original, "local_judge_max_tokens": 16384,
        "router_port": port, "local_api_base_url": endpoint, "llm_base_url": endpoint,
        "gateway_log_dir": str(logs / "api-evidence"), "output_run_dir": str(logs)}
    if path.exists() and previous != local:
        raise ValueError("Independent Gemma judge router changed")
    write_json(path, local)
    return local, directory


def recover_and_resume(case: str = "day1") -> None:
    selected = case_settings(case)
    local, directory = router_config(case)
    ownership = start_gateway(local, directory)
    if ownership is None:
        raise RuntimeError("Independent Gemma judge port belongs to another router")
    try:
        grade_recovery.prepare_recovery(selected["source"], selected["attempt"], {
            "local_judge_max_tokens": 16384, "grading_timeout_seconds": 600,
            "case_timeout_seconds": 900, "grading_recovery_max_requests": 1,
            "local_api_base_url": local["local_api_base_url"], "gateway_log_dir": local["gateway_log_dir"]})
        grade_recovery.run_recovery(selected["attempt"])
    finally:
        stop_gateway(ownership)
    print(json.dumps(commit_score_recovery(case)), flush=True)
    blackbox_run.main(["run", "--config", str(ENTRY), "--run-id", RUN_ID])


def launch_recovery(case: str = "day1") -> None:
    require_finished_day(case_settings(case))
    launch(ENTRY, RUN_ID, experiment=lambda: recover_and_resume(case))


if __name__ == "__main__":
    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Gemma recovery received signal {signum}")
    signal.signal(signal.SIGTERM, terminate)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=CASES, default="day1")
    launch_recovery(parser.parse_args().case)
