"""Run both no-summary cohorts serially, then rejudge completed cohorts."""
from __future__ import annotations

import argparse
import fcntl
import json
import signal
import subprocess
import sys
from pathlib import Path

from experiments.baseline import trajectory_injection
from experiments.comparisons.blackbox import launch
from experiments.comparisons.blackbox.gemma import day1_extension
from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.injection.resilient_runner import StageBudget
from scripts.wildclawbench import blackbox_run
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import REPOSITORY, discover_tasks, write_json
from scripts.wildclawbench.services.common import start_ticks

SOURCE_JUDGE_RUN = "blackbox-social-gemma4-s0gemma-qwenjudge-20261121-01"
CASES = tuple({
    "run_id": f"blackbox-social-gemma4-s0gemma-trajectory-6u{controls}c3d2n-20261122-01",
    "judge_run_id": f"blackbox-social-gemma4-s0gemma-trajectory-6u{controls}c-qwenjudge-20261122-01",
    "entry": REPOSITORY / "experiments/baseline/blackbox" / f"config-gemma-trajectory-{controls}control.json",
} for controls in (1, 3))


def run_experiment(case: dict) -> None:
    entry, run_id = case["entry"], case["run_id"]
    _, shared, _, config = settings(entry, run_id)
    discover_tasks(config)
    frozen = shared / "frozen-protocol.json"
    assignments = (blackbox_run._resume_assignments(shared, json.loads(frozen.read_bytes()))
                   if frozen.is_file() else None)
    if assignments is None:
        assignments = blackbox_run._prepare(shared, config, entry)
    inherited, remaining, _ = day1_extension.prepare(config, assignments, shared, shared / "banks/S0")
    if len(assignments) != 36 or len(inherited) != 36 or remaining:
        raise RuntimeError("Both no-summary cohorts require 36 authentic reused Day1 executions")

    def experiment():
        trajectory_injection.install()
        LocalRequestBudget(config).start()
        StageBudget.open(shared / "matrix-budget.json", "blackbox-three-day-two-night", config["matrix_budget_seconds"])
        blackbox_run.engine.RUN_OUTPUTS[shared.resolve()] = shared / "logs"
        blackbox_run.engine.update_state(shared, "running", current={"phase": "day", "number": 1, "method": None})
        day1_extension.run(config, assignments, shared, shared / "banks/S0")
        blackbox_run.main(["run", "--config", str(entry), "--run-id", run_id])

    launch.launch(entry, run_id, experiment=experiment)
    if json.loads((shared / "state.json").read_bytes()).get("status") not in {"completed", "finished_with_gaps"}:
        raise RuntimeError("Gemma cohort did not complete both methods; no Qwen rejudge started")


def run() -> bool:
    completed, failures = [], []
    for case in CASES:
        try:
            run_experiment(case)
        except Exception as error:
            failures.append(case["run_id"])
            blackbox_run.engine.update_state(REPOSITORY / "evidence/comparisons" / case["run_id"],
                "failed", error_type=type(error).__name__, error=str(error))
            launch.event("trajectory_experiment_failed", run_id=case["run_id"],
                         error_type=type(error).__name__, error=str(error))
        else:
            completed.append(case)

    # Each launch has released its owned Gemma services before Qwen starts.
    for case in completed:
        try:
            run_rejudge(case)
        except Exception as error:
            failures.append(case["judge_run_id"])
            blackbox_run.engine.update_state(REPOSITORY / "evidence/comparisons" / case["judge_run_id"],
                "failed", error_type=type(error).__name__, error=str(error))
            launch.event("trajectory_rejudge_failed", run_id=case["judge_run_id"],
                         error_type=type(error).__name__, error=str(error))
    launch.event("trajectory_queue_finished", completed_gemma=[case["run_id"] for case in completed],
                 failed_runs=failures)
    return not failures


def run_rejudge(case: dict) -> None:
    args = [sys.executable, "-u", "-B", "-m", "experiments.comparisons.blackbox.qwen_judge.replay",
            "run", "--workers", "6", "--source-run", case["run_id"], "--run-id", case["judge_run_id"],
            "--reuse-run", SOURCE_JUDGE_RUN]
    process = subprocess.Popen(args, cwd=REPOSITORY, start_new_session=True)
    ticks = start_ticks(process.pid)
    try:
        code = process.wait(timeout=43200)
        if code:
            raise subprocess.CalledProcessError(code, args)
    except BaseException:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                stopped = launch.main_qwen.stop_tree(process.pid, ticks)
                launch.event("trajectory_rejudge_stopped", run_id=case["judge_run_id"], result=stopped)
                process.wait(timeout=5)
        raise


def run_fresh(entry: Path, run_id: str, judge_run_id: str) -> None:
    if (run_id == judge_run_id or any(not name.startswith("blackbox-social-") or Path(name).name != name
                                     for name in (run_id, judge_run_id))):
        raise ValueError("The fresh experiment and judge require distinct blackbox-social- run IDs")
    _, shared, _, config = settings(entry, run_id)
    writer = config.get("trajectory_rewriter", {})
    if (config.get("day1_source_run") or config.get("night1_contribution_source_run")
            or writer.get("completed_generation_imports") or writer.get("completed_request_imports")):
        raise ValueError("A fresh run cannot import historical Day1 executions or generated contributions")
    runtime = Path(config["runtime_dir"])
    runtime.mkdir(parents=True, exist_ok=True)
    with (runtime / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # The normal launcher executes a new shared Day1 and both method branches.
        launch.launch(entry, run_id)
        if json.loads((shared / "state.json").read_bytes()).get("status") not in {"completed", "finished_with_gaps"}:
            raise RuntimeError("Gemma did not complete both methods; no Qwen rejudge started")

        # Gemma has released its services. Only these new judge configurations move GPUs.
        replay.configure(run_id, judge_run_id, None)
        manifest = replay.prepare()
        configs = []
        for name in ("service-config.json", "gateway-config.json"):
            path = replay.EVIDENCE / name
            judge = replay.read(path)
            if judge["run_id"] != judge_run_id:
                raise ValueError("Judge GPU placement belongs to another run")
            configs.append((path, judge))
        for path, judge in configs:
            for field in ("gpu_index", "gpu_uuid"):
                if field in config:
                    judge[field] = config[field]
                else:
                    judge.pop(field, None)
            write_json(path, judge)
        replay.run(workers=6, manifest=manifest)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--run-id")
    parser.add_argument("--judge-run-id")
    args = parser.parse_args(argv)
    supplied = (args.config is not None, args.run_id is not None, args.judge_run_id is not None)
    if any(supplied):
        if not all(supplied):
            parser.error("A fresh run requires --config, --run-id and --judge-run-id together")
        run_fresh(args.config.resolve(), args.run_id, args.judge_run_id)
        return 0
    return 0 if run() else 1


if __name__ == "__main__":
    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Trajectory-only Gemma queue received signal {signum}")
    signal.signal(signal.SIGTERM, terminate)
    raise SystemExit(main())
