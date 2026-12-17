"""Backend lifecycle checks with no model, NVIDIA, network or child service."""
import copy
import errno
import io
import json
import os
import shutil
import signal
import socket
import subprocess
from pathlib import Path

import pytest

from experiments.RL.common import local_backend as backend


@pytest.fixture
def spec(tmp_path):
    model = tmp_path / "models" / "frozen-revision"
    model.mkdir(parents=True)
    return {"model_path": str(model), "revision": model.name, "model_id": "trial-model",
            "tool_call_parser": "gemma4", "language_model_only": True}


@pytest.fixture
def service(tmp_path, monkeypatch):
    made = []

    class Process:
        pid = 43210
        returncode = None
        signals = []

        def __init__(self, command, **kwargs):
            self.command, self.options = command, kwargs
            self.signals = []
            self.job = Path(command[-1])
            made.append(self)

        def poll(self):
            return self.returncode

        def send_signal(self, value):
            self.signals.append(value)
            self.returncode = 0
            evidence = Path(json.loads(self.job.read_text())["evidence"])
            evidence.write_text(json.dumps({"quiescent": True, "surviving_writers": [],
                "stopped_process_identities": {"43211": "child-start-ticks"}}))

        def wait(self, timeout):
            assert 0 < timeout <= 30
            return self.returncode

    monkeypatch.setattr(backend, "_admit", lambda spec=None: None)
    monkeypatch.setattr(backend, "_identity", lambda pid, command: {
        "pid": pid, "start_ticks": "original-ticks", "uid": 1234, "command": command})
    monkeypatch.setattr(backend, "_owned", lambda _: True)
    monkeypatch.setattr(backend, "_ready", lambda _: True)
    monkeypatch.setattr(backend.subprocess, "Popen", Process)
    return made


def test_exact_gemma_and_llama_commands_keep_resources_isolated(spec):
    command = backend._command(spec)
    assert command[:2] == [backend.VLLM, "serve"]
    for option, value in {"--host": "127.0.0.1", "--port": "18186", "--dtype": "bfloat16",
                          "--max-model-len": "32768", "--max-num-seqs": "1",
                          "--gpu-memory-utilization": "0.20", "--kv-cache-memory-bytes": "5368709120",
                          "--tool-call-parser": "gemma4", "--seed": "42", "--generation-config": "vllm"}.items():
        assert command[command.index(option) + 1] == value
    assert "--enforce-eager" in command and "--enable-auto-tool-choice" in command
    assert "--max-num-batched-tokens" not in command and "--enable-chunked-prefill" not in command
    assert "--language-model-only" in command
    assert json.loads(command[command.index("--default-chat-template-kwargs") + 1]) == {"enable_thinking": False}
    alternate = {**spec, "tool_call_parser": "llama3_json", "language_model_only": False}
    llama = backend._command(alternate)
    assert llama[llama.index("--tool-call-parser") + 1] == "llama3_json"
    assert "--language-model-only" not in llama
    with pytest.raises(ValueError, match="pinned local"):
        backend._command({**spec, "revision": "another-revision"})


@pytest.mark.parametrize("tokens", [1, 2048, 4096, 32768])
def test_explicit_prefill_batch_limit_reaches_frozen_service_command(tmp_path, spec, service, tokens):
    current = {**spec, "max_num_batched_tokens": tokens}
    with backend.running(current, tmp_path / "artifacts", tmp_path / "outputs"):
        frozen = json.loads((tmp_path / "artifacts/service-job.json").read_text())
        command = frozen["command"]
        assert frozen["spec"]["max_num_batched_tokens"] == tokens
        assert command[command.index("--max-num-batched-tokens") + 1] == str(tokens)
        assert "--enable-chunked-prefill" in command


def test_parallel_sequence_limit_reaches_frozen_command(tmp_path, spec, service):
    with backend.running({**spec, "max_num_seqs": 3}, tmp_path / "artifacts", tmp_path / "outputs"):
        frozen = json.loads((tmp_path / "artifacts/service-job.json").read_text())
        assert frozen["spec"]["max_num_seqs"] == 3
        assert frozen["command"][frozen["command"].index("--max-num-seqs") + 1] == "3"


def test_full_round_service_lifetime_reaches_supervisor_job_and_remains_bounded(tmp_path, spec, service):
    with backend.running({**spec, "wall_seconds": 43200}, tmp_path / "artifacts", tmp_path / "outputs"):
        job = json.loads((tmp_path / "artifacts/service-job.json").read_text())
        assert job["wall_seconds"] == job["spec"]["wall_seconds"] == 43200
    assert service[0].signals == [signal.SIGTERM]
    with pytest.raises(ValueError, match="at most 43200"):
        with backend.running({**spec, "wall_seconds": 43201}, tmp_path / "invalid", tmp_path / "unused"):
            pytest.fail("Service exceeded the authorized round budget")
    assert len(service) == 1 and not (tmp_path / "invalid").exists()


@pytest.mark.parametrize("patch,expected", [
    ({"port": 18181, "kv_cache_memory_bytes": 3 * 1024**3, "kv_cache_dtype": "auto",
      "gpu_memory_utilization": 0.4, "min_free_gib": 60,
      "tool_call_parser": "qwen3_xml", "reasoning_parser": "qwen3"},
     {"--port": "18181", "--kv-cache-memory-bytes": str(3 * 1024**3), "--kv-cache-dtype": "auto",
      "--gpu-memory-utilization": "0.4", "--tool-call-parser": "qwen3_xml", "--reasoning-parser": "qwen3"}),
    ({"port": 18186, "kv_cache_memory_bytes": 6 * 1024**3, "kv_cache_dtype": "fp8",
      "gpu_memory_utilization": 0.7, "min_free_gib": 78, "tool_call_parser": "llama3_json"},
     {"--port": "18186", "--kv-cache-memory-bytes": str(6 * 1024**3), "--kv-cache-dtype": "fp8",
      "--gpu-memory-utilization": "0.7", "--tool-call-parser": "llama3_json"}),
])
def test_configured_model_resources_reach_frozen_command_and_yielded_endpoint(
    tmp_path, spec, service, monkeypatch, patch, expected
):
    current = {**spec, **patch}
    admitted = []
    monkeypatch.setattr(backend, "_admit", lambda value: admitted.append(copy.deepcopy(value)))
    with backend.running(current, tmp_path / "artifacts", tmp_path / "outputs") as running:
        assert running["base_url"] == f"http://127.0.0.1:{patch['port']}/v1"
        frozen = json.loads((tmp_path / "artifacts/service-job.json").read_text())
        command = frozen["command"]
        assert frozen["spec"] == current
        assert all(command[command.index(flag) + 1] == value for flag, value in expected.items())
        assert frozen["environment"]["CUDA_VISIBLE_DEVICES"] == "1"
    assert admitted == [current] and service[0].signals == [signal.SIGTERM]


@pytest.mark.parametrize("patch", [
    {"port": 18185}, {"port": True}, {"port": 18181.0},
    {"kv_cache_memory_bytes": 0}, {"kv_cache_memory_bytes": -1}, {"kv_cache_memory_bytes": True},
    {"kv_cache_memory_bytes": 1024.0}, {"kv_cache_dtype": "bfloat16"},
    {"gpu_memory_utilization": 0}, {"gpu_memory_utilization": 1}, {"gpu_memory_utilization": True},
    {"gpu_memory_utilization": "0.2"}, {"gpu_memory_utilization": float("nan")},
    {"min_free_gib": 0}, {"min_free_gib": False}, {"min_free_gib": float("inf")},
    {"reasoning_parser": "qwen3"}, {"reasoning_parser": "gemma4"},
    {"tool_call_parser": "qwen3_xml"}, {"tool_call_parser": "qwen3_xml", "reasoning_parser": "wrong"},
    {"gpu": 0},
    {"max_num_batched_tokens": 0}, {"max_num_batched_tokens": -1}, {"max_num_batched_tokens": 32769},
    {"max_num_batched_tokens": True}, {"max_num_batched_tokens": 2048.0},
    {"max_num_batched_tokens": "2048"}, {"max_num_batched_tokens": None},
    {"max_num_seqs": 0}, {"max_num_seqs": True}, {"max_num_seqs": 1.5},
])
def test_invalid_resource_or_parser_configuration_fails_before_admission(tmp_path, spec, monkeypatch, patch):
    monkeypatch.setattr(backend, "_admit", lambda *a: pytest.fail("Invalid settings cannot probe resources"))
    monkeypatch.setattr(
        backend.subprocess, "Popen", lambda *a, **k: pytest.fail("Invalid settings cannot start a service")
    )
    with pytest.raises(ValueError):
        with backend.running({**spec, **patch}, tmp_path / "invalid", tmp_path / "outputs"):
            pytest.fail("Invalid backend must not become ready")
    assert not (tmp_path / "invalid").exists() and not (tmp_path / "outputs").exists()


def test_context_freezes_command_sources_and_stops_own_descendants(tmp_path, monkeypatch, spec, service):
    monkeypatch.setenv("VLLM_API_KEY", "do-not-write-this-secret")
    artifacts, outputs = tmp_path / "artifacts", tmp_path / "outputs"
    with backend.running(spec, artifacts, outputs) as ready:
        assert ready["base_url"] == "http://127.0.0.1:18186/v1"
        assert ready["pid"] == ready["supervisor_pid"] == service[0].pid
        assert ready["revision"] == spec["revision"]
        assert json.loads((artifacts / "lifecycle.json").read_text())["status"] == "ready"
        command = json.loads((artifacts / "service-job.json").read_text())
        assert command["command"] == backend._command(spec)
        expected_environment = {**backend.ENVIRONMENT, "CUDA_HOME": backend.CUDA_HOME,
                                "PATH": service[0].options["env"]["PATH"]}
        assert command["environment"] == expected_environment
        assert command["environment"]["CUDA_VISIBLE_DEVICES"] == "1"
        assert "do-not-write-this-secret" not in (artifacts / "service-job.json").read_text()
        assert "VLLM_API_KEY" not in service[0].options["env"]
        assert service[0].options["start_new_session"] is True
        assert (artifacts / "source/local_backend.py").read_bytes() == Path(backend.__file__).read_bytes()
        assert (artifacts / "source/agent_supervisor.py").is_file()
    assert service[0].signals == [signal.SIGTERM]
    lifecycle = json.loads((artifacts / "lifecycle.json").read_text())
    assert lifecycle["status"] == "stopped" and lifecycle["shutdown"]["quiescent"] is True
    assert sorted(path.name for path in outputs.iterdir()) == ["service.stderr.log", "service.stdout.log"]


def test_service_environment_finds_existing_build_tools_without_changing_parent(tmp_path, monkeypatch):
    venv, cuda, inherited = tmp_path / "vllm-venv/bin", tmp_path / "cuda/bin", tmp_path / "inherited-bin"
    for directory in (venv, cuda, inherited):
        directory.mkdir(parents=True)
    for executable in (venv / "ninja", cuda / "nvcc", inherited / "python"):
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    monkeypatch.setattr(backend, "VLLM", str(venv / "vllm"))
    monkeypatch.setattr(backend, "CUDA_HOME", str(cuda.parent))
    monkeypatch.setenv("PATH", str(inherited))
    monkeypatch.setenv("VLLM_API_KEY", "secret")
    original = dict(os.environ)
    environment = backend._environment()
    assert environment["PATH"].split(os.pathsep) == [str(venv), str(cuda), str(inherited)]
    assert environment["CUDA_HOME"] == str(cuda.parent)
    assert shutil.which("ninja", path=environment["PATH"]) == str(venv / "ninja")
    assert shutil.which("nvcc", path=environment["PATH"]) == str(cuda / "nvcc")
    assert shutil.which("python", path=environment["PATH"]) == str(inherited / "python")
    assert "VLLM_API_KEY" not in environment and dict(os.environ) == original


def test_caller_error_still_stops_service_and_preserves_failure(tmp_path, spec, service):
    with pytest.raises(ValueError, match="downstream failed"):
        with backend.running(spec, tmp_path / "artifacts", tmp_path / "outputs"):
            raise ValueError("downstream failed")
    lifecycle = json.loads((tmp_path / "artifacts/lifecycle.json").read_text())
    assert service[0].signals == [signal.SIGTERM]
    assert lifecycle["status"] == "failed" and lifecycle["error_type"] == "ValueError"
    assert lifecycle["shutdown"]["quiescent"] is True


def test_startup_deadline_is_bounded_and_cleans_descendants(tmp_path, monkeypatch, spec, service):
    clock = iter(range(0, 2000, 120))
    sleeps = []
    monkeypatch.setattr(backend.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(backend.time, "sleep", sleeps.append)
    monkeypatch.setattr(backend, "_ready", lambda _: False)
    with pytest.raises(RuntimeError, match="480-second"):
        with backend.running(spec, tmp_path / "artifacts", tmp_path / "outputs"):
            pytest.fail("Never yield an unready backend")
    assert all(0 <= delay <= 1 for delay in sleeps)
    assert service[0].signals == [signal.SIGTERM]
    assert json.loads((tmp_path / "artifacts/lifecycle.json").read_text())["shutdown"]["quiescent"] is True


def test_changed_supervisor_identity_is_never_signaled(tmp_path, monkeypatch, spec, service):
    monkeypatch.setattr(backend, "_owned", lambda _: False)
    with pytest.raises(RuntimeError, match="identity changed"):
        with backend.running(spec, tmp_path / "artifacts", tmp_path / "outputs"):
            pass
    assert service[0].signals == []
    assert json.loads((tmp_path / "artifacts/lifecycle.json").read_text())["status"] == "cleanup_failed"


def test_port_and_gpu_admission_never_reclaim_existing_services(monkeypatch):
    calls = []

    class Socket:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def setsockopt(self, level, option, enabled):
            assert (level, option, enabled) == (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

        def bind(self, endpoint):
            calls.append(endpoint)

    monkeypatch.setattr(backend.socket, "socket", Socket)
    monkeypatch.setattr(backend.subprocess, "check_output", lambda command, **_: calls.append(command) or "28672\n")
    backend._admit()
    assert calls[0] == ("127.0.0.1", 18186)
    assert calls[1] == ["nvidia-smi", "--id=1", "--query-gpu=memory.free", "--format=csv,noheader,nounits"]
    monkeypatch.setattr(backend.subprocess, "check_output", lambda *a, **k: "28671\n")
    with pytest.raises(RuntimeError, match="28 GiB"):
        backend._admit()


@pytest.mark.parametrize("port,min_free", [(18181, 60), (18186, 78), (18186, 78.5)])
def test_configured_admission_uses_selected_port_and_free_gpu1_threshold(monkeypatch, port, min_free):
    endpoints, commands = [], []

    class Probe:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def setsockopt(self, *options):
            assert options == (socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        def bind(self, endpoint):
            endpoints.append(endpoint)

    def free(command, **kwargs):
        commands.append(command)
        return str(int(min_free * 1024))

    monkeypatch.setattr(backend.socket, "socket", Probe)
    monkeypatch.setattr(backend.subprocess, "check_output", free)
    backend._admit({"port": port, "min_free_gib": min_free})
    assert endpoints == [("127.0.0.1", port)] and commands[0][1] == "--id=1"
    monkeypatch.setattr(backend.subprocess, "check_output", lambda *a, **k: str(int(min_free * 1024) - 1))
    with pytest.raises(RuntimeError, match="existing services were left untouched"):
        backend._admit({"port": port, "min_free_gib": min_free})
    monkeypatch.setattr(Probe, "bind", lambda *a: (_ for _ in ()).throw(OSError("Address in use")))
    monkeypatch.setattr(
        backend.subprocess, "check_output", lambda *a, **k: pytest.fail("Occupied port must stop first")
    )
    with pytest.raises(OSError, match="Address in use"):
        backend._admit({"port": port, "min_free_gib": min_free})


def test_port_admission_accepts_time_wait_but_rejects_active_listener(monkeypatch):
    monkeypatch.setattr(backend.subprocess, "check_output", lambda *a, **k: "28672\n")
    with socket.socket() as listener, socket.socket() as client:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        endpoint = listener.getsockname()
        monkeypatch.setattr(backend, "PORT", endpoint[1])
        with pytest.raises(OSError) as occupied:
            backend._admit()
        assert occupied.value.errno == errno.EADDRINUSE
        client.settimeout(1)
        client.connect(endpoint)
        accepted, _ = listener.accept()
        with accepted:
            accepted.settimeout(1)
            accepted.shutdown(socket.SHUT_WR)
            assert client.recv(1) == b""
            client.shutdown(socket.SHUT_WR)
            assert accepted.recv(1) == b""
    with socket.socket() as ordinary_probe:
        with pytest.raises(OSError) as stale:
            ordinary_probe.bind(endpoint)
        assert stale.value.errno == errno.EADDRINUSE
    backend._admit()


@pytest.mark.parametrize("port", [18181, 18186])
def test_readiness_requires_exact_model_id_and_snapshot_root(spec, monkeypatch, port):
    spec = {**spec, "port": port}
    calls = []
    model = {"id": spec["model_id"], "root": spec["model_path"]}

    class Response(io.StringIO):
        status = 200

    def request(url, timeout):
        calls.append((url, timeout))
        return Response("{}" if url.endswith("/health") else json.dumps({"data": [model]}))

    monkeypatch.setattr(backend.urllib.request, "urlopen", request)
    assert backend._ready(spec) is True
    assert [url for url, _ in calls] == [f"http://127.0.0.1:{port}/health", f"http://127.0.0.1:{port}/v1/models"]
    assert all(timeout <= 2 for _, timeout in calls)
    model["root"] = "/another/model/revision"
    with pytest.raises(ValueError, match="pinned model root"):
        backend._ready(spec)
    model.update(root=spec["model_path"], id="another-model")
    with pytest.raises(ValueError, match="model ID"):
        backend._ready(spec)


def test_ownership_binds_start_ticks_uid_exact_command_and_group(monkeypatch):
    pid = os.getpid()
    command = [os.fsdecode(value) for value in Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
    identity = backend._identity(pid, command)
    monkeypatch.setattr(backend.os, "getpgid", lambda value: value)
    assert backend._owned(identity) is True
    for name, value in (("start_ticks", "changed"), ("uid", -1), ("command", ["another-command"])):
        assert backend._owned({**copy.deepcopy(identity), name: value}) is False
    monkeypatch.setattr(backend.os, "getpgid", lambda value: value + 1)
    assert backend._owned(identity) is False


def test_unresponsive_supervisor_uses_isolated_authenticated_cleanup(tmp_path, monkeypatch, spec, service):
    process = service
    with backend.running(spec, tmp_path / "artifacts", tmp_path / "outputs"):
        original_wait = process[0].wait
        attempts = []

        def wait(timeout):
            attempts.append(timeout)
            if len(attempts) == 1:
                raise subprocess.TimeoutExpired(process[0].command, timeout)
            return original_wait(timeout)

        def cleanup(command, **kwargs):
            assert command[-2] == "--cleanup" and kwargs["timeout"] <= 30
            assert "-B" in command and kwargs["check"] is True
            return subprocess.CompletedProcess(command, 0)

        monkeypatch.setattr(process[0], "wait", wait)
        monkeypatch.setattr(backend.subprocess, "run", cleanup)
    assert attempts == [30, 5]


@pytest.mark.parametrize("wall", [1800, 43200])
def test_worker_stops_descendants_inside_its_subreaper_on_sigterm(tmp_path, monkeypatch, wall):
    evidence, job = tmp_path / "evidence.json", tmp_path / "job.json"
    job.write_text(json.dumps({"command": ["fake-vllm", "serve"], "wall_seconds": wall,
                               "evidence": str(evidence)}))
    handlers, stopped = {}, []
    monkeypatch.setattr(backend.signal, "signal", lambda signum, handler: handlers.update({signum: handler}))

    def supervise(command, timeout, destination):
        assert command == ["fake-vllm", "serve"] and timeout == wall and destination == evidence
        handlers[signal.SIGTERM](signal.SIGTERM, None)

    def stop_children(owner):
        stopped.append(owner)
        return {"quiescent": True, "surviving_writers": []}

    monkeypatch.setattr(backend.supervisor, "supervise", supervise)
    monkeypatch.setattr(backend.supervisor, "stop_children", stop_children)
    with pytest.raises(SystemExit) as result:
        backend._worker(job)
    assert result.value.code == 0 and stopped == [os.getpid()]
    assert handlers[signal.SIGTERM] == signal.SIG_IGN
    assert json.loads(evidence.read_text())["quiescent"] is True


def test_fallback_worker_refuses_foreign_identity_before_cleanup(tmp_path, monkeypatch):
    job = tmp_path / "job.json"
    job.write_text(json.dumps({"evidence": str(tmp_path / "evidence.json")}))
    job.with_name("identity.json").write_text(json.dumps({"pid": 1234}))
    monkeypatch.setattr(backend, "_owned", lambda _: False)
    monkeypatch.setattr(backend.supervisor, "stop_children", lambda *_: pytest.fail("Do not inspect a foreign tree"))
    monkeypatch.setattr(backend.os, "kill", lambda *_: pytest.fail("Do not signal a foreign process"))
    with pytest.raises(RuntimeError, match="foreign"):
        backend._worker(job, cleanup=True)
