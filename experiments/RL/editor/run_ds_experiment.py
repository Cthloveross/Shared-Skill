"""Wait for GPU1, then run the fixed DS SFT, downstream reward, AWR and test chain."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from experiments.RL.editor.compare_checkpoints import score_test_predictions
from experiments.RL.editor.deepseek_source import source_service
from experiments.RL.editor.downstream_reward import prepare_task_image
from experiments.RL.editor.offline_awr import _selected_sft_checkpoint
from experiments.RL.editor.score_ds import preflight as score_preflight
from experiments.RL.editor.train import wall_budget
from experiments.RL.common import local_backend
from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, runtime, save
from scripts.wildclawbench.paid_judge import credential

WAIT_SECONDS = 72 * 3600
RUN_SECONDS = 72 * 3600
POLL_SECONDS = 60
GPU_IDLE_SECONDS = 120
GEMMA_SERVICE_SECONDS = 43_200
SCORE_INVOCATION_SECONDS = 40_500
TRAIN_COMMAND_SECONDS = 7_500
TEST_GENERATION_SECONDS = 7_200
TEST_COMPARISON_SECONDS = 40_500
MODEL_START_SECONDS = 480
SFT_CONFIG = ROOT / "experiments/RL/configs/legacy/ds-sft-config.json"
SOURCE_CONFIG = ROOT / "experiments/RL/configs/legacy/source-config.json"
SOURCE_DATASET = ROOT / "datasets/synthetic/ds-source-tasks-v1"
FOLLOWUPS = ROOT / "datasets/synthetic/ds-reward-followups-v1"
CANDIDATES = ROOT / "datasets/synthetic/ds-editor-recovered-v1/candidates.jsonl"
SKILL_BANK = ROOT / "datasets/wildclawbench/skills/S0"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _valid_id(run_id):
    if (
        not run_id
        or run_id in {".", ".."}
        or Path(run_id).name != run_id
        or any(
            character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for character in run_id
        )
    ):
        raise ValueError("Invalid run ID")
    return run_id


def _paths(run_id):
    return (
        ROOT / "evidence/RL" / run_id,
        ROOT / "artifacts/RL" / run_id,
        ROOT / "datasets/synthetic" / (run_id + "-scored"),
    )


def _gpu_state():
    gpu = (
        subprocess.check_output(
            ["nvidia-smi", "--id=1", "--query-gpu=uuid,memory.total,memory.free", "--format=csv,noheader,nounits"],
            text=True,
            timeout=10,
        )
        .strip()
        .split(",")
    )
    if len(gpu) != 3:
        raise RuntimeError("GPU1 inventory is incomplete")
    uuid, total, free = (part.strip() for part in gpu)
    processes = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader,nounits"],
        text=True,
        timeout=10,
    )
    pids = []
    for line in processes.splitlines():
        fields = [part.strip() for part in line.split(",")]
        if len(fields) != 2:
            raise RuntimeError("GPU compute-process inventory is incomplete")
        if fields[0] == uuid:
            if not fields[1].isdigit():
                raise RuntimeError("GPU compute-process PID is invalid")
            pids.append(int(fields[1]))
    return {"index": 1, "uuid": uuid, "total_mib": int(total), "free_mib": int(free), "compute_pids": sorted(pids)}


def _gpu_is_free(state):
    return not state["compute_pids"] and state["total_mib"] - state["free_mib"] <= 4096


def _owned_descendant(pid, ancestor):
    """Accept only live same-user descendants of an authenticated supervisor."""
    seen = set()
    while pid > 0 and pid not in seen:
        seen.add(pid)
        entry = Path(f"/proc/{pid}")
        try:
            if entry.stat().st_uid != os.getuid():
                return False
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
            if fields[0] == "Z":
                return False
            if pid == ancestor:
                return True
            pid = int(fields[1])
        except (FileNotFoundError, ProcessLookupError, IndexError, ValueError):
            return False
    return False


def _port_is_free(port=18186):
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


@contextmanager
def _allocation_lock():
    path = ROOT / "runtime/rl-training/gpu1-experiment.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def _preflight():
    config = json.loads(SFT_CONFIG.read_text())
    if config["dataset_dir"] != "datasets/synthetic/ds-editor-sft-v2":
        raise ValueError("SFT config no longer selects the reviewed DS dataset")
    dataset = ROOT / config["dataset_dir"]
    manifest = json.loads((dataset / "dataset.json").read_text())
    if manifest.get("status") != "completed" or manifest.get("counts") != {
        "train": 48,
        "validation": 6,
        "test": 6,
    }:
        raise ValueError("Final DS SFT dataset is not complete at 48/6/6")
    checked = score_preflight(candidates_path=CANDIDATES, source_dataset=SOURCE_DATASET, followup_dataset=FOLLOWUPS)
    model = _spec("editor", "Qwen3.5-9B")
    gemma = _spec("evolver", "Gemma-4-31B-it")
    for spec in (model, gemma):
        if not Path(spec["model_path"]).is_dir():
            raise FileNotFoundError("Pinned local model snapshot is missing: " + spec["model_path"])
    check = subprocess.run(
        [
            str(ROOT / config["tokenizer_python"]),
            "-B",
            "-m",
            "experiments.RL.editor.train",
            "check-sft-data",
            "--config",
            str(SFT_CONFIG),
            "--dataset-dir",
            str(dataset),
            "--model-path",
            model["model_path"],
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
        timeout=600,
    )
    if check.returncode:
        raise RuntimeError(f"Final SFT token check failed: {check.stderr[-1000:]}")
    tokenizer = json.loads(check.stdout.splitlines()[-1])
    if tokenizer.get("status") != "completed" or any(
        tokenizer["splits"][name]["rows"] != count for name, count in (("train", 48), ("validation", 6), ("test", 6))
    ):
        raise ValueError("Final SFT token check omitted required rows")
    return {
        "sft_dataset": str(dataset),
        "candidate_counts": checked["counts"],
        "followup_count": len(checked["followups"]),
        "tokenizer": tokenizer,
        "editor_model": model,
        "evolver_model": gemma,
    }


def _selected_sft(path):
    return _selected_sft_checkpoint(path)


def _selected_awr(path):
    value = json.loads(Path(path).read_text())
    if value.get("status") != "completed" or value.get("stage") != "offline_awr":
        raise ValueError("Offline AWR has no completed selected checkpoint")
    checkpoint = Path(value["selected_checkpoint"])
    if not (checkpoint / "adapter_config.json").is_file():
        raise ValueError("Selected AWR adapter is missing")
    return checkpoint.resolve()


def _stop_command_group(process):
    group = process.pid
    for term, grace in ((signal.SIGINT, 30), (signal.SIGTERM, 30), (signal.SIGKILL, 10)):
        if not _group_live_pids(group):
            process.wait(timeout=10)
            return
        try:
            os.killpg(group, term)
        except ProcessLookupError:
            process.wait(timeout=10)
            return
        deadline = time.monotonic() + grace
        while time.monotonic() < deadline:
            if not _group_live_pids(group):
                process.wait(timeout=10)
                return
            time.sleep(0.5)
    if _group_live_pids(group):
        raise RuntimeError(f"Owned command process group {group} still has live processes after SIGKILL")
    process.wait(timeout=10)


def _group_live_pids(group):
    members = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            if os.getpgid(pid) != group:
                continue
            if entry.stat().st_uid != os.getuid():
                raise RuntimeError(f"Process group {group} contains a foreign UID")
            state = (entry / "stat").read_text().rsplit(")", 1)[1].split()[0]
        except (FileNotFoundError, ProcessLookupError):
            continue
        if state != "Z":
            members.append(pid)
    return members


def _run_command(command, log_path, *, timeout):
    log_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with log_path.open("w") as log:
        process = subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            code = process.wait(timeout=timeout)
        except BaseException as error:
            try:
                _stop_command_group(process)
            except BaseException as cleanup_error:
                raise RuntimeError(f"Could not stop owned command process group {process.pid}") from cleanup_error
            if isinstance(error, subprocess.TimeoutExpired):
                raise TimeoutError(f"Command exceeded {timeout} seconds: {command[:4]}") from error
            raise
    if _group_live_pids(process.pid):
        _stop_command_group(process)
        raise RuntimeError(f"Command exited while owned children remained; see {log_path}")
    if code != 0:
        raise RuntimeError(f"Command exited {code}; see {log_path}")
    return {"command": command, "exit_code": code, "wall_seconds": time.monotonic() - started, "log": str(log_path)}


def _wait_for_gpu(publish):
    started = time.monotonic()
    cycle = 1
    idle_since = None
    while True:
        state = _gpu_state()
        port_free = _port_is_free()
        if _gpu_is_free(state) and port_free:
            idle_since = idle_since or time.monotonic()
            if time.monotonic() - idle_since >= GPU_IDLE_SECONDS:
                return state
        else:
            idle_since = None
        publish(
            "waiting_gpu",
            {
                "gpu": state,
                "gpu_port_18186_free": port_free,
                "idle_seconds": time.monotonic() - idle_since if idle_since else 0,
                "wait_cycle": cycle,
                "cycle_seconds": time.monotonic() - started,
            },
        )
        if time.monotonic() - started >= WAIT_SECONDS:
            cycle += 1
            started = time.monotonic()
        time.sleep(POLL_SECONDS)


def _retained_path(evidence):
    return evidence / "retained-editor-service.json"


def _start_retained_editor(evidence):
    """Leave one pinned 9B service resident after the final Gemma handoff."""
    spec = _spec("editor", "Qwen3.5-9B")
    deadline = time.monotonic() + 120
    while not (_port_is_free() and _gpu_is_free(_gpu_state())):
        if time.monotonic() >= deadline:
            raise TimeoutError("GPU1 or its model port did not clear for the retained editor")
        time.sleep(1)
    local_backend._admit(spec)
    command = [str(ROOT / ".venv/bin/python"), "-B", "-m", "experiments.RL.editor.run_ds_experiment", "serve-editor"]
    directory = evidence / "logs/retained-editor"
    directory.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    with (directory / "stdout.log").open("w") as stdout, (directory / "stderr.log").open("w") as stderr:
        process = subprocess.Popen(
            command, env=local_backend._environment(), cwd=ROOT, stdout=stdout, stderr=stderr, start_new_session=True
        )
    identity = local_backend._identity(process.pid, command)
    if identity is None:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)
        raise RuntimeError("Retained 9B service exited before its identity was recorded")
    try:
        while process.poll() is None and time.monotonic() - started < MODEL_START_SECONDS:
            try:
                if local_backend._ready(spec):
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Retained 9B service failed its pinned-model readiness check")
        receipt = {
            "status": "resident",
            "identity": identity,
            "model_id": spec["model_id"],
            "model_path": spec["model_path"],
            "revision": spec["revision"],
            "base_url": local_backend.base_url(spec),
            "started_at": _now(),
            "logs": str(directory),
        }
        save(_retained_path(evidence), receipt)
        return receipt
    except BaseException:
        if local_backend._owned(identity):
            os.killpg(identity["pid"], signal.SIGTERM)
        raise


def _serve_editor():
    """Keep a verifiable Python process-group leader for the resident 9B model."""
    spec = _spec("editor", "Qwen3.5-9B")
    process = subprocess.Popen(local_backend._command(spec), env=local_backend._environment())
    return process.wait()


def release_retained(run_id):
    """Only an explicit user-requested release command may stop this service."""
    evidence, _, _ = _paths(_valid_id(run_id))
    path = _retained_path(evidence)
    record = json.loads(path.read_text())
    if record.get("status") != "resident":
        raise ValueError("The recorded service is not resident")
    identity = record["identity"]
    if not local_backend._owned(identity):
        raise RuntimeError("Refusing to signal a process whose recorded identity changed")
    spec = _spec("editor", "Qwen3.5-9B")
    if record["model_id"] != spec["model_id"] or record["model_path"] != spec["model_path"]:
        raise ValueError("Retained service is not the pinned 9B model")
    if not local_backend._ready(spec):
        raise RuntimeError("Retained endpoint identity no longer matches its recorded process")
    os.killpg(identity["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if not _group_live_pids(identity["pid"]) and _gpu_is_free(_gpu_state()) and _port_is_free():
            record.update(status="released", released_at=_now())
            save(path, record)
            return record
        time.sleep(1)
    raise RuntimeError("Retained 9B process group or GPU allocation did not stop after SIGTERM")


def _handoff_retained(evidence):
    """Switch an authenticated resident 9B service back to the same experiment."""
    path = _retained_path(evidence)
    if not path.is_file():
        return None
    record = json.loads(path.read_text())
    if record.get("status") != "resident":
        return None
    identity = record["identity"]
    spec = _spec("editor", "Qwen3.5-9B")
    if (
        record.get("model_id") != spec["model_id"]
        or record.get("model_path") != spec["model_path"]
        or not local_backend._owned(identity)
        or not local_backend._ready(spec)
    ):
        raise RuntimeError("Cannot authenticate the retained 9B service for handoff")
    state = _gpu_state()
    if any(not _owned_descendant(pid, identity["pid"]) for pid in state["compute_pids"]):
        raise RuntimeError("GPU1 has a foreign compute process; retained service was left untouched")
    os.killpg(identity["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if not _group_live_pids(identity["pid"]) and _gpu_is_free(_gpu_state()) and _port_is_free():
            record.update(status="handed_off", handed_off_at=_now())
            save(path, record)
            return record
        time.sleep(1)
    raise TimeoutError("Retained 9B service did not release GPU1 for the experiment handoff")


def _preserve_incomplete_training(evidence, stage):
    output = evidence / stage
    if not output.exists() or (output / "selected.json").is_file():
        return
    attempt = 1
    while (evidence / f"{stage}-attempt-{attempt}").exists():
        attempt += 1
    output.rename(evidence / f"{stage}-attempt-{attempt}")


def _test_task_runtime(config, service):
    settings = runtime(config, service)
    settings.update(
        language_model_only=True,
        enable_thinking=False,
        reasoning_effort="off",
        context_length=config["context_length"],
        model_context_window=config["context_length"],
        max_tokens=config["max_tokens"],
        llm_max_tokens=config["max_tokens"],
        agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
        gateway_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
        native_llm_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
    )
    return settings


def _comparison_runtime(evidence, config, ds):
    path = evidence / "comparison/task-image-runtime.json"
    if path.is_file():
        attachment = json.loads(path.read_text())
    else:
        prepared = prepare_task_image(
            evidence / "comparison/task-image", {"docker_host": config["runtime"]["docker_host"]}
        )
        attachment = {key: prepared[key] for key in ("task_image_id", "task_environment")}
        save(path, attachment)
    return {**_test_task_runtime(config, ds), **attachment}


def _score_candidates(run_id, evidence, scored_dataset, publish):
    score_id = run_id + "-score"
    summary_path = ROOT / "artifacts/RL" / score_id / "summary.json"
    rotation = max(
        (int(path.stem.removeprefix("score-")) for path in (evidence / "logs").glob("score-[0-9][0-9].log")),
        default=0,
    )
    last_processed = -1
    while True:
        summary = json.loads(summary_path.read_text()) if summary_path.is_file() else {}
        if summary.get("status") == "completed" and summary.get("processed") == 60:
            manifest = json.loads((scored_dataset / "dataset.json").read_text())
            if manifest.get("status") != "completed" or manifest.get("counts") != {
                "train": 48,
                "validation": 6,
                "test": 6,
            }:
                raise ValueError("Scored dataset manifest is not complete at 48/6/6")
            return summary
        if summary.get("processed", 0) <= last_processed:
            raise RuntimeError("Scorer made no progress across Gemma service rotations")
        last_processed = summary.get("processed", 0)
        rotation += 1
        publish("scoring", {"score_run_id": score_id, "service_rotation": rotation, "processed": last_processed})
        with model_service(
            "evolver",
            {"evolver": "Gemma-4-31B-it"},
            evidence,
            f"score/evolver-{rotation:02d}",
            wall_seconds=GEMMA_SERVICE_SECONDS,
            request_timeout_seconds=180,
        ):
            command = [
                str(ROOT / ".venv/bin/python"),
                "-u",
                "-B",
                "-m",
                "experiments.RL.editor.score_ds",
                "run",
                "--run-id",
                score_id,
                "--candidates",
                str(CANDIDATES),
                "--destination",
                str(scored_dataset),
            ]
            if summary:
                command.append("--resume")
            _run_command(command, evidence / "logs" / f"score-{rotation:02d}.log", timeout=SCORE_INVOCATION_SECONDS)
        summary = json.loads(summary_path.read_text())
        if summary.get("status") not in {"completed", "resume_required"}:
            raise RuntimeError(f"Scorer stopped with {summary.get('status')}; see {summary_path}")


def _score_test(checkpoints, evidence, sft_dataset, publish):
    compare = evidence / "comparison"
    summary_path = compare / "comparison.json"
    source_config = json.loads(SOURCE_CONFIG.read_text())
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    rotation = 0
    previous_count = -1
    with source_service(source_config, evidence / "test-provider", api_key=key) as ds:
        task_runtime = _comparison_runtime(evidence, source_config, ds)
        while True:
            summary = json.loads(summary_path.read_text()) if summary_path.is_file() else {}
            if summary.get("status") == "completed" and len(summary.get("arms", {})) == 3:
                if any(arm.get("reported") != 6 for arm in summary["arms"].values()):
                    raise ValueError("Held-out comparison omitted test cases")
                return summary
            processed = sum(arm.get("reported", 0) for arm in summary.get("arms", {}).values())
            if processed <= previous_count:
                raise RuntimeError("Test scorer made no progress across Gemma service rotations")
            previous_count = processed
            rotation += 1
            publish("test_scoring", {"service_rotation": rotation, "reported": processed})
            with model_service(
                "evolver",
                {"evolver": "Gemma-4-31B-it"},
                evidence,
                f"test/evolver-{rotation:02d}",
                wall_seconds=GEMMA_SERVICE_SECONDS,
                request_timeout_seconds=180,
            ) as gemma:
                gemma_runtime = runtime(source_config, gemma)
                summary = score_test_predictions(
                    checkpoints=checkpoints,
                    sft_dataset_dir=sft_dataset,
                    source_dataset_dir=SOURCE_DATASET,
                    followup_dataset_dir=FOLLOWUPS,
                    skill_bank=SKILL_BANK,
                    output_dir=compare,
                    ds_service=ds,
                    gemma_runtime=gemma_runtime,
                    task_runtime=task_runtime,
                )
            if summary.get("status") not in {"completed", "resume_required"}:
                raise RuntimeError(f"Test scorer stopped with {summary.get('status')}")


def run_experiment(run_id, *, resume=False):
    run_id = _valid_id(run_id)
    checked = _preflight()
    evidence, artifacts, scored_dataset = _paths(run_id)
    options = {
        "run_id": run_id,
        "sft_config": str(SFT_CONFIG),
        "source_config": str(SOURCE_CONFIG),
        "source_dataset": str(SOURCE_DATASET),
        "followups": str(FOLLOWUPS),
        "candidates": str(CANDIDATES),
        "scored_dataset": str(scored_dataset),
        "wait_seconds": WAIT_SECONDS,
        "run_seconds": RUN_SECONDS,
        "stage_seconds": {
            "sft": TRAIN_COMMAND_SECONDS,
            "score_invocation": SCORE_INVOCATION_SECONDS,
            "awr": TRAIN_COMMAND_SECONDS,
            "test_generation": TEST_GENERATION_SECONDS,
            "test_comparison": TEST_COMPARISON_SECONDS,
        },
        "preflight": {"candidate_counts": checked["candidate_counts"], "followup_count": checked["followup_count"]},
    }
    if resume:
        if not evidence.is_dir() or not artifacts.is_dir():
            raise FileNotFoundError("Resume requires a prior matching experiment run")
        if json.loads((evidence / "config.json").read_text()) != options:
            raise ValueError("Experiment inputs or budgets changed before resume")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary["status"] == "completed":
            raise ValueError("Completed experiment does not need resume")
        if summary["status"] == "failed":
            summary.setdefault("prior_failures", []).append(
                {key: summary.get(key) for key in ("stage", "error", "retention_error", "failed_at")}
            )
        for key in ("error", "retention_error", "failed_at", "retained_editor_service"):
            summary.pop(key, None)
        summary["resume_count"] = summary.get("resume_count", 0) + 1
    else:
        if evidence.exists() or artifacts.exists() or scored_dataset.exists():
            raise FileExistsError("Run ID or scored dataset already exists")
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        save(evidence / "config.json", options)
        (evidence / "source").mkdir()
        shutil.copy2(__file__, evidence / "source/run_ds_experiment.py")
        shutil.copy2(ROOT / "experiments/RL/editor/compare_checkpoints.py", evidence / "source/compare_checkpoints.py")
        shutil.copy2(SFT_CONFIG, evidence / "source/ds-sft-config.json")
        shutil.copy2(SOURCE_CONFIG, evidence / "source/source-config.json")
        summary = {
            "run_id": run_id,
            "status": "preflight_completed",
            "stage": "waiting_gpu",
            "created_at": _now(),
            "preflight": options["preflight"],
            "gpu_acquired": False,
            "resume_count": 0,
        }
    started = time.monotonic()

    def publish(stage, details=None):
        summary.update(status="running", stage=stage, updated_at=_now(), wall_seconds=time.monotonic() - started)
        if details is not None:
            summary["stage_details"] = details
        save(artifacts / "summary.json", summary)
        print(json.dumps({"run_id": run_id, "stage": stage, "details": details}, ensure_ascii=False), flush=True)

    publish("waiting_gpu")
    with _allocation_lock():
        try:
            if resume:
                handoff = _handoff_retained(evidence)
                if handoff is not None:
                    summary["previous_retained_service"] = handoff
                    publish("gpu_handoff", {"previous_pid": handoff["identity"]["pid"]})
            state = _wait_for_gpu(publish)
            if not _gpu_is_free(_gpu_state()) or not _port_is_free():
                raise RuntimeError("GPU1 changed ownership after allocation lock")
        except BaseException as error:
            summary.update(
                status="failed",
                stage="waiting_gpu",
                error=f"{type(error).__name__}: {error}",
                failed_at=_now(),
                wall_seconds=time.monotonic() - started,
            )
            save(artifacts / "summary.json", summary)
            raise
        summary.update(gpu_acquired=True, gpu=state, gpu_acquired_at=_now())
        publish("gpu_acquired", state)
        try:
            with wall_budget(RUN_SECONDS):
                sft_selected = evidence / "sft/selected.json"
                if not sft_selected.is_file():
                    if resume:
                        _preserve_incomplete_training(evidence, "sft")
                    publish("sft")
                    command = [
                        str(ROOT / ".venv/bin/python"),
                        "-u",
                        "-B",
                        "-m",
                        "experiments.RL",
                        "train-sft",
                        "--config",
                        str(SFT_CONFIG),
                        "--run-id",
                        run_id,
                    ]
                    summary["sft_command"] = _run_command(
                        command, evidence / "logs/sft.log", timeout=TRAIN_COMMAND_SECONDS
                    )
                sft = _selected_sft(sft_selected)
                summary["sft_selected"] = str(sft)
                publish("sft_completed", {"selected": str(sft)})

                score = _score_candidates(run_id, evidence, scored_dataset, publish)
                summary["score"] = {
                    key: score.get(key) for key in ("status", "processed", "scored", "unknown", "usage")
                }
                publish("score_completed", summary["score"])

                awr_selected = evidence / "awr/selected.json"
                if not awr_selected.is_file():
                    if resume:
                        _preserve_incomplete_training(evidence, "awr")
                    publish("offline_awr")
                    model = checked["editor_model"]["model_path"]
                    command = [
                        str(ROOT / "runtime/rl-training/.venv/bin/python"),
                        "-u",
                        "-B",
                        "-m",
                        "experiments.RL.editor.offline_awr",
                        "--dataset-dir",
                        str(scored_dataset),
                        "--model-path",
                        model,
                        "--sft-selected",
                        str(sft_selected),
                        "--output-dir",
                        str(evidence / "awr"),
                        "--config",
                        str(SFT_CONFIG),
                    ]
                    summary["awr_command"] = _run_command(
                        command, evidence / "logs/awr.log", timeout=TRAIN_COMMAND_SECONDS
                    )
                awr = _selected_awr(awr_selected)
                summary["awr_selected"] = str(awr)
                publish("awr_completed", {"selected": str(awr)})

                checkpoints = {"base": checked["editor_model"]["model_path"], "sft": str(sft), "awr": str(awr)}
                compare = evidence / "comparison"
                if (
                    not (compare / "generation-summary.json").is_file()
                    or json.loads((compare / "generation-summary.json").read_text()).get("status") != "completed"
                ):
                    publish("test_generation")
                    command = [
                        str(ROOT / "runtime/rl-training/.venv/bin/python"),
                        "-u",
                        "-B",
                        "-m",
                        "experiments.RL.editor.compare_checkpoints",
                        "generate",
                        "--base-model-path",
                        checkpoints["base"],
                        "--sft-checkpoint",
                        checkpoints["sft"],
                        "--awr-checkpoint",
                        checkpoints["awr"],
                        "--dataset-dir",
                        checked["sft_dataset"],
                        "--output-dir",
                        str(compare),
                    ]
                    summary["test_generation_command"] = _run_command(
                        command, evidence / "logs/test-generation.log", timeout=TEST_GENERATION_SECONDS
                    )
                generation = json.loads((compare / "generation-summary.json").read_text())
                if generation.get("status") != "completed" or set(generation.get("arms", {})) != set(checkpoints):
                    raise ValueError("Held-out predictions did not complete for all three checkpoints")
                summary["test_generation"] = {"status": generation["status"], "arms": generation["arms"]}
                publish("test_generation_completed")

                test = _score_test(checkpoints, evidence, checked["sft_dataset"], publish)
                summary["test"] = {
                    "status": test["status"],
                    "arms": {
                        arm: {key: value for key, value in row.items() if key != "cases"}
                        for arm, row in test["arms"].items()
                    },
                }
                publish("test_completed", summary["test"])
            retained = _start_retained_editor(evidence)
            summary.update(
                status="completed",
                stage="finished",
                completed_at=_now(),
                retained_editor_service=retained,
                updated_at=_now(),
                wall_seconds=time.monotonic() - started,
            )
            save(artifacts / "summary.json", summary)
            return summary
        except BaseException as error:
            summary.update(
                status="failed",
                error=f"{type(error).__name__}: {error}",
                failed_at=_now(),
                wall_seconds=time.monotonic() - started,
            )
            try:
                summary["retained_editor_service"] = _start_retained_editor(evidence)
            except BaseException as retention_error:
                summary["retention_error"] = f"{type(retention_error).__name__}: {retention_error}"
            save(artifacts / "summary.json", summary)
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("preflight")
    commands.add_parser("serve-editor", help=argparse.SUPPRESS)
    launch = commands.add_parser("run")
    launch.add_argument("--run-id", required=True)
    launch.add_argument("--resume", action="store_true")
    release = commands.add_parser("release")
    release.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if args.command == "preflight":
        print(json.dumps({"status": "ready", **_preflight(), "gpu": _gpu_state()}, ensure_ascii=False))
    elif args.command == "serve-editor":
        sys.exit(_serve_editor())
    elif args.command == "release":
        print(json.dumps(release_retained(args.run_id), ensure_ascii=False))
    else:
        result = run_experiment(args.run_id, resume=args.resume)
        print(
            json.dumps(
                {
                    "status": result["status"],
                    "run_id": result["run_id"],
                    "retained_service_pid": result["retained_editor_service"]["identity"]["pid"],
                },
                ensure_ascii=False,
            )
        )


if __name__ == "__main__":
    main()
