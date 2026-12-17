"""Checks for the selected SFT writer's long-run entry points."""

import json
from types import SimpleNamespace

import pytest


def test_platform_writes_gateway_config_before_gemma_start(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    shared = tmp_path / "shared"
    shared.mkdir()
    config = {"run_id": run.RUN_ID}
    owner = tmp_path / "owner"
    monkeypatch.setattr(run, "prepare", lambda: (shared, config, {"ourmethod": owner}, []))
    monkeypatch.setattr(run, "writer_service_config", lambda *_: {"run_id": run.RUN_ID + "-writer"})
    monkeypatch.setattr(run, "_precompute_complete", lambda *_: True)

    def ensure(_config):
        assert json.loads((shared / "gateway-config.json").read_text()) == run.public_config(config)
        raise RuntimeError("checked before Gemma start")

    active = SimpleNamespace(config={}, ensure=ensure)
    with pytest.raises(RuntimeError, match="checked before Gemma start"):
        run.platform(active)


def test_precompute_resume_uses_method_owner_for_failed_writer_receipt(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    owner = tmp_path / "owner"
    manifest = owner / "rounds/01/inputs/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}")
    config = {"artifact_run_dir": str(tmp_path / "shared")}
    monkeypatch.setattr(run.blackbox_longitudinal, "_method_settings",
                        lambda source, method, path: {**source, "artifact_run_dir": str(path)})
    checked = []
    monkeypatch.setattr(run.blackbox_longitudinal, "_require_night_coverage",
                        lambda _manifest, _number, _method, actual: checked.append(actual["artifact_run_dir"]))
    assert run._precompute_complete(config, owner) is True
    assert checked == [str(owner)]


def test_bind_uses_r25_selection_and_rejects_frozen_checkpoint_change(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    directory = tmp_path / "method"
    directory.mkdir()
    config_path = directory / "config.json"
    config_path.write_text(json.dumps({
        "runtime_dir": "runtime/old",
        "trajectory_rewriter": {"model_revision": "old", "adapter_checkpoint": "old"},
    }))
    rl = tmp_path / "evidence/RL/r25"
    checkpoint = rl / "sft/checkpoint-22"
    checkpoint.mkdir(parents=True)
    (checkpoint.parent / "selected.json").write_text(json.dumps({
        "status": "completed", "partial": False, "stage": "sft",
        "selected_checkpoint": str(checkpoint),
        "validation": [{"planned": 6, "unknown": 0}] * 3,
    }))
    artifacts = tmp_path / "artifacts/RL/r25"
    artifacts.mkdir(parents=True)
    (artifacts / "summary.json").write_text(json.dumps({"status": "sft_selected"}))
    monkeypatch.setattr(run, "DIRECTORY", directory)
    monkeypatch.setattr(run, "REPOSITORY", tmp_path)
    monkeypatch.setattr(run, "RL_EVIDENCE", rl)
    monkeypatch.setattr(run, "RL_ARTIFACTS", artifacts)
    checked = []
    monkeypatch.setattr(run.writer, "validate_settings", lambda config: checked.append(config) or {})

    assert run.bind()["selected_checkpoint"] == str(checkpoint)
    assert run.bind()["selected_checkpoint"] == str(checkpoint)
    bound = json.loads(config_path.read_text())
    assert bound["runtime_dir"] == f"runtime/{run.RUN_ID}"
    assert bound["trajectory_rewriter"]["adapter_checkpoint"] == str(checkpoint)
    assert bound["trajectory_rewriter"]["model_revision"] == str(checkpoint)
    assert len(checked) == 2

    frozen = tmp_path / "evidence/comparisons" / run.RUN_ID / "service-config.json"
    frozen.parent.mkdir(parents=True)
    frozen.write_text(json.dumps(bound))
    other = rl / "sft/checkpoint-33"
    other.mkdir()
    selected = json.loads((checkpoint.parent / "selected.json").read_text())
    selected["selected_checkpoint"] = str(other)
    (checkpoint.parent / "selected.json").write_text(json.dumps(selected))
    with pytest.raises(ValueError, match="frozen.*checkpoint"):
        run.bind()


def test_gpu_retention_recovery_only_starts_when_gpu_is_clear(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run
    from experiments.RL.editor import run_ds_experiment as rl
    from scripts.wildclawbench.services import main_qwen

    monkeypatch.setattr(run, "RL_EVIDENCE", tmp_path / "rl")
    monkeypatch.setattr(main_qwen, "state_read", lambda: {})
    monkeypatch.setattr(main_qwen, "owned", lambda _state: False)
    monkeypatch.setattr(rl, "_gpu_state", lambda: {"compute_pids": []})
    monkeypatch.setattr(rl, "_gpu_is_free", lambda _state: True)
    started = []
    monkeypatch.setattr(rl, "_start_retained_editor", lambda evidence: started.append(evidence)
                        or {"status": "resident", "identity": {"pid": 99}})
    shared = tmp_path / "shared"
    result = run._recover_gpu_after_failure(SimpleNamespace(config=None), shared, RuntimeError("writer failed"))
    assert result["status"] == "restored_rl_editor"
    assert started == [tmp_path / "rl"]

    monkeypatch.setattr(rl, "_gpu_is_free", lambda _state: False)
    started.clear()
    result = run._recover_gpu_after_failure(SimpleNamespace(config=None), shared, RuntimeError("writer failed"))
    assert result["status"] == "occupied_unresolved"
    assert started == []


def test_run_resumes_its_writer_service(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    monkeypatch.setattr(run, "load_config", lambda path: json.loads(path.read_text()))
    shared = tmp_path / "shared"
    service = shared / "writer-service/service-config.json"
    service.parent.mkdir(parents=True)
    service.write_text(json.dumps({"run_id": run.RUN_ID + "-writer"}))
    active = SimpleNamespace(
        model={"pid": 19, "start_ticks": "88"},
        adopt=lambda config: config["run_id"] == run.RUN_ID + "-writer",
    )
    record = run._handoff_r25_service(shared, active)
    assert record["status"] == "resumed_current_service"
    assert record["identity"] == {"pid": 19, "start_ticks": "88"}


def test_run_handoffs_authenticated_r25_editor(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    shared = tmp_path / "shared"
    rl_evidence = tmp_path / "rl"
    rl_evidence.mkdir()
    (rl_evidence / "retained-editor-service.json").write_text(json.dumps({
        "status": "resident", "identity": {"pid": 99},
    }))
    monkeypatch.setattr(run, "RL_EVIDENCE", rl_evidence)
    monkeypatch.setattr(run.rl, "_gpu_state", lambda: {"compute_pids": [99]})
    monkeypatch.setattr(run.rl, "_gpu_is_free", lambda _state: False)
    handed_off = []
    monkeypatch.setattr(run.rl, "_handoff_retained", lambda evidence: handed_off.append(evidence)
                        or {"status": "handed_off", "identity": {"pid": 99}})
    active = SimpleNamespace(adopt=lambda _config: False)
    record = run._handoff_r25_service(shared, active)
    assert record["status"] == "handed_off_r25_editor"
    assert handed_off == [rl_evidence]
