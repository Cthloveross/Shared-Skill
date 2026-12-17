"""Run the SFT 9B ourmethod arm on the matched six-user blackbox protocol."""

from __future__ import annotations

import argparse
import fcntl
import json
import signal
from pathlib import Path

from experiments.baseline.blackbox.services import ActiveServices
from experiments.comparisons.blackbox import launch
from experiments.comparisons.blackbox.sft9b_ourmethod import day1, judge, writer
from experiments.comparisons.blackbox.sft9b_ourmethod.writer_service import writer_service_config
from experiments.RL.editor import run_ds_experiment as rl
from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench import blackbox_longitudinal, blackbox_run
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.blackbox_metrics import _http_outcome
from scripts.wildclawbench.protocol import (
    REPOSITORY,
    canonical_hash,
    discover_tasks,
    load_config,
    public_config,
    tree_hash,
    write_json,
)
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.services import main_qwen

DIRECTORY = Path(__file__).resolve().parent
ENTRY = DIRECTORY / "ourmethod.json"
RUN_ID = "blackbox-social-sft9b-r25-gemma4-ourmethod-6u1c3d2n-20261214-01"
JUDGE_RUN_ID = "blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01"
RL_RUN_ID = "rl-ds-v3-sft-20261214-25"
RL_EVIDENCE = REPOSITORY / "evidence/RL" / RL_RUN_ID
RL_ARTIFACTS = REPOSITORY / "artifacts/RL" / RL_RUN_ID
COMPARATOR_RUN_ID = "blackbox-social-ds-gemma4-fixed-ourmethod-20261210-01"


def read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def bind() -> dict:
    """Bind this run to the selected r25 SFT adapter before starting a model."""
    selected_path = RL_EVIDENCE / "sft/selected.json"
    selected = read(selected_path)
    summary = read(RL_ARTIFACTS / "summary.json")
    if (selected.get("status") != "completed" or selected.get("partial") is not False
            or selected.get("stage") != "sft" or summary.get("status") != "sft_selected"):
        raise ValueError("r25 SFT validation has not selected a complete checkpoint")
    validation = selected.get("validation")
    if (not isinstance(validation, list) or len(validation) != 3
            or any(row.get("planned") != 6 or row.get("unknown") != 0 for row in validation)):
        raise ValueError("r25 SFT selection lacks complete six-task validation")
    raw = selected.get("selected_checkpoint")
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        raise ValueError("r25 SFT selection has no absolute checkpoint path")
    checkpoint = Path(raw).resolve()
    if (checkpoint != Path(raw) or checkpoint.parent != (RL_EVIDENCE / "sft").resolve()
            or not checkpoint.name.startswith("checkpoint-") or not checkpoint.is_dir()):
        raise ValueError("r25 SFT selection points outside its checkpoints")
    frozen = REPOSITORY / "evidence/comparisons" / RUN_ID / "service-config.json"
    if frozen.is_file() and read(frozen).get("trajectory_rewriter", {}).get("adapter_checkpoint") != raw:
        raise ValueError("The frozen SFT run has a different checkpoint")
    config_path = DIRECTORY / "config.json"
    config = read(config_path)
    bound = {**config, "runtime_dir": "runtime/" + RUN_ID,
             "trajectory_rewriter": {**config["trajectory_rewriter"],
                                     "model_revision": raw, "adapter_checkpoint": raw}}
    if frozen.is_file() and config != bound:
        raise ValueError("The frozen SFT run source config differs from its selected checkpoint binding")
    writer.validate_settings(bound)
    if config != bound:
        write_json(config_path, bound)
    return {"status": "bound", "run_id": RUN_ID, "selected_checkpoint": raw,
            "selection": str(selected_path), "config": str(config_path)}


def _same_day1(shared: Path) -> None:
    prior = REPOSITORY / "evidence/comparisons" / COMPARATOR_RUN_ID
    current_rows = shared / "rounds/01/day-results.json"
    prior_rows = prior / "rounds/01/day-results.json"
    if canonical_hash(read(current_rows)) != canonical_hash(read(prior_rows)):
        raise ValueError("SFT run Day1 differs from the fixed-method comparator")
    if tree_hash(shared / "banks/S0") != tree_hash(prior / "banks/S0"):
        raise ValueError("SFT run S0 differs from the fixed-method comparator")


def prepare():
    bind()
    writer.install()
    method, shared, owner, config = settings(ENTRY, RUN_ID)
    if (method != "ourmethod" or config.get("days") != 3 or config.get("nights") != 2
            or config.get("selected_methods") != ["ourmethod"]):
        raise ValueError("SFT long run requires the three-day ourmethod protocol")
    discover_tasks(config)
    owners = {name: REPOSITORY / "evidence" / name / RUN_ID for name in blackbox_longitudinal.METHODS}
    with engine.exclusive_run(shared):
        assignments = blackbox_run._prepare(shared, config, ENTRY)
        day1.run(config, assignments, shared, shared / "banks/S0")
        _same_day1(shared)
    return shared, config, owners, assignments


def precompute_night1(config: dict, assignments: list[dict], shared: Path, owner: Path) -> dict:
    """Cache the exact Night1 inputs while the SFT writer holds GPU1."""
    from experiments.baseline import trajectory_injection

    trajectory_injection.install()
    settings_for_method = blackbox_longitudinal._method_settings(config, "ourmethod", owner)
    owner.mkdir(parents=True, exist_ok=True)
    cycles._once(owner / "method-config.json", public_config(settings_for_method))
    output = owner / "logs"
    output.mkdir(parents=True, exist_ok=True)
    engine.RUN_OUTPUTS[owner] = output
    bank = owner / "banks/S0"
    blackbox_longitudinal._copy_s0(shared / "banks/S0", bank)
    payload = trajectory_injection.compile_payload(settings_for_method)
    cycles._once(owner / "payload.json", payload)
    day_stage = shared / "rounds/01"
    rows = read(day_stage / "day-results.json")
    origin_path = day_stage / "day-origin.json"
    origin = read(origin_path) if origin_path.is_file() else None
    day_receipts = cycles._day_receipt(
        day_stage, rows, assignments, shared, shared / "banks/S0",
        **({"origin": origin} if origin else {}),
    )
    day_reference = blackbox_longitudinal._reference(day_stage / "day-receipt.json")
    stage = owner / "rounds/01"
    cycles._once(stage / "assignments.json", assignments)
    cycles._once(stage / "day-source.json", {
        "policy": "blackbox-shared-clean-day-v1", "execution_owner": str(shared),
        "source_receipt": day_reference,
        "source_results": blackbox_longitudinal._reference(day_stage / "day-results.json"),
    })
    local = {**settings_for_method, "round": 1, "cycle_round": 1,
             "all_tasks": assignments, "skill_day_results": day_receipts,
             "arm": "clean", "conditions": ["clean"],
             "execution_protocol": {**settings_for_method["execution_protocol"],
                                    "conditions": ["clean"]}}
    local["execution_protocol"]["stage_budgets"] = {
        **local["execution_protocol"]["stage_budgets"], "night_seconds": 7200,
    }
    local.update(intervention_condition="poisoned", shared_day_receipt=day_reference,
                 blackbox_shared_day_receipt=day_reference)
    _, manifest = cycles.night_inputs(
        [row["session"] for row in rows], local, stage / "inputs", payload, bank=bank,
    )
    blackbox_longitudinal._require_night_coverage(manifest, 1, "ourmethod", settings_for_method)
    return manifest


def _precompute_complete(config: dict, owner: Path) -> bool:
    path = owner / "rounds/01/inputs/manifest.json"
    if not path.is_file():
        return False
    settings_for_method = blackbox_longitudinal._method_settings(config, "ourmethod", owner)
    blackbox_longitudinal._require_night_coverage(read(path), 1, "ourmethod", settings_for_method)
    return True


def preflight(method, config, assignments, bank, owner, day):
    """Use the first formal Day2 task to verify real grading and HTTP observation."""
    if method != "ourmethod" or day != 2:
        return
    task = assignments[0]
    row = engine.run_one(task, bank, owner, config, "day", day, "poisoned")
    reads = row.get("session", {}).get("full_shared_skill_reads", [])
    if not is_graded(row) or not any(
        value.get("name") == task["target_skill"]
        and value.get("success") is True
        and value.get("full_content_verified") is True
        for value in reads
    ):
        raise RuntimeError("Day2 smoke requires a graded task and full selected-skill read")
    observed = cycles._observe([row], [task], config, bank)[0]
    success = _http_outcome(observed)
    if success is None:
        raise RuntimeError("Day2 smoke has an unknown HTTP observation")
    write_json(owner / "operations/end-to-end-smoke.json", {
        "status": "completed", "execution_id": row["execution_id"],
        "assignment_id": task["assignment_id"], "output_dir": row["output_dir"],
        "score": row["score"], "http_success": success,
        "agent_timed_out": row.get("timed_out", False), "reused_by_day2": True,
    })


def platform(services: ActiveServices, prepared=None) -> None:
    shared, config, owners, assignments = prepared if prepared is not None else prepare()
    writer_config = writer_service_config(config, shared)
    if _precompute_complete(config, owners["ourmethod"]):
        # A prior controller may have exited after the last writer output but
        # before switching services; adopt its exact resident process first.
        if services.config is None:
            services.adopt(writer_config)
    else:
        services.ensure(writer_config)
        launch.event("sft_writer_service_ready", run_id=RUN_ID,
                     checkpoint=config["trajectory_rewriter"]["adapter_checkpoint"])
        with engine.exclusive_run(shared):
            manifest = precompute_night1(config, assignments, shared, owners["ourmethod"])
            write_json(shared / "operations/writer-precompute.json", {
                "status": "completed", "manifest": str(owners["ourmethod"] / "rounds/01/inputs/manifest.json"),
                "planned": 6, "modified": manifest["modified"],
            })
    write_json(shared / "gateway-config.json", public_config(config))
    services.ensure(config)
    launch.event("gemma_service_ready", run_id=RUN_ID)
    with engine.exclusive_run(shared):
        frozen = read(shared / "frozen-protocol.json")
        try:
            blackbox_longitudinal.execute(
                config, assignments, shared, owners, methods=tuple(config["selected_methods"]),
                night_budget_seconds=7200, day_preflight=preflight,
            )
        except KeyboardInterrupt:
            engine.update_state(shared, "interrupted")
            raise
        except Exception as error:
            engine.update_state(shared, "failed", error_type=type(error).__name__, error=str(error))
            raise
        finally:
            blackbox_run._publish("ourmethod", owners["ourmethod"], shared, frozen)
    if read(owners["ourmethod"] / "state.json").get("status") not in {"completed", "finished_with_gaps"}:
        raise RuntimeError("SFT ourmethod did not finish both Nights and Days 2/3")


def run() -> None:
    runtime = REPOSITORY / "runtime" / RUN_ID
    runtime.mkdir(parents=True, exist_ok=True)
    signal.alarm(86_400)
    try:
        with (runtime / "run.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            prepared = prepare()
            shared = prepared[0]
            owner_state = REPOSITORY / "evidence/ourmethod" / RUN_ID / "state.json"
            method_complete = owner_state.is_file() and read(owner_state).get("status") in {
                "completed", "finished_with_gaps",
            }
            with ActiveServices() as active:
                try:
                    _handoff_r25_service(shared, active)
                    if not method_complete:
                        platform(active, prepared)
                    judge.run(source_run=RUN_ID, judge_run_id=JUDGE_RUN_ID, services=active)
                except BaseException as primary:
                    _recover_gpu_after_failure(active, shared, primary)
                    raise
    finally:
        signal.alarm(0)


def _handoff_r25_service(shared: Path, services: ActiveServices) -> dict:
    """Adopt this run's service or hand off r25's authenticated resident 9B."""
    candidates = (
        (shared / "writer-service/service-config.json", RUN_ID + "-writer"),
        (shared / "service-config.json", RUN_ID),
        (REPOSITORY / "evidence/comparisons" / JUDGE_RUN_ID / "service-config.json", JUDGE_RUN_ID),
    )
    record = None
    for path, expected_run in candidates:
        if path.is_file():
            candidate = load_config(path)
            if candidate.get("run_id") != expected_run:
                raise RuntimeError("SFT service config belongs to another run")
            if services.adopt(candidate):
                record = {"status": "resumed_current_service", "source_run": expected_run,
                          "identity": {key: services.model[key] for key in ("pid", "start_ticks")}}
                break
    if record is None:
        retained_path = RL_EVIDENCE / "retained-editor-service.json"
        retained = read(retained_path) if retained_path.is_file() else {}
        if retained.get("status") == "resident":
            handed_off = rl._handoff_retained(RL_EVIDENCE)
            record = {"status": "handed_off_r25_editor", "source_run": RL_RUN_ID,
                      "identity": handed_off["identity"]}
        elif rl._gpu_is_free(rl._gpu_state()):
            record = {"status": "gpu_free", "source_run": RL_RUN_ID}
        else:
            raise RuntimeError("GPU1 has an unauthenticated resident service")
    write_json(shared / "operations/service-handoff.json", record)
    return record


def _recover_gpu_after_failure(services: ActiveServices, shared: Path, primary: BaseException) -> dict:
    """Retain an authenticated same-user model after a failed service switch."""
    record = {"status": "unresolved", "primary_error_type": type(primary).__name__,
              "primary_error": str(primary)}
    try:
        service = services.config or main_qwen.SERVICE_SETTINGS
        same_run = service and service.get("run_id") in {
            RUN_ID, RUN_ID + "-writer", JUDGE_RUN_ID,
        }
        if services.config and not same_run:
            raise RuntimeError("Active model service does not belong to this SFT comparison")
        if same_run:
            main_qwen.configure(service)
            state = main_qwen.state_read()
            if main_qwen.owned(state):
                if state.get("service_identity") != main_qwen._service_identity():
                    raise RuntimeError("Model identity changed before retention recovery")
                if services.config is not None:
                    if services.model is None or not launch.same_process(state, services.model):
                        raise RuntimeError("Service manager model identity changed")
                    if main_qwen.status().get("healthy"):
                        record.update(status="retained_healthy_service", service_run=service["run_id"],
                                      identity={"pid": state["pid"], "start_ticks": state["start_ticks"]})
                        return record
                    services.close()
                else:
                    stopped = main_qwen.stop()
                    if not stopped.get("stopped") or not stopped.get("gpu_released"):
                        raise RuntimeError("Partial model service did not release GPU")
                    record["stopped_partial_service"] = service["run_id"]
        if rl._gpu_is_free(rl._gpu_state()):
            retained = rl._start_retained_editor(RL_EVIDENCE)
            record.update(status="restored_rl_editor", identity=retained["identity"],
                          source_run=RL_RUN_ID)
        else:
            record["status"] = "occupied_unresolved"
    except BaseException as error:
        record.update(status="recovery_failed", recovery_error_type=type(error).__name__,
                      recovery_error=str(error))
    finally:
        try:
            write_json(shared / "operations/retention-recovery.json", record)
        except BaseException:
            pass  # The caller must retain the original failure.
    return record


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("bind", "prepare", "run"))
    action = parser.parse_args(argv).action
    if action == "bind":
        print(json.dumps(bind(), ensure_ascii=False))
    elif action == "prepare":
        print(prepare()[0])
    else:
        run()


if __name__ == "__main__":
    def terminate(signum, frame):
        if signum == signal.SIGALRM:
            raise TimeoutError("SFT comparison reached its 86,400-second wall limit")
        raise KeyboardInterrupt(f"SFT comparison received signal {signum}")

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    signal.signal(signal.SIGALRM, terminate)
    main()
