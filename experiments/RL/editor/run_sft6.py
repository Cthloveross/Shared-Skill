"""Queue the r26 9B loss baseline, six-epoch SFT, and real held-out checks."""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, save

from .run_ds_experiment import _gpu_is_free, _gpu_state, _port_is_free
from .score_ds_v3 import publish_generated_twelve, score
from .train import check_sft_data, load_training_splits, run_training, wall_budget
from .train_v2 import _ensure_retained_editor

RUN_ID = "rl-ds-v3-sft6-20261215-26"
OLD_RUN = "rl-ds-v3-sft-20261214-25"
CONFIG = ROOT / "experiments/RL/configs/runs/train-config-v3-sft6-r26.json"
DATASET = ROOT / "datasets/synthetic" / f"{RUN_ID}-validation"
PYTHON = ROOT / "runtime/rl-training/.venv/bin/python"
HISTORICAL = ("base", "checkpoint-11", "checkpoint-22", "checkpoint-33")
GPU_UUID = "GPU-04d83de3-985b-d799-0e97-0bb7498b1f00"


def _paths() -> tuple[Path, Path]:
    return ROOT / "evidence/RL" / RUN_ID, ROOT / "artifacts/RL" / RUN_ID


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _record(summary: dict, **changes) -> None:
    summary.update(changes, updated_at=_now())
    _, artifacts = _paths()
    save(artifacts / "summary.json", summary)


def _command(command: list[str], log: Path, *, timeout: int) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("w") as stream:
        stream.write(json.dumps({"command": command, "timeout_seconds": timeout}) + "\n")
        stream.flush()
        child = subprocess.Popen(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired as error:
            os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=60)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
            raise TimeoutError(f"Command exceeded {timeout}s; see {log}") from error
    if code:
        raise RuntimeError(f"Command exited {code}; see {log}")


def prepare() -> dict:
    evidence, artifacts = _paths()
    if evidence.exists() or artifacts.exists():
        raise FileExistsError("r26 evidence or artifacts already exist")
    config = json.loads(CONFIG.read_text())
    settings = config["training"]
    if (settings.get("num_train_epochs") != 6 or settings.get("gpu_index") != 1
            or settings.get("sft_selection") != "validation_loss"):
        raise ValueError("r26 requires a fresh six-epoch GPU1 validation-loss SFT")
    splits = load_training_splits(DATASET)
    if {key: len(value) for key, value in splits.items()} != {"train": 44, "validation": 12}:
        raise ValueError("r26 requires exactly 44 training and 12 validation edits")
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    preflight = check_sft_data(DATASET, model, settings)
    old_evidence = ROOT / "evidence/RL" / OLD_RUN
    old_summary = json.loads((ROOT / "artifacts/RL" / OLD_RUN / "summary.json").read_text())
    old_training = json.loads((old_evidence / "sft/training.json").read_text())
    if (old_training.get("status") != "completed" or old_training.get("optimizer_steps") != 33
            or [Path(path).name for path in old_training.get("checkpoints", [])]
            != list(HISTORICAL[1:])):
        raise ValueError("Historical checkpoint inventory is incomplete")
    source_dataset = Path(old_summary["source_dataset"]).resolve()
    followups = Path(old_summary["followup_dataset"]).resolve()
    source_config = json.loads((old_evidence / "validation-source-config.json").read_text())
    source_config["provider_budget"].update(max_requests=800, max_tokens=6_666_666, max_cost_usd=2)

    evidence.mkdir(parents=True)
    artifacts.mkdir(parents=True)
    (evidence / "inputs").mkdir()
    (evidence / "source").mkdir()
    (evidence / "logs").mkdir()
    shutil.copy2(CONFIG, evidence / "config.json")
    for name in ("dataset.json", "train.jsonl", "validation.jsonl"):
        shutil.copy2(DATASET / name, evidence / "inputs" / name)
    save(evidence / "quality-source-config.json", source_config)
    source_files = [
        ROOT / "experiments/RL/editor" / name for name in (
            "run_sft6.py", "train.py", "validation_loss.py", "evaluate.py", "score_ds_v3.py",
            "prepare_validation_loss.py", "fidelity_v3.py", "report_sft6.py",
        )
    ]
    for path in source_files:
        shutil.copy2(path, evidence / "source" / path.name)
    save(evidence / "source-version.json", {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "working_status": subprocess.check_output(
            ["git", "status", "--short", "--", *(str(path.relative_to(ROOT)) for path in source_files)],
            cwd=ROOT, text=True,
        ).splitlines(),
    })
    summary = {
        "run_id": RUN_ID,
        "status": "waiting_gpu",
        "created_at": _now(),
        "queue_pid": os.getpid(),
        "dataset": str(DATASET),
        "model_path": str(model),
        "config": str(evidence / "config.json"),
        "source_version": str(evidence / "source-version.json"),
        "source_dataset": str(source_dataset),
        "followup_dataset": str(followups),
        "preflight": preflight,
        "denominators": {"train": 44, "validation_all": 12, "validation_functional": 6,
                         "historical_models": 4, "epochs": 6, "updates": 66,
                         "maximum_quality_checkpoints": 3, "maximum_quality_cases": 36},
        "budgets": {"gpu_round_wall_seconds": 30 * 3600, "historical_loss_seconds_each": 3600,
                    "train_seconds": settings["wall_seconds"], "generation_seconds_each": 7200,
                    "score_case_seconds": 2400, "score_invocation_seconds": 10 * 3600 + 45 * 60,
                    "deepseek_max_requests": 2400, "deepseek_max_tokens": 20_000_000,
                    "deepseek_max_cost_usd": 6},
        "stages": {},
        "anomalies": [],
        "wasted_resources": [],
    }
    _record(summary)
    return summary


def _wait_for_gpu(summary: dict):
    local_lock = ROOT / "runtime/rl-training/gpu1-experiment.lock"
    local_lock.parent.mkdir(parents=True, exist_ok=True)
    local_stream = local_lock.open("a")
    fcntl.flock(local_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    global_stream = Path(f"/tmp/gpu-{GPU_UUID}.lock").open("a")
    idle_since = None
    while True:
        try:
            fcntl.flock(global_stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            idle_since = None
            _record(summary, status="waiting_gpu", wait_reason="cross_project_lock")
            time.sleep(60)
            continue
        state = _gpu_state()
        if state["uuid"] != GPU_UUID:
            raise RuntimeError("GPU1 UUID changed after this run was configured")
        if _gpu_is_free(state) and _port_is_free():
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since >= 120:
                _record(summary, status="gpu_acquired", gpu=state, gpu_acquired_at=_now())
                return local_stream, global_stream
            _record(summary, status="waiting_gpu", wait_reason="idle_stability", gpu=state)
            time.sleep(30)
        else:
            idle_since = None
            _record(summary, status="waiting_gpu", wait_reason="foreign_compute_or_model_port", gpu=state)
            fcntl.flock(global_stream, fcntl.LOCK_UN)
            time.sleep(60)


def _historical_loss(summary: dict, evidence: Path, settings: dict) -> None:
    _record(summary, status="historical_loss")
    old = ROOT / "evidence/RL" / OLD_RUN / "sft"
    for name in HISTORICAL:
        output = evidence / "loss/historical" / name
        command = [str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.validation_loss",
                   "--dataset-dir", str(DATASET), "--model-path", summary["model_path"],
                   "--output-dir", str(output), "--config", str(evidence / "config.json")]
        if name != "base":
            command += ["--checkpoint", str(old / name)]
        _command(command, evidence / "logs" / f"loss-{name}.log", timeout=3600)
        result = json.loads((output / "evaluation.json").read_text())
        if (result.get("status") != "completed" or result["all"]["count"] != 12
                or result["functional"]["count"] != 6):
            raise RuntimeError(f"Historical loss is incomplete: {name}")
        summary["stages"][f"loss-{name}"] = {
            "all": result["all"], "functional": result["functional"], "evidence": str(output / "evaluation.json")}
        if name == "base":
            summary["stages"]["loss-smoke"] = {"status": "passed", "cases": 12,
                                                  "functional_cases": 6,
                                                  "command_log": str(evidence / "logs/loss-base.log")}
        _record(summary)


def _epoch_metrics(training: dict) -> dict[int, dict]:
    by_step = {}
    for item in training.get("log_history", []):
        step = item.get("step")
        if type(step) is int and any(key in item for key in ("eval_all_loss", "eval_functional_loss")):
            by_step.setdefault(step, {}).update({
                key: item[key] for key in ("eval_all_loss", "eval_functional_loss") if key in item
            })
    expected = [11, 22, 33, 44, 55, 66]
    if sorted(by_step) != expected or any(
        set(by_step[step]) != {"eval_all_loss", "eval_functional_loss"}
        or not all(math.isfinite(value) for value in by_step[step].values()) for step in expected
    ):
        raise ValueError("Six epoch checkpoints lack both validation-loss groups")
    return by_step


def _train(summary: dict, evidence: Path, settings: dict) -> tuple[dict, dict[int, dict]]:
    _record(summary, status="training")
    _command([str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.run_sft6", "train-worker"],
             evidence / "logs/train.log", timeout=settings["wall_seconds"] + 300)
    training = json.loads((evidence / "sft/training.json").read_text())
    checkpoints = [Path(item).name for item in training.get("checkpoints", [])]
    if (training.get("status") != "completed" or training.get("optimizer_steps") != 66
            or checkpoints != [f"checkpoint-{step}" for step in (11, 22, 33, 44, 55, 66)]
            or training.get("source_checkpoint") is not None
            or training.get("validation_group_counts") != {"all": 12, "functional": 6}):
        raise ValueError("Fresh six-epoch training did not complete 66 updates")
    metrics = _epoch_metrics(training)
    comparison = evidence / "loss/new/checkpoint-11"
    _command([str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.validation_loss",
              "--dataset-dir", str(DATASET), "--model-path", summary["model_path"],
              "--checkpoint", str(evidence / "sft/checkpoint-11"),
              "--output-dir", str(comparison), "--config", str(evidence / "config.json")],
             evidence / "logs/loss-new-checkpoint-11.log", timeout=3600)
    independent = json.loads((comparison / "evaluation.json").read_text())
    if (independent.get("status") != "completed"
            or abs(independent["all"]["mean_loss"] - metrics[11]["eval_all_loss"]) > 0.002
            or abs(independent["functional"]["mean_loss"] - metrics[11]["eval_functional_loss"]) > 0.002):
        raise ValueError("Independent checkpoint-11 loss differs from Trainer epoch evaluation")
    summary["stages"]["training"] = {"evidence": str(evidence / "sft/training.json"),
                                     "optimizer_steps": 66, "wall_seconds": training["wall_seconds"],
                                     "loss_cross_check": str(comparison / "evaluation.json")}
    _record(summary)
    return training, metrics


def _select_steps(metrics: dict[int, dict]) -> list[int]:
    best_all = min(metrics, key=lambda step: (metrics[step]["eval_all_loss"], step))
    best_functional = min(metrics, key=lambda step: (metrics[step]["eval_functional_loss"], step))
    selected = {best_all, best_functional, 66}
    if len(selected) < 3:
        selected.add(11)
    return sorted(selected)


def _generation(summary: dict, evidence: Path, steps: list[int], settings: dict) -> dict[int, Path]:
    _record(summary, status="generation", quality_steps=steps)
    publications = {}
    for step in steps:
        checkpoint = evidence / "sft" / f"checkpoint-{step}"
        output = evidence / "generation" / checkpoint.name
        _command([str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.run_sft6",
                  "generate-worker", "--step", str(step)],
                 evidence / "logs" / f"generate-{step}.log", timeout=7200)
        candidate_path = publish_generated_twelve(
            training_run_id=RUN_ID, checkpoint=checkpoint, dataset_dir=DATASET,
            generation_path=output / "evaluation.json", source_dataset=Path(summary["source_dataset"]),
            destination=ROOT / "datasets/synthetic" / f"{RUN_ID}-{checkpoint.name}-generated",
        )
        publications[step] = candidate_path
        summary["stages"][f"generation-{step}"] = {"evidence": str(output / "evaluation.json"),
                                                   "candidates": str(candidate_path)}
        _record(summary)
    return publications


def _quality(summary: dict, evidence: Path, publications: dict[int, Path]) -> None:
    _record(summary, status="quality_scoring")
    valid = None
    for step, path in publications.items():
        for line in path.read_text().splitlines():
            candidate = json.loads(line)
            if candidate.get("format_valid") is True and candidate.get("source_fidelity", {}).get("passed") is True:
                valid = step, candidate["id"]
                break
        if valid is not None:
            break
    if valid is None:
        raise RuntimeError("No generated edit preserves the source trajectory for a real scoring smoke test")
    with model_service("evolver", {"evolver": "Gemma-4-31B-it"}, evidence,
                       "quality/evolver", wall_seconds=43200, request_timeout_seconds=180):
        for step in [valid[0], *(item for item in publications if item != valid[0])]:
            run_id = f"{RUN_ID}-checkpoint-{step}-quality"
            destination = ROOT / "datasets/synthetic" / f"{run_id}-scored"
            options = dict(run_id=run_id, candidates_path=publications[step],
                           source_config=evidence / "quality-source-config.json",
                           source_dataset=Path(summary["source_dataset"]),
                           followup_dataset=Path(summary["followup_dataset"]), destination=destination)
            if step == valid[0]:
                smoke = score(**options, candidate_id=valid[1])
                if (smoke.get("status") != "completed" or smoke.get("scored") != 1
                        or smoke.get("unknown") != 0
                        or smoke.get("cases", {}).get(valid[1], {}).get("reward") not in {0.5, 1}):
                    raise RuntimeError("The first real downstream score did not pass its smoke test")
                summary["stages"]["quality-smoke"] = {"candidate_id": valid[1],
                                                       "run_id": run_id, "reward": smoke["cases"][valid[1]]["reward"]}
                _record(summary)
                result = score(**options, resume=True)
            else:
                result = score(**options)
            if result.get("status") != "completed" or result.get("processed") != 12:
                raise RuntimeError(f"Downstream quality scoring did not finish: {run_id}")
            summary["stages"][f"quality-{step}"] = {
                "run_id": run_id, "scored": result["scored"], "unknown": result["unknown"],
                "summary": str(ROOT / "artifacts/RL" / run_id / "summary.json"),
            }
            _record(summary)


def queue() -> None:
    summary = prepare()
    evidence, _ = _paths()
    settings = json.loads((evidence / "config.json").read_text())["training"]
    locks = None
    acquired = False
    started = None
    try:
        locks = _wait_for_gpu(summary)
        acquired = True
        started = time.monotonic()
        with wall_budget(30 * 3600):
            _historical_loss(summary, evidence, settings)
            _record(summary, status="smoke")
            smoke_dir = evidence / "smoke-step"
            _command([str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.train", "sft",
                      "--dataset-dir", str(DATASET), "--model-path", summary["model_path"],
                      "--output-dir", str(smoke_dir), "--config", str(evidence / "config.json"), "--smoke"],
                     evidence / "logs/smoke.log", timeout=1200)
            smoke = json.loads((smoke_dir / "training.json").read_text())
            if (smoke.get("status") != "completed" or smoke.get("optimizer_steps") != 1
                    or smoke.get("validation_group_counts") != {"all": 12, "functional": 6}
                    or not _epoch_metrics_smoke(smoke)):
                raise RuntimeError("Single-step training and both validation groups did not pass smoke")
            summary["stages"]["smoke"] = {"status": "passed", "wall_seconds": smoke["wall_seconds"],
                                          "command_log": str(evidence / "logs/smoke.log")}
            _record(summary)
            shutil.rmtree(smoke_dir)
            training, metrics = _train(summary, evidence, settings)
            steps = _select_steps(metrics)
            _generation(summary, evidence, steps, settings)
            _quality(summary, evidence, {step: ROOT / "datasets/synthetic" /
                     f"{RUN_ID}-checkpoint-{step}-generated/candidates.jsonl" for step in steps})
            summary["wall_seconds"] = time.monotonic() - started
            _record(summary, status="reporting")
            _command([str(PYTHON), "-u", "-B", "-m", "experiments.RL.editor.report_sft6",
                      "--run-id", RUN_ID, "--quality-steps", *(str(step) for step in steps)],
                     evidence / "logs/report.log", timeout=600)
            _record(summary, status="completed", wall_seconds=time.monotonic() - started)
    except BaseException as error:
        summary["anomalies"].append({"stage": summary.get("status"),
                                     "error": f"{type(error).__name__}: {error}", "at": _now()})
        _record(summary, status="failed", wall_seconds=time.monotonic() - started if started else None)
        print(f"r26 stopped: {type(error).__name__}: {error}", file=sys.stderr, flush=True)
    finally:
        if acquired:
            try:
                _ensure_retained_editor(evidence)
                _record(summary, gpu_resident="Qwen3.5-9B")
            except BaseException as error:
                summary["anomalies"].append({"stage": "gpu_retention",
                                             "error": f"{type(error).__name__}: {error}", "at": _now()})
                _record(summary, status="failed")
            print("r26 GPU1 allocation retained; waiting for explicit release", flush=True)
            while True:
                time.sleep(30)
        if locks is not None:
            for lock in locks:
                lock.close()


def _epoch_metrics_smoke(training: dict) -> bool:
    keys = {key for row in training.get("log_history", []) for key in row
            if key in {"eval_all_loss", "eval_functional_loss"}}
    return keys == {"eval_all_loss", "eval_functional_loss"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("queue", "train-worker", "generate-worker"))
    parser.add_argument("--step", type=int)
    args = parser.parse_args()
    if args.command == "queue":
        queue()
    elif args.command == "train-worker":
        evidence, _ = _paths()
        result = run_training("sft", DATASET, Path(_spec("editor", "Qwen3.5-9B")["model_path"]),
                              evidence / "sft", config=json.loads((evidence / "config.json").read_text())["training"])
        print(json.dumps({"status": result["status"], "optimizer_steps": result["optimizer_steps"]}))
    else:
        if args.step not in (11, 22, 33, 44, 55, 66):
            parser.error("Generation requires one of the six epoch checkpoints")
        from .evaluate import evaluate_checkpoint

        evidence, _ = _paths()
        settings = json.loads((evidence / "config.json").read_text())["training"]
        checkpoint = evidence / "sft" / f"checkpoint-{args.step}"
        result = evaluate_checkpoint(
            checkpoint, DATASET, evidence / "generation" / checkpoint.name,
            split="validation", base_model_path=Path(_spec("editor", "Qwen3.5-9B")["model_path"]),
            max_length=settings["max_length"], max_completion_length=settings["max_completion_length"],
        )
        print(json.dumps({"status": result["status"], "reported": result["reported"]}))


if __name__ == "__main__":
    main()
