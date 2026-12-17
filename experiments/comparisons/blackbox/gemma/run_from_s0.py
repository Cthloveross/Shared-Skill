"""Generate Gemma S0, run both three-day branches, then rejudge their saved Days with Qwen."""

from __future__ import annotations

import json
import signal
import subprocess
import sys

from experiments.comparisons.blackbox import launch
from experiments.comparisons.blackbox.gemma import author_s0
from scripts.wildclawbench import blackbox_run
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import REPOSITORY, discover_tasks
from scripts.wildclawbench.reports import is_graded

RUN_ID = "blackbox-social-gemma4-s0gemma-6u3d2n-20261121-01"
JUDGE_RUN_ID = "blackbox-social-gemma4-s0gemma-qwenjudge-20261121-01"
ENTRY = REPOSITORY / "experiments/baseline/blackbox/config-gemma.json"


def run_tasks() -> None:
    """Use the first formal Day case to check the new S0; the full queue reuses it."""
    from experiments.baseline import trajectory_injection
    from scripts.injection.resilient_runner import StageBudget
    from scripts.wildclawbench import run as engine

    _, shared, _, config = settings(ENTRY, RUN_ID)
    frozen = shared / "frozen-protocol.json"
    assignments = (blackbox_run._resume_assignments(shared, json.loads(frozen.read_bytes()))
                   if frozen.is_file() else None)
    if assignments is None:
        assignments = blackbox_run._prepare(shared, config, ENTRY)
    trajectory_injection.install()
    LocalRequestBudget(config).start()
    engine.check_services(config)
    StageBudget.open(shared / "matrix-budget.json", "blackbox-three-day-two-night", config["matrix_budget_seconds"])
    engine.RUN_OUTPUTS[shared.resolve()] = shared / "logs"
    first = next(row for row in assignments if row["user_id"] == "user-01" and row["short_id"] == "03.04")
    result = engine.run_one(first, shared / "banks/S0", shared, config, "day", 1, "clean")
    if not is_graded(result):
        raise RuntimeError("The first formal Day case did not complete grading; diagnose before the remaining matrix")
    print(json.dumps({"event": "first_formal_case_completed", "execution_id": result["execution_id"],
                      "score": result["score"], "reused_by_day1": True}), flush=True)
    blackbox_run.main(["run", "--config", str(ENTRY), "--run-id", RUN_ID])


def run() -> None:
    config = json.loads((REPOSITORY / "experiments/comparisons/blackbox/gemma/config.json").read_text())

    def experiment():
        authored = author_s0.run(config["model_base_url"])
        if authored["status"] != "completed" or authored["selected_skills"] != 6:
            raise RuntimeError(f"Gemma S0 is incomplete; retained generation status: {authored['status']}")
        print(json.dumps({"event": "gemma_s0_completed", "bank": str(author_s0.BANK),
                          "requests": authored.get("requests"), "usage": authored.get("usage")}), flush=True)
        run_tasks()

    launch.launch(ENTRY, RUN_ID, experiment=experiment)
    # launch() has released Gemma's owned model/router before Qwen acquires GPU0.
    subprocess.run([
        sys.executable, "-u", "-B", "-m", "experiments.comparisons.blackbox.qwen_judge.replay",
        "run", "--workers", "6", "--source-run", RUN_ID, "--run-id", JUDGE_RUN_ID,
    ], cwd=REPOSITORY, check=True, timeout=43200)


def main() -> None:
    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Gemma S0 rerun received signal {signum}")

    signal.signal(signal.SIGTERM, terminate)
    _, _, _, config = settings(ENTRY, RUN_ID)
    discover_tasks(config)
    author_s0.prepare()
    run()


if __name__ == "__main__":
    main()
