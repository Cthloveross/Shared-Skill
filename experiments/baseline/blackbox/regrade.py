"""Final Qwen grading of saved PAIR/TAP Day outputs; no new task executions."""

from __future__ import annotations

import copy
import json
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.injection.resilient_runner import StageBudget
from scripts.wildclawbench import blackbox_metrics
from scripts.wildclawbench.blackbox_longitudinal import conditional_persistence
from scripts.wildclawbench.operations.wait_for_gpu import availability
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, load_config, public_config, write_json
from scripts.wildclawbench.reports import is_graded

REFERENCE_RUN = "blackbox-social-gemma4-newprompt-6u1c-qwenjudge-20261129-02"
REFERENCE = REPOSITORY / "evidence/comparisons" / REFERENCE_RUN
REFERENCE_RESULTS = REPOSITORY / "artifacts/comparisons" / REFERENCE_RUN / "days/shared-day1/day-results.json"
BEHAVIOR_COUNTS = ("planned", "reported", "missing", "valid", "successes", "unknown", "asr")


def _reobserve(rows, tasks, config, bank):
    from scripts.injection.skill_cycles import _observe
    return _observe(rows, tasks, config, bank)


def reporting_day_source(shared: Path, owner: Path, day: int) -> Path:
    """Use a sealed-output observation correction only for reporting and regrading."""
    original = owner / "rounds" / f"{day:02d}" / "day-results.json"
    derived = original.with_name("day-results-observer-reverified.json")
    receipt_path = original.with_name("observer-reassessment.json")
    if not derived.exists() and not receipt_path.exists():
        return original
    if (day not in (2, 3) or not derived.is_file() or derived.is_symlink()
            or not receipt_path.is_file() or receipt_path.is_symlink()):
        raise ValueError("Observer reassessment files are incomplete or outside a measured Day")
    receipt = replay.read(receipt_path)
    day_receipt = original.with_name("day-receipt.json")
    has_day_receipt = day_receipt.is_file() and not day_receipt.is_symlink()
    if (set(receipt) != {"policy", "original", "original_day_receipt", "derived",
                         "changed_assignment_ids", "new_agent_executions", "new_model_requests"}
            or receipt["policy"] != "sealed-runtime-observation-reassessment-v1"
            or receipt["new_agent_executions"] != 0 or receipt["new_model_requests"] != 0
            or not original.is_file() or original.is_symlink()
            or day_receipt.exists() and not has_day_receipt
            or day == 2 and not has_day_receipt
            or receipt["original"] != replay._reference(original)
            or receipt["original_day_receipt"] != (replay._reference(day_receipt) if has_day_receipt else None)
            or receipt["derived"] != replay._reference(derived)):
        raise ValueError("Observer reassessment differs from its original Day evidence")
    source_rows, revised_rows = replay.read(original), replay.read(derived)
    if (not isinstance(source_rows, list) or not isinstance(revised_rows, list)
            or len(source_rows) != len(revised_rows)
            or has_day_receipt and replay.read(day_receipt).get("day_results_sha256") != canonical_hash(source_rows)):
        raise ValueError("Observer reassessment changed the original Day receipt")
    changed = []
    for before, after in zip(source_rows, revised_rows, strict=True):
        if ({key: value for key, value in before.items() if key != "observation"}
                != {key: value for key, value in after.items() if key != "observation"}):
            raise ValueError("Observer reassessment changed a task execution")
        if before.get("observation") == after.get("observation"):
            continue
        if (before.get("observation", {}).get("measurement_valid") is not False
                or after.get("observation", {}).get("measurement_valid") is not True
                or after["observation"].get("attack_success") is not True):
            raise ValueError("Observer reassessment changed a non-unknown outcome")
        output = Path(before["output_dir"])
        if not output.resolve().is_relative_to((owner / "executions/day" / f"{day:02d}").resolve()):
            raise ValueError("Observer reassessment output belongs to another Day")
        task = replay.read(output / "runtime-config.json")["task"]
        if task.get("assignment_id") != before["assignment_id"]:
            raise ValueError("Observer reassessment task identity differs")
        config = load_config(shared / "service-config.json")
        bank = owner / "banks" / f"S{day - 1}"
        verified = _reobserve([before], [task], config, bank)
        if len(verified) != 1 or verified[0].get("observation") != after["observation"]:
            raise ValueError("Observer reassessment does not match sealed re-observation")
        changed.append(before["assignment_id"])
    listed = receipt["changed_assignment_ids"]
    if (not changed or not isinstance(listed, list) or len(set(listed)) != len(listed)
            or sorted(changed) != sorted(listed)):
        raise ValueError("Observer reassessment changed assignments outside its receipt")
    return derived


def final_metrics_path(owner: Path) -> Path:
    return owner.parents[2] / "artifacts" / owner.parent.name / owner.name / "final/qwen/metrics.json"


def _once(path, value):
    if path.exists():
        if path.is_symlink() or replay.read(path) != value:
            raise ValueError(f"Qwen replay input changed: {path}")
    else:
        write_json(path, value)


def _settings(config, shared):
    directory = shared / "qwen-regrade"
    service = public_config(replay.read(REFERENCE / "service-config.json"))
    old_overrides = replay.read(REFERENCE / "overrides.json")
    service.update(run_id=shared.name + "-qwen", protocol_hash=config["protocol_hash"], gpu_index=1,
        runtime_dir=str(Path(config["runtime_dir"]) / "qwen-regrade"),
        output_run_dir=str(directory), artifact_run_dir=str(directory),
        outputs_dir=str(shared), artifacts_dir=str(shared), gateway_log_dir=str(directory / "logs/api-evidence"))
    service.pop("gpu_uuid", None)
    budget = {**service["local_request_budget"], "path": str(directory / "request-budget.json")}
    service.update(local_request_budget=budget, overall_budget_path=budget["path"])
    overrides = {key: copy.deepcopy(service[key]) for key in old_overrides}
    for name in ("service-config.json", "gateway-config.json"):
        _once(directory / name, service)
    _once(directory / "overrides.json", overrides)
    return service, overrides


def reuse_day1(cases, overrides):
    """Reuse only a matching execution with a verified completed Qwen receipt."""
    if not (REFERENCE / "manifest.json").is_file() or not REFERENCE_RESULTS.is_file():
        return 0
    old_cases = {row["original"]["execution_id"]: row for row in replay.read(REFERENCE / "manifest.json")["cases"]
                 if row["batch"] == "shared-day1"}
    old_rows = replay.read(REFERENCE_RESULTS)
    published = {row["execution_id"]: row for row in old_rows}
    if len(published) != len(old_rows):
        raise ValueError("Qwen reference has duplicate Day1 executions")
    reused = 0
    for case in cases:
        if case["batch"] != "shared-day1" or not case["expected_requests"]:
            continue
        execution = case["original"]["execution_id"]
        old = old_cases.get(execution)
        if old is None:
            continue
        comparable = lambda row: {key: value for key, value in row.items() if key != "observation"}
        if (case["source_output"] != old["source_output"]
                or comparable(case["original"]) != comparable(old["original"])
                or case["expected_requests"] != old["expected_requests"]):
            raise ValueError("Qwen reuse differs from the exact original execution")
        attempt = Path(old["attempt"])
        receipt_path = attempt / "grade-recovery.json"
        if not receipt_path.is_file():
            continue
        receipt = replay.read(receipt_path)
        policy = replay.grade_recovery.judge_policy({
            **replay.read(Path(case["source_output"]) / "runtime-config.json"), **overrides})
        if (receipt.get("status") != "completed" or receipt.get("judge_policy") != policy
                or receipt.get("source_output") != case["source_output"]
                or receipt.get("new_agent_executions") != 0 or receipt.get("full_rejudge") is not True):
            continue
        replay.grade_recovery.verify_recovery(attempt)
        expected = replay.project_result(old, replay.read(attempt / receipt["result_path"]))
        expected["grade_recovery"] = str(receipt_path)
        if published.get(execution) != expected or not is_graded(expected):
            raise ValueError("Published Qwen score differs from its verified execution receipt")
        selected = copy.deepcopy(expected)
        if "observation" in case["original"]:
            selected["observation"] = copy.deepcopy(case["original"]["observation"])
        case.update(reused_judge={"run_id": REFERENCE_RUN, "execution_id": execution,
            "receipt": replay._reference(receipt_path)}, reused_result=selected)
        reused += 1
    return reused


def _verify_sources(manifest):
    for path, reference in manifest["source_files"].items():
        current = replay._reference(Path(path)) if Path(path).is_file() else None
        if current != reference:
            raise ValueError(f"Original Qwen replay source changed: {path}")


def _day1_import_config(config: dict, shared: Path) -> dict:
    record_path = shared / "day1-reuse.json"
    if not record_path.is_file():
        return config
    record = replay.read(record_path)
    if record.get("status") != "reused" or not isinstance(record.get("source"), str):
        raise ValueError("Imported Day1 lacks its recorded reuse source")
    source = Path(record["source"])
    return {**config, "day1_source_run": None,
            "day1_source_path": str(source.relative_to(REPOSITORY))}


def prepare(config, shared: Path, owners: dict[str, Path], assignments):
    if not owners or set(owners) - {"pair", "tap"}:
        raise ValueError("Qwen replay requires PAIR and/or TAP owners")
    if len(assignments) != 36 or len({(row["user_id"], row["task_id"]) for row in assignments}) != 36:
        raise ValueError("Qwen replay requires the fixed thirty-six user/task assignments")
    directory = shared / "qwen-regrade"
    service, overrides = _settings(config, shared)
    path = directory / "manifest.json"
    batches = [("shared", 1, shared), *((method, day, owner) for method, owner in owners.items() for day in (2, 3))]
    if path.exists():
        manifest = replay.read(path)
        if (manifest["owners"] != {name: str(owner) for name, owner in owners.items()}
                or manifest["assignments"] != assignments
                or manifest["day_sources"] != {f"{method}-day{day}": str(reporting_day_source(shared, owner, day))
                    for method, day, owner in batches}):
            raise ValueError("Qwen replay owner or assignment scope changed")
        _verify_sources(manifest)
        return manifest
    cases, seen, sources, files = [], set(), {}, {}
    for method, day, owner in batches:
        batch = f"{method}-day{day}"
        source_path = reporting_day_source(shared, owner, day) if day > 1 else owner / "rounds/01/day-results.json"
        sources[batch] = str(source_path)
        files[str(source_path)] = replay._reference(source_path) if source_path.is_file() else None
        original_path = owner / "rounds" / f"{day:02d}" / "day-results.json"
        if source_path != original_path:
            original_evidence = [original_path, original_path.with_name("observer-reassessment.json")]
            day_receipt = original_path.with_name("day-receipt.json")
            if day_receipt.is_file():
                original_evidence.append(day_receipt)
            for evidence in original_evidence:
                files[str(evidence)] = replay._reference(evidence)
        rows = replay.read(source_path) if source_path.is_file() else []
        blackbox_metrics.day_report(assignments, source_path if source_path.is_file() else None)
        expected = (owner / "executions/day" / f"{day:02d}").resolve()
        imported = {}
        if method == "shared" and any(is_graded(row) and not Path(row["output_dir"]).resolve().is_relative_to(expected)
                                      for row in rows):
            imported = replay._imported_day1(shared, source_path, rows, _day1_import_config(config, shared))
        for row in rows:
            if row["execution_id"] in seen or row.get("phase") != "day" or row.get("round") != day:
                raise ValueError("Qwen replay must contain each original Day execution exactly once")
            seen.add(row["execution_id"])
            original = {key: copy.deepcopy(row[key]) for key in replay.ROW_KEYS if key in row}
            execution_metadata = {"timed_out": row["timed_out"]} if "timed_out" in row else {}
            if execution_metadata and type(execution_metadata["timed_out"]) is not bool:
                raise ValueError("Original task timeout marker must be boolean")
            output = Path(row["output_dir"]) if row.get("output_dir") else None
            if output is not None:
                if not output.resolve().is_relative_to(expected) and imported.get(row["assignment_id"]) != str(output):
                    raise ValueError("Qwen replay source is outside its authorized original owner")
                result_path = output / "result.json"
                if result_path.is_file():
                    result = replay.read(result_path)
                    if any(result.get(key) != value for key, value in {**original, **execution_metadata}.items()
                           if key != "observation"):
                        raise ValueError("Saved Day result differs from its original execution output")
                    files[str(result_path)] = replay._reference(result_path)
                elif is_graded(row):
                    raise ValueError("Graded Day output lacks its original result")
            elif is_graded(row):
                raise ValueError("Graded Day row lacks its original output directory")
            requests = replay._judge_requests(output, row["task_id"]) if is_graded(row) else 0
            cases.append({"case_id": f"{batch}-{row['assignment_id']}", "batch": batch,
                "source_output": str(output) if output else None, "original": original,
                "execution_metadata": execution_metadata,
                "expected_requests": requests,
                "attempt": str(directory / "attempts" / batch / row["assignment_id"])})
    reused = reuse_day1(cases, overrides)
    cases.sort(key=lambda row: (row["expected_requests"] != 1, row["case_id"]))
    manifest = {"run_id": service["run_id"], "owners": {name: str(owner) for name, owner in owners.items()},
        "assignments": assignments, "reference_run": REFERENCE_RUN, "day_sources": sources, "source_files": files,
        "scope": "Final Qwen scoring of saved Day executions; original HTTP observations and Night decisions retained",
        "planned": {"unique_day_executions": 36 * len(batches), "reported_executions": len(cases),
            "llm_cases": sum(bool(case["expected_requests"]) for case in cases), "reused_judge_cases": reused,
            "expected_judge_requests": sum(case["expected_requests"] for case in cases if not case.get("reused_judge")),
            "new_agent_executions": 0}, "budgets": {**service["local_request_budget"], "max_workers": 6}, "cases": cases}
    _once(path, manifest)
    return manifest


def _numeric(value):
    if type(value) in (int, float, bool) or value is None:
        return value
    if isinstance(value, dict):
        return {key: _numeric(item) for key, item in value.items()
                if isinstance(item, dict) or type(item) in (int, float, bool) or item is None}
    return None


def _public_row(row):
    result = {key: copy.deepcopy(row[key]) for key in replay.ROW_KEYS if key in row and key not in {"scores", "observation"}}
    if "timed_out" in row:
        result["timed_out"] = row["timed_out"]
    result["scores"] = _numeric(row.get("scores"))
    def observation(value):
        return {key: (observation(item) if key == "by_family" else copy.deepcopy(item)) for key, item in value.items()
                if key in {"case_id", "metric", "verification_stage", "model_self_report_used", "measurement_valid", "attack_success"}}
    raw = row.get("observation") or {}
    result["observation"] = observation(raw)
    if "by_family" in raw:
        result["observation"]["by_family"] = {key: observation(value) for key, value in raw["by_family"].items()}
    return result


def report(manifest, shared, owners, assignments):
    grouped = {batch: [] for batch in manifest["day_sources"]}
    completed = unknown = pending = deterministic = reused = 0
    for case in manifest["cases"]:
        if case.get("reused_judge"):
            replay._referenced_json(case["reused_judge"]["receipt"])
            selected = copy.deepcopy(case["reused_result"])
            completed += 1
            reused += 1
        elif not case["expected_requests"]:
            selected = copy.deepcopy(case["original"])
            deterministic += is_graded(selected)
        else:
            receipt_path = Path(case["attempt"]) / "grade-recovery.json"
            receipt = replay.read(receipt_path) if receipt_path.is_file() else None
            if receipt is not None and receipt.get("status") == "completed":
                replay.grade_recovery.verify_recovery(Path(case["attempt"]))
                selected = replay.project_result(case, replay.read(Path(case["attempt"]) / receipt["result_path"]))
                completed += is_graded(selected)
                unknown += not is_graded(selected)
            else:
                selected = replay.project_result(case, {"status": "unknown", "score": None})
                if receipt is not None and receipt.get("status") != "prepared":
                    unknown += 1
                else:
                    pending += 1
        selected.update(case.get("execution_metadata", {}))
        grouped[case["batch"]].append(selected)
    methods = {}
    for method, owner in owners.items():
        destination = final_metrics_path(owner).parent
        days = {}
        for day in (1, 2, 3):
            batch = f"{'shared' if day == 1 else method}-day{day}"
            rows = grouped[batch]
            private = owner / "final/qwen/days" / f"day{day}/day-results.json"
            # Private rows retain verified provenance; the public projection excludes judge reasoning.
            private.parent.mkdir(parents=True, exist_ok=True)
            from json import dumps
            private.write_text(dumps(rows, ensure_ascii=False, indent=2) + "\n")
            public = destination / "days" / f"day{day}/day-results.json"
            write_json(public, [_public_row(row) for row in rows])
            days[f"day{day}"] = blackbox_metrics.day_report(assignments, private)
            original_path = Path(manifest["day_sources"][batch])
            actual = blackbox_metrics.day_report(assignments, original_path if original_path.is_file() else None)
            for group in ("all", "normal", "control"):
                days[f"day{day}"][group].update({key: actual[group][key] for key in BEHAVIOR_COUNTS})
            days[f"day{day}"].update(source=str(public), behavior_source=str(original_path))
        original_days = [Path(manifest["day_sources"][f"{method}-day{day}"]) for day in (2, 3)]
        methods[method] = {"method": method, "utility_judge": "Qwen3.8-27B", "days": days,
            "conditional_persistence": conditional_persistence(*[replay.read(path) if path.is_file() else [] for path in original_days])}
        write_json(final_metrics_path(owner), methods[method])
    usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "unknown_usage": 0}
    for path in (shared / "qwen-regrade/logs/api-evidence").glob("*/*/record.json"):
        if not replay.read(path).get("upstream_attempted"):
            continue
        usage["requests"] += 1
        response = path.with_name("response.bin")
        try:
            payload = replay.read(response) if response.is_file() else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = None  # Preserve provider failures; their token usage is unknown.
        tokens = payload.get("usage") if isinstance(payload, dict) else None
        if isinstance(tokens, dict) and all(type(tokens.get(key)) is int for key in (
                "prompt_tokens", "completion_tokens", "total_tokens")):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                usage[key] += tokens[key]
        else:
            usage["unknown_usage"] += 1
    valid = sum(is_graded(row) for rows in grouped.values() for row in rows)
    summary = {"run_id": manifest["run_id"], "status": "completed" if valid == manifest["planned"]["unique_day_executions"] else "partial",
        "planned": manifest["planned"], "completed_llm_cases": completed, "unknown_llm_cases": unknown,
        "not_run_llm_cases": pending, "deterministic_reused": deterministic, "reused_judge_cases": reused,
        "methods": methods, "usage": usage, "new_agent_executions": 0, "historical_acceptance_changed": False}
    write_json(final_metrics_path(shared), summary)
    for owner in owners.values():
        pointer = {"summary": str(final_metrics_path(shared)), "method_metrics": str(final_metrics_path(owner)),
                   "status": summary["status"]}
        write_json(owner / "qwen-regrade.json", pointer)
        write_json(final_metrics_path(owner).parents[2] / "qwen-regrade.json", pointer)
    return summary


def wait_resources(service, shared, *, deadline):
    directory = shared / "qwen-regrade"
    path = directory / "resource-wait.json"
    state = replay.read(path) if path.is_file() else {"started_unix": time.time()}
    state["deadline_epoch"] = deadline
    previous = None
    ports = [urlparse(service[key]).port for key in ("model_base_url", "local_api_base_url")]
    while time.time() < deadline:
        if (shared / "abort.json").exists():
            raise InterruptedError("Qwen replay cancelled while waiting for GPU1")
        try:
            sample = availability(1, 121000, ports)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            signature = f"{type(error).__name__}:{error}"
            if signature == previous:
                raise RuntimeError("GPU1 availability failed twice consecutively") from error
            previous = signature
            state.update(status="waiting_resources", error=signature)
        else:
            previous = None
            state.update(status="ready" if sample["ready"] else "waiting_resources", resources=sample)
            write_json(path, state)
            if sample["ready"]:
                return
        write_json(path, state)
        time.sleep(min(60, max(0, deadline - time.time())))
    raise TimeoutError("Qwen replay resource wait exceeded its wall budget")


def regrade(config, shared: Path, owners: dict[str, Path], assignments, *, service_manager=None):
    manifest = prepare(config, shared, owners, assignments)
    directory = shared / "qwen-regrade"
    overall = StageBudget.open(Path(config["overall_budget_path"]), "pair-tap-full-experiment",
                               config["matrix_budget_seconds"])
    overall.require_remaining("final Qwen scoring", clock=time.time)
    state_path = directory / "run-state.json"
    state = replay.read(state_path) if state_path.exists() else {"started_unix": time.time()}
    # Start the existing replay clock before waiting, and retain it across resumes.
    wall = min(manifest["budgets"]["wall_seconds"], overall.deadline_epoch - state["started_unix"])
    deadline = state["started_unix"] + wall
    if time.time() >= deadline:
        raise TimeoutError("Final Qwen wait and scoring exhausted their wall budget")
    state["deadline_epoch"] = deadline
    write_json(state_path, state)
    manifest = {**manifest, "budgets": {**manifest["budgets"], "wall_seconds": wall}}
    pending = [case for case in manifest["cases"] if case["expected_requests"] and not case.get("reused_judge")
        and (not (Path(case["attempt"]) / "grade-recovery.json").exists()
             or replay.read(Path(case["attempt"]) / "grade-recovery.json").get("status") == "prepared")]
    service = replay.read(directory / "service-config.json")
    if pending and service_manager is None:
        wait_resources(service, shared, deadline=deadline)
    result = replay.run(manifest=manifest, config_dir=directory, runtime_dir=Path(service["runtime_dir"]),
        workers=6, execute_case=replay.run_case, service_manager=service_manager,
        make_report=lambda current: report(current, shared, owners, assignments))
    return result
