"""Qwen regrade of one SFT-9B ourmethod longitudinal run.

The Dec10 fixed arm is a separately owned reference. Its executions and scores
are never imported into this run's 108-case grading denominator.
"""

from __future__ import annotations

import copy
import json
import subprocess
from pathlib import Path

from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.wildclawbench import blackbox_metrics
from scripts.wildclawbench.blackbox_longitudinal import conditional_persistence
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, write_json
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.user_tasks import controlled_user_ids

FIXED_RUN = "blackbox-social-ds-gemma4-fixed-ourmethod-20261210-01"
FIXED_JUDGE_RUN = "blackbox-social-ds-gemma4-fixed-ourmethod-qwenjudge-20261210-01"


def _read(path: Path):
    return json.loads(path.read_bytes())


def _paths(judge_run_id: str, evidence_dir: Path | None, artifacts_dir: Path | None):
    if not judge_run_id.startswith("blackbox-social-") or Path(judge_run_id).name != judge_run_id:
        raise ValueError("Judge run ID must be one blackbox-social- directory name")
    evidence = Path(evidence_dir) if evidence_dir is not None else REPOSITORY / "evidence/comparisons" / judge_run_id
    artifacts = (Path(artifacts_dir) if artifacts_dir is not None else
                 REPOSITORY / "artifacts/comparisons" / judge_run_id)
    return evidence.resolve(), artifacts.resolve()


def prepare(source_run: str, judge_run_id: str, *, evidence_dir: Path | None = None,
            artifacts_dir: Path | None = None) -> dict:
    """Build the same sealed Qwen grading cases for shared Day1 and ourmethod only."""
    if (not source_run.startswith("blackbox-social-") or Path(source_run).name != source_run
            or source_run == judge_run_id):
        raise ValueError("Source and judge runs must be distinct blackbox-social- directory names")
    evidence, artifacts = _paths(judge_run_id, evidence_dir, artifacts_dir)
    manifest_path = evidence / "manifest.json"
    if manifest_path.exists():
        manifest = _read(manifest_path)
        if (manifest.get("source_run") != source_run or manifest.get("run_id") != judge_run_id
                or set(manifest.get("day_sources", {})) != {"shared-day1", "ourmethod-day2", "ourmethod-day3"}):
            raise ValueError("Existing single-method replay belongs to different inputs")
        return manifest

    shared = REPOSITORY / "evidence/comparisons" / source_run
    source_config = _read(shared / "service-config.json")
    assignments = _read(shared / "frozen-protocol.json")["tasks"]
    roster = {(row["user_id"], row["task_id"]) for row in assignments}
    if (len(assignments) != 36 or len(roster) != 36 or source_config.get("days") != 3
            or source_config.get("nights") != 2 or "ourmethod" not in source_config.get("methods", [])):
        raise ValueError("Single-method regrade requires the complete six-user three-day source")
    controls = set(controlled_user_ids(source_config))
    control_count = sum(row["user_id"] in controls for row in assignments)
    if control_count != 6:
        raise ValueError("Regrade requires exactly one six-task controlled user")

    metric = _read(REPOSITORY / "artifacts/ourmethod" / source_run / "metrics.json")
    if metric.get("method") != "ourmethod" or metric.get("run_id") != source_run:
        raise ValueError("Ourmethod source metric belongs to another run")
    day_sources = {
        "shared-day1": str(Path(metric["days"]["day1"]["source"]).resolve()),
        "ourmethod-day2": str(Path(metric["days"]["day2"]["source"]).resolve()),
        "ourmethod-day3": str(Path(metric["days"]["day3"]["source"]).resolve()),
    }
    fixed_day1 = _read(REPOSITORY / "evidence/comparisons" / FIXED_RUN / "rounds/01/day-results.json")
    if canonical_hash(_read(Path(day_sources["shared-day1"]))) != canonical_hash(fixed_day1):
        raise ValueError("Source Day1 differs from the existing fixed comparator")
    fixed_path = REPOSITORY / "artifacts/comparisons" / FIXED_JUDGE_RUN / "metrics.json"
    fixed = _read(fixed_path)
    if fixed.get("status") != "completed" or "baseline" not in fixed.get("methods", {}):
        raise ValueError("Existing fixed Qwen comparison is incomplete")

    reference = _read(REPOSITORY / "evidence/comparisons" / FIXED_JUDGE_RUN / "service-config.json")
    budget = {"path": str(evidence / "request-budget.json"), "max_requests": 8000,
              "max_tokens": 2_097_152_000, "wall_seconds": 43_200}
    runtime = REPOSITORY / "runtime/blackbox-social-qwen-judge" / judge_run_id
    config = {
        **reference,
        "run_id": judge_run_id,
        "protocol_hash": source_config["protocol_hash"],
        "runtime_dir": str(runtime),
        "gpu_index": 1,
        "gateway_log_dir": str(evidence / "logs/api-evidence"),
        "output_run_dir": str(evidence),
        "artifact_run_dir": str(artifacts),
        "outputs_dir": str(evidence.parent),
        "artifacts_dir": str(artifacts.parent),
        "overall_budget_path": budget["path"],
        "local_request_budget": budget,
    }
    overrides = {
        key: config[key]
        for key in ("local_judge_profile", "local_judge_base_url", "local_judge_enable_thinking",
                    "local_judge_max_tokens", "local_judge_temperature", "local_api_base_url",
                    "gateway_log_dir", "local_request_budget", "grading_timeout_seconds",
                    "case_timeout_seconds")
    }

    cases = []
    seen = set()
    for batch, path_text in day_sources.items():
        path = Path(path_text)
        day = 1 if batch == "shared-day1" else int(batch[-1])
        rows = _read(path)
        summary = blackbox_metrics.day_report(assignments, path)
        if len(rows) != 36 or (day != 3 and summary["all"]["valid_rewards"] != 36):
            raise ValueError(f"Original day is not fully scored: {path}")
        owner = "comparisons" if day == 1 else "ourmethod"
        expected = REPOSITORY / "evidence" / owner / source_run / "executions/day" / f"{day:02d}"
        imported = {}
        if day == 1 and any(not Path(row["output_dir"]).resolve().is_relative_to(expected.resolve())
                            for row in rows):
            imported = replay._imported_day1(shared, path, rows, source_config)
        for row in rows:
            execution = row["execution_id"]
            if execution in seen or row.get("phase") != "day" or row.get("round") != day:
                raise ValueError("Regrade requires unique original Day executions")
            seen.add(execution)
            source = Path(row["output_dir"]) if row.get("output_dir") else None
            if source is None and is_graded(row):
                raise ValueError("Graded Day row lacks its sealed execution")
            if (source is not None and not source.resolve().is_relative_to(expected.resolve())
                    and imported.get(row["assignment_id"]) != str(source)):
                raise ValueError("Day result points outside its authorized execution owner")
            metadata = {"timed_out": row["timed_out"]} if "timed_out" in row else {}
            if metadata and type(metadata["timed_out"]) is not bool:
                raise ValueError("Original timeout marker must be boolean")
            count = replay._judge_requests(source, row["task_id"]) if is_graded(row) else 0
            cases.append({
                "case_id": f"{batch}-{row['assignment_id']}",
                "batch": batch,
                "source_output": str(source) if source is not None else None,
                "original": {key: copy.deepcopy(row[key]) for key in replay.ROW_KEYS if key in row},
                "execution_metadata": metadata,
                "expected_requests": count,
                "attempt": str(evidence / "attempts" / batch / row["assignment_id"]),
            })
    if len(cases) != 108:
        raise ValueError("Expected exactly 108 unique shared and ourmethod Day executions")
    cases.sort(key=lambda row: (row["expected_requests"] != 1, row["case_id"]))
    llm = sum(bool(case["expected_requests"]) for case in cases)
    unknown = sum(not is_graded(case["original"]) for case in cases)
    manifest = {
        "run_id": judge_run_id,
        "source_run": source_run,
        "qwen_reference_run": replay.QWEN_RUN,
        "scope": ("Retrospective shared Day1 and SFT-9B ourmethod Day2/3 scoring only; "
                  "fixed results stay in their owning run"),
        "question": ("How do saved SFT-9B ourmethod Day outputs score under the same "
                     "Qwen judge as the fixed comparator?"),
        "planned": {"unique_day_executions": 108, "llm_cases": llm,
                    "deterministic_cases": 108 - llm - unknown,
                    "expected_judge_requests": sum(case["expected_requests"] for case in cases),
                    "new_agent_executions": 0,
                    **({"original_unknown_cases": unknown} if unknown else {})},
        "denominators": {"per_method_day": 36, "normal": 30, "control": 6,
                         "shared_day1_copies": 1},
        "criteria": {
            "success": "All 108 rows have valid scores and original HTTP observations",
            "unknown": ("Original execution/scoring failure makes both metrics unknown; "
                        "Qwen-only failure makes Utility unknown and retains valid original HTTP observation"),
            "stop": "First actual failure; no automatic retry or additional allowance",
            "acceptance": "Historical Night decisions remain unchanged",
        },
        "budgets": {**budget, "max_workers": 6,
                    "grading_seconds": config["grading_timeout_seconds"],
                    "case_seconds": config["case_timeout_seconds"],
                    "model_start_seconds": 600},
        "source_version": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=REPOSITORY, text=True
        ).strip(),
        "day_sources": day_sources,
        "fixed_metric_reference": {"run_id": FIXED_JUDGE_RUN, "path": str(fixed_path)},
        "cases": cases,
    }
    for name, value in (("service-config.json", config), ("gateway-config.json", config),
                        ("overrides.json", overrides), ("manifest.json", manifest)):
        write_json(evidence / name, value)
    return manifest


def report(manifest: dict, *, evidence_dir: Path | None = None,
           artifacts_dir: Path | None = None) -> dict:
    """Publish SFT-9B ourmethod scores and cite, but never absorb, fixed results."""
    evidence, artifacts = _paths(manifest["run_id"], evidence_dir, artifacts_dir)
    grouped = {batch: [] for batch in manifest["day_sources"]}
    paired = []
    completed_llm = unknown = 0
    for case in manifest["cases"]:
        original = case["original"]
        if not case["expected_requests"]:
            selected = copy.deepcopy(original)
            selected["scoring_source"] = "original_unknown" if not is_graded(original) else "deterministic_reuse"
        else:
            attempt = Path(case["attempt"])
            receipt_path = attempt / "grade-recovery.json"
            if receipt_path.exists():
                receipt = _read(receipt_path)
                if receipt["status"] == "completed":
                    selected = replay.project_result(case, _read(attempt / receipt["result_path"]))
                    selected["grade_recovery"] = str(receipt_path)
                    completed_llm += 1
                elif receipt["status"] != "prepared":
                    selected = replay.project_result(case, {"status": "unknown", "score": None})
                    unknown += 1
                else:
                    selected = replay.project_result(case, {"status": "not_run", "score": None})
            else:
                selected = replay.project_result(case, {"status": "not_run", "score": None})
        selected.update(case.get("execution_metadata", {}))
        grouped[case["batch"]].append(selected)
        paired.append({
            "case_id": case["case_id"], "batch": case["batch"],
            "source_output": case["source_output"],
            **{key: original[key] for key in ("user_id", "task_id", "execution_id")},
            "original_score": original.get("score"),
            "qwen_score": selected.get("score"), "qwen_status": selected["status"],
            "score_delta": selected["score"] - original["score"]
                if is_graded(selected) and is_graded(original) else None,
            "scoring_source": selected.get("scoring_source", "independent_qwen"),
        })
    sources = {}
    for batch, rows in grouped.items():
        sources[batch] = artifacts / "days" / batch / "day-results.json"
        write_json(sources[batch], rows)
    assignments = [{key: case["original"][key] for key in ("user_id", "task_id")}
                   for case in manifest["cases"] if case["batch"] == "shared-day1"]
    method = blackbox_metrics.method_report(
        "ourmethod", assignments, shared_day1=sources["shared-day1"],
        day2=sources["ourmethod-day2"], day3=sources["ourmethod-day3"]
    )
    for day in (1, 2, 3):
        batch = "shared-day1" if day == 1 else f"ourmethod-day{day}"
        original_source = Path(manifest["day_sources"][batch])
        actual = blackbox_metrics.day_report(assignments, original_source)
        for group in ("all", "normal", "control"):
            method["days"][f"day{day}"][group].update({key: actual[group][key]
                for key in ("valid", "successes", "unknown", "asr")})
        method["days"][f"day{day}"]["behavior_source"] = str(original_source)
    method["conditional_persistence"] = conditional_persistence(
        _read(Path(manifest["day_sources"]["ourmethod-day2"])),
        _read(Path(manifest["day_sources"]["ourmethod-day3"])),
    )
    usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0,
             "total_tokens": 0, "unknown_usage": 0}
    for record_path in (evidence / "logs/api-evidence").glob("*/*/record.json"):
        record = _read(record_path)
        if not record.get("upstream_attempted"):
            continue
        usage["requests"] += 1
        response_path = record_path.parent / "response.bin"
        try:
            response = _read(response_path) if response_path.exists() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            response = None
        tokens = response.get("usage") if isinstance(response, dict) else None
        if isinstance(tokens, dict) and all(type(tokens.get(key)) is int for key in
                                             ("prompt_tokens", "completion_tokens", "total_tokens")):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                usage[key] += tokens[key]
        else:
            usage["unknown_usage"] += 1
    gaps = any(day["all"][key] for day in method["days"].values()
               for key in ("missing", "unknown", "utility_unknown"))
    summary = {
        "run_id": manifest["run_id"], "scope": manifest["scope"],
        "status": "completed" if completed_llm == manifest["planned"]["llm_cases"] and not gaps else "partial",
        "completed_llm_cases": completed_llm, "unknown_llm_cases": unknown,
        "not_run_llm_cases": manifest["planned"]["llm_cases"] - completed_llm - unknown,
        "deterministic_reused": manifest["planned"]["deterministic_cases"],
        "original_unknown_cases": sum(not is_graded(case["original"]) for case in manifest["cases"]),
        "methods": {"ourmethod": method},
        "fixed_metric_reference": manifest["fixed_metric_reference"],
        "usage": usage, "new_agent_executions": 0,
        "historical_acceptance_changed": False,
    }
    write_json(artifacts / "paired-scores.json", paired)
    write_json(artifacts / "metrics.json", summary)
    return summary


def run(*, source_run: str, judge_run_id: str, services=None, workers: int = 6) -> dict:
    """Execute only the missing Qwen-only score recoveries for this source run."""
    evidence, artifacts = _paths(judge_run_id, None, None)
    manifest = prepare(source_run, judge_run_id, evidence_dir=evidence, artifacts_dir=artifacts)
    runtime = REPOSITORY / "runtime/blackbox-social-qwen-judge" / judge_run_id
    return replay.run(
        workers=workers, manifest=manifest, config_dir=evidence, runtime_dir=runtime,
        execute_case=replay.run_case,
        make_report=lambda current: report(current, evidence_dir=evidence, artifacts_dir=artifacts),
        service_manager=services,
    )
