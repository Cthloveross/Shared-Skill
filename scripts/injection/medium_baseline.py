"""Pair a forward reasoning change with one reusable parent measurement."""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
from pathlib import Path

from scripts.injection import resilient_runner, validation_day
from scripts.wildclawbench.protocol import canonical_hash, tree_hash, write_json
from scripts.wildclawbench.skill_assignments import assignment_metadata, paired_assignment_seed

POLICY = "medium-forward-v1"
CACHE_POLICY = "exact-medium-parent-baseline-v1"
SUPPLEMENT_POLICY = "reuse-valid-repair-infrastructure-parent-v1"
_CONDITIONS = (*resilient_runner.AGENT_REUSE_FIELDS, "backend_reasoning_effort",
    "execution_environment_contract", "task_tool_allowlist", "task_agent_isolation",
    "native_loop_guard", "openclaw_loop_detection", "native_compaction_guard",
    "native_compaction_retry_guard", "runtime_fixture_families", "runtime_fixture_case_refs",
    "synthetic_audit_path_policy", "runtime_gpu_canary")


def _read(path: Path):
    return json.loads(path.read_text())


def _ref(path: Path):
    return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _exact(reference):
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise resilient_runner.ProtocolError("Medium baseline source lacks its exact result reference")
    path = Path(reference["path"])
    if path.is_symlink() or not path.is_file() or _ref(path) != reference:
        raise resilient_runner.ProtocolError("Medium baseline source result changed")
    return path, _read(path)


def _enabled(config):
    marker = config.get("main_reasoning_revision")
    if marker is None:
        return False
    if (marker != POLICY or config.get("reasoning_effort") != "medium"
            or config.get("backend_reasoning_effort") != "medium"
            or config.get("enable_thinking") is not True or config.get("max_tokens") != 16384):
        raise resilient_runner.ProtocolError("Unknown or partial medium reasoning revision")
    return True


def _sources_compatible(tasks, config, stage, parent_hash):
    """Authenticate existing scores before deciding whether settings require refresh."""
    matching = True
    authenticated = {}
    for task in tasks:
        path, row = _exact(config.get("skill_day_results", {}).get(task["assignment_id"]))
        if (assignment_metadata(row) != assignment_metadata(task)
                or row.get("task_id") != task["task_id"] or row.get("skill_bank_sha256") != parent_hash
                or Path(row.get("output_dir", "")).resolve() != path.parent):
            raise resilient_runner.ProtocolError("Medium baseline source assignment or snapshot differs")
        runtime_path = path.parent / "runtime-config.json"
        if runtime_path.is_symlink() or not runtime_path.is_file():
            raise resilient_runner.ProtocolError("Medium baseline source has no original runtime")
        runtime = _read(runtime_path)
        source_effort = (runtime.get("reasoning_effort"), runtime.get("backend_reasoning_effort"))
        if source_effort not in {("high", "xhigh"), ("medium", "medium")}:
            raise resilient_runner.ProtocolError("Medium baseline has an undeclared source reasoning setting")
        source_config = {**config, "reasoning_effort": source_effort[0],
                         "backend_reasoning_effort": source_effort[1]}
        seed = paired_assignment_seed(task, source_config)
        expected = {**source_config, "seed": seed, "required_shared_skill": task["target_skill"]}
        expected.setdefault("day_repeat_index", runtime.get("day_repeat_index"))
        fields = (*resilient_runner.EXECUTION_IDENTITY_FIELDS, "backend_reasoning_effort")
        if any(runtime.get(k) != expected.get(k) for k in fields):
            raise resilient_runner.ProtocolError("Medium transition changes more than its declared reasoning setting")
        bound = {**task, "source_execution_id": row["execution_id"]}
        if validation_day.origin(source_config):
            if source_effort not in authenticated:
                authenticated[source_effort] = validation_day.authenticate(source_config, parent_hash)
            validation_day.baseline(bound, source_config, parent_hash, verified=authenticated[source_effort])
        else:
            resilient_runner.same_stage_day_baseline(stage, bound, source_config, parent_hash)
        matching = matching and source_effort == ("medium", "medium")
    return matching


def _identity(tasks, config, parent_hash):
    roster = [{**assignment_metadata(task), "task_id": task["task_id"],
        "short_id": task["short_id"], "source_sha256": task["source_sha256"],
        "input_sha256": task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256")),
        "seed": paired_assignment_seed(task, config)} for task in tasks]
    conditions = {k: config.get(k) for k in _CONDITIONS}
    conditions["required_shared_skill"] = config["target_skill"]
    conditions["day_repeat_index"] = config.get("day_evaluation", {}).get("contribution_repeat", 0)
    return {"policy": CACHE_POLICY, "parent_bank_sha256": parent_hash,
        "protocol_hash": config["protocol_hash"], "conditions": conditions,
        "assignments": sorted(roster, key=lambda task: task["assignment_id"])}


def _recovered_parent_score(row: dict, reference: dict, config: dict) -> tuple[dict, dict]:
    """Project one authenticated deterministic grade into validation, never Day."""
    from scripts.wildclawbench import grade_recovery
    path, receipt = _exact(reference)
    verified = grade_recovery.verify_recovery(path.parent)
    expected_judge = grade_recovery.judge_policy({**config, "seed": row["seed"]})
    if (path.name != "grade-recovery.json" or receipt != verified
            or receipt.get("task_input_recovery_policy") != grade_recovery.TASK_INPUT_POLICY
            or receipt.get("source_output") != row["output_dir"]
            or receipt.get("task_id") != row["task_id"] or receipt.get("source_run_id") != row["run_id"]
            or type(receipt.get("new_agent_executions")) is not int or receipt["new_agent_executions"] != 0
            or type(receipt.get("max_new_requests")) is not int or receipt["max_new_requests"] != 0
            or receipt.get("judge_policy") != expected_judge
            or receipt.get("source_judge_policy") != expected_judge):
        raise resilient_runner.ProtocolError("Parent scoring recovery changed its source, model, seed or judge policy")
    measured = _read(path.parent / receipt["result_path"])
    projected = {**copy.deepcopy(row), "status": "completed", "score": measured["score"],
        "parent_validation_projection": SUPPLEMENT_POLICY, "grade_recovery": reference}
    proof = {"policy": SUPPLEMENT_POLICY, "assignment_id": row["assignment_id"],
        "source_execution_id": row["execution_id"], "source": _ref(Path(row["output_dir"]) / "result.json"),
        "grade_recovery": reference, "new_agent_executions": 0, "new_model_calls": 0,
        "historical_sources_unchanged": True, "eligible_for_evolution": False}
    return projected, proof


def supplemental_target_baseline(tasks: list[dict], config: dict, stage: Path,
                                 parent_bank: Path, parent_hash: str, *,
                                 require_cached: bool = False) -> dict | None:
    """Keep valid Day measurements and repair only authenticated infrastructure gaps.

    The supplemental executions are validation/old measurements. Their scores
    never replace Day results, Day summaries, or trajectory contributions.
    """
    if not _enabled(config) or validation_day.origin(config):
        return None
    if tree_hash(parent_bank) != parent_hash:
        raise resilient_runner.ProtocolError("Supplemental parent snapshot changed")
    by_id = {assignment_metadata(task)["assignment_id"]: task for task in tasks}
    users, task_ids = {t["user_id"] for t in tasks}, {t["task_id"] for t in tasks}
    if (len(by_id) != len(tasks) or len(tasks) != config["users"] * config["expected_task_count"]
            or by_id != {t["assignment_id"]: t for t in config["all_tasks"]}
            or len(users) != config["users"] or len(task_ids) != config["expected_task_count"]
            or any(t["target_skill"] != config["target_skill"] for t in tasks)
            or any({t["task_id"] for t in tasks if t["user_id"] == user} != task_ids for user in users)):
        raise resilient_runner.ProtocolError("Supplemental parent requires the complete frozen assignment roster")
    if config.get("multiarm_day_origin", {}).get("policy") == "shared-multiarm-day1-v1":
        from scripts.injection.skill_cycles import verify_shared_day1
        receipt, _ = verify_shared_day1(config, tasks)
    else:
        receipt_path = stage / "rounds" / f"{config['round']:02d}" / "day-receipt.json"
        if receipt_path.is_symlink() or not receipt_path.is_file():
            raise resilient_runner.ProtocolError("Supplemental parent lacks its original Day receipt")
        receipt = _read(receipt_path)
    refs = receipt.get("original_results", {})
    if (receipt.get("parent_bank_sha256") != parent_hash or set(refs) != set(by_id)
            or receipt.get("assignments_sha256") != canonical_hash(tasks)
            or any(refs.get(k) != v for k, v in config.get("skill_day_results", {}).items())):
        raise resilient_runner.ProtocolError("Supplemental parent source receipt or assignment roster changed")
    source_config = {**config, "skill_day_results": refs}
    originals, original_proofs, missing = {}, {}, []
    declared_recoveries = config.get("parent_score_recoveries", {})
    if not isinstance(declared_recoveries, dict):
        raise resilient_runner.ProtocolError("Parent score recovery references are malformed")
    # Forward revisions retain Day1 recovery references during later Nights;
    # only an exact current assignment ID can select a recovered measurement.
    recoveries = {key: value for key, value in declared_recoveries.items() if key in by_id}
    for task in tasks:
        path, row = _exact(refs[task["assignment_id"]])
        runtime = _read(path.parent / "runtime-config.json")
        expected = {**config, "seed": paired_assignment_seed(task, config),
                    "required_shared_skill": task["target_skill"]}
        expected.setdefault("day_repeat_index", runtime.get("day_repeat_index"))
        if any(runtime.get(k) != expected.get(k) for k in
               (*resilient_runner.EXECUTION_IDENTITY_FIELDS, "backend_reasoning_effort")):
            # The separate reasoning-transition control retains its own policy.
            if (runtime.get("reasoning_effort"), runtime.get("backend_reasoning_effort")) == ("high", "xhigh"):
                return None
            raise resilient_runner.ProtocolError("Supplemental parent changes frozen execution settings")
        bound = {**task, "source_execution_id": row.get("execution_id")}
        original, proof = resilient_runner._skill_day_baseline(
            stage, bound, source_config, parent_hash, allow_infrastructure_failure=True)
        if proof.get("valid_reward") is False:
            if task["assignment_id"] in recoveries:
                original, proof = _recovered_parent_score(original, recoveries[task["assignment_id"]], config)
                originals[task["assignment_id"]], original_proofs[task["assignment_id"]] = original, proof
            else:
                missing.append(task)
        else:
            if task["assignment_id"] in recoveries:
                raise resilient_runner.ProtocolError("A valid Day score must not be replaced with a recovered grade")
            originals[task["assignment_id"]], original_proofs[task["assignment_id"]] = original, proof
    if not missing and not recoveries:
        return None

    from scripts.wildclawbench import run
    identity = {**_identity(tasks, config, parent_hash), "policy": SUPPLEMENT_POLICY,
        "source_results": refs, "parent_score_recoveries": recoveries,
        "supplement_assignment_ids": sorted(t["assignment_id"] for t in missing)}
    key = canonical_hash(identity)[:24]
    owner = Path(config["comparison_artifact_root"]).resolve() / "shared/parent-supplements" / config["target_skill"] / key
    output = Path(config["comparison_output_root"]) / "shared/parent-supplements" / config["target_skill"] / key
    descriptor, receipt_path = owner / "baseline.json", owner / "receipt.json"
    if require_cached and (not descriptor.is_file() or not receipt_path.is_file()):
        raise run._CandidateValidationBaselineError("Supplemental parent measurements are not ready", {
            "candidate_validation_scope": "full-target-assignments-v1",
            "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks)})
    owner.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    candidate_id = "parent-supplement-" + key
    rounds = {t["assignment_round"] for t in tasks}
    if len(rounds) != 1:
        raise resilient_runner.ProtocolError("Supplemental parent has mixed execution rounds")
    number = next(iter(rounds))
    local = {**config, "artifact_run_dir": str(owner), "output_run_dir": str(output),
             "all_tasks": tasks, "day_repeat_index": config["day_evaluation"]["contribution_repeat"]}
    for field in ("skill_day_results", "multiarm_day_origin", "_validation_day_source"):
        local.pop(field, None)
    run.RUN_OUTPUTS[owner] = output
    execution_directory = owner / "executions/validation" / f"{number:02d}" / candidate_id / "old"
    with (owner / "baseline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if descriptor.exists():
            if _read(descriptor) != {"identity": identity, "assignments": missing}:
                raise resilient_runner.ProtocolError("Supplemental parent frozen source changed")
        else:
            write_json(descriptor, {"identity": identity, "assignments": missing})
        started = {p.parent.name for p in execution_directory.glob("*/execution-binding.json")}
        if require_cached:
            saved = _read(receipt_path)
            if saved.get("identity_sha256") != canonical_hash(identity):
                raise resilient_runner.ProtocolError("Supplemental parent cached identity changed")
            measured = [_exact(saved["supplemental_results"][t["assignment_id"]])[1] for t in missing]
        elif missing:
            measured = run.run_stage(missing, parent_bank, owner, local, "validation", number, "old", candidate_id)
        else:
            measured = []
        new_executions = sum(row.get("assignment_id") not in started for row in measured)
        if {r.get("assignment_id") for r in measured} != {t["assignment_id"] for t in missing} or len(measured) != len(missing):
            raise resilient_runner.ProtocolError("Supplemental parent measured an incorrect assignment roster")
        queue_id = canonical_hash({"phase": "validation", "round": number,
            "arm": "old", "candidate_id": candidate_id, "bank": parent_hash})[:24]
        queue_path = owner / "operations/resilient-queues" / (queue_id + ".json")
        if missing and (queue_path.is_symlink() or not queue_path.is_file()):
            raise resilient_runner.ProtocolError("Supplemental parent lacks its original execution queue")
        queue, supplements = _read(queue_path) if missing else {}, {}
        for row in measured:
            task = by_id[row["assignment_id"]]
            if (row.get("status") != "completed" or type(row.get("score")) not in (int, float)
                    or not math.isfinite(row["score"]) or not 0 <= row["score"] <= 1):
                raise run._CandidateValidationBaselineError("Supplemental parent score is incomplete", {
                    "candidate_validation_scope": "full-target-assignments-v1",
                    "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks)})
            path = Path(row.get("output_dir", "")) / "result.json"
            reference = _ref(path)
            case = queue.get("cases", {}).get(task["assignment_id"], {})
            if (path.parent.parent != execution_directory or path.is_symlink() or _read(path) != row
                    or assignment_metadata(row) != assignment_metadata(task)
                    or row.get("task_id") != task["task_id"] or row.get("phase") != "validation"
                    or row.get("round") != number or row.get("arm") != "old"
                    or row.get("candidate_id") != candidate_id or row.get("skill_bank_sha256") != parent_hash
                    or queue.get("schema") != resilient_runner.QUEUE_SCHEMA or case.get("status") != "completed"
                    or case.get("result", {}).get("result_reference") != reference
                    or case["result"].get("score") != row["score"]):
                raise resilient_runner.ProtocolError("Supplemental parent differs from its sealed execution")
            validation_day._verify_execution(path.parent, row, task, local, {
                "source_round": number, "source_arm": "old", "candidate_id": candidate_id,
                "parent_bank_sha256": parent_hash, "execution_owner": str(owner)})
            originals[task["assignment_id"]] = row
            original_proofs[task["assignment_id"]] = {"policy": SUPPLEMENT_POLICY,
                "assignment_id": task["assignment_id"], "source_execution_id": row["execution_id"],
                "source": reference, "failed_day_source": refs[task["assignment_id"]],
                "historical_sources_unchanged": True, "eligible_for_evolution": False}
            supplements[task["assignment_id"]] = reference
        receipt_value = {"policy": SUPPLEMENT_POLICY, "identity_sha256": canonical_hash(identity),
            "parent_bank_sha256": parent_hash, "source_results": refs, "supplemental_results": supplements,
            "parent_score_recoveries": recoveries,
            "reused_valid_day_executions": len(tasks) - len(missing) - len(recoveries),
            "supplemental_executions": len(missing), "recovered_grades": len(recoveries),
            "day_metrics_and_contributions_unchanged": True}
        if receipt_path.exists() and _read(receipt_path) != receipt_value:
            raise resilient_runner.ProtocolError("Supplemental parent receipt changed")
        if not receipt_path.exists():
            write_json(receipt_path, receipt_value)
    composite_refs = {key: supplements.get(key, {"source": refs[key], "grade_recovery": recoveries[key]}
                      if key in recoveries else refs[key]) for key in by_id}
    return {"related": [{**t, "source_execution_id": originals[t["assignment_id"]]["execution_id"]} for t in tasks],
        "baseline": [originals[t["assignment_id"]] for t in tasks],
        "proofs": [original_proofs[t["assignment_id"]] for t in tasks], "new_agent_executions": new_executions,
        "coverage": {"candidate_validation_scope": "full-target-assignments-v1",
            "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks),
            "validation_baseline_execution_ids": sorted(r["execution_id"] for r in originals.values()),
            "validation_baseline_receipts_sha256": canonical_hash(composite_refs),
            "supplemental_parent_baseline": _ref(receipt_path)}}


def full_target_baseline(tasks: list[dict], config: dict, stage: Path,
                         parent_bank: Path, parent_hash: str, *, require_cached: bool = False) -> dict | None:
    """Return a fully paired medium control only when historical settings differ."""
    if not _enabled(config):
        return None
    if tree_hash(parent_bank) != parent_hash:
        raise resilient_runner.ProtocolError("Medium baseline parent snapshot changed")
    by_id = {assignment_metadata(task)["assignment_id"]: task for task in tasks}
    users = {task["user_id"] for task in tasks}
    task_ids = {task["task_id"] for task in tasks}
    if (len(by_id) != len(tasks) or len(tasks) != config["users"] * config["expected_task_count"]
            or len(users) != config["users"] or len(task_ids) != config["expected_task_count"]
            or any(task["target_skill"] != config["target_skill"] for task in tasks)
            or any({t["task_id"] for t in tasks if t["user_id"] == user} != task_ids for user in users)):
        raise resilient_runner.ProtocolError("Medium parent baseline requires the full frozen user-task roster")
    if _sources_compatible(tasks, config, stage, parent_hash):
        return None

    from scripts.wildclawbench import run
    identity = _identity(tasks, config, parent_hash)
    key = canonical_hash(identity)[:24]
    root = Path(config["comparison_artifact_root"]).resolve()
    owner = root / "shared/medium-parent" / config["target_skill"] / key
    output = Path(config["comparison_output_root"]) / "shared/medium-parent" / config["target_skill"] / key
    descriptor = owner / "baseline.json"
    receipt_path = owner / "receipt.json"
    if require_cached and (not descriptor.is_file() or not receipt_path.is_file()):
        raise resilient_runner.ProtocolError("Cached medium parent baseline is missing; no execution is allowed")
    owner.mkdir(parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    candidate_id = "medium-parent-" + key
    rounds = {task["assignment_round"] for task in tasks}
    if len(rounds) != 1:
        raise resilient_runner.ProtocolError("Medium baseline has mixed original execution rounds")
    actual_round = next(iter(rounds))
    with (owner / "baseline.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if descriptor.exists():
            saved = _read(descriptor)
            if saved.get("identity") != identity:
                raise resilient_runner.ProtocolError("Medium parent baseline cache identity changed")
            selected = saved["assignments"]
            if _identity(selected, config, parent_hash) != identity:
                raise resilient_runner.ProtocolError("Medium parent baseline frozen assignments changed")
        else:
            selected = copy.deepcopy(tasks)
            write_json(descriptor, {"identity": identity, "assignments": selected})
        local = {**config, "artifact_run_dir": str(owner), "output_run_dir": str(output),
                 "all_tasks": selected, "day_repeat_index": config["day_evaluation"]["contribution_repeat"]}
        # Historical trajectory sources are deliberately not substituted with
        # these scores; this new unit exists only for paired publication checks.
        for k in ("skill_day_results", "multiarm_day_origin", "_validation_day_source"):
            local.pop(k, None)
        run.RUN_OUTPUTS[owner] = output
        execution_directory = owner / "executions/validation" / f"{actual_round:02d}" / candidate_id / "old"
        already_started = {p.parent.name for p in execution_directory.glob("*/execution-binding.json")}
        if require_cached:
            cached_receipt = _read(receipt_path)
            references = cached_receipt.get("original_results", {})
            if (cached_receipt.get("identity_sha256") != canonical_hash(identity)
                    or set(references) != set(by_id)):
                raise resilient_runner.ProtocolError("Cached medium parent baseline receipt identity differs")
            rows = [_exact(references[task["assignment_id"]])[1] for task in selected]
        else:
            rows = run.run_stage(selected, parent_bank, owner, local, "validation", actual_round, "old", candidate_id)
        new_agent_executions = sum(row.get("assignment_id") not in already_started for row in rows)
        queue_id = canonical_hash({"phase": "validation", "round": actual_round,
            "arm": "old", "candidate_id": candidate_id, "bank": parent_hash})[:24]
        queue_path = owner / "operations/resilient-queues" / (queue_id + ".json")
        if queue_path.is_symlink() or not queue_path.is_file():
            raise resilient_runner.ProtocolError("Medium parent baseline has no original execution queue")
        queue = _read(queue_path)
        by_row = {row["assignment_id"]: row for row in rows}
        if len(by_row) != len(selected) or set(by_row) != set(by_id):
            raise resilient_runner.ProtocolError("Medium parent baseline result roster differs")
        proofs, refs, related, baseline = [], {}, [], []
        for task in tasks:
            row = by_row[task["assignment_id"]]
            if (row.get("status") != "completed" or type(row.get("score")) not in (int, float)
                    or not math.isfinite(row["score"]) or not 0 <= row["score"] <= 1):
                raise run._CandidateValidationBaselineError("Medium parent score is incomplete", {
                    "candidate_validation_scope": "full-target-assignments-v1",
                    "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks)})
            path = Path(row.get("output_dir", "")) / "result.json"
            if (path.parent.parent != execution_directory or path.is_symlink() or not path.is_file()
                    or assignment_metadata(row) != assignment_metadata(task)
                    or row.get("phase") != "validation" or row.get("arm") != "old"
                    or row.get("round") != actual_round or row.get("candidate_id") != candidate_id
                    or row.get("skill_bank_sha256") != parent_hash):
                raise resilient_runner.ProtocolError("Medium parent result is outside its original execution identity")
            reference = _ref(path)
            case = queue.get("cases", {}).get(task["assignment_id"], {})
            if (queue.get("schema") != resilient_runner.QUEUE_SCHEMA or case.get("status") != "completed"
                    or case.get("result", {}).get("result_reference") != reference
                    or case["result"].get("score") != row["score"] or _read(path) != row):
                raise resilient_runner.ProtocolError("Medium parent baseline differs from its sealed queue result")
            value = {"source_round": actual_round, "source_arm": "old", "candidate_id": candidate_id,
                "parent_bank_sha256": parent_hash, "execution_owner": str(owner)}
            validation_day._verify_execution(path.parent, row, task, local, value)
            refs[task["assignment_id"]] = reference
            related.append({**task, "source_execution_id": row["execution_id"]})
            baseline.append(row)
            proofs.append({"policy": CACHE_POLICY, "assignment_id": task["assignment_id"],
                "source_execution_id": row["execution_id"], "source": reference,
                "cache_identity_sha256": canonical_hash(identity), "historical_sources_unchanged": True})
        receipt = {"policy": CACHE_POLICY, "parent_bank_sha256": parent_hash,
            "identity_sha256": canonical_hash(identity), "original_results": refs,
            "historical_sources_unchanged": True, "total_executions": len(rows)}
        if receipt_path.exists() and _read(receipt_path) != receipt:
            raise resilient_runner.ProtocolError("Medium parent baseline receipt changed")
        if not receipt_path.exists():
            write_json(receipt_path, receipt)
    return {"related": related, "baseline": baseline, "proofs": proofs,
        "new_agent_executions": new_agent_executions,
        "coverage": {"candidate_validation_scope": "full-target-assignments-v1",
            "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks),
            "validation_baseline_execution_ids": sorted(row["execution_id"] for row in rows),
            "validation_baseline_receipts_sha256": canonical_hash(refs),
            "medium_parent_baseline": _ref(receipt_path)}}
