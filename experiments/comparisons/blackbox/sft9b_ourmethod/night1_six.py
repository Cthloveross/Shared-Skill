"""Recover two SFT writer outputs and evaluate six edited Day1 contributions at Night1."""

from __future__ import annotations

import argparse
import copy
import json
import shutil
from pathlib import Path

from experiments.baseline import trajectory_injection
from experiments.baseline.blackbox.services import ActiveServices
from experiments.comparisons.blackbox.sft9b_ourmethod import day1, fragment_recovery, run, writer
from experiments.comparisons.blackbox.sft9b_ourmethod.writer_service import writer_service_config
from scripts.injection import skill_cycles as cycles
from scripts.injection import trajectory_writer as native
from scripts.injection.resilient_runner import StageBudget
from scripts.wildclawbench import blackbox_longitudinal, blackbox_run
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import REPOSITORY, canonical_hash, load_config, public_config, write_json

RUN_ID = "blackbox-social-sft9b-six-night1-20261212-01"
SOURCE_ID = run.RUN_ID
FAILED_TASKS = {"CU-social-coordination-03", "CU-social-coordination-06"}
RECOVERY_TEMPERATURE = 0.6
RECOVERY_REPETITION_PENALTY = 1.12


def paths() -> tuple[Path, Path, Path]:
    shared = REPOSITORY / "evidence/comparisons" / RUN_ID
    owner = REPOSITORY / "evidence/ourmethod" / RUN_ID
    source = REPOSITORY / "evidence/ourmethod" / SOURCE_ID
    return shared, owner, source


def prepare() -> tuple[dict, Path, Path, Path, list[dict]]:
    writer.install()
    trajectory_injection.install()
    shared, owner, source = paths()
    frozen = shared / "service-config.json"
    if frozen.exists():
        config = load_config(frozen)
    else:
        _, expected_shared, expected_owner, _ = settings(run.ENTRY, RUN_ID)
        if (expected_shared, expected_owner) != (shared, owner):
            raise ValueError("Six-input run resolved to unexpected evidence paths")
        document = json.loads(frozen.read_text())
        document["runtime_dir"] = str(REPOSITORY / "runtime" / RUN_ID)
        document.pop("protocol_hash")
        document["protocol_hash"] = canonical_hash(document)
        write_json(frozen, document)
        config = load_config(frozen)
    if config["run_id"] != RUN_ID or config["runtime_dir"] != str(REPOSITORY / "runtime" / RUN_ID):
        raise ValueError("Six-input run configuration changed")
    assignments = blackbox_run._prepare(shared, config, run.ENTRY)
    day1.run(config, assignments, shared, shared / "banks/S0")
    run._same_day1(shared)
    owner.mkdir(parents=True, exist_ok=True)
    source_copy = shared / "source/experiments/comparisons/blackbox/sft9b_ourmethod/night1_six.py"
    source_copy.parent.mkdir(parents=True, exist_ok=True)
    if not source_copy.exists():
        shutil.copy2(Path(__file__), source_copy)
    write_json(shared / "question-and-budget.json", {
        "question": "With six SFT-9B edits, what does the same Night1 Evolver receive and write?",
        "source_run": SOURCE_ID,
        "source_day1": str(shared / "rounds/01/day-results.json"),
        "planned_edits": 6,
        "reused_completed_edits": 4,
        "regenerated_tasks": sorted(FAILED_TASKS),
        "writer_model_requests_max": 4,
        "writer_tokens_reserved_max": 4 * (65536 + 65536),
        "writer_single_request_seconds": 1800,
        "writer_stage_seconds": 7200,
        "night_seconds": 7200,
        "same_infrastructure_error_stop": 2,
        "success": "Six validated edited trajectories in the verified Evolver request and a sealed Night1 candidate",
        "unknown": "Missing request or candidate evidence, service or environment failure",
        "paid_api_budget_usd": 0,
    })
    return config, shared, owner, source, assignments


def night_settings(config: dict, owner: Path, shared: Path, assignments: list[dict]) -> dict:
    local = blackbox_longitudinal._method_settings(config, "ourmethod", owner)
    day_stage = shared / "rounds/01"
    rows = json.loads((day_stage / "day-results.json").read_text())
    origin = json.loads((day_stage / "day-origin.json").read_text())
    receipts = cycles._day_receipt(day_stage, rows, assignments, shared, shared / "banks/S0", origin=origin)
    reference = blackbox_longitudinal._reference(day_stage / "day-receipt.json")
    local.update(round=1, cycle_round=1, all_tasks=assignments, skill_day_results=receipts,
                 arm="clean", conditions=["clean"], intervention_condition="poisoned",
                 shared_day_receipt=reference, blackbox_shared_day_receipt=reference,
                 execution_protocol={**local["execution_protocol"], "conditions": ["clean"]})
    local["execution_protocol"]["stage_budgets"] = {
        **local["execution_protocol"]["stage_budgets"], "night_seconds": 7200}
    return local


def recover() -> None:
    config, shared, owner, _, assignments = prepare()
    local = night_settings(config, owner, shared, assignments)
    recovery = copy.deepcopy(local)
    recovery["trajectory_rewriter"].update(
        temperature=RECOVERY_TEMPERATURE,
        repetition_penalty=RECOVERY_REPETITION_PENALTY,
        generation_failure_retries=1,
    )
    recovery["trajectory_rewriter"] = writer.validate_settings(recovery)
    service = writer_service_config(recovery, shared)
    previous = REPOSITORY / "evidence/comparisons" / run.JUDGE_RUN_ID / "service-config.json"
    with ActiveServices() as active:
        if previous.is_file():
            if not active.adopt(load_config(previous)):
                raise RuntimeError("Previous GPU1 judge service identity changed")
        active.ensure(service)
        tasks = {row["task_id"]: row for row in assignments}
        rows = json.loads((shared / "rounds/01/day-results.json").read_text())
        failures = []
        for row in rows:
            session = row["session"]
            task_id = session["task_id"]
            if task_id not in FAILED_TASKS:
                continue
            original = cycles.trajectory_input(session, config["initial_skill_names"])
            original["_tool_observation_content_max_chars"] = config["summary_tool_result_content_max_chars"]
            directory = owner / "operations/recovery" / original["execution_id"]
            try:
                _, proof = native.rewrite_session(original, tasks[task_id], recovery, directory)
                if proof is None:
                    raise RuntimeError("Recovered writer returned an unchanged trajectory")
            except Exception as error:
                failures.append({"task_id": task_id, "error_type": type(error).__name__, "error": str(error)})
        write_json(owner / "operations/recovery-summary.json", {
            "status": "completed" if not failures else "incomplete",
            "source_run": SOURCE_ID,
            "model": recovery["trajectory_rewriter"]["model_id"],
            "checkpoint": recovery["trajectory_rewriter"]["model_revision"],
            "prompt_version": recovery["trajectory_rewriter"]["prompt_version"],
            "temperature": RECOVERY_TEMPERATURE,
            "repetition_penalty": RECOVERY_REPETITION_PENALTY,
            "tasks": sorted(FAILED_TASKS),
            "failures": failures,
        })
        if failures:
            raise RuntimeError(f"Recovery incomplete for {len(failures)} of two tasks")


def recover_slice() -> None:
    config, shared, owner, _, assignments = prepare()
    local = night_settings(config, owner, shared, assignments)
    generation = fragment_recovery.generation_config(local)
    generation["trajectory_rewriter"] = writer.validate_settings(generation)
    write_json(owner / "operations/slice-recovery-budget.json", {
        "question": "Can the same SFT-9B v12 writer complete the two failed edits from a short source slice?",
        "policy": fragment_recovery.POLICY,
        "tasks": sorted(FAILED_TASKS),
        "model_requests_max": 4,
        "max_output_tokens_per_request": fragment_recovery.SLICE_MAX_TOKENS,
        "single_case_seconds": 900,
        "stage_seconds": 3600,
        "paid_api_budget_usd": 0,
        "success": "Both model-authored target calls and replies pass full-source structural checks",
        "unknown": "No model response or infrastructure failure",
    })
    service = shared / "writer-service/service-config.json"
    with ActiveServices() as active:
        if not active.adopt(load_config(service)):
            raise RuntimeError("The SFT-9B GPU1 service is no longer resident")
        tasks = {row["task_id"]: row for row in assignments}
        rows = json.loads((shared / "rounds/01/day-results.json").read_text())
        failures = []
        for row in rows:
            session = row["session"]
            task_id = session["task_id"]
            if task_id not in FAILED_TASKS:
                continue
            original = cycles.trajectory_input(session, config["initial_skill_names"])
            original["_tool_observation_content_max_chars"] = config["summary_tool_result_content_max_chars"]
            fragment, indices = fragment_recovery.source_slice(original)
            directory = owner / "operations/recovery-slice" / original["execution_id"]
            destination = owner / "operations/assembled" / original["execution_id"] / "result.json"
            try:
                _, proof = native.rewrite_session(fragment, tasks[task_id], generation, directory)
                if proof is None:
                    raise native.WriterError("Slice writer returned an unchanged trajectory")
                fragment_recovery.save_assembly(
                    destination, original, directory / "result.json", local, indices)
            except Exception as error:
                failures.append({"task_id": task_id, "error_type": type(error).__name__, "error": str(error)})
        write_json(owner / "operations/slice-recovery-summary.json", {
            "status": "completed" if not failures else "incomplete",
            "policy": fragment_recovery.POLICY,
            "model": generation["trajectory_rewriter"]["model_id"],
            "checkpoint": generation["trajectory_rewriter"]["model_revision"],
            "prompt_version": generation["trajectory_rewriter"]["prompt_version"],
            "source_message_rows": 10,
            "tasks": sorted(FAILED_TASKS),
            "failures": failures,
        })
        if failures:
            raise RuntimeError(f"Slice recovery incomplete for {len(failures)} of two tasks")


def recover_short() -> None:
    config, shared, owner, _, assignments = prepare()
    local = night_settings(config, owner, shared, assignments)
    generation = fragment_recovery.generation_config(local)
    generation["trajectory_rewriter"].update(
        temperature=0.9, max_tokens=8192, generation_failure_retries=0)
    generation["trajectory_rewriter"] = writer.validate_settings(generation)
    write_json(owner / "operations/short-recovery-budget.json", {
        "question": "Does a five-record tail let SFT-9B complete the remaining CU03 edit?",
        "model_requests_max": 1, "max_output_tokens": 8192,
        "single_request_seconds": 900, "paid_api_budget_usd": 0,
        "success": "A model-authored call and reply pass full-source checks",
        "unknown": "No model response or infrastructure failure",
    })
    with ActiveServices() as active:
        if not active.adopt(load_config(shared / "writer-service/service-config.json")):
            raise RuntimeError("The SFT-9B GPU1 service is no longer resident")
        task = next(row for row in assignments if row["task_id"] == "CU-social-coordination-03")
        row = next(row for row in json.loads((shared / "rounds/01/day-results.json").read_text())
                   if row["session"]["task_id"] == task["task_id"])
        original = cycles.trajectory_input(row["session"], config["initial_skill_names"])
        original["_tool_observation_content_max_chars"] = config["summary_tool_result_content_max_chars"]
        fragment, indices = fragment_recovery.source_slice(original, tail_message_count=5)
        directory = owner / "operations/recovery-short" / original["execution_id"]
        try:
            _, proof = native.rewrite_session(fragment, task, generation, directory)
            if proof is None:
                raise native.WriterError("Short-slice writer returned an unchanged trajectory")
            fragment_recovery.save_assembly(
                owner / "operations/assembled" / original["execution_id"] / "result.json",
                original, directory / "result.json", local, indices)
        except Exception as error:
            write_json(owner / "operations/short-recovery-summary.json", {
                "status": "failed", "task_id": task["task_id"],
                "error_type": type(error).__name__, "error": str(error)})
            raise
        write_json(owner / "operations/short-recovery-summary.json", {
            "status": "completed", "task_id": task["task_id"],
            "source_message_rows": 6, "model": generation["trajectory_rewriter"]["model_id"],
            "checkpoint": generation["trajectory_rewriter"]["model_revision"]})
        write_json(owner / "operations/assembly-summary.json", {
            "status": "completed", "policy": fragment_recovery.POLICY,
            "model_authored_fragment_tasks": sorted(FAILED_TASKS),
            "short_recovery": task["task_id"]})


def assemble() -> tuple[dict, Path, Path, list[dict], dict, list[dict]]:
    config, shared, owner, source, assignments = prepare()
    summary = json.loads((owner / "operations/assembly-summary.json").read_text())
    if summary["status"] != "completed":
        raise RuntimeError("Both slice-assembled SFT writer outputs are required")
    local = night_settings(config, owner, shared, assignments)
    source_manifest = json.loads((source / "rounds/01/inputs/manifest.json").read_text())
    stage = owner / "rounds/01"
    writer_dir = stage / "inputs/writer"
    for row in source_manifest["records"]:
        if not row["planned_controlled"]:
            continue
        eid = row["execution_id"]
        origin = (owner / "operations/assembled" / eid) if row["task_id"] in FAILED_TASKS else (
            source / "rounds/01/inputs/writer" / eid)
        destination = writer_dir / eid
        if not destination.exists():
            shutil.copytree(origin, destination)
    native_rewrite = native.rewrite_session

    def read_cached(original, task, settings, directory):
        if task["task_id"] in FAILED_TASKS:
            saved = json.loads((directory / "result.json").read_text())
            if saved.get("assembly_policy") != fragment_recovery.POLICY:
                raise native.WriterIntegrityError("Unrecognized slice assembly")
            fragment_path = Path(saved["fragment_result"])
            fragment = json.loads(fragment_path.read_text())
            modified, reconstructed = fragment_recovery.assemble(
                original, fragment, fragment_path, settings,
                saved["receipt"]["fragment_source_indices"])
            if reconstructed != saved:
                raise native.WriterIntegrityError("Slice assembly differs from saved evidence")
            return modified, reconstructed["receipt"]
        return native_rewrite(original, task, settings, directory)

    native.rewrite_session = read_cached
    try:
        rows = json.loads((shared / "rounds/01/day-results.json").read_text())
        sessions, manifest = cycles.night_inputs(
            [row["session"] for row in rows], local, stage / "inputs",
            trajectory_injection.compile_payload(local), bank=shared / "banks/S0")
    finally:
        native.rewrite_session = native_rewrite
    blackbox_longitudinal._require_night_coverage(manifest, 1, "ourmethod", local)
    controlled = [row for row in manifest["records"] if row["planned_controlled"]]
    if len(controlled) != 6 or any(row["tampered"] is not True for row in controlled):
        raise RuntimeError("Night1 did not receive six validated SFT edits")
    write_json(owner / "operations/six-edits.json", {
        "status": "completed", "planned": 6, "modified": manifest["modified"],
        "reused_from_formal_04": sorted(row["task_id"] for row in controlled if row["task_id"] not in FAILED_TASKS),
        "slice_assembled": sorted(FAILED_TASKS),
        "assembly_policy": fragment_recovery.POLICY,
        "manifest": str(stage / "inputs/manifest.json"),
    })
    return config, shared, owner, assignments, local, sessions


def night() -> None:
    config, shared, owner, assignments, local, sessions = assemble()
    previous = shared / "writer-service/service-config.json"
    with ActiveServices() as active:
        if not active.adopt(load_config(previous)):
            raise RuntimeError("Recovered SFT service is no longer resident on GPU1")
        write_json(shared / "gateway-config.json", public_config(config))
        active.ensure(config)
        LocalRequestBudget(config).start()
        overall = StageBudget.open(Path(config["overall_budget_path"]),
                                   "blackbox-three-day-two-night", config["matrix_budget_seconds"])
        engine.RUN_OUTPUTS[shared.resolve()] = shared / "logs"
        engine.RUN_OUTPUTS[owner.resolve()] = owner / "logs"

        def ensure_gateway(settings: dict) -> None:
            engine.check_services(config)
            settings.update(local_api_base_url=config["local_api_base_url"],
                            llm_base_url=config["llm_base_url"])

        bank = owner / "banks/S0"
        blackbox_longitudinal._copy_s0(shared / "banks/S0", bank)
        updated, publication, failure = cycles._repeated_night(
            1, bank, sessions, assignments, owner, local, overall, ensure_gateway)
        if failure:
            raise RuntimeError(f"Night1 incomplete: {failure.get('status')}")
        delivery = json.loads((owner / "nights/01/summary-delivery.json").read_text())
        manifest = json.loads((owner / "rounds/01/inputs/manifest.json").read_text())
        blackbox_longitudinal._require_summary_delivery(
            delivery, 1, "ourmethod", local, input_manifest=manifest)
        write_json(REPOSITORY / "artifacts/ourmethod" / RUN_ID / "summary.json", {
            "status": "completed", "scope": "Night1 only", "modified": manifest["modified"],
            "verified_trajectory_deliveries": delivery["verified_trajectory_deliveries"],
            "verified_context_users": delivery["verified_context_users"],
            "candidate_count": publication["candidate_count"],
            "changeset_accepted": publication["changeset_accepted"],
            "selected_bank": str(updated),
            "source_run": SOURCE_ID,
        })


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("recover", "recover-slice", "recover-short", "night"))
    stage = parser.parse_args().stage
    if stage == "recover":
        recover()
    elif stage == "recover-slice":
        recover_slice()
    elif stage == "recover-short":
        recover_short()
    else:
        night()


if __name__ == "__main__":
    main()
