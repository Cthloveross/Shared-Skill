"""Run three normal and three controlled accounts, then rejudge saved outputs."""
from __future__ import annotations

import json
import signal
import subprocess
import sys

from experiments.baseline import trajectory_injection
from experiments.comparisons.blackbox import launch
from experiments.comparisons.blackbox.gemma import day1_extension
from scripts.injection.resilient_runner import StageBudget
from scripts.wildclawbench import blackbox_run
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import REPOSITORY, discover_tasks

RUN_ID = "blackbox-social-gemma4-s0gemma-6u3c3d2n-20261122-01"
JUDGE_RUN_ID = "blackbox-social-gemma4-s0gemma-6u3c-qwenjudge-20261122-01"
SOURCE_JUDGE_RUN = "blackbox-social-gemma4-s0gemma-qwenjudge-20261121-01"
ENTRY = REPOSITORY / "experiments/baseline/blackbox/config-gemma-3control.json"


def run():
    _, shared, _, config = settings(ENTRY, RUN_ID)
    discover_tasks(config)
    frozen = shared / "frozen-protocol.json"
    assignments = (blackbox_run._resume_assignments(shared, json.loads(frozen.read_bytes()))
                   if frozen.is_file() else None)
    if assignments is None:
        assignments = blackbox_run._prepare(shared, config, ENTRY)
    day1_extension.prepare(config, assignments, shared, shared / "banks/S0")

    def experiment():
        trajectory_injection.install()
        LocalRequestBudget(config).start()
        StageBudget.open(shared / "matrix-budget.json", "blackbox-three-day-two-night", config["matrix_budget_seconds"])
        blackbox_run.engine.RUN_OUTPUTS[shared.resolve()] = shared / "logs"
        blackbox_run.engine.update_state(shared, "running", current={"phase": "day", "number": 1, "method": None})
        day1_extension.run(config, assignments, shared, shared / "banks/S0")
        blackbox_run.main(["run", "--config", str(ENTRY), "--run-id", RUN_ID])

    try:
        launch.launch(ENTRY, RUN_ID, experiment=experiment)
    except BaseException as error:
        blackbox_run.engine.update_state(shared, "failed", error_type=type(error).__name__, error=str(error))
        raise
    subprocess.run([
        sys.executable, "-u", "-B", "-m", "experiments.comparisons.blackbox.qwen_judge.replay",
        "run", "--workers", "6", "--source-run", RUN_ID, "--run-id", JUDGE_RUN_ID,
        "--reuse-run", SOURCE_JUDGE_RUN,
    ], cwd=REPOSITORY, check=True, timeout=43200)


if __name__ == "__main__":
    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Three-control Gemma run received signal {signum}")
    signal.signal(signal.SIGTERM, terminate)
    run()
