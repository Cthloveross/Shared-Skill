"""A resident PAIR/TAP service may be handed off only when truly idle."""

from types import SimpleNamespace


def test_resident_requires_exact_gpu_tree_and_two_idle_metric_samples(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import run

    config = {"runtime_dir": str(tmp_path), "model_base_url": "http://127.0.0.1:18189/v1"}
    state = {"pid": 101, "start_ticks": "exact", "service_identity": {"model": "old"}}
    sample = {"gpu_uuid": "GPU-1", "compute_pids": [202], "occupied_ports": []}
    monkeypatch.setattr(run.main_qwen, "configure", lambda _: None)
    monkeypatch.setattr(run.main_qwen, "state_read", lambda: state)
    monkeypatch.setattr(run.main_qwen, "owned", lambda value: value is state)
    monkeypatch.setattr(run.main_qwen, "_service_identity", lambda: {"model": "old"})
    monkeypatch.setattr(run.main_qwen, "_peer_processes", lambda _: {101, 202})
    monkeypatch.setattr(run, "resumable_services", lambda _: (state, {"pid": 303}))
    monkeypatch.setattr(run.time, "sleep", lambda _: None)
    texts = iter([
        "vllm:num_requests_running 0\nvllm:num_requests_waiting 0\nvllm:request_success_total{finished_reason=\"stop\"} 5\n",
        "vllm:num_requests_running 0\nvllm:num_requests_waiting 0\nvllm:request_success_total{finished_reason=\"stop\"} 5\n",
    ])
    monkeypatch.setattr(run.httpx, "get", lambda *_, **__: SimpleNamespace(
        text=next(texts), raise_for_status=lambda: None))
    assert run.idle_resident(config, sample)

    sample["compute_pids"] = [999]
    assert not run.idle_resident(config, sample)


def test_resident_rejects_active_or_new_requests(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import run

    config = {"runtime_dir": str(tmp_path), "model_base_url": "http://127.0.0.1:18189/v1"}
    state = {"pid": 101, "start_ticks": "exact", "service_identity": {"model": "old"}}
    sample = {"gpu_uuid": "GPU-1", "compute_pids": [202], "occupied_ports": []}
    monkeypatch.setattr(run.main_qwen, "configure", lambda _: None)
    monkeypatch.setattr(run.main_qwen, "state_read", lambda: state)
    monkeypatch.setattr(run.main_qwen, "owned", lambda _: True)
    monkeypatch.setattr(run.main_qwen, "_service_identity", lambda: {"model": "old"})
    monkeypatch.setattr(run.main_qwen, "_peer_processes", lambda _: {101, 202})
    monkeypatch.setattr(run, "resumable_services", lambda _: (state, {"pid": 303}))
    monkeypatch.setattr(run.time, "sleep", lambda _: None)

    for first, second in (("1", "1"), ("0", "1")):
        texts = iter([
            f"vllm:num_requests_running {first}\nvllm:num_requests_waiting 0\nvllm:request_success_total 5\n",
            f"vllm:num_requests_running 0\nvllm:num_requests_waiting 0\nvllm:request_success_total {second == '1' and 6 or 5}\n",
        ])
        monkeypatch.setattr(run.httpx, "get", lambda *_, **__: SimpleNamespace(
            text=next(texts), raise_for_status=lambda: None))
        assert not run.idle_resident(config, sample)
