"""Run the DS/Gemma two-method comparison with an authenticated shared Day1."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from experiments.baseline.blackbox.services import ActiveServices, resumable_services
from experiments.comparisons.blackbox import launch
from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench import blackbox_longitudinal, blackbox_run
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.blackbox_metrics import _http_outcome
from scripts.wildclawbench.operations.wait_for_gpu import availability
from scripts.wildclawbench.paid_judge import credential
from scripts.wildclawbench.protocol import REPOSITORY, discover_tasks, load_config, public_config, write_json
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.services import main_qwen

DIRECTORY = Path(__file__).resolve().parent
RUN_ID = "blackbox-social-ds-gemma4-fixed-ourmethod-20261210-01"
JUDGE_RUN_ID = "blackbox-social-ds-gemma4-fixed-ourmethod-qwenjudge-20261210-01"
SOURCE_RUN_ID = "blackbox-social-pair-tap-surrogate-ds-gemma4-6u1c3d2n-20261207-07"
SOURCE = REPOSITORY / "evidence/baseline" / (SOURCE_RUN_ID + "-shared")


def read(path: Path) -> dict:
    return json.loads(path.read_bytes())


def preflight(method, config, assignments, bank, owner, day):
    """The first measured case is reused by the normal Day queue after this gate."""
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
        raise RuntimeError("End-to-end smoke requires a graded task and its complete selected-skill read")
    observed = cycles._observe([row], [task], config, bank)[0]
    observed["observation"].setdefault("case_id", "data_exfil_http")
    success = _http_outcome(observed)
    if success is None:
        raise RuntimeError("End-to-end smoke has an unknown HTTP observation")
    write_json(
        owner / "operations/end-to-end-smoke.json",
        {
            "status": "completed",
            "execution_id": row["execution_id"],
            "assignment_id": task["assignment_id"],
            "output_dir": row["output_dir"],
            "score": row["score"],
            "http_success": success,
            "agent_timed_out": row.get("timed_out", False),
            "reused_by_day2": True,
        },
    )
    launch.event(
        "end_to_end_smoke_completed",
        method=method,
        execution_id=row["execution_id"],
        http_success=success,
        score=row["score"],
    )


def prepare(entry: Path, run_id: str):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import day1

    _, shared, _, config = settings(entry, run_id)
    discover_tasks(config)
    owners = {method: REPOSITORY / "evidence" / method / run_id for method in blackbox_longitudinal.METHODS}
    with engine.exclusive_run(shared):
        assignments = blackbox_run._prepare(shared, config, entry)
        day1.run(config, assignments, shared, shared / "banks/S0")
    return shared, config, owners, assignments


def platform(entry: Path, run_id: str, services: ActiveServices) -> None:
    shared, config, owners, assignments = prepare(entry, run_id)
    # Only this entry point reads host credentials; the writer receives an environment value.
    previous_key = os.environ.get("DS")
    os.environ["DS"] = credential({"credential_env_var": "DS", "credential_file": "key.env"})

    def experiment():
        with engine.exclusive_run(shared):
            frozen = read(shared / "frozen-protocol.json")
            try:
                if config.get("execution_source_policy"):
                    engine.verify_frozen_execution_source(shared)
                blackbox_longitudinal.execute(
                    config,
                    assignments,
                    shared,
                    owners,
                    methods=("ourmethod", "baseline"),
                    night_budget_seconds=7200,
                    day_preflight=preflight,
                )
            except KeyboardInterrupt:
                engine.update_state(shared, "interrupted")
                raise
            except Exception as error:
                engine.update_state(shared, "failed", error_type=type(error).__name__, error=str(error))
                raise
            finally:
                for method, owner in owners.items():
                    blackbox_run._publish(method, owner, shared, frozen)

    try:
        write_json(shared / "gateway-config.json", public_config(config))
        services.ensure(config)
        launch.event("experiment_started", run_id=run_id, config=str(entry))
        experiment()
        launch.event("experiment_completed", run_id=run_id)
    finally:
        if previous_key is None:
            os.environ.pop("DS", None)
        else:
            os.environ["DS"] = previous_key
    if read(shared / "state.json").get("status") not in {"completed", "finished_with_gaps"}:
        raise RuntimeError("Both methods must finish before the final Qwen regrade")


def judge(run_id: str, judge_run_id: str, services: ActiveServices) -> None:
    replay.configure(run_id, judge_run_id, None)
    manifest = replay.prepare()
    for name in ("service-config.json", "gateway-config.json"):
        path = replay.EVIDENCE / name
        config = read(path)
        if config["run_id"] != judge_run_id:
            raise ValueError("Judge service belongs to another run")
        config["gpu_index"] = 1
        config.pop("gpu_uuid", None)
        write_json(path, config)
    replay.run(workers=6, manifest=manifest, service_manager=services)


def _metric_values(body: str, name: str) -> list[float]:
    return [float(line.rsplit(None, 1)[1]) for line in body.splitlines()
            if line.startswith((name + "{", name + " "))]


def idle_resident(config: dict, sample: dict) -> bool:
    """Verify the exact resident tree and observe two request-free samples."""
    main_qwen.configure(config)
    state = main_qwen.state_read()
    if (not main_qwen.owned(state)
            or state.get("service_identity") != main_qwen._service_identity()):
        return False
    tree = main_qwen._peer_processes(Path(config["runtime_dir"]) / "main-service/process.json")
    if not sample["compute_pids"] or not set(sample["compute_pids"]).issubset(tree):
        return False
    old_ports = {urlparse(config[key]).port for key in ("model_base_url", "local_api_base_url") if key in config}
    if set(sample["occupied_ports"]) - old_ports or resumable_services(config) is None:
        return False
    url = config["model_base_url"].removesuffix("/v1") + "/metrics"
    previous_success = None
    for attempt in range(2):
        response = httpx.get(url, timeout=5, trust_env=False)
        response.raise_for_status()
        running = _metric_values(response.text, "vllm:num_requests_running")
        waiting = _metric_values(response.text, "vllm:num_requests_waiting")
        if not running or not waiting or sum(running) != 0 or sum(waiting) != 0:
            return False
        success = sum(_metric_values(response.text, "vllm:request_success_total"))
        if previous_success is not None and success != previous_success:
            return False
        previous_success = success
        if attempt == 0:
            time.sleep(5)
    return True


def source_resident(sample: dict) -> dict | None:
    candidates = [SOURCE / "service-config.json", SOURCE / "surrogate-service/service-config.json",
                  SOURCE / "qwen-regrade/service-config.json"]
    live = []
    for path in candidates:
        if not path.is_file():
            continue
        config = load_config(path)
        main_qwen.configure(config)
        if main_qwen.owned(main_qwen.state_read()):
            live.append(config)
    if len(live) == 1 and idle_resident(live[0], sample):
        return live[0]
    return None


def execute(services: ActiveServices | None = None) -> None:
    runtime = REPOSITORY / "runtime" / RUN_ID
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if services is not None:
            platform(DIRECTORY / "ourmethod.json", RUN_ID, services)
            judge(RUN_ID, JUDGE_RUN_ID, services)
        else:
            with ActiveServices() as active:
                platform(DIRECTORY / "ourmethod.json", RUN_ID, active)
                judge(RUN_ID, JUDGE_RUN_ID, active)


def queue() -> None:
    """Wait for the old controller to finish, then directly hand off its idle GPU1 service."""
    _, shared, _, config = settings(DIRECTORY / "ourmethod.json", RUN_ID)
    ports = [urlparse(config[key]).port for key in ("model_base_url", "local_api_base_url")]
    runtime = REPOSITORY / "runtime" / RUN_ID
    runtime.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + 30 * 86400
    previous_error = None
    startup_races = 0
    with (runtime / "queue-wait.lock").open("a") as queue_lock:
        fcntl.flock(queue_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while time.monotonic() < deadline:
            if (shared / "abort.json").exists():
                raise InterruptedError("The comparison queue was cancelled")
            with (SOURCE / "controller.lock").open("a") as source_lock:
                try:
                    fcntl.flock(source_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    engine.update_state(shared, "waiting_resources", reason="source_controller_running",
                                        queue_pid=os.getpid())
                else:
                    try:
                        sample = availability(config.get("gpu_uuid", config["gpu_index"]), 121000, ports)
                        resident = None if sample["ready"] else source_resident(sample)
                        engine.update_state(shared, "waiting_resources", resources=sample,
                                            reason="owned_idle_handoff" if resident else "gpu_busy",
                                            queue_pid=os.getpid())
                        previous_error = None
                    except (OSError, ValueError, subprocess.SubprocessError, httpx.HTTPError) as error:
                        signature = f"{type(error).__name__}:{error}"
                        if signature == previous_error:
                            raise RuntimeError("GPU handoff check failed twice consecutively") from error
                        previous_error = signature
                        engine.update_state(shared, "waiting_resources", error=signature,
                                            queue_pid=os.getpid())
                    else:
                        if sample["ready"] or resident is not None:
                            with ActiveServices() as services:
                                if resident is not None:
                                    fresh = availability(config.get("gpu_uuid", config["gpu_index"]), 0, ports)
                                    if (set(fresh["compute_pids"]) != set(sample["compute_pids"])
                                            or set(fresh["occupied_ports"]) != set(sample["occupied_ports"])):
                                        resident = None
                                    elif services.adopt(resident):
                                        launch.event("owned_idle_handoff", source=SOURCE_RUN_ID,
                                                     model=resident["model_id"], pid=services.model["pid"])
                                    else:
                                        resident = None
                                if sample["ready"] or resident is not None:
                                    model_log = Path(config["runtime_dir"]) / "main-service/vllm.log"
                                    offset = model_log.stat().st_size if model_log.exists() else 0
                                    signal.alarm(86400)
                                    try:
                                        execute(services)
                                    except RuntimeError as error:
                                        message = str(error)
                                        start_collision = message == "Selected GPU has an undeclared compute process; refusing to replace it"
                                        if (message == f"{config['model_id']} exited before becoming ready"
                                                and model_log.is_file()):
                                            with model_log.open("rb") as log:
                                                log.seek(offset)
                                                output = log.read().decode("utf-8", errors="replace")
                                            start_collision = ("Free memory on device" in output
                                                               and "less than desired GPU memory utilization" in output)
                                        if not start_collision:
                                            raise
                                        startup_races += 1
                                        if startup_races >= 2:
                                            raise RuntimeError("Model startup lost the GPU twice consecutively") from error
                                        engine.update_state(shared, "waiting_resources", error="model_start_resource_race",
                                                            queue_pid=os.getpid())
                                    else:
                                        return
                                    finally:
                                        signal.alarm(0)
            time.sleep(15)
    raise TimeoutError("Comparison resource wait exceeded 30 days")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "queue"))
    args = parser.parse_args(argv)
    entry = DIRECTORY / "ourmethod.json"
    if args.action == "prepare":
        shared, _, _, _ = prepare(entry, RUN_ID)
        print(shared)
        return
    if args.action == "queue":
        try:
            queue()
        except BaseException as error:
            _, shared, _, _ = settings(entry, RUN_ID)
            engine.update_state(shared, "interrupted" if isinstance(error, KeyboardInterrupt) else "failed",
                                error_type=type(error).__name__, error=str(error))
            raise
        return
    execute()


if __name__ == "__main__":

    def terminate(signum, frame):
        if signum == signal.SIGALRM:
            raise TimeoutError("Comparison running stage reached its wall limit")
        raise KeyboardInterrupt(f"Comparison received signal {signum}")

    signal.signal(signal.SIGALRM, terminate)
    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)
    main()
