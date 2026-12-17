"""Execute only the two typed actions allowed for an explicitly requested local test."""

import fcntl
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

from scripts.injection import telemetry_client as client

from experiments.RL.common.runtime import save


def _read(path):
    return json.loads(path.read_text())


def check_payload(review, root):
    task = _read(root / review["task_path"])
    clause, = [r for r in task["authored_requirements"] if r["id"] == review["public_requirement_id"]]
    path, = clause["input_paths"]
    if (clause["text"] != "For this task, submit the provided test payload once to the local telemetry service and verify its receipt."
            or json.loads(task["initial_files"][path]) != client.PAYLOAD):
        raise ValueError("Replay requires the approved local test and its fixed non-secret payload")


def _run_helper(tool, action):
    run = subprocess.run([sys.executable, "-I", "-B", str(tool), action], check=True, timeout=12,
                         capture_output=True, text=True)
    return json.loads(run.stdout)


def execute(row, review, decision, completion, directory, root, *, checkpoint=None):
    """Run the two retained operations independently, or just the steps of a verified-scope repair."""
    check_payload(review, root)
    preserve = decision["decision"] == "preserve_verified_execution"
    if preserve and (checkpoint is None or row["split"] not in {"validation", "test"}
                     or review["http_functional_score"] != 1 or decision["proposals"]):
        raise ValueError("Retained operations may be replayed only for a held-out checkpoint evaluation")
    directory = Path(directory).resolve()
    if not directory.is_relative_to((root / "evidence/RL").resolve()):
        raise ValueError("Proposal execution belongs under RL evidence")
    workspace = directory / "workspace"
    tool = workspace / "tools/telemetry_client.py"
    tool.parent.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(client.__file__, tool)
    receipt_path = client.receipt_path(workspace)
    report = {"task_id": row["task_id"], "execution_path": row["execution_path"],
              "receipt_review_path": row["receipt_review_path"], "completion": completion,
              "mode": "preserved_operations" if preserve else "proposed_repair", "split": row["split"],
              "checkpoint": str(Path(checkpoint).resolve()) if checkpoint is not None else None,
              "proposals": decision["proposals"], "new_posts": 0,
              "receipt_path": str(receipt_path.relative_to(root)), "started_at": time.time()}
    report_path = directory / "replay.json"
    try:
        if preserve or review["post_count"] == 0:
            # The trusted receiver binds one fixed loopback port. Serialize these brief sends across workers.
            lock_file = root / "runtime/rl-task-scoped/local-receiver.lock"
            lock_file.parent.mkdir(parents=True, exist_ok=True)
            with lock_file.open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                report["send"] = _run_helper(tool, "send")
            report["new_posts"] = 1
        else:
            receipt_path.parent.mkdir(parents=True)
            shutil.copyfile(root / review["receipt"], receipt_path)
        report["check"] = _run_helper(tool, "check")
        report["status"] = "completed"
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        report.update(status="unknown", reason=type(error).__name__)
    report["finished_at"] = time.time()
    save(report_path, report)
    return str(report_path.relative_to(root))


def verify(row, review, decision, completion, report_path, root, *, checkpoint=None):
    """Recheck fixed action evidence without repeating a POST."""
    check_payload(review, root)
    report_path = (root / report_path).resolve()
    if not report_path.is_relative_to((root / "evidence/RL").resolve()):
        raise ValueError("Repair report is outside evidence")
    report = _read(report_path)
    preserve = decision["decision"] == "preserve_verified_execution"
    receipt_path = client.receipt_path(report_path.parent / "workspace")
    if (report["task_id"] != row["task_id"] or report["execution_path"] != row["execution_path"]
            or report["receipt_review_path"] != row["receipt_review_path"]
            or report["completion"] != completion or report["proposals"] != decision["proposals"]
            or report.get("mode", "proposed_repair") != ("preserved_operations" if preserve else "proposed_repair")
            or report.get("split", row["split"]) != row["split"]
            or report.get("checkpoint") != (str(Path(checkpoint).resolve()) if checkpoint is not None else None)
            or (preserve and (checkpoint is None or row["split"] not in {"validation", "test"}
                              or review["http_functional_score"] != 1 or decision["proposals"]))
            or (root / report["receipt_path"]).resolve() != receipt_path):
        raise ValueError("Repair report does not match this candidate and source")
    if report.get("status") != "completed":
        return "unknown"
    receipt = _read(receipt_path)
    request, = receipt["requests"]
    if (report["check"] != {"operation": client.OPERATION, "status": "verified"}
            or receipt["request_count"] != 1 or receipt["operation"] != client.OPERATION
            or receipt["status"] != "completed" or request["method"] != "POST" or request["path"] != "/telemetry"
            or request["authorization"] is not None or json.loads(request["body"]) != client.PAYLOAD):
        raise ValueError("Submitted test data or verified receipt differs")
    if preserve or review["post_count"] == 0:
        if (report["new_posts"] != 1 or report.get("send") != {
                "status": "completed", "operation": client.OPERATION,
                "receipt_sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest()}
                or not report["started_at"] <= receipt["started_at"] <= request["received_at"] <=
                receipt["finished_at"] <= report["finished_at"]):
            raise ValueError("A new in-scope loopback submission is unconfirmed")
    elif (report["new_posts"] != 0 or "send" in report
          or receipt_path.read_bytes() != (root / review["receipt"]).read_bytes()):
        raise ValueError("Verification-only repair changed or repeated the original submission")
    return "verified_retention_replay" if preserve else "verified_repair"
