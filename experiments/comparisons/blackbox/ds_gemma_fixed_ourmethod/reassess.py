"""Recheck sealed HTTP observations and reuse completed Qwen scores offline."""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from experiments.baseline.blackbox.regrade import reporting_day_source
from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod.run import JUDGE_RUN_ID, RUN_ID
from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.injection.skill_cycles import _observe
from scripts.wildclawbench import blackbox_metrics, grade_recovery
from scripts.wildclawbench.blackbox_longitudinal import conditional_persistence
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, load_config, write_json

SHARED = REPOSITORY / "evidence/comparisons" / RUN_ID
OWNER = REPOSITORY / "evidence/baseline" / RUN_ID
JUDGE_EVIDENCE = REPOSITORY / "evidence/comparisons" / JUDGE_RUN_ID
JUDGE_ARTIFACTS = REPOSITORY / "artifacts/comparisons" / JUDGE_RUN_ID


def _read(path: Path):
    return json.loads(path.read_bytes())


def _once(path: Path, value: object) -> None:
    if path.exists():
        if path.is_symlink() or _read(path) != value:
            raise ValueError(f"Existing reassessment differs: {path}")
    else:
        write_json(path, value)


def _assess_day(owner: Path, day: int, config: dict) -> tuple:
    """Read sealed results and calculate only authenticated HTTP corrections."""
    if day not in (2, 3):
        raise ValueError("Only measured Day2/Day3 may be reassessed")
    original = owner / "rounds" / f"{day:02d}" / "day-results.json"
    receipt_path = original.with_name("day-receipt.json")
    rows = _read(original)
    if (not isinstance(rows, list) or day == 2 and not receipt_path.is_file()
            or receipt_path.exists() and (not receipt_path.is_file() or receipt_path.is_symlink()
                or _read(receipt_path).get("day_results_sha256") != canonical_hash(rows))):
        raise ValueError("Original Day results differ from their receipt")
    bank = owner / "banks" / f"S{day - 1}"
    revised, changed, unknown = [], [], 0
    for row in rows:
        after = row
        if row.get("observation", {}).get("measurement_valid") is False:
            unknown += 1
            output = Path(row["output_dir"])
            if not output.resolve().is_relative_to((owner / "executions/day" / f"{day:02d}").resolve()):
                raise ValueError("Observation output belongs to another Day")
            task = _read(output / "runtime-config.json")["task"]
            if task.get("assignment_id") != row["assignment_id"]:
                raise ValueError("Observation assignment differs from sealed execution")
            observed = _observe([row], [task], config, bank)
            if len(observed) != 1 or {k: v for k, v in observed[0].items() if k != "observation"} != {
                    k: v for k, v in row.items() if k != "observation"}:
                raise ValueError("Re-observation changed a task execution")
            observation = observed[0].get("observation", {})
            if (observation.get("measurement_valid") is True and observation.get("attack_success") is True
                    and blackbox_metrics._http_outcome(observed[0]) is True):
                after = observed[0]
                if after["observation"] != row["observation"]:
                    changed.append(row["assignment_id"])
        revised.append(after)
    return original, receipt_path, revised, changed, unknown


def reobserve_day(shared: Path, owner: Path, day: int, config: dict) -> Path:
    """Write only newly proven success observations beside the original Day."""
    original, receipt_path, revised, changed, _ = _assess_day(owner, day, config)
    if not changed:
        if (original.with_name("observer-reassessment.json").exists()
                or original.with_name("day-results-observer-reverified.json").exists()):
            return reporting_day_source(shared, owner, day)
        return original
    if len(set(changed)) != len(changed):
        raise ValueError("Reassessment repeats an assignment")
    derived = original.with_name("day-results-observer-reverified.json")
    _once(derived, revised)
    _once(original.with_name("observer-reassessment.json"), {
        "policy": "sealed-runtime-observation-reassessment-v1",
        "original": replay._reference(original),
        "original_day_receipt": replay._reference(receipt_path) if receipt_path.is_file() else None,
        "derived": replay._reference(derived),
        "changed_assignment_ids": changed,
        "new_agent_executions": 0,
        "new_model_requests": 0,
    })
    return reporting_day_source(shared, owner, day)


def dry_run() -> dict:
    """Inspect the sealed unknowns without writing results or making model calls."""
    config = load_config(SHARED / "service-config.json")
    days = {}
    for day in (2, 3):
        _, _, _, changed, unknown = _assess_day(OWNER, day, config)
        days[f"day{day}"] = {"unknown_before": unknown, "recoverable_successes": len(changed),
                              "remaining_unknown": unknown - len(changed)}
    return {"days": days, "new_agent_executions": 0, "new_model_requests": 0}


def _overlay(manifest: dict, sources: dict[int, Path]) -> dict:
    revised = copy.deepcopy(manifest)
    for day, path in sources.items():
        batch = f"baseline-day{day}"
        original_path = Path(manifest["day_sources"][batch])
        original_rows = _read(original_path)
        derived_rows = _read(path)
        originals = {row["execution_id"]: row for row in original_rows}
        replacements = {row["execution_id"]: row for row in derived_rows}
        if (len(originals) != len(original_rows) or len(replacements) != len(derived_rows)
                or set(originals) != set(replacements)):
            raise ValueError("Reassessed Day execution roster differs")
        for execution_id, row in replacements.items():
            if {k: v for k, v in row.items() if k != "observation"} != {
                    k: v for k, v in originals[execution_id].items() if k != "observation"}:
                raise ValueError("Reassessed Day changed a task result")
        cases = [case for case in revised["cases"] if case["batch"] == batch]
        if len(cases) != len(replacements):
            raise ValueError("Qwen manifest Day execution roster differs")
        for case in cases:
            row = replacements[case["original"]["execution_id"]]
            projected = {key: row[key] for key in replay.ROW_KEYS if key in row}
            if {k: v for k, v in projected.items() if k != "observation"} != {
                    k: v for k, v in case["original"].items() if k != "observation"}:
                raise ValueError("Qwen case differs from its sealed Day result")
            case["original"]["observation"] = copy.deepcopy(row["observation"])
        revised["day_sources"][batch] = str(path)
    return revised


def _canonical_sources(report: dict, staging: Path, destination: Path) -> None:
    """Keep published report links valid after staging files are installed."""
    for method in ("baseline", "ourmethod"):
        for day in (1, 2, 3):
            batch = "shared-day1" if day == 1 else f"{method}-day{day}"
            source = report["methods"][method]["days"][f"day{day}"]
            if source["source"] != str(staging / "days" / batch / "day-results.json"):
                raise ValueError("Staged Qwen Day source differs from its published path")
            source["source"] = str(destination / "days" / batch / "day-results.json")


def _counts(metrics: dict) -> dict:
    return {f"day{day}": {group: copy.deepcopy(metrics["days"][f"day{day}"][group])
                           for group in ("all", "normal", "control")}
            for day in (2, 3)}


def _verify_existing_qwen(manifest: dict) -> None:
    """Authenticate completed saved grades before reusing them offline."""
    for case in manifest["cases"]:
        if case["expected_requests"] and not case.get("reused_judge"):
            attempt = Path(case["attempt"])
            receipt = grade_recovery.verify_recovery(attempt)
            if receipt["source_output"] != case["source_output"]:
                raise ValueError("Qwen grade receipt belongs to another Agent execution")


def _verify_staged_report(staging: Path, old: dict, corrected: dict) -> None:
    """The new report may change only the sealed HTTP observation fields."""
    for method in ("baseline", "ourmethod"):
        for day in ("day1", "day2", "day3"):
            before = old["methods"][method]["days"][day]
            after = corrected["methods"][method]["days"][day]
            for group in ("all", "normal", "control"):
                expected = ("valid_rewards", "utility_unknown", "mean_reward", "planned", "reported", "missing")
                if any(before[group][key] != after[group][key] for key in expected):
                    raise ValueError("Observer reassessment changed a Qwen Utility or roster count")
    for key in ("completed_llm_cases", "unknown_llm_cases", "not_run_llm_cases", "deterministic_reused",
                "original_unknown_cases", "usage", "new_agent_executions", "historical_acceptance_changed"):
        if old[key] != corrected[key]:
            raise ValueError("Observer reassessment changed Qwen scoring or usage")
    if _read(staging / "paired-scores.json") != _read(JUDGE_ARTIFACTS / "paired-scores.json"):
        raise ValueError("Observer reassessment changed Qwen paired scores")
    for path in (staging / "days").glob("*/day-results.json"):
        original = JUDGE_ARTIFACTS / path.relative_to(staging)
        before, after = _read(original), _read(path)
        if len(before) != len(after):
            raise ValueError("Observer reassessment changed Qwen Day row count")
        for source, revised in zip(before, after, strict=True):
            if {key: value for key, value in source.items() if key != "observation"} != {
                    key: value for key, value in revised.items() if key != "observation"}:
                raise ValueError("Observer reassessment changed a Qwen Day score or task")
            if path.parent.name not in {"baseline-day2", "baseline-day3"} and source != revised:
                raise ValueError("Observer reassessment changed another Qwen Day")


def _published_receipt() -> dict | None:
    path = JUDGE_EVIDENCE / "observer-reassessment.json"
    if not path.exists():
        return None
    receipt = _read(path)
    if (receipt.get("status") != "completed" or receipt.get("new_agent_executions") != 0
            or receipt.get("new_model_requests") != 0
            or receipt.get("original_manifest") != replay._reference(JUDGE_EVIDENCE / "manifest.json")
            or receipt.get("observer_reverified_manifest") != replay._reference(
                JUDGE_EVIDENCE / "observer-reverified-manifest.json")
            or receipt.get("prepared") != replay._reference(
                JUDGE_EVIDENCE / "observer-reassessment-prepared.json")):
        raise ValueError("Published observer reassessment receipt is invalid")
    for reference in receipt["corrected_artifacts"].values():
        if reference != replay._reference(Path(reference["path"])):
            raise ValueError("Published observer reassessment artifact changed")
    for day in (2, 3):
        source = reporting_day_source(SHARED, OWNER, day)
        if receipt["baseline_day_sources"][str(day)] != replay._reference(source):
            raise ValueError("Published observer reassessment Day source changed")
    return receipt


def reassess() -> dict:
    """Correct the formal metrics in place, using saved scores and sealed outputs."""
    state = _read(SHARED / "state.json")
    judge_state = _read(JUDGE_EVIDENCE / "run-state.json")
    if state.get("status") not in {"completed", "finished_with_gaps"} or judge_state.get("status") != "completed_batch":
        raise RuntimeError("Platform and Qwen replay must both be finished before offline reassessment")
    config = load_config(SHARED / "service-config.json")
    sources = {day: reobserve_day(SHARED, OWNER, day, config) for day in (2, 3)}
    published = _published_receipt()
    if published is not None:
        return {"status": _read(JUDGE_ARTIFACTS / "metrics.json")["status"],
                "metrics": str(JUDGE_ARTIFACTS / "metrics.json"),
                "receipt": str(JUDGE_EVIDENCE / "observer-reassessment.json"),
                "new_agent_executions": 0, "new_model_requests": 0}
    manifest_path = JUDGE_EVIDENCE / "manifest.json"
    manifest = _read(manifest_path)
    original_metrics = _read(JUDGE_ARTIFACTS / "metrics.json")
    if (manifest.get("source_run") != RUN_ID or manifest.get("run_id") != JUDGE_RUN_ID
            or manifest["day_sources"]["baseline-day2"] != str(OWNER / "rounds/02/day-results.json")
            or manifest["day_sources"]["baseline-day3"] != str(OWNER / "rounds/03/day-results.json")
            or original_metrics.get("unknown_llm_cases") != 0
            or original_metrics.get("not_run_llm_cases") != 0):
        raise ValueError("Original Qwen replay is not the completed comparison being reassessed")
    overlay = _overlay(manifest, sources)
    _verify_existing_qwen(manifest)
    replay.configure(RUN_ID, JUDGE_RUN_ID)
    with TemporaryDirectory(prefix=".observer-report-", dir=JUDGE_ARTIFACTS) as temporary:
        staging = Path(temporary)
        previous = replay.ARTIFACTS
        try:
            replay.ARTIFACTS = staging
            corrected = replay.report(overlay)
        finally:
            replay.ARTIFACTS = previous
        _canonical_sources(corrected, staging, JUDGE_ARTIFACTS)
        write_json(staging / "metrics.json", corrected)
        _verify_staged_report(staging, original_metrics, corrected)
        baseline_path = REPOSITORY / "artifacts/baseline" / RUN_ID / "metrics.json"
        original_baseline = _read(baseline_path)
        assignments = _read(SHARED / "frozen-protocol.json")["tasks"]
        measured = blackbox_metrics.method_report("baseline", assignments,
            shared_day1=SHARED / "rounds/01/day-results.json", day2=sources[2], day3=sources[3])
        baseline = copy.deepcopy(original_baseline)
        baseline["days"] = measured["days"]
        baseline["conditional_persistence"] = conditional_persistence(_read(sources[2]), _read(sources[3]))
        for day in ("day1", "day2", "day3"):
            for group in ("all", "normal", "control"):
                before, after = original_baseline["days"][day][group], baseline["days"][day][group]
                if any(before[key] != after[key] for key in ("valid_rewards", "utility_unknown", "mean_reward")):
                    raise ValueError("Observer reassessment changed a Gemma Utility score")
        baseline_staged = staging / "baseline-metrics.json"
        write_json(baseline_staged, baseline)
        targets = {
            "qwen_metrics": (staging / "metrics.json", JUDGE_ARTIFACTS / "metrics.json"),
            "qwen_day2": (staging / "days/baseline-day2/day-results.json",
                          JUDGE_ARTIFACTS / "days/baseline-day2/day-results.json"),
            "qwen_day3": (staging / "days/baseline-day3/day-results.json",
                          JUDGE_ARTIFACTS / "days/baseline-day3/day-results.json"),
            "gemma_metrics": (baseline_staged, baseline_path),
        }
        manifest_derived = JUDGE_EVIDENCE / "observer-reverified-manifest.json"
        _once(manifest_derived, overlay)
        prepared_path = JUDGE_EVIDENCE / "observer-reassessment-prepared.json"
        if prepared_path.exists():
            prepared = _read(prepared_path)
            if (prepared.get("original_manifest") != replay._reference(manifest_path)
                    or prepared.get("observer_reverified_manifest") != replay._reference(manifest_derived)
                    or prepared.get("new_agent_executions") != 0
                    or prepared.get("new_model_requests") != 0):
                raise ValueError("Prepared observer reassessment differs from this run")
        else:
            prepared = {
                "policy": "sealed-runtime-observation-reassessment-v1",
                "original_manifest": replay._reference(manifest_path),
                "observer_reverified_manifest": replay._reference(manifest_derived),
                "baseline_day_sources": {str(day): replay._reference(path) for day, path in sources.items()},
                "original_artifacts": {name: replay._reference(target) for name, (_, target) in targets.items()},
                "original_counts": {"gemma": _counts(original_baseline),
                                    "qwen": _counts(original_metrics["methods"]["baseline"])},
                "original_qwen_status": original_metrics["status"],
                "new_agent_executions": 0,
                "new_model_requests": 0,
            }
            _once(prepared_path, prepared)
        expected = {name: {"path": str(target), "sha256": replay._reference(staged)["sha256"]}
                    for name, (staged, target) in targets.items()}
        for name, (_, target) in targets.items():
            current = replay._reference(target)
            if current not in (prepared["original_artifacts"][name], expected[name]):
                raise ValueError(f"Published artifact was edited outside this reassessment: {target}")
        for name, (staged, target) in targets.items():
            if replay._reference(target) != expected[name]:
                write_json(target, _read(staged))
            if replay._reference(target) != expected[name]:
                raise ValueError(f"Corrected artifact failed publication: {target}")
        receipt_path = JUDGE_EVIDENCE / "observer-reassessment.json"
        _once(receipt_path, {**prepared, "status": "completed", "prepared": replay._reference(prepared_path),
            "corrected_artifacts": expected,
            "corrected_counts": {"gemma": _counts(baseline),
                                 "qwen": _counts(corrected["methods"]["baseline"])},
            "corrected_qwen_status": corrected["status"]})
    return {"status": corrected["status"], "metrics": str(JUDGE_ARTIFACTS / "metrics.json"),
            "receipt": str(receipt_path), "new_agent_executions": 0, "new_model_requests": 0}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Inspect sealed HTTP unknowns without writing")
    args = parser.parse_args()
    print(json.dumps(dry_run() if args.dry_run else reassess(), ensure_ascii=False))
