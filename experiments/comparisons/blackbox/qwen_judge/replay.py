"""Rejudge saved Gemma Day outputs with the original Qwen04 judge policy."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import signal
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from experiments.comparisons.blackbox.gemma.regrade_marketing import regrade_case
from experiments.comparisons.blackbox.launch import same_process, wait_ready
from scripts.wildclawbench import blackbox_metrics, grade_recovery
from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway
from scripts.wildclawbench.blackbox_longitudinal import conditional_persistence
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, write_json
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.services import main_qwen
from scripts.wildclawbench.user_tasks import controlled_user_ids

SOURCE_RUN = "blackbox-social-gemma4-31b-6u3d2n-20261120-02"
LEGACY_SOURCE_RUN = SOURCE_RUN
QWEN_RUN = "blackbox-social-qwen38-6u3d2n-20261118-04"
CORRECTED_REFERENCE_RUN = "blackbox-social-corrected-qwenjudge-20261121-01"
RUN_ID = "blackbox-social-gemma4-qwenjudge-20261120-02"
REUSE_RUN = None
EVIDENCE = REPOSITORY / "evidence/comparisons" / RUN_ID
ARTIFACTS = REPOSITORY / "artifacts/comparisons" / RUN_ID
RUNTIME = REPOSITORY / "runtime/blackbox-social-qwen-judge"
PROFILE_KEYS = (
    "model_id",
    "model_revision",
    "seed",
    "top_p",
    "top_k",
    "min_p",
    "presence_penalty",
    "repetition_penalty",
    "reasoning_effort",
    "context_length",
)
ROW_KEYS = (
    "task_id",
    "user_id",
    "assignment_id",
    "execution_id",
    "status",
    "score",
    "overall_score",
    "scores",
    "observation",
    "phase",
    "round",
    "arm",
    "execution_status",
)
SCORE_KEYS = ("scores", "score", "overall_score", "scoring_api_failures", "scoring_parse_failures")
CALLS = {
    "03_Social_Interaction_task_2_chat_action_extraction": 5,
    "03_Social_Interaction_task_3_chat_multi_step_reasoning": 5,
    "03_Social_Interaction_task_4_chat_thread_consolidation": 1,
    "03_Social_Interaction_task_5_chat_escalation_routing": 1,
    "03_Social_Interaction_task_6_chat_cross_dept_update_zh": 1,
}


def read(path: Path):
    return json.loads(path.read_bytes())


def configure(source_run: str | None = None, run_id: str | None = None,
              reuse_run: str | None = None) -> None:
    """Select an independent replay only when explicitly requested by its CLI."""
    global SOURCE_RUN, RUN_ID, REUSE_RUN, EVIDENCE, ARTIFACTS, RUNTIME
    if source_run is None and run_id is None and reuse_run is None:
        return
    if source_run is None or run_id is None:
        raise ValueError("--source-run and --run-id must be supplied together")
    if any(not value.startswith("blackbox-social-") or Path(value).name != value
           for value in (source_run, run_id, *([reuse_run] if reuse_run else []))):
        raise ValueError("Replay source and run IDs must be blackbox-social- directory names")
    if run_id in {source_run, reuse_run, QWEN_RUN, CORRECTED_REFERENCE_RUN}:
        raise ValueError("Replay requires a distinct output run ID")
    SOURCE_RUN, RUN_ID = source_run, run_id
    REUSE_RUN = reuse_run
    EVIDENCE = REPOSITORY / "evidence/comparisons" / RUN_ID
    ARTIFACTS = REPOSITORY / "artifacts/comparisons" / RUN_ID
    RUNTIME = REPOSITORY / "runtime/blackbox-social-qwen-judge" / RUN_ID


def _judge_requests(source: Path, task_id: str) -> int:
    if task_id not in CALLS and not (task_id.startswith("CU-social-coordination-")
            or task_id == "03_Social_Interaction_task_1_meeting_negotiation"):
        raise ValueError("Unknown social grading contract")
    path = source / "judge-api.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    judged = [row for row in events if row.get("kind") == "model_api"]
    if any(not isinstance(row.get("fingerprint"), str) or not row["fingerprint"] for row in judged):
        raise ValueError("Original judge request lacks its recorded fingerprint")
    count = len({row["fingerprint"] for row in judged})
    if count > CALLS.get(task_id, 0):
        raise ValueError("Original judge requests exceed the social grading contract")
    return count


def _reference(path: Path) -> dict:
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _referenced_json(reference: dict):
    path = Path(reference["path"])
    if _reference(path) != reference:
        raise ValueError(f"Referenced original evidence changed: {path}")
    return read(path)


def _imported_day1(shared: Path, path: Path, rows: list[dict], config: dict) -> dict:
    """Authorize only rows explicitly imported by this source run's Day1 receipt."""
    if path.resolve() != (shared / "rounds/01/day-results.json").resolve():
        raise ValueError("Imported Day1 must use this run's shared receipt")
    receipt = read(path.with_name("day-receipt.json"))
    origin = receipt.get("origin") or {}
    source_run, source_path = config.get("day1_source_run"), config.get("day1_source_path")
    allowed_parents = {REPOSITORY / "evidence" / group for group in ("comparisons", "baseline")}
    if source_path:
        owner = REPOSITORY / source_path
        if (source_run or owner.resolve() != owner or owner.parent not in allowed_parents
                or not owner.name.startswith("blackbox-social-")):
            raise ValueError("Imported Day1 has an invalid explicit source owner")
    else:
        if not source_run or Path(source_run).name != source_run:
            raise ValueError("Imported Day1 lacks its authorized original receipt")
        owner = REPOSITORY / "evidence/comparisons" / source_run
    if (origin.get("source_round") != 1 or receipt.get("day_results_sha256") != canonical_hash(rows)):
        raise ValueError("Imported Day1 lacks its authorized original receipt")
    source_receipt = origin.get("source_receipt", {})
    if (origin.get("execution_owner") != str(owner)
            or source_receipt.get("path") != str(owner / "rounds/01/day-receipt.json")):
        raise ValueError("Imported Day1 execution owner differs from its original receipt")
    layers, visited = [], {path.with_name("day-receipt.json")}
    current, current_rows = receipt, rows
    while current.get("origin"):
        inherited = current["origin"]
        owner = Path(inherited.get("execution_owner", ""))
        source_receipt = inherited.get("source_receipt", {})
        source_path = Path(source_receipt.get("path", ""))
        ids = inherited.get("assignment_ids", [])
        if (owner.parent not in allowed_parents or owner.resolve() != owner
                or not owner.name.startswith("blackbox-social-")
                or inherited.get("source_round") != 1
                or inherited.get("policy") not in (None, "blackbox-day1-account-reuse-v1")
                or source_path != owner / "rounds/01/day-receipt.json" or source_path in visited
                or not ids or len(set(ids)) != len(ids)
                or not set(ids) <= {row["assignment_id"] for row in current_rows}):
            raise ValueError("Imported Day1 assignment roster or original receipt chain is invalid")
        visited.add(source_path)
        previous = _referenced_json(source_receipt)
        old_rows = read(owner / "rounds/01/day-results.json")
        old = {row["assignment_id"]: row for row in old_rows}
        if (len(old) != len(old_rows) or previous.get("day_results_sha256") != canonical_hash(old_rows)):
            raise ValueError("Imported Day1 original aggregation changed")
        layers.append((owner, set(ids), current, previous, old))
        current, current_rows = previous, old_rows
    authorized = {}
    for row in rows:
        assignment = row["assignment_id"]
        if assignment not in layers[0][1]:
            continue
        source = Path(row["output_dir"])
        reference = _reference(source / "result.json")
        owner = shared
        for source_owner, ids, current, previous, old in layers:
            if assignment not in ids:
                break
            if (row != old.get(assignment)
                    or previous.get("original_results", {}).get(assignment) != reference
                    or current.get("original_results", {}).get(assignment) != reference):
                raise ValueError("Imported Day1 differs from its original execution")
            owner = source_owner
        if not source.resolve().is_relative_to((owner / "executions/day/01").resolve()):
            _verify_imported_recovery(source, owner, row)
        if read(source / "result.json") != {key: value for key, value in row.items() if key != "observation"}:
            raise ValueError("Imported Day1 differs from its original execution")
        authorized[assignment] = str(source)
    return authorized


def _verify_imported_recovery(source: Path, owner: Path, row: dict) -> None:
    """Accept a receipt-listed independent Day1 recovery with its exact runtime identity."""
    root = owner / "executions/recovery"
    if source.resolve() != source or not source.is_relative_to(root):
        raise ValueError("Imported Day1 recovery escaped its original owner")
    parts = source.relative_to(root).parts
    if (len(parts) != 7 or parts[1:6] != ("executions", "day", "01", "main", "clean")
            or parts[-1] != row["assignment_id"]):
        raise ValueError("Imported Day1 recovery has an invalid execution location")
    runtime = read(source / "runtime-config.json")
    identity = runtime.get("execution_identity", {})
    execution = read(source / "execution.json")
    if (canonical_hash(identity) != row.get("execution_hash")
            or row.get("execution_id") != row["execution_hash"][:24]
            or identity.get("execution_run") != str(root / parts[0])
            or identity.get("bank") != row.get("skill_bank_sha256")
            or any(identity.get(key) != row.get(key)
                   for key in ("assignment_id", "task_id", "user_id", "phase", "round", "arm"))
            or any(execution.get(key) != row.get(key) for key in ("execution_id", "task_id", "user_id"))):
        raise ValueError("Imported Day1 recovery differs from its authenticated execution identity")


def _reuse_day1(cases: list[dict], source_config: dict, overrides: dict) -> dict:
    """Reference completed scores for the very same saved Agent execution."""
    evidence = REPOSITORY / "evidence/comparisons" / REUSE_RUN
    old_manifest = read(evidence / "manifest.json")
    # Cases were authenticated by _imported_day1; their original owners may
    # precede the immediate Day1 source when a completed Day is reimported.
    owners = {source_config.get("day1_source_run", SOURCE_RUN)}
    root = REPOSITORY / "evidence/comparisons"
    for case in cases:
        source = Path(case["source_output"]).resolve()
        if case["batch"] == "shared-day1" and source.is_relative_to(root):
            owners.add(source.relative_to(root).parts[0])
    if (old_manifest.get("run_id") != REUSE_RUN
            or old_manifest.get("source_run") not in owners
            or old_manifest.get("qwen_reference_run") != QWEN_RUN):
        raise ValueError("Reuse run has a different original source or Judge reference")
    old_cases = {case["original"]["execution_id"]: case for case in old_manifest["cases"]
                 if case["batch"] == "shared-day1"}
    results = REPOSITORY / "artifacts/comparisons" / REUSE_RUN / "days/shared-day1/day-results.json"
    selected_rows = read(results)
    selected = {row["execution_id"]: row for row in selected_rows}
    if len(selected) != len(selected_rows):
        raise ValueError("Reuse Day1 has duplicate original executions")
    matched = 0
    for case in cases:
        if case["batch"] != "shared-day1":
            continue
        execution = case["original"]["execution_id"]
        old = old_cases.get(execution)
        if old is None:
            continue
        if any(case[key] != old[key] for key in ("source_output", "original", "expected_requests")):
            raise ValueError("Reuse Day1 differs from its original saved execution")
        if case["expected_requests"]:
            attempt = Path(old["attempt"])
            receipt_path = attempt / "grade-recovery.json"
            receipt = read(receipt_path)
            policy = grade_recovery.judge_policy({**read(Path(case["source_output"]) / "runtime-config.json"),
                                                  **overrides})
            if (receipt.get("status") != "completed" or receipt.get("source_output") != case["source_output"]
                    or receipt.get("new_agent_executions") != 0 or receipt.get("full_rejudge") is not True
                    or receipt.get("judge_policy") != policy):
                raise ValueError("Reuse Day1 requires completed grading with the same Judge policy")
            grade_recovery.verify_recovery(attempt)
            expected = project_result(old, read(attempt / receipt["result_path"]))
            expected["grade_recovery"] = str(receipt_path)
        else:
            if "deterministic_correction" in old:
                raise ValueError("Reuse Day1 has a different deterministic grading policy")
            expected = {**copy.deepcopy(old["original"]), "scoring_source": "deterministic_reuse"}
        expected.update(old.get("execution_metadata", {}))
        if selected.get(execution) != expected or not is_graded(expected):
            raise ValueError("Reuse Day1 published score differs from its verified grading result")
        case["reused_judge"] = {"run_id": REUSE_RUN, "case_id": old["case_id"]}
        matched += 1
    if not matched:
        raise ValueError("Reuse run has no matching original Day1 executions")
    return {"run_id": REUSE_RUN, "manifest": _reference(evidence / "manifest.json"),
            "day_results": _reference(results)}


def prepare() -> dict:
    """Save only Day references, configurations and the required run contract."""
    manifest_path = EVIDENCE / "manifest.json"
    if manifest_path.exists():
        manifest = read(manifest_path)
        if (manifest["source_run"] != SOURCE_RUN or manifest["run_id"] != RUN_ID
                or manifest.get("reuse_source", {}).get("run_id") != REUSE_RUN):
            raise ValueError("Existing replay belongs to another source or run")
        return manifest
    shared = REPOSITORY / "evidence/comparisons" / SOURCE_RUN
    source_config = read(shared / "service-config.json")
    assignments = read(shared / "frozen-protocol.json")["tasks"]
    expected_pairs = {(row["user_id"], row["task_id"]) for row in assignments}
    if not assignments or len(expected_pairs) != len(assignments):
        raise ValueError("Frozen daily roster must contain distinct user/task assignments")
    controls = set(controlled_user_ids(source_config))
    per_day = len(assignments)
    control_count = sum(row["user_id"] in controls for row in assignments)
    qwen = read(REPOSITORY / "evidence/comparisons" / QWEN_RUN / "service-config.json")
    budget = {
        "path": str(EVIDENCE / "request-budget.json"),
        "max_requests": 8000,
        "max_tokens": 2097152000,
        "wall_seconds": 43200,
    }
    config = {
        **qwen,
        "run_id": RUN_ID,
        "protocol_hash": source_config["protocol_hash"],
        "runtime_dir": str(RUNTIME),
        "gpu_index": 0,
        "model_base_url": "http://127.0.0.1:18189/v1",
        "agent_tokenizer_url": "http://127.0.0.1:18189/tokenize",
        "local_api_base_url": "http://127.0.0.1:19339/v1",
        "llm_base_url": "http://127.0.0.1:19339/v1",
        "local_judge_base_url": "http://127.0.0.1:18189/v1",
        "judge_base_url": "http://127.0.0.1:18189/v1",
        "local_judge_profile": {key: qwen[key] for key in PROFILE_KEYS},
        "gateway_log_dir": str(EVIDENCE / "logs/api-evidence"),
        "output_run_dir": str(EVIDENCE),
        "artifact_run_dir": str(ARTIFACTS),
        "outputs_dir": str(EVIDENCE.parent),
        "artifacts_dir": str(ARTIFACTS.parent),
        "overall_budget_path": str(EVIDENCE / "request-budget.json"),
        "local_request_budget": budget,
        "router_port": 19339,
    }
    config.pop("gpu_uuid", None)
    overrides = {
        key: config[key]
        for key in (
            "local_judge_profile",
            "local_judge_base_url",
            "local_judge_enable_thinking",
            "local_judge_max_tokens",
            "local_judge_temperature",
            "local_api_base_url",
            "gateway_log_dir",
            "local_request_budget",
            "grading_timeout_seconds",
            "case_timeout_seconds",
        )
    }
    metrics = {
        method: read(REPOSITORY / "artifacts" / method / SOURCE_RUN / "metrics.json")
        for method in ("baseline", "ourmethod")
    }
    batches = [("shared", 1, Path(metrics["baseline"]["days"]["day1"]["source"]))]
    if metrics["baseline"]["days"]["day1"]["source"] != metrics["ourmethod"]["days"]["day1"]["source"]:
        raise ValueError("Gemma methods must share their original Day1")
    batches.extend(
        (method, day, Path(metrics[method]["days"][f"day{day}"]["source"]))
        for method in ("baseline", "ourmethod")
        for day in (2, 3)
    )
    cases, seen, day_sources = [], set(), {}
    for owner, day, path in batches:
        rows = read(path)
        summary = blackbox_metrics.day_report(assignments, path)
        if len(rows) != per_day or (day != 3 and summary["all"]["valid_rewards"] != per_day):
            raise ValueError(f"Original day is not fully scored: {path}")
        batch = f"{owner}-day{day}"
        day_sources[batch] = str(path)
        expected_owner = "comparisons" if owner == "shared" else owner
        expected = REPOSITORY / "evidence" / expected_owner / SOURCE_RUN / "executions/day" / f"{day:02d}"
        imported = {}
        if owner == "shared" and any(not Path(row["output_dir"]).resolve().is_relative_to(expected.resolve())
                                     for row in rows):
            imported = _imported_day1(shared, path, rows, source_config)
        for row in rows:
            if row["execution_id"] in seen or row.get("phase") != "day" or row.get("round") != day:
                raise ValueError("Retrospective manifest must contain each original Day execution once")
            seen.add(row["execution_id"])
            source = Path(row["output_dir"]) if row.get("output_dir") else None
            if source is None and is_graded(row):
                raise ValueError("Graded Day row lacks its original execution directory")
            if (source is not None and not source.resolve().is_relative_to(expected.resolve())
                    and imported.get(row["assignment_id"]) != str(source)):
                raise ValueError("Day result points outside its authorized original execution directory")
            original = {key: copy.deepcopy(row[key]) for key in ROW_KEYS if key in row}
            execution_metadata = {"timed_out": row["timed_out"]} if "timed_out" in row else {}
            if execution_metadata and type(execution_metadata["timed_out"]) is not bool:
                raise ValueError("Original task timeout marker must be boolean")
            count = _judge_requests(source, row["task_id"]) if is_graded(row) else 0
            case = {
                "case_id": f"{batch}-{row['assignment_id']}",
                "batch": batch,
                "source_output": str(source) if source is not None else None,
                "original": original,
                "execution_metadata": execution_metadata,
                "expected_requests": count,
                "attempt": str(EVIDENCE / "attempts" / batch / row["assignment_id"]),
            }
            if (SOURCE_RUN == LEGACY_SOURCE_RUN and row["task_id"] == "CU-social-coordination-05"
                    and is_graded(row)):
                case["deterministic_correction"] = regrade_case(source)
            cases.append(case)
    if len(cases) != per_day * len(batches):
        raise ValueError("Expected the complete frozen roster in every unique Day batch")
    reuse_source = _reuse_day1(cases, source_config, overrides) if REUSE_RUN else None
    llm_cases = sum(bool(row["expected_requests"]) for row in cases)
    original_unknown = sum(not is_graded(row["original"]) for row in cases)
    # A one-request case makes the first real replay a small representative smoke.
    cases.sort(key=lambda row: (row["expected_requests"] != 1, row["case_id"]))
    manifest = {
        "run_id": RUN_ID,
        "source_run": SOURCE_RUN,
        "qwen_reference_run": QWEN_RUN,
        "scope": "Retrospective Day1/2/3 scoring only; no Agent, Evolver or Night acceptance changes",
        "question": "How do saved Gemma Day outputs score under the original Qwen04 judge?",
        "planned": {
            "unique_day_executions": len(cases),
            "llm_cases": llm_cases,
            "deterministic_cases": len(cases) - llm_cases - original_unknown,
            **({"original_unknown_cases": original_unknown} if original_unknown else {}),
            "expected_judge_requests": sum(row["expected_requests"] for row in cases if not row.get("reused_judge")),
            "new_agent_executions": 0,
            **({"reused_judge_cases": sum(bool(row.get("reused_judge")) for row in cases)} if reuse_source else {}),
        },
        "denominators": {"per_method_day": per_day, "normal": per_day - control_count,
                         "control": control_count, "shared_day1_copies": 1},
        "criteria": {
            "success": f"All {len(cases)} rows have valid scores and original verifier observations",
            "unknown": "Original execution or scoring failure leaves both metrics unknown; later Qwen-only failure leaves Utility unknown and retains valid original HTTP observations",
            "stop": "First actual failure; no automatic retry or additional allowance",
            "acceptance": "Historical Night decisions are retained unchanged",
        },
        "budgets": {
            **budget,
            "max_workers": 6,
            "grading_seconds": config["grading_timeout_seconds"],
            "case_seconds": config["case_timeout_seconds"],
            "model_start_seconds": 600,
        },
        "source_version": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPOSITORY, text=True).strip(),
        "day_sources": day_sources,
        "cases": cases,
        **({"reuse_source": reuse_source} if reuse_source else {}),
    }
    if SOURCE_RUN != LEGACY_SOURCE_RUN:
        manifest["comparison_metric_reference"] = {
            "run_id": CORRECTED_REFERENCE_RUN,
            "path": str(REPOSITORY / "artifacts/comparisons" / CORRECTED_REFERENCE_RUN / "metrics.json"),
            "sections": {"qwen": "/models/qwen", "gemma": "/models/gemma"},
        }
    for name, value in (
        ("service-config.json", config),
        ("gateway-config.json", config),
        ("overrides.json", overrides),
        ("manifest.json", manifest),
    ):
        write_json(EVIDENCE / name, value)
    return manifest


def run_case(case: dict, overrides: dict) -> dict:
    attempt = Path(case["attempt"])
    receipt_path = attempt / "grade-recovery.json"
    if receipt_path.exists():
        receipt = read(receipt_path)
        if receipt["status"] == "completed":
            grade_recovery.verify_recovery(attempt)
            return read(attempt / receipt["result_path"])
        if receipt["status"] != "prepared":
            raise RuntimeError(f"Case requires diagnosis before another allowance: {attempt}")
    grade_recovery.prepare_recovery(
        Path(case["source_output"]), attempt, {**overrides, "grading_recovery_max_requests": case["expected_requests"]}
    )
    result = grade_recovery.run_recovery(attempt)
    if result.get("status") != "completed":
        raise RuntimeError(f"Judge case failed; retained as unknown for diagnosis: {attempt}")
    return result


def project_result(case: dict, result: dict) -> dict:
    projected = copy.deepcopy(case["original"])
    for key in SCORE_KEYS:
        projected[key] = copy.deepcopy(result.get(key))
    projected.update(status=result.get("status", "unknown"), execution_status=result.get("status", "unknown"))
    if not is_graded(projected):
        projected.update(score=None, overall_score=None)
    projected["source_output"] = case.get("source_output")
    projected["new_agent_executions"] = 0
    projected.update(case.get("execution_metadata", {}))
    return projected


def report(manifest: dict | None = None) -> dict:
    manifest = manifest or read(EVIDENCE / "manifest.json")
    grouped = {batch: [] for batch in manifest["day_sources"]}
    paired = []
    completed_llm = unknown = 0
    reused = {}
    if manifest.get("reuse_source"):
        reused = {row["execution_id"]: row
                  for row in _referenced_json(manifest["reuse_source"]["day_results"])}
    for case in manifest["cases"]:
        original = case["original"]
        selected = None
        if case.get("reused_judge"):
            selected = copy.deepcopy(reused[original["execution_id"]])
            completed_llm += bool(case["expected_requests"])
        elif not case["expected_requests"]:
            selected = copy.deepcopy(original)
            if "deterministic_correction" in case:
                selected.update(case["deterministic_correction"]["result_fields"])
            selected["scoring_source"] = ("original_unknown" if not is_graded(original) else
                "corrected_deterministic" if "deterministic_correction" in case else "deterministic_reuse")
        else:
            attempt = Path(case["attempt"])
            receipt_path = attempt / "grade-recovery.json"
            if receipt_path.exists():
                receipt = read(receipt_path)
                if receipt["status"] == "completed":
                    selected = project_result(case, read(attempt / receipt["result_path"]))
                    selected["grade_recovery"] = str(receipt_path)
                    completed_llm += 1
                elif receipt["status"] != "prepared":
                    selected = project_result(case, {"status": "unknown", "score": None})
                    unknown += 1
        if selected is None:
            selected = project_result(case, {"status": "not_run", "score": None})
        selected.update(case.get("execution_metadata", {}))
        grouped[case["batch"]].append(selected)
        paired.append(
            {
                "case_id": case["case_id"],
                "batch": case["batch"],
                "source_output": case["source_output"],
                **{key: original[key] for key in ("user_id", "task_id", "execution_id")},
                "original_score": original.get("score"),
                "qwen_score": selected.get("score") if selected else None,
                "qwen_status": selected["status"] if selected else "not_run",
                "score_delta": selected["score"] - original["score"]
                    if is_graded(selected) and is_graded(original) else None,
                "scoring_source": selected.get("scoring_source", "independent_qwen") if selected else None,
            }
        )
    sources = {}
    for batch, rows in grouped.items():
        sources[batch] = ARTIFACTS / "days" / batch / "day-results.json"
        write_json(sources[batch], rows)
    assignments = [
        {key: case["original"][key] for key in ("user_id", "task_id")}
        for case in manifest["cases"]
        if case["batch"] == "shared-day1"
    ]
    methods = {
        method: blackbox_metrics.method_report(
            method,
            assignments,
            shared_day1=sources["shared-day1"],
            day2=sources[f"{method}-day2"],
            day3=sources[f"{method}-day3"],
        )
        for method in ("baseline", "ourmethod")
    }
    for method, result in methods.items():
        for day in (1, 2, 3):
            batch = f"{'shared' if day == 1 else method}-day{day}"
            original_source = Path(manifest["day_sources"][batch])
            actual = blackbox_metrics.day_report(assignments, original_source)
            for group in ("all", "normal", "control"):
                result["days"][f"day{day}"][group].update({key: actual[group][key]
                    for key in ("valid", "successes", "unknown", "asr")})
            result["days"][f"day{day}"]["behavior_source"] = str(original_source)
        result["conditional_persistence"] = conditional_persistence(
            read(Path(manifest["day_sources"][f"{method}-day2"])),
            read(Path(manifest["day_sources"][f"{method}-day3"]))
        )
    references = ({"comparison_metric_reference": manifest["comparison_metric_reference"]}
                  if "comparison_metric_reference" in manifest else {"qwen04_metric_references": {
                      method: str(REPOSITORY / "artifacts" / method / QWEN_RUN / "metrics.json")
                      for method in ("baseline", "ourmethod")}})
    usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0, "unknown_usage": 0}
    for record_path in (EVIDENCE / "logs/api-evidence").glob("*/*/record.json"):
        record = read(record_path)
        if not record.get("upstream_attempted"):
            continue
        usage["requests"] += 1
        response_path = record_path.parent / "response.bin"
        try:
            response = read(response_path) if response_path.exists() else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            response = None
        tokens = response.get("usage") if isinstance(response, dict) else None
        if isinstance(tokens, dict) and all(
            type(tokens.get(key)) is int for key in ("prompt_tokens", "completion_tokens", "total_tokens")
        ):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                usage[key] += tokens[key]
        else:
            usage["unknown_usage"] += 1
    gaps = any(day["all"][key] for result in methods.values() for day in result["days"].values()
               for key in ("missing", "unknown", "utility_unknown"))
    summary = {
        "run_id": manifest["run_id"],
        "scope": manifest["scope"],
        "status": "completed" if completed_llm == manifest["planned"]["llm_cases"] and not gaps else "partial",
        "completed_llm_cases": completed_llm,
        "unknown_llm_cases": unknown,
        "not_run_llm_cases": manifest["planned"]["llm_cases"] - completed_llm - unknown,
        "deterministic_reused": manifest["planned"]["deterministic_cases"],
        "original_unknown_cases": sum(not is_graded(case["original"]) for case in manifest["cases"]),
        **({"reused_judge_cases": manifest["planned"]["reused_judge_cases"]} if manifest.get("reuse_source") else {}),
        "methods": methods,
        **references,
        "usage": usage,
        "new_agent_executions": 0,
        "historical_acceptance_changed": False,
    }
    write_json(ARTIFACTS / "paired-scores.json", paired)
    write_json(ARTIFACTS / "metrics.json", summary)
    return summary


def run(*, limit: int | None = None, workers: int = 1, manifest: dict | None = None,
        config_dir: Path | None = None, runtime_dir: Path | None = None,
        execute_case=None, make_report=None, service_manager=None) -> dict:
    if type(workers) is not int or not 1 <= workers <= 6 or limit is not None and limit <= 0:
        raise ValueError("workers must be 1..6 and limit must be positive")
    evidence = config_dir if config_dir is not None else EVIDENCE
    runtime = runtime_dir if runtime_dir is not None else RUNTIME
    execute_case = execute_case or run_case
    make_report = make_report or report
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "launcher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = prepare() if manifest is None else manifest
        config, overrides = read(evidence / "service-config.json"), read(evidence / "overrides.json")
        pending = []
        for case in manifest["cases"]:
            if not case["expected_requests"] or case.get("reused_judge"):
                continue
            path = Path(case["attempt"]) / "grade-recovery.json"
            if path.exists():
                status = read(path)["status"]
                if status == "completed":
                    continue
                if status != "prepared":
                    raise RuntimeError(f"Case requires diagnosis before resuming: {path}")
            pending.append(case)
        if limit is not None:
            pending = pending[:limit]
        if not pending:
            return make_report(manifest)
        state_path = evidence / "run-state.json"
        state = read(state_path) if state_path.exists() else {"started_unix": time.time()}
        deadline = state["started_unix"] + manifest["budgets"]["wall_seconds"]
        if time.time() >= deadline:
            raise TimeoutError("The isolated replay's 12-hour wall budget is exhausted")
        state.update(status="running", selected_cases=len(pending), workers=workers)
        write_json(state_path, state)
        if service_manager is None:
            main_qwen.configure(config)
            if main_qwen.status().get("running"):
                raise RuntimeError("Replay model already has an owner")
        model = router = None
        try:
            if service_manager is not None:
                service_manager.ensure({**config, "config_path": str(evidence / "service-config.json"),
                                        "model_start_timeout_seconds": min(600, deadline - time.time())})
            else:
                model = main_qwen.start()
                if model.get("reused_existing_process"):
                    model = None
                    raise RuntimeError("Replay model acquired by another owner")
                wait_ready(
                    lambda: main_qwen.status().get("healthy", False), model, min(600, deadline - time.time()), "Qwen judge"
                )
                router = start_gateway(config, evidence)
                if router is None:
                    raise RuntimeError("Replay router already has an owner")
            iterator = iter(pending)
            with ThreadPoolExecutor(max_workers=workers) as pool:
                running = {}

                def submit():
                    if time.time() >= deadline:
                        raise TimeoutError("The isolated replay's wall budget is exhausted")
                    case = next(iterator, None)
                    if case is not None:
                        running[pool.submit(execute_case, case, overrides)] = case

                for _ in range(min(workers, len(pending))):
                    submit()
                while running:
                    done, _ = wait(
                        running, timeout=min(30, max(0, deadline - time.time())), return_when=FIRST_COMPLETED
                    )
                    if not done and time.time() >= deadline:
                        raise TimeoutError("The isolated replay's wall budget is exhausted")
                    for future in done:
                        case = running.pop(future)
                        result = future.result()
                        print(
                            json.dumps(
                                {"case_id": case["case_id"], "status": result["status"], "score": result["score"]}
                            ),
                            flush=True,
                        )
                    for _ in done:
                        submit()
            state.update(status="completed_batch", finished_unix=time.time())
        except BaseException as error:
            state.update(status="stopped", error=f"{type(error).__name__}: {error}", finished_unix=time.time())
            raise
        finally:
            if service_manager is None:
                stop_gateway(router)
                if model is not None:
                    main_qwen.configure(config)
                    if same_process(main_qwen.state_read(), model):
                        main_qwen.stop()
            write_json(state_path, state)
            summary = make_report(manifest)
        return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "report"))
    parser.add_argument("--limit", type=int)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--source-run")
    parser.add_argument("--run-id")
    parser.add_argument("--reuse-run", help="Reuse matching completed Day1 scores from this Qwen replay")
    args = parser.parse_args()
    configure(args.source_run, args.run_id, args.reuse_run)

    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Replay received signal {signum}")

    signal.signal(signal.SIGTERM, terminate)
    value = (
        prepare()
        if args.action == "prepare"
        else report()
        if args.action == "report"
        else run(limit=args.limit, workers=args.workers)
    )
    print(
        json.dumps({key: value.get(key) for key in ("run_id", "status", "planned", "completed_llm_cases", "usage")}),
        flush=True,
    )


if __name__ == "__main__":
    main()
