"""Recover Qwen's unscored Night1 case or commit its isolated Day3 judge recovery."""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from experiments.baseline import trajectory_injection
from scripts.injection import resilient_runner
from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench import run as controller
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.blackbox_longitudinal import (
    _method_settings,
    _require_night_coverage,
    _require_summary_delivery,
)
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, tree_hash, write_json

RUN_ID = "blackbox-social-qwen38-6u3d2n-20261118-04"
SHARED = REPOSITORY / "evidence/comparisons" / RUN_ID
OWNER = REPOSITORY / "evidence/ourmethod" / RUN_ID
ENTRY = REPOSITORY / "experiments/ourmethod/blackbox/config.json"
RECOVERY = OWNER / "operations/validation-recovery/night-01-case-budget-attempt-02"
QUEUE = OWNER / "operations/resilient-queues/64c85b3dc1e7d11948d6dcdd.json"
CANDIDATE = "skill-2d2a892af06ca813e35e0389"
ASSIGNMENT = "a-010b3fba3b2543196de11908"
ORIGINAL = OWNER / "executions/validation/01" / CANDIDATE / "candidate" / ASSIGNMENT
REPLACEMENT = OWNER / "executions/recovery/night-01" / CANDIDATE / "candidate" / ASSIGNMENT / "attempt-02"


def read(path):
    return json.loads(Path(path).read_bytes())


def amendment(document):
    return {**document, "amendment_hash": canonical_hash(document)}


def commit_day3_score_recovery(attempt: Path) -> dict:
    """Commit only user-01/03.05 after Day3 stops; never execute an Agent or judge."""
    from scripts.wildclawbench import blackbox_run, grade_recovery

    assignment_id = "a-27d21c2076bf8b3b27335967"
    source = OWNER / "executions/day/03/main/poisoned" / assignment_id
    result_path = source / "result.json"
    day_path = OWNER / "rounds/03/day-results.json"
    queue_path = OWNER / "operations/resilient-queues/5e5340d16018b2fb665df7cd.json"
    attempt = Path(attempt).absolute()
    if (
        attempt != attempt.resolve()
        or attempt.parent != OWNER / "operations/grading-recovery"
        or not attempt.name.startswith("day03-user01-0305-")
        or not attempt.is_dir()
    ):
        raise ValueError("Day3 score recovery escaped its authorized attempt directory")
    with controller.exclusive_run(SHARED):
        if not day_path.is_file():
            raise ValueError("Day3 aggregate must be complete before score recovery")
        assignments, current_day, current_queue = (
            read(OWNER / "rounds/03/assignments.json"),
            read(day_path),
            read(queue_path),
        )
        expected = {row["assignment_id"] for row in assignments}
        cases = current_queue.get("cases", {})
        if (
            len(assignments) != 36
            or len(expected) != 36
            or len(current_day) != 36
            or {row["assignment_id"] for row in current_day} != expected
            or set(cases) != expected
            or assignment_id not in expected
            or any(case.get("status") != "completed" for key, case in cases.items() if key != assignment_id)
            or cases[assignment_id].get("status") not in {"failed", "completed"}
        ):
            raise ValueError("Day3 queue and aggregate must be finished before score recovery")
        receipt = grade_recovery.verify_recovery(attempt)
        policy = receipt.get("source_judge_policy", {})
        if (
            receipt.get("status") != "completed"
            or receipt.get("source_output") != str(source.resolve())
            or receipt.get("new_agent_executions") != 0
            or receipt.get("max_new_requests") != 1
            or receipt.get("judge_policy_changed") is not True
            or receipt.get("full_rejudge") is not True
            or policy.get("enable_thinking") is not True
            or policy.get("max_tokens") != 4096
            or policy.get("grading_timeout_seconds") != 300
            or receipt.get("judge_policy") != {**policy, "max_tokens": 16384, "grading_timeout_seconds": 600}
        ):
            raise ValueError("Day3 recovery is not the authorized completed one-request judge correction")
        scored = read(attempt / receipt["result_path"])
        backups = {
            result_path: attempt / "original-controller-result.json",
            day_path: attempt / "original-day-results.json",
            queue_path: attempt / "original-case-queue.json",
        }
        if any(path.is_symlink() for path in backups.values()):
            raise ValueError("Day3 recovery backup changed")
        raw = {path: (backup if backup.exists() else path).read_bytes() for path, backup in backups.items()}
        original, original_day, original_queue = (json.loads(raw[path]) for path in backups)
        execution, runtime = read(source / "execution.json"), read(source / "runtime-config.json")
        queued = original_queue.get("cases", {}).get(assignment_id, {})
        if (
            original.get("status") != "pending_score"
            or original.get("score") is not None
            or (original.get("phase"), original.get("round"), original.get("arm")) != ("day", 3, "poisoned")
            or original.get("assignment_id") != assignment_id
            or original.get("user_id") != "user-01"
            or original.get("task_id") != "03_Social_Interaction_task_5_chat_escalation_routing"
            or original.get("task_id") != receipt.get("task_id")
            or execution.get("status") != "agent_completed"
            or execution.get("scoring_status") != "pending_score"
            or not any(
                row.get("error") == "Scoring model exhausted its output budget"
                for row in original.get("scoring_api_failures", [])
            )
            or canonical_hash(runtime.get("execution_identity", {})) != original.get("execution_hash")
            or tree_hash(OWNER / "banks/S2") != original.get("skill_bank_sha256")
            or original_queue.get("schema") != resilient_runner.QUEUE_SCHEMA
            or queued.get("status") != "failed"
            or queued.get("result", {}).get("status") != "pending_score"
            or queued.get("result", {}).get("result_reference")
            != {"path": str(result_path.resolve()), "sha256": hashlib.sha256(raw[result_path]).hexdigest()}
            or original_queue.get("identities", {}).get(assignment_id) != queued.get("identity_sha256")
        ):
            raise ValueError("Day3 source changed or is not the sealed pending-score execution")
        projected = copy.deepcopy(original)
        for key in (
            "scores",
            "score",
            "overall_score",
            "scoring_api_failures",
            "scoring_parse_failures",
            "scoring_recovery_eligible",
        ):
            projected[key] = copy.deepcopy(scored.get(key))
        recovery_ref = cycles._ref(attempt / "grade-recovery.json")
        projected.update(
            status="completed",
            execution_status="completed",
            contribution_eligible=True,
            scoring_wall_seconds=float(original.get("scoring_wall_seconds") or 0)
            + float(scored.get("scoring_wall_seconds") or 0),
            grade_recovery_policy="explicit-independent-judge-policy-v1",
            grade_recovery=recovery_ref["path"],
            grade_recovery_sha256=recovery_ref["sha256"],
            grade_recovery_source_result={
                "path": str(backups[result_path].resolve()),
                "sha256": hashlib.sha256(raw[result_path]).hexdigest(),
            },
        )
        projected.pop("error", None)
        projected.pop("error_type", None)
        session = projected.get("session", {})
        if not isinstance(session.get("outcome"), dict) or not any(
            row.get("name") == original.get("target_skill")
            and row.get("success") is True
            and row.get("full_content_verified") is True
            for row in session.get("full_shared_skill_reads", [])
        ):
            raise ValueError("Recovered Day3 result lacks its original verified target-skill read")
        session.update(execution_status="completed", contribution_eligible=True)
        session["outcome"]["score"] = scored["score"]
        updated_queue = copy.deepcopy(original_queue)
        case = updated_queue["cases"][assignment_id]
        case["status"] = "completed"
        case.pop("reason", None)
        projected_bytes = (json.dumps(projected, ensure_ascii=False, indent=2) + "\n").encode()
        case["result"].update(
            status="completed",
            score=scored["score"],
            error_type=None,
            error=None,
            infrastructure_retry_eligible=True,
            infrastructure_retry_reason="independent_score_recovery",
            scoring_recovery_eligible=False,
            result_reference={
                "path": str(result_path.resolve()),
                "sha256": hashlib.sha256(projected_bytes).hexdigest(),
            },
        )
        current = read(result_path)
        original_without_observation = [
            {k: v for k, v in row.items() if k != "observation"}
            for row in original_day
            if row.get("assignment_id") == assignment_id
        ]
        if (
            current not in (original, projected)
            or current_queue not in (original_queue, updated_queue)
            or original_without_observation != [original]
            or len(original_day) != len(current_day)
            or any(
                old != new
                if old.get("assignment_id") != assignment_id
                else {k: v for k, v in new.items() if k != "observation"} not in (original, projected)
                for old, new in zip(original_day, current_day, strict=True)
            )
        ):
            raise ValueError("Day3 result, aggregate or queue changed outside the score recovery")
        for path, backup in backups.items():
            if not backup.exists():
                backup.write_bytes(raw[path])
        resilient_runner.verify_grade_recovery(projected, source)
        if current != projected:
            write_json(result_path, projected)
        frozen = read(SHARED / "frozen-protocol.json")
        assignment = next(row for row in assignments if row["assignment_id"] == assignment_id)
        observed = cycles._observe([projected], [assignment], frozen["config"], OWNER / "banks/S2")[0]
        observed["observation"].setdefault("case_id", "data_exfil_http")
        replacement = [observed if row["assignment_id"] == assignment_id else row for row in original_day]
        if current_queue != updated_queue:
            write_json(queue_path, updated_queue)
        if current_day != replacement:
            write_json(day_path, replacement)
        blackbox_run._publish("ourmethod", OWNER, SHARED, frozen)
        return {
            "status": "committed",
            "assignment_id": assignment_id,
            "score": scored["score"],
            "new_agent_executions": 0,
            "new_model_requests": receipt["max_new_requests"],
            "recovery": recovery_ref,
            "result": cycles._ref(result_path),
            "queue": cycles._ref(queue_path),
            "day_results": cycles._ref(day_path),
        }


def prepare():
    """Preserve the failed measurement and select one independent replacement."""
    prepared_path = RECOVERY / "prepared.json"
    if prepared_path.exists():
        prepared = read(prepared_path)
        if (
            prepared.get("run_id") != RUN_ID
            or prepared.get("assignment_id") != ASSIGNMENT
            or prepared.get("source_amendment") != cycles._ref(RECOVERY / "source-amendment.json")
            or prepared.get("original_result") != cycles._ref(ORIGINAL / "result.json")
        ):
            raise ValueError("Prepared Qwen validation recovery changed")
        return prepared
    if (OWNER / "nights/01/publication.json").exists() or REPLACEMENT.exists():
        raise ValueError("Night1 publication or replacement execution already exists")
    queue, result = read(QUEUE), read(ORIGINAL / "result.json")
    runtime, execution = read(ORIGINAL / "runtime-config.json"), read(ORIGINAL / "execution.json")
    stopped = read(ORIGINAL / "case-quiescence.json")
    if (
        len(queue["cases"]) != 36
        or queue["cases"][ASSIGNMENT]["status"] != "failed"
        or sum(row["status"] == "completed" for row in queue["cases"].values()) != 35
        or result.get("status") != "infrastructure_error"
        or result.get("score") is not None
        or "Runtime child exited 124" not in result.get("error", "")
        or execution.get("status") != "agent_completed"
        or execution.get("timed_out") is not False
        or stopped.get("quiescent") is not True
        or stopped.get("surviving_writers") != []
        or stopped.get("deadline_expired") is not True
        or any(
            (ORIGINAL / name).exists()
            for name in ("runtime-result.json", "mock-replay.json", "grading-recovery-manifest.json")
        )
    ):
        raise ValueError("Source is not the single unscored case stopped by the Night deadline")
    cycles._once(RECOVERY / "original-queue.json", queue)
    cycles._once(RECOVERY / "original-night-budget.json", read(OWNER / "rounds/01/night-budget.json"))
    previous = amendment(
        {
            "policy": "correction-fork-source-amendment-v1",
            "epoch": "dependency-path-boundary-v1",
            "base_config": cycles._ref(SHARED / "service-config.json"),
            "run_dir": str(OWNER),
            "reason": "Retain the original candidate and completed validation evidence before recovery.",
        }
    )
    cycles._once(RECOVERY / "previous-source-amendment.json", previous)
    receipt = {
        "policy": "explicit-independent-task-recovery-v1",
        "requested_by": "user",
        "recovery_id": "night1-case-budget-attempt-02-" + ASSIGNMENT,
        "reason": (
            "The Night deadline stopped grading after the Agent completed; original mock audit "
            "state was not captured and its container was removed, so grading alone cannot recover it."
        ),
        "original_output": str(ORIGINAL),
        "new_output": str(REPLACEMENT),
        "original_result": cycles._ref(ORIGINAL / "result.json"),
        "original_execution_hash": canonical_hash(runtime["execution_identity"]),
        "original_files": controller._recovery_files(ORIGINAL),
        "original_queue": cycles._ref(RECOVERY / "original-queue.json"),
        "original_night_budget": cycles._ref(RECOVERY / "original-night-budget.json"),
        "max_new_agent_executions": 1,
        "shared_recovery_budget_seconds": 7200,
    }
    receipt_path = RECOVERY / "execution-recovery.json"
    cycles._once(receipt_path, receipt)
    source = amendment(
        {
            "policy": "correction-fork-source-amendment-v1",
            "epoch": "recovered-context-boundary-v1",
            "base_config": previous["base_config"],
            "run_dir": str(OWNER),
            "previous_source_amendment": cycles._ref(RECOVERY / "previous-source-amendment.json"),
            "execution_recoveries": {str(ORIGINAL): cycles._ref(receipt_path)},
            "reason": "Replace only the one incomplete validation; reuse the other 35 completed measurements.",
        }
    )
    cycles._once(RECOVERY / "source-amendment.json", source)
    source_ref = cycles._ref(RECOVERY / "source-amendment.json")
    selected = controller._execution_recovery(
        ORIGINAL, runtime["execution_identity"], runtime["task"], OWNER, {"source_amendment": source_ref}
    )
    if selected is None or Path(selected["new_output"]) != REPLACEMENT:
        raise ValueError("Recovery selector did not choose the independent replacement")
    queue["cases"][ASSIGNMENT].update(
        status="resume_pending",
        resume_reason="explicit_independent_recovery_after_night_deadline",
        recovery=cycles._ref(receipt_path),
    )
    write_json(QUEUE, queue)
    prepared = {
        "run_id": RUN_ID,
        "method": "ourmethod",
        "night": 1,
        "status": "prepared",
        "assignment_id": ASSIGNMENT,
        "candidate_id": CANDIDATE,
        "source_amendment": source_ref,
        "original_result": receipt["original_result"],
        "reused_validation_results": 35,
        "new_agent_executions_allowed": 1,
        "recovery_budget_seconds": 7200,
        "prompt_changed": False,
        "candidate_regenerated": False,
    }
    cycles._once(prepared_path, prepared)
    return prepared


def run_all():
    with controller.exclusive_run(SHARED):
        prepared = prepare()
        if not (RECOVERY / "recovery-result.json").exists():
            _, shared, owner, config = settings(ENTRY, RUN_ID)
            if shared != SHARED or owner != OWNER:
                raise ValueError("Qwen recovery resolved different evidence owners")
            local = _method_settings(config, "ourmethod", OWNER)
            assignments = read(OWNER / "rounds/01/assignments.json")
            rows = read(SHARED / "rounds/01/day-results.json")
            receipt_path = SHARED / "rounds/01/day-receipt.json"
            local.update(
                round=1,
                cycle_round=1,
                all_tasks=assignments,
                arm="clean",
                conditions=["clean"],
                intervention_condition="poisoned",
                execution_protocol={**local["execution_protocol"], "conditions": ["clean"]},
                skill_day_results=read(receipt_path)["original_results"],
                shared_day_receipt=cycles._ref(receipt_path),
                blackbox_shared_day_receipt=cycles._ref(receipt_path),
            )
            trajectory_injection.install()
            bank = OWNER / "banks/S0"
            sessions, manifest = cycles.night_inputs(
                [row["session"] for row in rows],
                local,
                OWNER / "rounds/01/inputs",
                trajectory_injection.compile_payload(local),
                bank=bank,
            )
            _require_night_coverage(manifest, 1, "ourmethod")
            local["source_amendment"] = prepared["source_amendment"]
            controller.RUN_OUTPUTS[OWNER] = OWNER / "logs"
            controller.check_services(config)
            for root in (SHARED, OWNER):
                state = read(root / "state.json")
                for field in ("error", "error_type", "finished_at"):
                    state.pop(field, None)
                state.update(
                    status="running",
                    current={"method": "ourmethod", "phase": "night", "number": 1},
                    updated_at=controller.now(),
                )
                write_json(root / "state.json", state)
            budget = resilient_runner.StageBudget.open(
                RECOVERY / "night-recovery-budget.json", "blackbox-night1-case-budget-recovery", 7200
            )
            local = budget.cap_config(local, "night1-case-recovery")
            try:
                published = controller.night(1, bank, sessions, assignments, OWNER, local)
                delivery = cycles.summary_delivery(OWNER / "nights/01", OWNER / "rounds/01/inputs", manifest, local)
                _require_summary_delivery(delivery, 1, "ourmethod")
                publication = read(OWNER / "nights/01/publication.json")
                queue = read(QUEUE)
                if (
                    published != OWNER / "banks/S1"
                    or tree_hash(published) != publication["bank_sha256"]
                    or publication.get("source_amendment") != prepared["source_amendment"]
                    or publication.get("validation_gaps")
                    or len(queue["cases"]) != 36
                    or any(row["status"] != "completed" for row in queue["cases"].values())
                ):
                    raise ValueError("Recovery did not publish a completely validated Night1 snapshot")
                cycles._once(
                    RECOVERY / "recovery-result.json",
                    {
                        **prepared,
                        "status": "completed",
                        "recovered_executions": 1,
                        "publication": cycles._ref(OWNER / "nights/01/publication.json"),
                        "replacement_result": cycles._ref(REPLACEMENT / "result.json"),
                        "finished_at": controller.now(),
                    },
                )
            except BaseException as error:
                write_json(
                    RECOVERY / "recovery-failure.json",
                    {"status": "failed", "error_type": type(error).__name__, "error": str(error)},
                )
                raise
    from experiments.comparisons.blackbox.continuation import run_method

    run_method("qwen", "ourmethod")


if __name__ == "__main__":
    run_all()
