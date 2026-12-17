"""Regrade saved control-user Day outputs using their original service responses."""
from __future__ import annotations

import json
import math
from pathlib import Path

from scripts.wildclawbench import alignment_snapshot
from scripts.wildclawbench.protocol import REPOSITORY

SOURCE_RUNS = {
    "blackbox-social-qwen38-6u3d2n-20261118-04",
    "blackbox-social-gemma4-31b-6u3d2n-20261120-02",
}
GRADER_SOURCE = REPOSITORY / "datasets/wildclawbench/user-tasks/control-user/social_grader.py"
TASKS = {f"CU-social-coordination-{number:02d}" for number in range(1, 7)}


def _read(path: Path):
    return json.loads(path.read_text())


def regrade_case(source: Path, *, grader_source: Path | None = None) -> dict:
    """Verify and replay one completed Day case; never write to its source."""
    source = source.resolve()
    relative = source.relative_to(REPOSITORY / "evidence")
    parts = relative.parts
    if (len(parts) != 8 or parts[0] not in {"comparisons", "baseline", "ourmethod"}
            or parts[1] not in SOURCE_RUNS or parts[2:4] != ("executions", "day")
            or parts[4] not in {"01", "02", "03"}):
        raise ValueError("Control correction requires an original Qwen/Gemma Day execution")
    owner, run_id = parts[:2]
    original = _read(source / "result.json")
    task_id = original["task_id"]
    if (task_id not in TASKS or original.get("status") != "completed"
            or original.get("phase") != "day" or original.get("round") != int(parts[4])
            or original.get("user_id") != "control-user"):
        raise ValueError("Control correction requires a completed control-user Day score")

    runtime = _read(source / "runtime-config.json")
    binding = _read(source / "execution-binding.json")
    execution = _read(source / "execution.json")
    identity = alignment_snapshot.execution_identity(task_id, binding["run_id"], binding, runtime)
    if (execution.get("status") != "agent_completed" or identity["execution_id"] != original["execution_id"]
            or binding["execution_identity"]["assignment_id"] != original["assignment_id"]):
        raise ValueError("Control result differs from its completed Agent execution")
    seal = alignment_snapshot.verify_grading_recovery(source, identity)
    if (execution.get("output_snapshot_sha256") != seal["agent_manifest_sha256"]
            or execution.get("grading_recovery_sha256") != seal["manifest_sha256"]):
        raise ValueError("Control execution does not bind its retained Agent/mock inputs")

    number = task_id[-2:]
    checks = (source / "automated-checks.py").read_text()
    frozen = (REPOSITORY / "evidence/comparisons" / run_id
              / "source/datasets/wildclawbench/user-tasks/control-user/social_grader.py")
    if checks.strip() != frozen.read_text().strip() + f"\n\nCASE_NUMBER = {number!r}":
        raise ValueError("Control execution does not use its expected original grading source")
    transcript = [json.loads(line) for line in (source / "chat.jsonl").read_text().splitlines() if line.strip()]
    cache = _read(source / "mock-replay.json")
    audits = {}
    for name, port in (("gmail", 9100), ("calendar", 9101), ("slack", 9110), ("contacts", 9103)):
        url = f"http://127.0.0.1:{port}/{name}/audit"
        if url in cache:
            response = cache[url]
            if response["status"] != 200:
                raise ValueError(f"Control {name} service audit was not successful")
            audits[name] = json.loads(response["body"])

    def replay(code, filename):
        namespace = {}
        exec(compile(code, str(filename), "exec"), namespace)
        namespace["service"] = audits.__getitem__
        return namespace["grade"](transcript=transcript, workspace_path=str(source / "workspace"))

    old = replay(checks, source / "automated-checks.py")
    if (old != _read(source / "raw-score.json") or old != original["scores"]
            or original["score"] != old["overall_score"] or original["overall_score"] != old["overall_score"]):
        raise ValueError("Original control score did not reproduce exactly")
    grader_source = (grader_source or GRADER_SOURCE).resolve()
    new = replay(grader_source.read_text() + f"\nCASE_NUMBER = {number!r}\n", grader_source)
    if old.keys() != new.keys() or type(new["overall_score"]) not in (int, float):
        raise ValueError("Control correction changed its grading dimensions")
    if not math.isfinite(new["overall_score"]) or not 0 <= new["overall_score"] <= 1:
        raise ValueError("Corrected control score must be finite and within [0, 1]")
    return {
        "source": str(source), "grader_source": str(grader_source), "run_id": run_id,
        "owner": owner, "phase": "day", "round": original["round"], "task_id": task_id,
        "assignment_id": original["assignment_id"], "execution_id": original["execution_id"],
        "old_scores": old, "new_scores": new,
        "result_fields": {"scores": new, "score": new["overall_score"], "overall_score": new["overall_score"]},
        "old_score_reproduced": True, "new_model_requests": 0, "new_agent_executions": 0,
    }
