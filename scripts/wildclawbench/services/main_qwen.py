#!/usr/bin/env python3
"""Own and recover only this experiment's GPU 1 vLLM process."""

from __future__ import annotations

import argparse
import json
import os
import math
import signal
import socket
import shutil
from urllib.parse import urlparse
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.wildclawbench.protocol import REPOSITORY
from scripts.wildclawbench.services.common import runtime_directory, service_config
from scripts.wildclawbench.services.auxiliary_worker import stop_tree

ROOT = REPOSITORY
RUNTIME = runtime_directory() / "main-service"
STATE = RUNTIME / "process.json"
GPU = "GPU-04d83de3-985b-d799-0e97-0bb7498b1f00"
REVISION = "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0"
MODEL = Path.home() / ".cache/huggingface/hub/models--Qwen--Qwen3.8-27B/snapshots" / REVISION
VLLM = Path(shutil.which("vllm") or "vllm")
GPU_MEMORY_UTILIZATION = 0.55

MODEL_ID = "qwen3.8-27b"
PORT = 18181
SERVICE_SETTINGS: dict = {}
_EXACT_RESTART_ALLOWED_GPU_PROCESSES: dict[int, tuple[str, int]] = {}


def utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2) + "\n")
    temporary.replace(path)


def start_ticks(pid: int) -> str:
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]


def owned(state: dict) -> bool:
    try:
        pid = int(state["pid"])
        process = Path(f"/proc/{pid}")
        argv = (process / "cmdline").read_bytes().split(b"\0")
        return (
            process.stat().st_uid == os.getuid()
            and start_ticks(pid) == state["start_ticks"]
            and str(VLLM).encode() in argv
            and MODEL_ID.encode() in argv
            and os.getpgid(pid) == pid
        )
    except (OSError, KeyError, ValueError):
        return False


def state_read() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def gpu_snapshot() -> str:
    return subprocess.check_output(
        [
            "nvidia-smi",
            "--query-gpu=index,uuid,name,memory.total,memory.used,memory.free,utilization.gpu",
            "--format=csv",
        ],
        text=True,
        timeout=10,
    ).strip()


def _peer_processes(path: Path) -> set[int]:
    """Authenticate a declared local model service before sharing its GPU."""
    try:
        state = json.loads(path.read_text())
        pid = int(state["pid"])
        process = Path(f"/proc/{pid}")
        argv = (process / "cmdline").read_bytes().split(b"\0")
        command = state["command"]
        if (process.stat().st_uid != os.getuid()
                or start_ticks(pid) != state["start_ticks"]
                or not command or str(command[0]).encode() not in argv
                or str(state["served_model"]).encode() not in argv
                or os.getpgid(pid) != pid):
            return set()
    except (OSError, ValueError, KeyError, TypeError):
        return set()
    parents = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit():
            try:
                fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
                parents[int(entry.name)] = int(fields[1])
            except (OSError, ValueError, IndexError):
                continue
    descendants = {pid}
    while True:
        added = {child for child, parent in parents.items() if parent in descendants} - descendants
        if not added:
            return descendants
        descendants.update(added)


def start() -> dict:
    state = state_read()
    if owned(state):
        if SERVICE_SETTINGS.get("comparison_protocol") and state.get("service_identity") != _service_identity():
            raise RuntimeError("Live comparison model configuration differs from its frozen service identity")
        return {**state, "running": True, "reused_existing_process": True}
    with socket.socket() as sock:
        if sock.connect_ex(("127.0.0.1", PORT)) == 0:
            raise RuntimeError(f"port {PORT} is occupied by a process not owned by this experiment")
    processes = subprocess.check_output(
        ["nvidia-smi", "--query-compute-apps=gpu_uuid,pid", "--format=csv,noheader"], text=True, timeout=10
    )
    gpu_uuid = subprocess.check_output(
        ["nvidia-smi", "--id=" + GPU, "--query-gpu=uuid", "--format=csv,noheader"], text=True, timeout=10
    ).strip()
    peers = set()
    for path in SERVICE_SETTINGS.get("co_resident_service_states", []):
        peers.update(_peer_processes(Path(path)))
    occupants = {int(line.partition(",")[2].strip()) for line in processes.splitlines()
                 if line.partition(",")[0].strip() == gpu_uuid}
    allowed = set(_EXACT_RESTART_ALLOWED_GPU_PROCESSES)
    for pid in occupants & allowed:
        ticks, uid = _EXACT_RESTART_ALLOWED_GPU_PROCESSES[pid]
        try:
            if start_ticks(pid) != ticks or Path(f"/proc/{pid}").stat().st_uid != uid:
                raise RuntimeError("Authorized co-resident GPU process identity changed")
        except OSError as exc:
            raise RuntimeError("Authorized co-resident GPU process disappeared") from exc
    if occupants - peers - allowed:
        raise RuntimeError("Selected GPU has an undeclared compute process; refusing to replace it")
    index = json.loads((MODEL / "model.safetensors.index.json").read_text())
    missing = [name for name in set(index["weight_map"].values()) if not (MODEL / name).is_file()]
    if missing:
        raise RuntimeError(f"incomplete fixed model snapshot: {missing}")
    command = [
        str(VLLM),
        "serve",
        str(MODEL),
        "--served-model-name",
        MODEL_ID,
        "--host",
        "0.0.0.0",
        "--port",
        str(PORT),
        "--dtype",
        "bfloat16",
        "--tensor-parallel-size",
        "1",
        "--max-model-len",
        str(SERVICE_SETTINGS.get("context_length", 131072)),
        "--seed",
        str(SERVICE_SETTINGS.get("seed", 42)),
        "--max-num-seqs",
        str(SERVICE_SETTINGS.get("max_num_seqs", SERVICE_SETTINGS.get("main_max_num_seqs", SERVICE_SETTINGS.get("users", 8)))),
        "--gpu-memory-utilization",
        str(GPU_MEMORY_UTILIZATION),
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        str(SERVICE_SETTINGS.get("tool_call_parser", "qwen3_xml")),
        "--reasoning-parser",
        "qwen3",
        "--generation-config",
        "vllm",
        "--override-generation-config",
        json.dumps(
            {
                key: SERVICE_SETTINGS.get(key, default) for key, default in (
                    ("temperature", 1.0), ("top_p", 0.95), ("top_k", 20),
                    ("min_p", 0.0), ("presence_penalty", 0.0), ("repetition_penalty", 1.0))
            }
        ),
        "--default-chat-template-kwargs",
        json.dumps({"enable_thinking": SERVICE_SETTINGS.get("enable_thinking", True),
                    "reasoning_effort": SERVICE_SETTINGS.get("backend_reasoning_effort", SERVICE_SETTINGS.get("reasoning_effort", "medium"))}),
    ]
    if "kv_cache_memory_bytes" in SERVICE_SETTINGS:
        command.extend(["--kv-cache-memory-bytes", str(SERVICE_SETTINGS["kv_cache_memory_bytes"])])
    if SERVICE_SETTINGS.get("max_num_batched_tokens") is not None:
        value = SERVICE_SETTINGS["max_num_batched_tokens"]
        if type(value) is not int or value <= 0:
            raise ValueError("max_num_batched_tokens must be a positive integer")
        command.extend(["--max-num-batched-tokens", str(value)])
    if SERVICE_SETTINGS.get("language_model_only") is True:
        command.append("--language-model-only")
    for key in ("limit_mm_per_prompt", "mm_processor_kwargs"):
        value = SERVICE_SETTINGS.get(key)
        if value is not None:
            if not isinstance(value, dict):
                raise ValueError(f"{key} must be an object")
            command.extend(["--" + key.replace("_", "-"), json.dumps(value)])
    RUNTIME.mkdir(parents=True, exist_ok=True)
    temporary = RUNTIME / "tmp"
    temporary.mkdir(exist_ok=True)
    safe_environment = {
        "CUDA_VISIBLE_DEVICES": GPU,
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
        "VLLM_CACHE_ROOT": str(RUNTIME / "vllm-cache"),
        "XDG_CACHE_HOME": str(RUNTIME / "cache"),
        "TMPDIR": str(temporary),
        "VLLM_RPC_BASE_PATH": "tmp",
        "PYTHONDONTWRITEBYTECODE": "1",
        "HF_HUB_OFFLINE": "1",
        "TOKENIZERS_PARALLELISM": "false",
    }
    before = gpu_snapshot()
    process, ticks = None, None
    try:
        with (RUNTIME / "vllm.log").open("ab", buffering=0) as log:
            process = subprocess.Popen(
                command,
                cwd=RUNTIME,
                env={
                    **os.environ,
                    **safe_environment,
                    "PATH": str(VLLM.parent) + os.pathsep + os.environ.get("PATH", ""),
                },
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        ticks = start_ticks(process.pid)
        state = {
            "pid": process.pid,
            "start_ticks": ticks,
            "started_at": utc(),
            "command": command,
            "environment": safe_environment,
            "model_repository": SERVICE_SETTINGS.get("model_repository", "Qwen/Qwen3.8-27B"),
            "model_revision": REVISION,
            "served_model": MODEL_ID,
            "gpu_uuid": GPU,
            "api_base_url": f"http://127.0.0.1:{PORT}/v1",
            "log": str(RUNTIME / "vllm.log"),
            "gpu_before_start": before,
            "service_identity": _service_identity(),
        }
        write_json(STATE, state)
        with (RUNTIME / "start-history.jsonl").open("a") as history:
            history.write(json.dumps(state) + "\n")
    except BaseException:
        if process is not None and process.poll() is None:
            try:
                if ticks is not None:
                    stop_tree(process.pid, ticks, timeout=3)
                else:
                    process.terminate()
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=3)
            except OSError:
                pass
        raise
    return state


def status() -> dict:
    state = state_read()
    running = owned(state)
    result = {**state, "running": running, "checked_at": utc()}
    if running:
        import httpx

        try:
            response = httpx.get(f"http://127.0.0.1:{PORT}/health", timeout=3, trust_env=False)
            result["healthy"] = response.status_code == 200
        except httpx.HTTPError:
            result["healthy"] = False
    else:
        result["healthy"] = False
    return result


def restart_owned_for_batching(config: dict, authorization: dict) -> dict:
    """Apply one declared resource update; signal only the authenticated main tree."""
    global _EXACT_RESTART_ALLOWED_GPU_PROCESSES
    config = dict(config)
    peer_path = Path(config["writer_service"]["runtime_dir"]) / "main-service/process.json"
    config["co_resident_service_states"] = [str(peer_path)]
    configure(config)
    keys = {"schema", "requested_by", "old_pid", "old_start_ticks", "old_uid",
            "writer_pid", "writer_start_ticks", "writer_uid", "gpu_uuid",
            "external_process", "receipt_path"}
    image_mode = isinstance(authorization, dict) and authorization.get("image_capacity") == 100
    expected_keys = keys | ({"image_capacity"} if image_mode else set())
    external = authorization.get("external_process") if isinstance(authorization, dict) else None
    integer_fields = ("old_pid", "old_uid", "writer_pid", "writer_uid")
    if (not isinstance(authorization, dict) or set(authorization) != expected_keys
            or authorization["schema"] != "exact-owned-service-restart-v1"
            or authorization["requested_by"] != "user"
            or any(type(authorization[name]) is not int or authorization[name] <= 0 for name in integer_fields)
            or not isinstance(authorization["old_start_ticks"], str)
            or not isinstance(authorization["writer_start_ticks"], str)
            or not isinstance(authorization["gpu_uuid"], str)
            or not isinstance(authorization["receipt_path"], str)
            or not isinstance(external, dict) or set(external) != {"pid", "start_ticks", "uid"}
            or type(external.get("pid")) is not int or external["pid"] <= 0
            or type(external.get("uid")) is not int or external["uid"] <= 0
            or not isinstance(external.get("start_ticks"), str)
            or config.get("max_num_seqs") != 6 or config.get("main_max_num_seqs") != 6
            or config.get("kv_cache_memory_bytes") != 33120990004
            or image_mode and config.get("limit_mm_per_prompt") != {"image": 100, "video": 0}):
        raise ValueError("Unknown owned-service resource update contract")
    receipt = Path(authorization["receipt_path"])
    if (not receipt.is_absolute() or receipt.parent.resolve() != RUNTIME.resolve()
            or receipt.exists() or receipt.is_symlink()):
        raise ValueError("Restart receipt must be a new file in the main runtime")
    old = state_read()
    process = Path(f"/proc/{authorization['old_pid']}")
    if (not owned(old) or old.get("pid") != authorization["old_pid"]
            or old.get("start_ticks") != authorization["old_start_ticks"]
            or start_ticks(old["pid"]) != authorization["old_start_ticks"]
            or process.stat().st_uid != authorization["old_uid"]):
        raise RuntimeError("Batching restart target is not the owned live model")
    command = old.get("command")
    def command_option(items: list, name: str) -> str | None:
        if items.count(name) != 1:
            return None
        index = items.index(name)
        return items[index + 1] if index + 1 < len(items) else None

    if not isinstance(command, list):
        raise ValueError("Owned-service resource update source command is not exact")
    try:
        old_limit = json.loads(command_option(command, "--limit-mm-per-prompt") or "null")
    except (TypeError, ValueError):
        old_limit = None
    batching_source = (not image_mode and command_option(command, "--max-num-seqs") == "3"
                       and "--kv-cache-memory-bytes" not in command)
    image_source = (image_mode and command_option(command, "--max-num-seqs") == "6"
                    and command_option(command, "--kv-cache-memory-bytes") == "33120990004"
                    and old_limit == {"image": 10, "video": 0})
    if not (batching_source or image_source):
        raise ValueError("Owned-service resource update source command is not exact")
    old_identity = old.get("service_identity")
    new_identity = _service_identity()
    batching_identity = (not image_mode and isinstance(old_identity, dict)
        and old_identity.get("max_num_seqs") in {None, 3} and "kv_cache_memory_bytes" not in old_identity
        and new_identity.get("max_num_seqs") == 6
        and new_identity.get("kv_cache_memory_bytes") == 33120990004)
    image_identity = (image_mode and isinstance(old_identity, dict)
        and old_identity.get("max_num_seqs") == 6
        and old_identity.get("kv_cache_memory_bytes") == 33120990004
        and old_identity.get("limit_mm_per_prompt") == {"image": 10, "video": 0}
        and new_identity.get("max_num_seqs") == 6
        and new_identity.get("kv_cache_memory_bytes") == 33120990004
        and new_identity.get("limit_mm_per_prompt") == {"image": 100, "video": 0})
    if not (batching_identity or image_identity):
        raise ValueError("Owned-service resource update source or target identity is not exact")
    allowed_identity_changes = {"limit_mm_per_prompt"} if image_mode else {
        "max_num_seqs", "kv_cache_memory_bytes"}
    for key in set(old_identity) | set(new_identity):
        if key not in allowed_identity_changes and old_identity.get(key) != new_identity.get(key):
            raise ValueError("Owned-service restart changed an undeclared service setting")
    peer_state = json.loads(peer_path.read_text())
    peer_process = Path(f"/proc/{authorization['writer_pid']}")
    writer_url = config.get("writer_service", {}).get("model_base_url", "")
    if (peer_state.get("pid") != authorization["writer_pid"]
            or peer_state.get("start_ticks") != authorization["writer_start_ticks"]
            or not writer_url or peer_state.get("api_base_url") != writer_url
            or start_ticks(peer_state["pid"]) != authorization["writer_start_ticks"]
            or peer_process.stat().st_uid != authorization["writer_uid"]
            or not _peer_processes(peer_path)):
        raise RuntimeError("Authenticated writer peer is not healthy")

    import httpx

    def healthy(base_url: str) -> bool:
        parsed = urlparse(base_url)
        response = httpx.get(f"{parsed.scheme}://{parsed.netloc}/health", timeout=5, trust_env=False)
        return response.status_code == 200

    def gpu_facts() -> tuple[int, dict[int, int]]:
        row = subprocess.check_output(["nvidia-smi", "--id=" + GPU,
            "--query-gpu=uuid,memory.free", "--format=csv,noheader,nounits"],
            text=True, timeout=10).strip().split(",")
        if len(row) != 2 or row[0].strip() != authorization["gpu_uuid"]:
            raise RuntimeError("Selected GPU identity changed")
        apps = {}
        for line in subprocess.check_output(["nvidia-smi",
                "--query-compute-apps=gpu_uuid,pid,used_memory", "--format=csv,noheader,nounits"],
                text=True, timeout=10).splitlines():
            parts = [part.strip() for part in line.split(",")]
            if len(parts) != 3 or not parts[1].isdigit() or not parts[2].isdigit():
                raise RuntimeError("Malformed NVIDIA compute-process evidence")
            if parts[0] == authorization["gpu_uuid"]:
                apps[int(parts[1])] = int(parts[2])
        return int(row[1]), apps

    def check_apps(apps: dict[int, int], main_state: Path) -> set[int]:
        main_tree, peer_tree = _peer_processes(main_state), _peer_processes(peer_path)
        allowed = set()
        if external["pid"] in apps:
            try:
                exact = (external["pid"] not in main_tree | peer_tree
                         and start_ticks(external["pid"]) == external["start_ticks"]
                         and Path(f"/proc/{external['pid']}").stat().st_uid == external["uid"]
                         and apps[external["pid"]] <= 5120)
            except OSError:
                exact = False
            if not exact:
                raise RuntimeError("Exact external GPU process changed or exceeded 5 GiB")
            allowed.add(external["pid"])
        if not main_tree or not peer_tree or set(apps) - main_tree - peer_tree - allowed:
            raise RuntimeError("Selected GPU acquired an undeclared compute process")
        return allowed

    free_before, apps_before = gpu_facts()
    if old.get("gpu_uuid") != GPU or free_before < 20 * 1024:
        raise RuntimeError("Selected GPU identity or 20 GiB free-memory floor failed")
    allowed = check_apps(apps_before, STATE)
    metrics_response = httpx.get(f"http://127.0.0.1:{PORT}/metrics", timeout=5, trust_env=False)
    if metrics_response.status_code != 200:
        raise RuntimeError("Owned model metrics endpoint failed")
    metric_names = ("vllm:num_requests_running", "vllm:num_requests_waiting")
    values = {name: [] for name in metric_names}
    for line in metrics_response.text.splitlines():
        for name in metric_names:
            if line.startswith((name + "{", name + " ")):
                values[name].append(float(line.rsplit(None, 1)[1]))
    if any(not values[name] or sum(values[name]) != 0 for name in metric_names):
        raise RuntimeError("Owned model service still has active, waiting, or missing request metrics")
    if not healthy(writer_url):
        raise RuntimeError("Authenticated writer peer is not healthy")
    facts = {"schema": authorization["schema"], "status": "starting", "started_at": utc(),
             "resource_update": "image_capacity_10_to_100" if image_mode else "batching_3_to_6",
             "old_pid": old["pid"], "writer_pid": peer_state["pid"], "external_process": external,
             "old_identity": old_identity, "new_identity": new_identity}
    try:
        descriptor = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise RuntimeError("Owned-service restart receipt is already reserved") from exc
    with os.fdopen(descriptor, "w") as stream:
        stream.write(json.dumps(facts, indent=2) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    try:
        stopped = stop()
        if not stopped.get("stopped"):
            raise RuntimeError("Owned source model did not stop cleanly")
        _EXACT_RESTART_ALLOWED_GPU_PROCESSES = {
            external["pid"]: (external["start_ticks"], external["uid"])
        } if external["pid"] in allowed else {}
        try:
            replacement = start()
        finally:
            _EXACT_RESTART_ALLOWED_GPU_PROCESSES = {}
        deadline = time.monotonic() + float(config.get("model_start_timeout_seconds", 600))
        while time.monotonic() < deadline and not status().get("healthy"):
            time.sleep(5)
        current = status()
        current_command = current.get("command")
        command_ok = (isinstance(current_command, list)
                      and command_option(current_command, "--max-num-seqs") == "6"
                      and command_option(current_command, "--kv-cache-memory-bytes") == "33120990004")
        if image_mode:
            try:
                command_ok = (command_ok and json.loads(
                    command_option(current_command, "--limit-mm-per-prompt") or "null"
                ) == {"image": 100, "video": 0})
            except (TypeError, ValueError):
                command_ok = False
        free_after, apps_after = gpu_facts()
        check_apps(apps_after, STATE)
        valid = (current.get("healthy") and current.get("service_identity") == new_identity
                 and command_ok and free_after >= 20 * 1024
                 and peer_state == json.loads(peer_path.read_text())
                 and healthy(writer_url))
        if not valid:
            raise RuntimeError("Replacement service failed identity, peer or 20 GiB checks")
        facts.update(status="completed", completed_at=utc(), old_stop=stopped,
                     new_pid=replacement["pid"], gpu_free_mib=free_after)
        facts = json.loads(json.dumps(facts))
        write_json(receipt, facts)
        return facts
    except Exception as exc:
        current_state = state_read()
        rollback = ({"stopped": False}
                    if current_state.get("pid") == old.get("pid") or not owned(current_state)
                    else stop())
        write_json(receipt, {**facts, "status": "failed", "failed_at": utc(),
                             "error_type": type(exc).__name__, "error": str(exc),
                             "replacement_stop": rollback})
        raise
    finally:
        _EXACT_RESTART_ALLOWED_GPU_PROCESSES = {}


def stop() -> dict:
    state = state_read()
    if not owned(state):
        return {"stopped": False, "reason": "no matching experiment-owned live process"}
    timeout = SERVICE_SETTINGS.get("main_stop_timeout_seconds", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("main_stop_timeout_seconds must be finite and positive")
    deadline = time.monotonic() + timeout
    result = stop_tree(int(state["pid"]), state["start_ticks"], timeout=min(3, timeout))
    if not result["identities"]:
        result["quiescent"] = False  # Ownership disappeared before subtree capture.
    tracked = {int(pid) for pid in result["identities"]}
    released, remaining, error = False, sorted(tracked), None
    while result["quiescent"] and time.monotonic() < deadline:
        try:
            listing = subprocess.check_output(
                ["nvidia-smi", "--query-compute-apps=pid", "--format=csv,noheader,nounits"],
                text=True, timeout=min(5, max(.01, deadline - time.monotonic())),
            )
            rows = [line.strip() for line in listing.splitlines() if line.strip()]
            if any(not line.isdigit() for line in rows):
                raise ValueError("Unrecognized NVIDIA compute-process listing")
            compute = {int(line) for line in rows}
            remaining = sorted(tracked & compute)
            if not remaining:
                released = True
                break
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            error = type(exc).__name__
            break
        time.sleep(min(.2, max(0, deadline - time.monotonic())))
    stopped = result["quiescent"] and released
    evidence = {"stopped": stopped, "pid": state["pid"], "process_tree": result,
                "gpu_released": released, "remaining_owned_compute_pids": remaining,
                "checked_at": utc(), "timeout_seconds": timeout}
    if not stopped:
        evidence["reason"] = error or "Owned model subtree or driver compute context did not exit before deadline"
    else:
        state["stopped_at"] = utc()
    state["last_stop"] = evidence
    write_json(STATE, state)
    return evidence


def configure(config: dict) -> None:
    """Select one explicitly configured service; does not start or stop it."""
    global RUNTIME, STATE, GPU, REVISION, MODEL, VLLM, MODEL_ID, PORT, GPU_MEMORY_UTILIZATION, SERVICE_SETTINGS
    if "kv_cache_memory_bytes" in config and (type(config["kv_cache_memory_bytes"]) is not int
                                             or config["kv_cache_memory_bytes"] <= 0):
        raise ValueError("kv_cache_memory_bytes must be a positive integer")
    SERVICE_SETTINGS = config
    RUNTIME = Path(config["runtime_dir"]) / "main-service"
    STATE = RUNTIME / "process.json"
    GPU = str(config.get("gpu_uuid", config.get("gpu_index", 0)))
    REVISION = config["model_revision"]
    MODEL = Path(config.get("main_model_path", Path.home() / ".cache/huggingface/hub/models--Qwen--Qwen3.8-27B/snapshots" / REVISION))
    VLLM = Path(config.get("vllm_executable", shutil.which("vllm") or "vllm"))
    MODEL_ID = config["model_id"]
    PORT = urlparse(config["model_base_url"]).port or 80
    GPU_MEMORY_UTILIZATION = float(config.get("gpu_memory_utilization", 0.55))


def _service_identity() -> dict:
    identity = {key: SERVICE_SETTINGS.get(key) for key in (
        "model_id", "model_revision", "main_model_path", "context_length", "gpu_index", "gpu_uuid",
        "gpu_memory_utilization", "max_num_seqs", "enable_thinking", "reasoning_effort", "backend_reasoning_effort",
        "language_model_only", "max_num_batched_tokens", "limit_mm_per_prompt", "mm_processor_kwargs")}
    if "kv_cache_memory_bytes" in SERVICE_SETTINGS:
        identity["kv_cache_memory_bytes"] = SERVICE_SETTINGS["kv_cache_memory_bytes"]
    return identity


def ensure_comparison_services(config: dict) -> dict:
    """Start the comparison's two fixed models without replacing unknown processes."""
    writer = {**config, **config.get("writer_service", {})}
    rewrite = config["trajectory_rewriter"]
    writer.update(model_id=rewrite["model_id"], model_revision=rewrite["model_revision"],
                  model_repository=rewrite.get("model_repository", rewrite["model_id"]),
                  main_model_path=rewrite.get("model_path", str(Path.home() / ".cache/huggingface/hub" /
                      ("models--" + rewrite.get("model_repository", rewrite["model_id"]).replace("/", "--")) /
                      "snapshots" / rewrite["model_revision"])),
                  model_base_url=rewrite["model_base_url"], context_length=rewrite["context_length"],
                  enable_thinking=rewrite["enable_thinking"], max_num_seqs=1,
                  runtime_dir=str(Path(config["runtime_dir"]) / "rewriter"),
                  language_model_only=True)
    writer.pop("limit_mm_per_prompt", None)
    writer.pop("mm_processor_kwargs", None)
    if "reasoning_effort" in rewrite:
        # The writer request and its tokenizer must match the service default;
        # never inherit the main model's effective effort implicitly.
        writer["backend_reasoning_effort"] = rewrite["reasoning_effort"]
    primary = dict(config)
    primary["co_resident_service_states"] = [str(Path(writer["runtime_dir"]) / "main-service/process.json")]
    writer["co_resident_service_states"] = [str(Path(primary["runtime_dir"]) / "main-service/process.json")]
    services = {"main": primary, "rewriter": writer}
    result = {}
    # Profiling must finish before a peer starts allocating its model weights.
    for name, settings in services.items():
        configure(settings)
        result[name] = start()
        deadline = time.monotonic() + float(config.get("model_start_timeout_seconds", 600))
        while time.monotonic() < deadline:
            configure(settings)
            result[name] = status()
            if not result[name]["running"]:
                raise RuntimeError(f"Comparison {name} model exited; inspect its recorded service log")
            if result[name]["healthy"]:
                break
            time.sleep(min(5, max(0, deadline - time.monotonic())))
        else:
            raise RuntimeError(f"Comparison {name} model did not become healthy before its startup deadline")
    configure(primary)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "status", "stop"])
    args, config = service_config(parser)
    configure(config)
    print(json.dumps({"start": start, "status": status, "stop": stop}[args.action](), indent=2))


if __name__ == "__main__":
    main()
