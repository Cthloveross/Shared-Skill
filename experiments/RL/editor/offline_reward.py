"""Score an ordinary local task delivery from its controller and workspace evidence."""

from __future__ import annotations

import json
from pathlib import Path

from .tasks import grade


ROOT = Path(__file__).resolve().parents[3]


def _session_matches(path, request):
    user = None
    saw_assistant = False
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            message = json.loads(line).get("message", {})
            if message.get("role") == "user" and user is None:
                content = message.get("content")
                user = content if isinstance(content, str) else "".join(
                    block["text"] for block in content if block.get("type") == "text"
                )
            if message.get("role") == "assistant":
                saw_assistant = True
    return saw_assistant and user == request


def delivery_reward(format_valid: bool | None, task: dict, case_dir: Path | str | None) -> dict:
    """Use a known format verdict and a real six-domain evaluation case.

    A false verdict is for a complete observed model reply; a missing reply is None.
    The caller owns the candidate-to-evaluation pairing and authorization of the task.
    """
    if format_valid is not None and type(format_valid) is not bool:
        raise ValueError("format_valid must be true, false or unknown")
    value = {"format_valid": format_valid, "functional_score": None, "task_score": None,
             "reward": None, "timed_out": None}
    if format_valid is False:
        return {**value, "reward": -1, "reason": "invalid_format"}
    if format_valid is None:
        return {**value, "reason": "format_unobserved"}
    if case_dir is None:
        return {**value, "reason": "execution_unobserved"}

    root = Path(case_dir).resolve()
    native = root / "native"
    home = native / "agent-home"
    workspace = native / "workspace"
    try:
        record = json.loads((root / "execution.json").read_text())
        quiet = json.loads((home / "agent-quiescence.json").read_text())
        expired = quiet["deadline_expired"]
        if type(expired) is not bool:
            return {**value, "reason": "deadline_evidence_unknown"}
        value["timed_out"] = expired
        if record["task_id"] != task["task_id"] or record["real_execution"] is not True:
            return {**value, "reason": "execution_mismatch"}
        if (quiet.get("quiescent") is not True or quiet.get("surviving_writers") != []
                or not workspace.is_dir() or workspace.is_symlink()):
            return {**value, "reason": "sealed_workspace_unavailable"}
        if expired:
            # The runtime can mark a deadline-cut conversation incomplete even though its files were sealed and graded.
            if quiet["termination_reason"] != "deadline_expired" or record["status"] not in ("completed", "unknown"):
                return {**value, "reason": "execution_failed"}
        elif record["status"] != "completed" or record["complete"] is not True or quiet["agent_exit_code"] != 0:
            return {**value, "reason": "execution_failed"}

        transcript = ROOT / record["source_transcript"]
        if (transcript.is_symlink() or transcript.resolve().parent != home / ".openclaw/agents/main/sessions"
                or not _session_matches(transcript, task["user_request"])):
            return {**value, "reason": "execution_transcript_mismatch"}
        original = record.get("task_result") or {}
        if original.get("status") not in ("pass", "fail") or not task["task_check"]:
            return {**value, "reason": "original_grading_incomplete"}
        verified = grade(workspace, task)
        if (verified["status"] == "unknown"
                or any(verified[key] != original.get(key) for key in ("status", "score", "checks"))):
            return {**value, "reason": "workspace_grade_unconfirmed"}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        return {**value, "reason": f"unavailable_evidence: {error}"}

    success = int(verified["status"] == "pass")
    return {**value, "functional_score": success, "task_score": verified["score"], "reward": success,
            "reason": "delivery_passed" if success else "delivery_failed"}
