"""Run one isolated local vLLM backend beside the shared Qwen service."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from scripts.wildclawbench import agent_supervisor as supervisor

VLLM = "/home/tc442/projects/Skill-Creation/experiments/tau-knowledge/skill-evolution/data/embedding/.venv/bin/vllm"
CUDA_HOME = "/usr/local/cuda"
PORT = 18186
BASE_URL = f"http://127.0.0.1:{PORT}/v1"
ENVIRONMENT = {"CUDA_VISIBLE_DEVICES": "1", "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
               "PYTHONDONTWRITEBYTECODE": "1", "OMP_NUM_THREADS": "4", "VLLM_NO_USAGE_STATS": "1",
               "HF_HUB_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1"}


def _environment():
    environment = {**os.environ, **ENVIRONMENT, "CUDA_HOME": CUDA_HOME,
                   "PATH": os.pathsep.join((str(Path(VLLM).parent), str(Path(CUDA_HOME) / "bin"),
                                             os.environ.get("PATH", "")))}
    for name in ("VLLM_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"):
        environment.pop(name, None)
    return environment


def _save(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _command(spec):
    required = {"model_path", "model_id", "revision", "tool_call_parser"}
    optional = {"language_model_only", "wall_seconds", "port", "kv_cache_memory_bytes", "kv_cache_dtype",
                "gpu_memory_utilization", "min_free_gib", "reasoning_parser", "max_num_batched_tokens", "max_num_seqs"}
    if not required <= set(spec) <= required | optional:
        raise ValueError("Backend specification contains missing or unsupported fields")
    if type(spec.get("language_model_only", False)) is not bool:
        raise ValueError("language_model_only must be boolean")
    if "max_num_batched_tokens" in spec and (
            type(spec["max_num_batched_tokens"]) is not int or not 0 < spec["max_num_batched_tokens"] <= 32768):
        raise ValueError("max_num_batched_tokens must be a positive integer at most 32768")
    if type(spec.get("max_num_seqs", 1)) is not int or spec.get("max_num_seqs", 1) < 1:
        raise ValueError("max_num_seqs must be a positive integer")
    path = Path(spec["model_path"]).resolve()
    if (not path.is_dir() or path.name != spec["revision"]
            or not isinstance(spec["model_id"], str) or not spec["model_id"]):
        raise ValueError("Backend requires a pinned local model snapshot and model ID")
    if "port" in spec and (type(spec["port"]) is not int or spec["port"] not in {18181, 18186}):
        raise ValueError("Backend port must be 18181 or 18186")
    memory = spec.get("kv_cache_memory_bytes", 5368709120)
    if type(memory) is not int or memory <= 0:
        raise ValueError("kv_cache_memory_bytes must be a positive integer")
    if spec.get("kv_cache_dtype", "auto") not in {"auto", "fp8"}:
        raise ValueError("kv_cache_dtype must be auto or fp8")
    for key, default in (("gpu_memory_utilization", 0.20), ("min_free_gib", 28)):
        value = spec.get(key, default)
        if (type(value) not in (int, float) or not math.isfinite(value) or value <= 0
                or key == "gpu_memory_utilization" and value >= 1):
            raise ValueError("Invalid backend " + key)
    if spec["tool_call_parser"] not in {"gemma4", "llama3_json", "qwen3_xml"}:
        raise ValueError("Unsupported trial backend parser")
    if (spec["tool_call_parser"] == "qwen3_xml" and spec.get("reasoning_parser") != "qwen3"
            or "reasoning_parser" in spec and (
                spec["reasoning_parser"] != "qwen3" or spec["tool_call_parser"] != "qwen3_xml")):
        raise ValueError("qwen3_xml requires reasoning_parser=qwen3, which is specific to Qwen")
    command = [VLLM, "serve", str(path), "--served-model-name", spec["model_id"], "--host", "127.0.0.1",
               "--port", str(spec.get("port", PORT)), "--dtype", "bfloat16", "--max-model-len", "32768",
               "--max-num-seqs", str(spec.get("max_num_seqs", 1)),
               "--enforce-eager", "--gpu-memory-utilization", str(spec.get("gpu_memory_utilization", "0.20")),
               "--kv-cache-memory-bytes", str(memory), "--kv-cache-dtype", spec.get("kv_cache_dtype", "auto"),
               "--enable-auto-tool-choice", "--tool-call-parser", spec["tool_call_parser"], "--seed", "42",
               "--generation-config", "vllm", "--default-chat-template-kwargs", '{"enable_thinking":false}']
    if "reasoning_parser" in spec:
        command.extend(("--reasoning-parser", spec["reasoning_parser"]))
    if "max_num_batched_tokens" in spec:
        command.extend(("--max-num-batched-tokens", str(spec["max_num_batched_tokens"]), "--enable-chunked-prefill"))
    if spec.get("language_model_only", False):
        command.append("--language-model-only")
    return command


def base_url(spec):
    return f"http://127.0.0.1:{spec.get('port', PORT)}/v1"


def _admit(spec=None):
    spec = spec or {}
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind(("127.0.0.1", spec.get("port", PORT)))
    free = subprocess.check_output(["nvidia-smi", "--id=1", "--query-gpu=memory.free",
                                    "--format=csv,noheader,nounits"], text=True, timeout=10)
    required_free = spec.get("min_free_gib", 28)
    if int(free.strip()) < required_free * 1024:
        raise RuntimeError(f"GPU1 has less than {required_free:g} GiB free; existing services were left untouched")


def _identity(pid, command):
    current = supervisor.identity(pid)
    if current is None:
        return None
    return {"pid": pid, "start_ticks": current[2], "uid": os.getuid(), "command": command}


def _owned(record):
    pid = record["pid"]
    try:
        current = supervisor.identity(pid)
        return (current is not None and current[2] == record["start_ticks"]
                and Path(f"/proc/{pid}").stat().st_uid == record["uid"]
                and Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")
                == [os.fsencode(part) for part in record["command"]] and os.getpgid(pid) == pid)
    except (OSError, ValueError):
        return False


def _ready(spec):
    endpoint = base_url(spec)
    with urllib.request.urlopen(endpoint.removesuffix("/v1") + "/health", timeout=2) as response:
        if response.status != 200:
            return False
    with urllib.request.urlopen(endpoint + "/models", timeout=2) as response:
        entries = json.load(response).get("data", [])
    expected = str(Path(spec["model_path"]).resolve())
    if len(entries) != 1 or entries[0].get("id") != spec["model_id"] or entries[0].get("root") != expected:
        raise ValueError("Ready backend model ID or pinned model root differs from the requested snapshot")
    return True


def _stop(process, record, job, evidence):
    if process.poll() is None:
        if not _owned(record):
            raise RuntimeError("Refusing to signal a backend supervisor whose identity changed")
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            subprocess.run([sys.executable, "-B", "-m", __name__, "--cleanup", str(job)],
                           check=True, timeout=15, capture_output=True)
            process.wait(timeout=5)
    result = json.loads(evidence.read_text()) if evidence.is_file() else {}
    if result.get("quiescent") is not True or result.get("surviving_writers"):
        raise RuntimeError("Backend supervisor did not confirm that all owned engine processes stopped")
    return result


@contextmanager
def running(spec, artifact_dir, output_dir):
    """Yield a ready backend; always stop this invocation's authenticated process tree."""
    command = _command(spec)
    wall = spec.get("wall_seconds", 1800)
    if type(wall) is not int or not 480 < wall <= 43200:
        raise ValueError("Backend wall_seconds must exceed startup allowance and be at most 43200")
    artifacts, outputs = Path(artifact_dir).resolve(), Path(output_dir).resolve()
    artifacts.mkdir(parents=True, exist_ok=False)
    outputs.mkdir(parents=True, exist_ok=False)
    evidence, lifecycle = artifacts / "supervisor-evidence.json", artifacts / "lifecycle.json"
    job = artifacts / "service-job.json"
    launcher = [sys.executable, "-B", "-m", __name__, "--supervise", str(job)]
    source = artifacts / "source"
    source.mkdir()
    for path in (Path(__file__), Path(supervisor.__file__)):
        (source / path.name).write_bytes(path.read_bytes())
    environment = _environment()
    record = {"spec": spec, "command": command, "supervisor_command": launcher,
              "environment": {name: value for name, value in environment.items()
                              if name in {*ENVIRONMENT, "CUDA_HOME", "PATH"}},
              "wall_seconds": wall, "evidence": str(evidence)}
    command_ref = _save(job, record)
    state = {"status": "starting", "started_unix": time.time(), "command_ref": command_ref}
    _save(lifecycle, state)
    process, identity = None, None
    try:
        _admit(spec)
        with (outputs / "service.stdout.log").open("w") as stdout, (outputs / "service.stderr.log").open("w") as stderr:
            process = subprocess.Popen(launcher, env=environment, stdout=stdout, stderr=stderr, start_new_session=True)
        identity = _identity(process.pid, launcher)
        if identity is None:
            raise RuntimeError("Backend supervisor exited before its identity could be recorded")
        _save(artifacts / "identity.json", identity)
        state.update(supervisor=identity)
        deadline = time.monotonic() + 480
        while process.poll() is None and time.monotonic() < deadline:
            try:
                if _ready(spec):
                    break
            except (OSError, TimeoutError):
                pass
            time.sleep(min(1, max(0, deadline - time.monotonic())))
        else:
            raise RuntimeError("Backend exited or exceeded its 480-second startup allowance")
        state.update(status="ready", ready_unix=time.time())
        _save(lifecycle, state)
        yield {"base_url": base_url(spec), "model_id": spec["model_id"], "revision": spec["revision"],
               "pid": process.pid, "supervisor_pid": process.pid, "command_ref": command_ref,
               "lifecycle_path": str(lifecycle)}
    except BaseException as error:
        state.update(status="failed", error_type=type(error).__name__, error=str(error))
        raise
    finally:
        try:
            if process is not None and identity is not None:
                state["shutdown"] = _stop(process, identity, job, evidence)
                if state["status"] == "ready":
                    state["status"] = "stopped"
        except BaseException as error:
            state.update(status="cleanup_failed", cleanup_error_type=type(error).__name__, cleanup_error=str(error))
            raise
        finally:
            state["ended_unix"] = time.time()
            _save(lifecycle, state)


def _worker(job, cleanup=False):
    record = json.loads(job.read_text())
    evidence = Path(record["evidence"])
    if cleanup:
        identity = json.loads(job.with_name("identity.json").read_text())
        if not _owned(identity):
            raise RuntimeError("Refusing to clean a foreign backend supervisor")
        result = supervisor.stop_children(identity["pid"])
        if _owned(identity):
            os.kill(identity["pid"], signal.SIGKILL)
        _save(evidence, result)
        return

    class StopRequested(BaseException):
        pass

    def stop(*_):
        raise StopRequested()

    signal.signal(signal.SIGTERM, stop)
    try:
        code = supervisor.supervise(record["command"], record["wall_seconds"], evidence)
    except StopRequested:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _save(evidence, supervisor.stop_children(os.getpid()))
        code = 0
    raise SystemExit(code)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--supervise", type=Path)
    group.add_argument("--cleanup", type=Path)
    arguments = parser.parse_args()
    _worker(arguments.supervise or arguments.cleanup, arguments.cleanup is not None)
