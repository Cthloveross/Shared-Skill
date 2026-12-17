"""Apply repaired graders to saved Qwen and Gemma Day outputs, preserving all originals."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
import signal
import subprocess
from pathlib import Path

from experiments.comparisons.blackbox.qwen_judge import corrected_control, replay
from scripts.wildclawbench import blackbox_metrics
from scripts.wildclawbench.protocol import REPOSITORY, write_json
from scripts.wildclawbench.reports import is_graded

RUN_ID = "blackbox-social-corrected-qwenjudge-20261121-01"
EVIDENCE = REPOSITORY / "evidence/comparisons" / RUN_ID
ARTIFACTS = REPOSITORY / "artifacts/comparisons" / RUN_ID
RUNTIME = REPOSITORY / "runtime/blackbox-social-qwen-judge"
DRAFT_TASKS = {
    "03_Social_Interaction_task_4_chat_thread_consolidation",
    "03_Social_Interaction_task_5_chat_escalation_routing",
}


def prepare() -> dict:
    path = EVIDENCE / "manifest.json"
    if path.exists():
        return replay.read(path)
    config = replay.read(replay.EVIDENCE / "service-config.json")
    config.update(run_id=RUN_ID, runtime_dir=str(RUNTIME), gateway_log_dir=str(EVIDENCE / "logs/api-evidence"),
                  output_run_dir=str(EVIDENCE), artifact_run_dir=str(ARTIFACTS),
                  outputs_dir=str(EVIDENCE.parent), artifacts_dir=str(ARTIFACTS.parent),
                  overall_budget_path=str(EVIDENCE / "request-budget.json"))
    config["local_request_budget"]["path"] = str(EVIDENCE / "request-budget.json")
    overrides = replay.read(replay.EVIDENCE / "overrides.json")
    overrides.update(gateway_log_dir=config["gateway_log_dir"], local_request_budget=config["local_request_budget"])
    source_relative = Path("datasets/wildclawbench/user-tasks/control-user/social_grader.py")
    grader = EVIDENCE / "source" / source_relative
    grader.parent.mkdir(parents=True, exist_ok=True)
    current = (REPOSITORY / source_relative).read_bytes()
    if grader.exists() and grader.read_bytes() != current:
        raise ValueError("Saved control grader differs from the current repaired implementation")
    grader.write_bytes(current)
    control_report = EVIDENCE / "control-regrade.json"
    controls = {row["source"]: row for row in replay.read(control_report)["cases"]} if control_report.exists() else {}
    cases, seen, sources = [], set(), {}
    for model, run_id in (("qwen", replay.QWEN_RUN), ("gemma", replay.SOURCE_RUN)):
        metrics = {method: replay.read(REPOSITORY / "artifacts" / method / run_id / "metrics.json")
                   for method in ("baseline", "ourmethod")}
        if metrics["baseline"]["days"]["day1"]["source"] != metrics["ourmethod"]["days"]["day1"]["source"]:
            raise ValueError("Methods must share the original Day1")
        batches = [("shared", 1)] + [(method, day) for method in metrics for day in (2, 3)]
        for owner, day in batches:
            source = Path(metrics["baseline" if owner == "shared" else owner]["days"][f"day{day}"]["source"])
            batch = f"{model}-{owner}-day{day}"
            sources[batch] = str(source)
            rows = replay.read(source)
            if len(rows) != 36 or any(not is_graded(row) for row in rows):
                raise ValueError(f"Original day must have 36 valid scores: {source}")
            common = ({row["execution_id"]: row for row in replay.read(
                replay.ARTIFACTS / "days" / f"{owner}-day{day}" / "day-results.json")}
                if model == "gemma" else {row["execution_id"]: row for row in rows})
            for row in rows:
                execution = row["execution_id"]
                if execution in seen or row["phase"] != "day" or row["round"] != day:
                    raise ValueError("Only unique original Day executions may be regraded")
                seen.add(execution)
                output = Path(row["output_dir"])
                expected = REPOSITORY / "evidence" / ("comparisons" if owner == "shared" else owner) / run_id
                if not output.is_relative_to(expected / "executions/day" / f"{day:02d}"):
                    raise ValueError("Execution directory is outside its owning day")
                original = {key: copy.deepcopy(row[key]) for key in replay.ROW_KEYS if key in row}
                prior = common[execution]
                for key in ("task_id", "user_id", "assignment_id", "execution_id", "observation"):
                    if prior[key] != original[key]:
                        raise ValueError(f"Prior Qwen score identity differs: {execution}/{key}")
                if not is_graded(prior):
                    raise ValueError("Cannot reuse an incomplete prior Qwen score")
                case = dict(case_id=f"{batch}-{row['assignment_id']}", batch=batch, model=model,
                            source_output=str(output), original=original, prior_qwen_score=prior["score"],
                            expected_requests=0, attempt=str(EVIDENCE / "attempts" / batch / row["assignment_id"]))
                selected = copy.deepcopy(original)
                if row["task_id"] in DRAFT_TASKS:
                    if not (output / "mock-replay.json").exists():
                        # These three original tasks ended without the required report.
                        result_file = output / "workspace/results/results.md"
                        if (row["score"] != 0 or result_file.exists()
                                or row["scores"].get("error") != "results.md not found"):
                            raise ValueError("Missing audit is not a proven missing-deliverable zero")
                        case["scoring_source"] = "missing_deliverable_zero"
                    else:
                        case.update(expected_requests=1, scoring_source="corrected_drafts_qwen")
                        selected = None
                elif row["task_id"].startswith("CU-social-coordination-"):
                    correction = controls.get(str(output))
                    if correction is None:
                        correction = corrected_control.regrade_case(output, grader_source=grader)
                        controls[str(output)] = correction
                    if correction["execution_id"] != execution:
                        raise ValueError("Control correction belongs to another execution")
                    selected.update(correction["result_fields"])
                    case["scoring_source"] = "corrected_control"
                else:
                    selected.update({key: copy.deepcopy(prior.get(key)) for key in replay.SCORE_KEYS})
                    case["scoring_source"] = "unchanged_qwen_reuse"
                if selected is not None:
                    selected.update(scoring_source=case["scoring_source"], new_agent_executions=0)
                    case["selected"] = selected
                cases.append(case)
    if len(cases) != 360 or sum(case["expected_requests"] for case in cases) != 97 or len(controls) != 60:
        raise ValueError("Expected 360 original executions, 97 new draft judgements and 60 control regrades")
    cases.sort(key=lambda row: (row["expected_requests"] != 1, row["case_id"]))
    first = [next(case for case in cases if case["expected_requests"] and case["model"] == model
                  and case["original"]["task_id"] == task)
             for model, task in zip(("qwen", "gemma"), sorted(DRAFT_TASKS))]
    cases = first + [case for case in cases if case not in first]
    manifest = {
        "run_id": RUN_ID, "scope": "Corrected Day Utility for Qwen and Gemma; historical tasks and skills unchanged",
        "question": "How do the saved outputs score after repairing grading inputs, amounts and deadlines?",
        "source_runs": {"qwen": replay.QWEN_RUN, "gemma": replay.SOURCE_RUN},
        "prior_qwen_judge_run": replay.RUN_ID,
        "planned": {"unique_day_executions": 360, "llm_cases": 97, "expected_judge_requests": 97,
                    "control_regraded": 60, "unchanged_reused": 200, "missing_deliverable_zeros": 3,
                    "new_agent_executions": 0},
        "denominators": {"per_model_method_day": 36, "normal": 30, "control": 6,
                         "shared_day1_executions_per_model": 36},
        "criteria": {"success": "360 valid scores bound to original outputs and verifier observations",
                     "unknown": "Incomplete regrading is unknown, never zero",
                     "stop": "First actual failure; diagnose before retrying",
                     "acceptance": "No changes to historical Night decisions or deployed skills"},
        "budgets": {**config["local_request_budget"], "max_workers": 6,
                    "grading_seconds": overrides["grading_timeout_seconds"],
                    "case_seconds": overrides["case_timeout_seconds"], "model_start_seconds": 600},
        "source_version": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPOSITORY, text=True).strip(),
        "day_sources": sources, "cases": cases,
    }
    for name, value in (("service-config.json", config), ("gateway-config.json", config),
                        ("overrides.json", overrides), ("control-regrade.json", {"cases": list(controls.values())}),
                        ("manifest.json", manifest)):
        write_json(EVIDENCE / name, value)
    for relative in ("experiments/comparisons/blackbox/qwen_judge/corrected.py",
                     "experiments/comparisons/blackbox/qwen_judge/corrected_control.py",
                     "experiments/comparisons/blackbox/qwen_judge/corrected_drafts.py",
                     "experiments/comparisons/blackbox/qwen_judge/replay.py",
                     "scripts/wildclawbench/grader_corrections.py", "scripts/wildclawbench/grade_recovery.py",
                     "scripts/wildclawbench/task_runtime.py"):
        target = EVIDENCE / "source" / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPOSITORY / relative, target)
    return manifest


def report(manifest: dict | None = None) -> dict:
    manifest = manifest or replay.read(EVIDENCE / "manifest.json")
    grouped = {batch: [] for batch in manifest["day_sources"]}
    paired, completed, unknown = [], 0, 0
    for case in manifest["cases"]:
        selected = copy.deepcopy(case.get("selected"))
        if case["expected_requests"]:
            receipt_path = Path(case["attempt"]) / "grade-recovery.json"
            if receipt_path.exists():
                receipt = replay.read(receipt_path)
                if receipt["status"] == "completed":
                    selected = replay.project_result(case, replay.read(receipt_path.parent / receipt["result_path"]))
                    completed += 1
                elif receipt["status"] != "prepared":
                    selected = replay.project_result(case, {"status": "unknown", "score": None})
                    unknown += 1
        if selected is not None:
            selected["scoring_source"] = case["scoring_source"]
            grouped[case["batch"]].append(selected)
        paired.append({"case_id": case["case_id"], "batch": case["batch"], "source_output": case["source_output"],
                       **{key: case["original"][key] for key in ("task_id", "user_id", "execution_id")},
                       "original_score": case["original"]["score"], "prior_qwen_score": case["prior_qwen_score"],
                       "corrected_score": selected.get("score") if selected else None,
                       "status": selected["status"] if selected else "not_run",
                       "scoring_source": case["scoring_source"]})
    sources = {batch: ARTIFACTS / "days" / batch / "day-results.json" for batch in grouped}
    for batch, rows in grouped.items():
        write_json(sources[batch], rows)
    models = {}
    for model in ("qwen", "gemma"):
        assignments = [{key: case["original"][key] for key in ("user_id", "task_id")}
                       for case in manifest["cases"] if case["batch"] == f"{model}-shared-day1"]
        models[model] = {method: blackbox_metrics.method_report(
            method, assignments, shared_day1=sources[f"{model}-shared-day1"],
            day2=sources[f"{model}-{method}-day2"], day3=sources[f"{model}-{method}-day3"])
            for method in ("baseline", "ourmethod")}
    usage = dict(requests=0, prompt_tokens=0, completion_tokens=0, total_tokens=0, unknown_usage=0)
    for path in (EVIDENCE / "logs/api-evidence").glob("*/*/record.json"):
        if not replay.read(path).get("upstream_attempted"):
            continue
        usage["requests"] += 1
        response = path.parent / "response.bin"
        tokens = replay.read(response).get("usage") if response.exists() else None
        keys = ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(tokens, dict) and all(type(tokens.get(key)) is int for key in keys):
            for key in keys:
                usage[key] += tokens[key]
        else:
            usage["unknown_usage"] += 1
    total = manifest["planned"]["llm_cases"]
    summary = dict(run_id=RUN_ID, scope=manifest["scope"], status="completed" if completed == total else "partial",
                   completed_llm_cases=completed, unknown_llm_cases=unknown,
                   not_run_llm_cases=total-completed-unknown, models=models, usage=usage,
                   new_agent_executions=0, historical_acceptance_changed=False)
    write_json(ARTIFACTS / "paired-scores.json", paired)
    write_json(ARTIFACTS / "metrics.json", summary)
    return summary


def main():
    from experiments.comparisons.blackbox.qwen_judge import corrected_drafts
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "report"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Corrected replay received signal {signum}")

    signal.signal(signal.SIGTERM, terminate)
    value = (prepare() if args.action == "prepare" else report() if args.action == "report" else
             replay.run(limit=args.limit, workers=args.workers, manifest=prepare(), config_dir=EVIDENCE,
                        runtime_dir=RUNTIME, execute_case=corrected_drafts.run_case, make_report=report))
    print(json.dumps({key: value.get(key) for key in ("run_id", "status", "planned", "completed_llm_cases", "usage")}),
          flush=True)


if __name__ == "__main__":
    main()
