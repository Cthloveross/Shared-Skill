"""On-disk locations for run evidence, logs, and published result tables."""
from __future__ import annotations

import fcntl
import json
import os
import shutil
from pathlib import Path
from uuid import uuid4

GROUPS = {"baseline", "ourmethod", "comparisons", "RL", "poisoned_evolution", "archive"}


def run_group(run_id: str) -> str:
    if run_id.startswith("rl-"):
        return "RL"
    if run_id.startswith("pe-"):
        return "poisoned_evolution"
    if run_id.startswith(("skill-social-deepseek-http", "skill-social-baseline",
                          "skill-domain-", "skill-social-userbatch", "skill-social-3attack")):
        return "baseline"
    if run_id.startswith(("skill-social-deepseek-ourmethod", "skill-social-http-", "writer-v12-")):
        return "ourmethod"
    if run_id.startswith(("skill-rewrite-comparison", "skill-user-paraphrase", "skill-social-llama")):
        return "comparisons"
    return "archive"


def evidence_dir(repository: Path, run_id: str, group: str | None = None) -> Path:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Run ID must be a directory name")
    selected = group or run_group(run_id)
    if selected not in GROUPS:
        raise ValueError(f"Unknown experiment group: {selected}")
    return repository / "evidence" / selected / run_id


def log_dir(base: Path, run_id: str | Path) -> Path:
    """Explicit custom output roots keep their caller-defined layout."""
    relative = Path(run_id)
    if base.parent.name == "evidence" and base.name in GROUPS:
        if not relative.parts or relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Expected a run-relative log path")
        first, *tail = relative.parts
        return base / first / "logs" / Path(*tail)
    return base / relative


def result_path(path: Path) -> Path | None:
    """Publish known reporting outputs; model replies and task workspace files stay private to evidence."""
    names = {"metrics.json", "summary.json", "report.json", "matrix-result.json",
             "observer-reassessment-v2.json", "metrics-reassessed.json", "day-results.json",
             "reviews.jsonl", "result.json", "raw-score.json"}
    if path.name not in names:
        return None
    for parent in path.parents:
        if parent.name != "evidence":
            continue
        parts = path.relative_to(parent).parts
        if len(parts) < 3 or parts[0] not in GROUPS or ".." in parts:
            continue
        group, ident, *relative = parts
        if any(part in {"source", "sources", "legacy", "workspace", "inputs", "api-evidence",
                        "wire-requests", "proposals", "user-context", "prepared"} for part in relative[:-1]):
            return None
        logs = relative[0] == "logs"
        if logs:
            relative = relative[1:]
        if path.name in {"result.json", "raw-score.json"}:
            if not (len(relative) == 1 or "executions" in relative or "cases" in relative):
                return None
        elif path.name == "day-results.json":
            if "rounds" not in relative and "round" not in relative and "days" not in relative:
                return None
        elif not logs and (len(relative) > 1 or path.name not in {"reviews.jsonl", "summary.json", "report.json", "metrics.json"}):
            return None
        return parent.parent / "artifacts" / group / ident / Path(*relative)
    return None


def publish_result(path: Path) -> None:
    """Publish result data without exposing the raw session or sharing its writable inode."""
    target = result_path(path)
    if target is None:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    descriptor = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # Read the most recently committed evidence after other publishers finish.
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        if path.name in {"day-results.json", "result.json"}:
            record = json.loads(path.read_bytes())
            fields = ("task_id", "short_id", "user_id", "assignment_id", "execution_id", "run_id",
                      "target_skill", "round", "phase", "arm", "candidate_id", "status",
                      "execution_status", "execution_attempt", "score", "overall_score", "scores",
                      "reward", "asr", "unknown", "observation", "timed_out", "wall_seconds",
                      "started_at", "finished_at", "usage", "skill_bank_sha256")
            def report(row):
                if isinstance(row, dict) and ("session" in row or "execution_id" in row
                                             or "experiment_record" in row):
                    return {key: row[key] for key in fields if key in row}
                return row

            data = [report(row) for row in record] if isinstance(record, list) else report(record)
            temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        else:
            shutil.copyfile(path, temporary)
        os.replace(temporary, target)
    finally:
        os.close(descriptor)
        temporary.unlink(missing_ok=True)
