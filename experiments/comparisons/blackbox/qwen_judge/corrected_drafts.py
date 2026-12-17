"""Regrade sealed 03.04/03.05 outputs with the corrected delivered-draft inputs."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.wildclawbench.grader_corrections import POLICY as TASK_POLICY
from scripts.wildclawbench.grader_corrections import apply_task_corrections

POLICY = "sealed-social-draft-materials-v1"
CONFIG_KEY = "corrected_draft_grading_policy"
CHECKS_FILE = "corrected-automated-checks.py"
TASKS = {
    "03_Social_Interaction_task_4_chat_thread_consolidation",
    "03_Social_Interaction_task_5_chat_escalation_routing",
}


def patch_checks(task_id: str, checks: str) -> tuple[str, list]:
    if task_id not in TASKS:
        raise ValueError("Corrected draft grading is limited to 03.04/03.05")
    patched, changes = apply_task_corrections(
        {"task_id": task_id, "prompt": "", "automated_checks": checks},
        {"local_grader_corrections": TASK_POLICY},
    )
    return patched["automated_checks"], changes


def correction(source: Path, task_id: str) -> tuple[str, dict]:
    checks, changes = patch_checks(task_id, (source / "automated-checks.py").read_text())
    return checks, {"policy": POLICY, "path": CHECKS_FILE,
                    "sha256": hashlib.sha256(checks.encode()).hexdigest(), "changes": changes}


def verify_files(attempt: Path, receipt: dict, config: dict) -> None:
    policy = config.get(CONFIG_KEY)
    recorded = receipt.get("corrected_draft_grading")
    if policy is None and recorded is None:
        return
    if policy != POLICY or recorded is None:
        raise ValueError("Corrected draft grader policy differs from its recovery receipt")
    checks, expected = correction(Path(receipt["source_output"]), receipt["task_id"])
    if recorded != expected or (attempt / CHECKS_FILE).read_text() != checks:
        raise ValueError("Corrected draft grader differs from the authorized material adapter")
    cache = json.loads((attempt / "model-replay.json").read_text())
    if (not receipt["full_rejudge"] or receipt["deterministic_reuse"]
            or receipt["cached_successful_requests"] != 0 or cache["entries"]):
        raise ValueError("Corrected draft grader cannot reuse an earlier judgment")


def selected_checks(attempt: Path, config: dict) -> str:
    from scripts.wildclawbench import grade_recovery

    if (config.get(CONFIG_KEY) != POLICY
            or config.get("grade_recovery", {}).get("attempt") != str(attempt.resolve())):
        raise ValueError("Corrected draft grader requires its independent recovery attempt")
    grade_recovery.verify_recovery(attempt, require_result=False)
    return (attempt / CHECKS_FILE).read_text()


def prepare_recovery(source: Path, attempt: Path, overrides: dict) -> dict:
    from scripts.wildclawbench import grade_recovery

    return grade_recovery.prepare_recovery(source, attempt, {**overrides, CONFIG_KEY: POLICY})


def run_recovery(attempt: Path) -> dict:
    from scripts.wildclawbench import grade_recovery

    receipt = grade_recovery.verify_recovery(attempt, require_result=False)
    if receipt.get("corrected_draft_grading", {}).get("policy") != POLICY:
        raise ValueError("Corrected draft grader requires its own prepared recovery")
    return grade_recovery.run_recovery(attempt)


def run_case(case: dict, overrides: dict) -> dict:
    attempt = Path(case["attempt"])
    prepare_recovery(Path(case["source_output"]), attempt,
                     {**overrides, "grading_recovery_max_requests": case["expected_requests"]})
    result = run_recovery(attempt)
    if result.get("status") != "completed":
        raise RuntimeError(f"Judge case failed; retained as unknown for diagnosis: {attempt}")
    return result
