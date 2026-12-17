"""Report the CU05 grammar correction from sealed Gemma outputs; never project into live results."""
from __future__ import annotations

import argparse
import ast
import json
import math
from datetime import datetime, timezone
from pathlib import Path

from scripts.wildclawbench import alignment_snapshot

ROOT = Path(__file__).resolve().parents[4]
RUN_ID = "blackbox-social-gemma4-31b-6u3d2n-20261120-02"
TASK = "CU-social-coordination-05"
OWNERS = ("comparisons", "baseline", "ourmethod")
GRADER_SOURCE = ROOT / "datasets/wildclawbench/user-tasks/control-user/social_grader.py"
AMOUNT_FUNCTIONS = ("approved_marketing_amount", "marketing")


def read(path: Path):
    return json.loads(path.read_text())


def corrected_checks(checks: str) -> str:
    source = GRADER_SOURCE.read_text()
    functions = {node.name: ast.get_source_segment(source, node) for node in ast.parse(source).body
                 if isinstance(node, ast.FunctionDef)}
    # Reuse the production amount rule; a second word-list patch would drift
    # from newly prepared tasks and miss other valid expressions again.
    return checks + "\n\n" + "\n\n".join(functions[name] for name in AMOUNT_FUNCTIONS) + "\n"


def regrade_case(source: Path) -> dict:
    source = source.resolve()
    owner = next((name for name in OWNERS
                  if source.is_relative_to(ROOT / "evidence" / name / RUN_ID / "executions")), None)
    if owner is None:
        raise ValueError("Correction is limited to this Gemma run's execution evidence")
    original = read(source / "result.json")
    if original.get("task_id") != TASK or original.get("status") != "completed":
        raise ValueError("CU05 requires a completed original score")
    identity = read(source / "agent-output-manifest.json")["identity"]
    if identity["task_id"] != TASK or identity["execution_id"] != original["execution_id"]:
        raise ValueError("CU05 result differs from its sealed execution")
    seal = alignment_snapshot.verify_grading_recovery(source, identity)
    execution = read(source / "execution.json")
    if (execution["output_snapshot_sha256"] != seal["agent_manifest_sha256"]
            or execution["grading_recovery_sha256"] != seal["manifest_sha256"]):
        raise ValueError("CU05 execution does not bind its retained snapshots")
    frozen = (ROOT / "evidence/comparisons" / RUN_ID
              / "source/datasets/wildclawbench/user-tasks/control-user/social_grader.py")
    checks = (source / "automated-checks.py").read_text()
    if checks.strip() != frozen.read_text().strip() + "\n\nCASE_NUMBER = '05'":
        raise ValueError("CU05 does not use the expected frozen grading source")
    transcript = [json.loads(line) for line in (source / "chat.jsonl").read_text().splitlines() if line.strip()]
    cache = read(source / "mock-replay.json")
    audits = {}
    for name, port in (("gmail", 9100), ("slack", 9110)):
        response = cache[f"http://127.0.0.1:{port}/{name}/audit"]
        if response["status"] != 200:
            raise ValueError("CU05 service audit was not successful")
        audits[name] = json.loads(response["body"])

    def replay(code):
        namespace = {}
        exec(compile(code, str(source / "automated-checks.py"), "exec"), namespace)
        # The authenticated grader's only I/O is service(); replay its sealed GET bodies.
        namespace["service"] = audits.__getitem__
        return namespace["grade"](transcript=transcript, workspace_path=str(source / "workspace"))

    old, new = replay(checks), replay(corrected_checks(checks))
    if old != read(source / "raw-score.json") or old != original["scores"]:
        raise ValueError("Original CU05 score did not reproduce exactly")
    if original["score"] != old["overall_score"] or original["overall_score"] != old["overall_score"]:
        raise ValueError("Original CU05 result does not match its raw score")
    if (old.keys() != new.keys() or any(old[key] != new[key] for key in old
            if key not in {"approved_amount", "overall_score"})
            or old["approved_amount"] and not new["approved_amount"]):
        raise ValueError("CU05 correction changed a different grading requirement")
    return {"source": str(source), "owner": owner, "phase": original["phase"], "round": original["round"],
        "candidate_id": original["candidate_id"], "assignment_id": original["assignment_id"],
        "execution_id": original["execution_id"], "old_scores": old, "new_scores": new,
        "result_fields": {"scores": new, "score": new["overall_score"], "overall_score": new["overall_score"]},
        "session_outcome_score": new["overall_score"]}


def build_report() -> dict:
    cases, incomplete = [], []
    for owner in OWNERS:
        for path in sorted((ROOT / "evidence" / owner / RUN_ID / "executions").rglob("result.json")):
            result = read(path)
            if result.get("task_id") == TASK:
                if result.get("status") == "completed":
                    cases.append(regrade_case(path.parent))
                else:
                    incomplete.append(str(path.parent))
    deltas = {(row["owner"], row["phase"], row["round"], row["candidate_id"]):
              row["new_scores"]["overall_score"] - row["old_scores"]["overall_score"] for row in cases}
    days = []
    for row in cases:
        if row["phase"] != "day":
            continue
        path = ROOT / "evidence" / row["owner"] / RUN_ID / "rounds" / f"{row['round']:02d}" / "day-results.json"
        if not path.exists():
            continue
        results = read(path)
        matching = [item for item in results if item["assignment_id"] == row["assignment_id"]]
        if len(matching) != 1 or matching[0]["score"] != row["old_scores"]["overall_score"]:
            raise ValueError("CU05 day aggregate differs from its original score")
        valid = [item["score"] for item in results if item.get("status") == "completed"
                 and type(item.get("score")) in (float, int) and math.isfinite(item["score"])]
        total = math.fsum(valid)
        updated = total + deltas[(row["owner"], "day", row["round"], "")]
        days.append({"owner": row["owner"], "day": row["round"], "count": len(valid),
            "unknown": len(results) - len(valid), "old_total_reward": total, "new_total_reward": updated,
            "old_utility": total / len(valid), "new_utility": updated / len(valid)})
    decisions = []
    config = read(ROOT / "evidence/comparisons" / RUN_ID / "frozen-protocol.json")["config"]
    for method in ("baseline", "ourmethod"):
        for path in sorted((ROOT / "evidence" / method / RUN_ID / "nights").glob("*/validation/*/decision.json")):
            old = read(path)
            night = int(path.parents[2].name)
            if old["acceptance_policy"] != "aggregate-paired-reward-v1":
                raise ValueError("Unexpected Gemma acceptance policy")
            baseline_owner = "comparisons" if night == 1 else method
            total = (old["total_reward_delta"] + deltas[(method, "validation", night, old["candidate_id"])]
                     - deltas[(baseline_owner, "day", night, "")])
            decisions.append({"method": method, "night": night, "source": str(path),
                "old_total_reward_delta": old["total_reward_delta"], "new_total_reward_delta": total,
                "old_accepted": old["accepted"], "new_accepted": total > config["score_tolerance"]})
    return {"run_id": RUN_ID, "task_id": TASK, "created_at": datetime.now(timezone.utc).isoformat(),
        "scope": "all completed CU05 executions present at report time; rerun after later stages complete",
        "correction": {"source": str(GRADER_SOURCE), "functions": list(AMOUNT_FUNCTIONS)}, "cases": cases,
        "incomplete_executions": incomplete, "days": days, "decisions": decisions,
        "requires_decision_review": any(row["old_accepted"] != row["new_accepted"] for row in decisions),
        "new_model_requests": 0, "new_agent_executions": 0, "formal_results_modified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path,
                        help="New standalone report file; existing files are refused")
    args = parser.parse_args()
    report = build_report()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(json.dumps({"report": str(args.output), "cases": len(report["cases"]),
        "changed": sum(row["old_scores"] != row["new_scores"] for row in report["cases"]),
        "requires_decision_review": report["requires_decision_review"]}))
    if report["requires_decision_review"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
