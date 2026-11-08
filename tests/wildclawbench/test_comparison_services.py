"""Model service coexistence must not grant ownership of unrelated processes."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts.wildclawbench.services import main_qwen


def test_peer_ownership_requires_live_pid_start_time_and_model(tmp_path):
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)", "model-peer"],
                               start_new_session=True)
    try:
        state = {"pid": process.pid, "start_ticks": main_qwen.start_ticks(process.pid),
                 "command": [sys.executable], "served_model": "model-peer"}
        path = tmp_path / "process.json"
        path.write_text(json.dumps(state))
        assert process.pid in main_qwen._peer_processes(path)
        path.write_text(json.dumps({**state, "start_ticks": "wrong"}))
        assert main_qwen._peer_processes(path) == set()
        path.write_text(json.dumps({**state, "served_model": "other-model"}))
        assert main_qwen._peer_processes(path) == set()
    finally:
        process.terminate()
        process.wait(timeout=5)


def test_comparison_keeps_two_model_paths_and_settings_distinct(tmp_path, monkeypatch):
    current, started = {}, []
    config = {"runtime_dir": str(tmp_path), "model_id": "Qwen3.8-27B",
              "main_model_path": "/weights/27b", "model_base_url": "http://127.0.0.1:18181/v1",
              "gpu_memory_utilization": .60,
              "writer_service": {"gpu_memory_utilization": .32, "kv_cache_memory_bytes": 9663676416},
              "trajectory_rewriter": {"model_id": "Qwen3.5-9B", "model_repository": "Qwen/Qwen3.5-9B",
                  "model_revision": "fixed", "model_base_url": "http://127.0.0.1:18185/v1",
                  "context_length": 262144, "enable_thinking": True}}

    def configure(value):
        current.clear()
        current.update(value)

    def start():
        started.append(dict(current))
        return {"running": True}

    monkeypatch.setattr(main_qwen, "configure", configure)
    monkeypatch.setattr(main_qwen, "start", start)
    monkeypatch.setattr(main_qwen, "status", lambda: {"running": True, "healthy": True})
    result = main_qwen.ensure_comparison_services(config)
    assert set(result) == {"main", "rewriter"}
    assert started[0]["main_model_path"] == "/weights/27b"
    assert "models--Qwen--Qwen3.5-9B" in started[1]["main_model_path"]
    assert started[1]["gpu_memory_utilization"] == .32
    assert started[1]["kv_cache_memory_bytes"] == 9663676416
    assert "kv_cache_memory_bytes" not in started[0]
    assert started[1]["runtime_dir"] == str(tmp_path / "rewriter")
    assert current["model_id"] == "Qwen3.8-27B"


def test_writer_service_uses_its_own_explicit_backend_effort(tmp_path, monkeypatch):
    current, started = {}, []
    config = {"runtime_dir": str(tmp_path), "model_id": "Qwen3.8-27B",
              "model_base_url": "http://127.0.0.1:18181/v1", "backend_reasoning_effort": "medium",
              "trajectory_rewriter": {"model_id": "Qwen3.5-9B", "model_repository": "Qwen/Qwen3.5-9B",
                  "model_revision": "fixed", "model_base_url": "http://127.0.0.1:18185/v1",
                  "context_length": 262144, "enable_thinking": True, "reasoning_effort": "xhigh"}}
    def configure(value):
        current.clear()
        current.update(value)
    monkeypatch.setattr(main_qwen, "configure", configure)
    monkeypatch.setattr(main_qwen, "start", lambda: started.append(dict(current)) or {"running": True})
    monkeypatch.setattr(main_qwen, "status", lambda: {"running": True, "healthy": True})
    main_qwen.ensure_comparison_services(config)
    assert started[0]["backend_reasoning_effort"] == "medium"
    assert started[1]["backend_reasoning_effort"] == "xhigh"


@pytest.mark.parametrize("value", [True, False, 0, -1, None, 1.5, "9663676416"])
def test_explicit_kv_bytes_must_be_a_positive_integer_before_selecting_service(value):
    original = main_qwen.SERVICE_SETTINGS
    with pytest.raises(ValueError, match="kv_cache_memory_bytes must be a positive integer"):
        main_qwen.configure({"kv_cache_memory_bytes": value})
    assert main_qwen.SERVICE_SETTINGS is original


@pytest.mark.parametrize("kv_bytes", [None, 9663676416])
def test_service_command_passes_exact_optional_kv_bytes(tmp_path, monkeypatch, kv_bytes):
    for name in ("RUNTIME", "STATE", "GPU", "REVISION", "MODEL", "VLLM", "MODEL_ID", "PORT",
                 "GPU_MEMORY_UTILIZATION", "SERVICE_SETTINGS"):
        monkeypatch.setattr(main_qwen, name, getattr(main_qwen, name))
    model = tmp_path / "weights"
    model.mkdir()
    (model / "model.safetensors.index.json").write_text('{"weight_map":{}}')
    config = {"runtime_dir": str(tmp_path / "runtime"), "model_id": "writer", "model_revision": "fixed",
        "main_model_path": str(model), "model_base_url": "http://127.0.0.1:18185/v1",
        "vllm_executable": str(tmp_path / "vllm"), "gpu_index": 1, "gpu_memory_utilization": .32,
        "context_length": 262144, "max_num_seqs": 1}
    if kv_bytes is not None:
        config["kv_cache_memory_bytes"] = kv_bytes
    main_qwen.configure(config)

    class UnusedPort:
        def __enter__(self):
            return self
        def __exit__(self, *_):
            pass
        def connect_ex(self, _):
            return 1

    monkeypatch.setattr(main_qwen, "owned", lambda _: False)
    monkeypatch.setattr(main_qwen.socket, "socket", lambda: UnusedPort())
    monkeypatch.setattr(main_qwen.subprocess, "check_output",
        lambda args, **_: "GPU-test\n" if "--query-gpu=uuid" in args else "")
    monkeypatch.setattr(main_qwen, "gpu_snapshot", lambda: "mock GPU snapshot")
    monkeypatch.setattr(main_qwen, "start_ticks", lambda _: "test-ticks")
    started = []
    monkeypatch.setattr(main_qwen.subprocess, "Popen",
        lambda command, **_: started.append(command) or SimpleNamespace(pid=999999999))
    result = main_qwen.start()
    command = result["command"]
    assert started == [command]
    assert command[command.index("--gpu-memory-utilization") + 1] == "0.32"
    assert command[command.index("--max-model-len") + 1] == "262144"
    if kv_bytes is None:
        assert "--kv-cache-memory-bytes" not in command
        assert "kv_cache_memory_bytes" not in result["service_identity"]
    else:
        assert command.count("--kv-cache-memory-bytes") == 1
        assert command[command.index("--kv-cache-memory-bytes") + 1] == "9663676416"
        assert result["service_identity"]["kv_cache_memory_bytes"] == kv_bytes


def test_writer_kv_setting_leaves_primary_identity_and_owned_process_unchanged(monkeypatch):
    settings = {"comparison_protocol": "trajectory-rewrite-comparison-v1", "model_id": "main",
        "model_revision": "fixed", "main_model_path": "/weights/27b", "context_length": 262144,
        "gpu_index": 1, "gpu_memory_utilization": .60, "max_num_seqs": 3, "enable_thinking": True,
        "reasoning_effort": "high", "backend_reasoning_effort": "xhigh",
        "writer_service": {"kv_cache_memory_bytes": 9663676416}}
    legacy = {"model_id": "main", "model_revision": "fixed", "main_model_path": "/weights/27b",
        "context_length": 262144, "gpu_index": 1, "gpu_uuid": None, "gpu_memory_utilization": .60,
        "max_num_seqs": 3, "enable_thinking": True, "reasoning_effort": "high",
        "backend_reasoning_effort": "xhigh", "language_model_only": None, "max_num_batched_tokens": None,
        "limit_mm_per_prompt": None, "mm_processor_kwargs": None}
    monkeypatch.setattr(main_qwen, "SERVICE_SETTINGS", settings)
    assert main_qwen._service_identity() == legacy
    original = {"pid": 12345, "service_identity": legacy}
    monkeypatch.setattr(main_qwen, "owned", lambda _: True)
    monkeypatch.setattr(main_qwen, "state_read", lambda: original)
    monkeypatch.setattr(main_qwen.subprocess, "Popen", lambda *_a, **_k: pytest.fail("Primary must remain running"))
    result = main_qwen.start()
    assert result == {**original, "running": True, "reused_existing_process": True}


@pytest.fixture
def batching_restart_case(tmp_path, monkeypatch):
    """A live-process-shaped unit fixture; no process receives a signal."""
    for name in ("RUNTIME", "STATE", "GPU", "REVISION", "MODEL", "VLLM", "MODEL_ID", "PORT",
                 "GPU_MEMORY_UTILIZATION", "SERVICE_SETTINGS", "_EXACT_RESTART_ALLOWED_GPU_PROCESSES"):
        monkeypatch.setattr(main_qwen, name, getattr(main_qwen, name))
    processes = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                  start_new_session=True) for _ in range(4)]
    old_process, writer_process, external_process, replacement_process = processes
    runtime = tmp_path / "main-runtime"
    writer_runtime = tmp_path / "writer-runtime"
    config = {
        "runtime_dir": str(runtime), "model_id": "qwen3.8-27b", "model_revision": "fixed",
        "main_model_path": "/weights/27b", "model_base_url": "http://127.0.0.1:18181/v1",
        "gpu_index": 1, "gpu_memory_utilization": .60, "context_length": 262144,
        "max_num_seqs": 6, "main_max_num_seqs": 6, "kv_cache_memory_bytes": 33120990004,
        "enable_thinking": True, "reasoning_effort": "medium", "backend_reasoning_effort": "medium",
        "comparison_protocol": "trajectory-rewrite-comparison-v1", "model_start_timeout_seconds": 1,
        "writer_service": {"runtime_dir": str(writer_runtime),
                           "model_base_url": "http://127.0.0.1:18185/v1"},
    }
    main_qwen.configure(config)
    new_identity = main_qwen._service_identity()
    old_identity = {**new_identity, "max_num_seqs": None}
    old_identity.pop("kv_cache_memory_bytes")
    old_state = {
        "pid": old_process.pid, "start_ticks": main_qwen.start_ticks(old_process.pid),
        "command": ["vllm", "--max-num-seqs", "3"], "served_model": config["model_id"],
        "gpu_uuid": "1", "service_identity": old_identity,
    }
    peer_state = {"pid": writer_process.pid, "start_ticks": main_qwen.start_ticks(writer_process.pid),
                  "api_base_url": "http://127.0.0.1:18185/v1"}
    main_qwen.write_json(main_qwen.STATE, old_state)
    peer_path = writer_runtime / "main-service/process.json"
    main_qwen.write_json(peer_path, peer_state)
    receipt = main_qwen.RUNTIME / "batching-restart-receipt.json"
    authorization = {
        "schema": "exact-owned-service-restart-v1", "requested_by": "user",
        "old_pid": old_process.pid, "old_start_ticks": old_state["start_ticks"],
        "old_uid": Path(f"/proc/{old_process.pid}").stat().st_uid,
        "writer_pid": writer_process.pid, "writer_start_ticks": peer_state["start_ticks"],
        "writer_uid": Path(f"/proc/{writer_process.pid}").stat().st_uid,
        "gpu_uuid": "GPU-test",
        "external_process": {"pid": external_process.pid,
            "start_ticks": main_qwen.start_ticks(external_process.pid),
            "uid": Path(f"/proc/{external_process.pid}").stat().st_uid},
        "receipt_path": str(receipt),
    }
    case = {"config": config, "authorization": authorization, "events": [], "started": False,
            "free_after": 25000, "external_mib": 4000, "external_present": True, "unknown_pid": None,
            "metrics_status": 200, "health_calls": [],
            "metrics": "vllm:num_requests_running{model_name=\"main\"} 0\n"
                       "vllm:num_requests_waiting{model_name=\"main\"} 0\n",
            "old": old_state, "new_identity": new_identity, "peer_path": peer_path,
            "processes": processes, "receipt": receipt}

    def peer_processes(path):
        path = Path(path)
        if path == main_qwen.STATE:
            return {replacement_process.pid if case["started"] else old_process.pid}
        if path == peer_path:
            return {writer_process.pid}
        return set()

    def check_output(command, **_kwargs):
        if "--query-gpu=uuid,memory.free" in command:
            return f"GPU-test, {case['free_after'] if case['started'] else 25000}\n"
        if "--query-compute-apps=gpu_uuid,pid,used_memory" in command:
            main_pid = replacement_process.pid if case["started"] else old_process.pid
            rows = [(main_pid, 90000), (writer_process.pid, 28000)]
            if case["external_present"]:
                rows.append((external_process.pid, case["external_mib"]))
            if case["unknown_pid"] is not None:
                rows.append((case["unknown_pid"], 1000))
            return "".join(f"GPU-test, {pid}, {memory}\n" for pid, memory in rows)
        raise AssertionError(command)

    def fake_stop():
        state = main_qwen.state_read()
        case["events"].append(("stop", state.get("pid")))
        return {"stopped": True, "pid": state.get("pid"),
                "process_tree": {"identities": {state.get("pid"): state.get("start_ticks")}}}

    def fake_start():
        assert main_qwen.SERVICE_SETTINGS["co_resident_service_states"] == [str(peer_path)]
        case["events"].append(("start", replacement_process.pid))
        case["started"] = True
        target_identity = main_qwen._service_identity()
        command = ["vllm", "--max-num-seqs", "6", "--kv-cache-memory-bytes", "33120990004"]
        if "limit_mm_per_prompt" in main_qwen.SERVICE_SETTINGS:
            command.extend(["--limit-mm-per-prompt",
                            json.dumps(main_qwen.SERVICE_SETTINGS["limit_mm_per_prompt"])])
        state = {**main_qwen.state_read(), "pid": replacement_process.pid,
                 "start_ticks": main_qwen.start_ticks(replacement_process.pid),
                 "command": command, "service_identity": target_identity}
        main_qwen.write_json(main_qwen.STATE, state)
        return state

    def fake_status():
        return {**main_qwen.state_read(), "running": True, "healthy": case["started"]}

    import httpx
    monkeypatch.setattr(main_qwen, "owned", lambda state: state.get("pid") in {old_process.pid,
                                                                              replacement_process.pid})
    monkeypatch.setattr(main_qwen, "_peer_processes", peer_processes)
    monkeypatch.setattr(main_qwen.subprocess, "check_output", check_output)
    monkeypatch.setattr(main_qwen, "stop", fake_stop)
    monkeypatch.setattr(main_qwen, "start", fake_start)
    monkeypatch.setattr(main_qwen, "status", fake_status)
    monkeypatch.setattr(main_qwen.time, "sleep", lambda _seconds: None)
    def get(url, **_kwargs):
        if url.endswith("/metrics"):
            return SimpleNamespace(status_code=case["metrics_status"], text=case["metrics"])
        case["health_calls"].append(url)
        return SimpleNamespace(status_code=200, text="")
    monkeypatch.setattr(httpx, "get", get)
    try:
        yield case
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=5)


def test_exact_batching_restart_preserves_peers_and_writes_receipt(batching_restart_case):
    case = batching_restart_case
    result = main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    assert result["status"] == "completed"
    assert case["events"] == [("stop", case["old"]["pid"]),
                              ("start", case["processes"][3].pid)]
    persisted = json.loads(case["receipt"].read_text())
    assert persisted == result
    assert set(persisted["old_stop"]["process_tree"]["identities"]) == {str(case["old"]["pid"])}
    assert case["processes"][1].poll() is None
    assert case["processes"][2].poll() is None
    assert case["health_calls"] == ["http://127.0.0.1:18185/health"] * 2
    assert main_qwen._EXACT_RESTART_ALLOWED_GPU_PROCESSES == {}


def test_exact_batching_restart_allows_authorized_external_process_to_exit(batching_restart_case):
    case = batching_restart_case
    case["external_present"] = False
    result = main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    assert result["status"] == "completed"
    assert case["events"] == [("stop", case["old"]["pid"]),
                              ("start", case["processes"][3].pid)]


def test_legacy_null_identity_does_not_allow_a_non_three_sequence_source(batching_restart_case):
    case = batching_restart_case
    bad = {**case["old"], "command": ["vllm", "--max-num-seqs", "2"]}
    main_qwen.write_json(main_qwen.STATE, bad)
    with pytest.raises(ValueError, match="source command is not exact"):
        main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    assert case["events"] == []
    assert not case["receipt"].exists()


def _media_capacity_restart(case):
    config = {**case["config"], "limit_mm_per_prompt": {"image": 100, "video": 0}}
    main_qwen.configure(config)
    old_identity = {**main_qwen._service_identity(),
                    "limit_mm_per_prompt": {"image": 10, "video": 0}}
    old = {**case["old"],
           "command": ["vllm", "--max-num-seqs", "6", "--kv-cache-memory-bytes", "33120990004",
                       "--limit-mm-per-prompt", json.dumps({"image": 10, "video": 0})],
           "service_identity": old_identity}
    main_qwen.write_json(main_qwen.STATE, old)
    case["old"] = old
    authorization = {**case["authorization"], "image_capacity": 100}
    return config, authorization


def test_exact_media_capacity_restart_changes_only_image_limit(batching_restart_case):
    case = batching_restart_case
    config, authorization = _media_capacity_restart(case)
    result = main_qwen.restart_owned_for_batching(config, authorization)
    assert result["status"] == "completed"
    assert result["resource_update"] == "image_capacity_10_to_100"
    assert result == json.loads(case["receipt"].read_text())
    assert result["old_identity"]["limit_mm_per_prompt"] == {"image": 10, "video": 0}
    assert result["new_identity"]["limit_mm_per_prompt"] == {"image": 100, "video": 0}


def test_media_capacity_restart_rejects_other_identity_change(batching_restart_case):
    case = batching_restart_case
    config, authorization = _media_capacity_restart(case)
    config["context_length"] = 131072
    with pytest.raises(ValueError, match="undeclared service setting"):
        main_qwen.restart_owned_for_batching(config, authorization)
    assert case["events"] == []
    assert not case["receipt"].exists()


@pytest.mark.parametrize("failure", ["unknown_process", "large_external", "missing_metric", "metrics_http"])
def test_batching_restart_rejects_inexact_preconditions(batching_restart_case, failure):
    case = batching_restart_case
    if failure == "unknown_process":
        case["unknown_pid"] = 999999998
    elif failure == "large_external":
        case["external_mib"] = 5121
    elif failure == "missing_metric":
        case["metrics"] = "vllm:num_requests_running{model_name=\"main\"} 0\n"
    else:
        case["metrics_status"] = 503
    with pytest.raises(RuntimeError):
        main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    assert case["events"] == []
    assert not case["receipt"].exists()


def test_batching_restart_records_start_failure(batching_restart_case, monkeypatch):
    case = batching_restart_case
    monkeypatch.setattr(main_qwen, "start", lambda: (_ for _ in ()).throw(RuntimeError("start failed")))
    with pytest.raises(RuntimeError, match="start failed"):
        main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    receipt = json.loads(case["receipt"].read_text())
    assert receipt["status"] == "failed"
    assert receipt["error"] == "start failed"
    assert case["events"] == [("stop", case["old"]["pid"])]


def test_batching_restart_stops_only_bad_replacement_and_records_failure(batching_restart_case):
    case = batching_restart_case
    case["free_after"] = 19000
    with pytest.raises(RuntimeError, match="20 GiB"):
        main_qwen.restart_owned_for_batching(case["config"], case["authorization"])
    assert case["events"] == [("stop", case["old"]["pid"]),
                              ("start", case["processes"][3].pid),
                              ("stop", case["processes"][3].pid)]
    receipt = json.loads(case["receipt"].read_text())
    assert receipt["status"] == "failed"
    assert receipt["replacement_stop"]["pid"] == case["processes"][3].pid


def test_start_cleans_up_child_if_identity_capture_fails(tmp_path, monkeypatch):
    for name in ("RUNTIME", "STATE", "GPU", "REVISION", "MODEL", "VLLM", "MODEL_ID", "PORT",
                 "GPU_MEMORY_UTILIZATION", "SERVICE_SETTINGS", "_EXACT_RESTART_ALLOWED_GPU_PROCESSES"):
        monkeypatch.setattr(main_qwen, name, getattr(main_qwen, name))
    model = tmp_path / "weights"
    model.mkdir()
    (model / "model.safetensors.index.json").write_text('{"weight_map":{}}')
    main_qwen.configure({"runtime_dir": str(tmp_path / "runtime"), "model_id": "main",
        "model_revision": "fixed", "main_model_path": str(model),
        "model_base_url": "http://127.0.0.1:18181/v1", "vllm_executable": "/fake/vllm",
        "gpu_uuid": "GPU-test", "context_length": 262144, "max_num_seqs": 6})

    class UnusedPort:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def connect_ex(self, _): return 1

    real_popen = subprocess.Popen
    child = []
    monkeypatch.setattr(main_qwen, "owned", lambda _state: False)
    monkeypatch.setattr(main_qwen.socket, "socket", lambda: UnusedPort())
    monkeypatch.setattr(main_qwen.subprocess, "check_output",
        lambda command, **_kwargs: "GPU-test\n" if "--query-gpu=uuid" in command else "")
    monkeypatch.setattr(main_qwen, "gpu_snapshot", lambda: "GPU-test")
    monkeypatch.setattr(main_qwen.subprocess, "Popen", lambda *_args, **_kwargs:
        child.append(real_popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                start_new_session=True)) or child[-1])
    monkeypatch.setattr(main_qwen, "start_ticks", lambda _pid: (_ for _ in ()).throw(OSError("lost")))
    with pytest.raises(OSError, match="lost"):
        main_qwen.start()
    assert len(child) == 1
    assert child[0].poll() is not None
