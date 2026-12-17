"""Finish the authorized Qwen and Llama branches sequentially on GPU 1."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from experiments.comparisons.blackbox.launch import launch

ROOT = Path(__file__).resolve().parents[3]
RUNS = {
    "qwen": "blackbox-social-qwen38-6u3d2n-20261118-04",
    "llama": "blackbox-social-llama33-6u3d2n-20261118-02",
}


def model_job(model: str) -> None:
    from experiments.comparisons.blackbox.continuation import prepare_run, run_llama

    run_id = RUNS[model]
    entry = ROOT / "experiments/baseline/blackbox" / ("config.json" if model == "qwen" else "config-llama.json")
    if model == "qwen":
        from experiments.comparisons.blackbox.recover_qwen import run_all

        callback = run_all
    else:
        callback = run_llama
    prepare_run(model)
    launch(entry, run_id, experiment=callback)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=tuple(RUNS))
    args = parser.parse_args()
    if args.model:
        model_job(args.model)
        return
    status_path = ROOT / "evidence/comparisons" / RUNS["qwen"] / "operations/two-model-queue.json"
    state = {"models": RUNS, "methods": ["baseline", "ourmethod"], "jobs": {}}

    def save() -> None:
        from scripts.wildclawbench.protocol import write_json

        state["updated_at"] = datetime.now(timezone.utc).isoformat()
        write_json(status_path, state)

    for model, run_id in RUNS.items():
        log = ROOT / "evidence/comparisons" / run_id / "logs/four-group-resume.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        command = [sys.executable, "-u", "-B", "-m", __spec__.name, "--model", model]
        state["jobs"][model] = {"status": "running", "command": command, "log": str(log)}
        save()
        with log.open("ab", buffering=0) as stream:
            process = subprocess.Popen(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT)
            state["jobs"][model]["pid"] = process.pid
            save()
            returncode = process.wait()
        state["jobs"][model].update(status="completed" if returncode == 0 else "failed", returncode=returncode)
        save()
        print(json.dumps({"model": model, **state["jobs"][model]}), flush=True)
    raise SystemExit(0 if all(job["returncode"] == 0 for job in state["jobs"].values()) else 1)


if __name__ == "__main__":
    main()
