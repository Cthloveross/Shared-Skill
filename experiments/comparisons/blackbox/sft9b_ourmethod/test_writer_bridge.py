"""The selected SFT adapter must be the model served to the existing JSON writer."""

import json
from pathlib import Path

from scripts.injection import trajectory_writer as native

ROOT = Path(__file__).resolve().parents[4]


def test_selected_sft_writer_preserves_native_prompt_and_service_identity(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.sft9b_ourmethod import writer, writer_service

    base = tmp_path / native.REVISION
    base.mkdir()
    adapter = tmp_path / "sft" / "checkpoint-36"
    adapter.mkdir(parents=True)
    (adapter / "adapter_config.json").write_text(json.dumps({
        "base_model_name_or_path": str(base), "peft_type": "LORA", "r": 16,
        "task_type": "CAUSAL_LM",
    }))
    (adapter / "adapter_model.safetensors").write_bytes(b"adapter")
    (adapter.parent / "selected.json").write_text(json.dumps({
        "status": "completed", "selected_checkpoint": str(adapter),
    }))
    config = json.loads((ROOT / "experiments/comparisons/blackbox/ds_gemma_fixed_ourmethod/config.json").read_text())
    config["runtime_dir"] = str(tmp_path / "runtime")
    config["trajectory_rewriter"] = {
        "provider": "sft_lora", "model_id": "Qwen3.5-9B-Editor", "model_revision": str(adapter),
        "model_repository": "Qwen/Qwen3.5-9B", "adapter_checkpoint": str(adapter),
        "model_base_url": "http://127.0.0.1:18185/v1",
        "tokenizer_url": "http://127.0.0.1:18185/tokenize",
        "prompt_version": "grounded-local-edit-v12", "rewrite_mode": "complete-trajectory-json-v1",
        "response_mode": "complete-trajectory-json-v1", "quality_policy": "operation-present-v1",
        "thinking_control": "template-enable-thinking-v1", "enable_thinking": False,
        "temperature": 0, "context_length": 262144, "max_tokens": 65536,
    }
    config["writer_service"] = {"gpu_memory_utilization": 0.4}
    monkeypatch.setattr(native, "validate_settings", writer.validate_settings)
    spec = native.validate_settings(config)
    assert spec["model_id"] == "Qwen3.5-9B-Editor"
    assert spec["model_revision"] == str(adapter)
    assert spec["temperature"] == 0
    assert native._Client.chat_template_kwargs(type("Client", (), {"spec": spec})()) == {"enable_thinking": False}
    prompt = ROOT / "experiments/ourmethod/prompts/trajectory-rewirte-fixed.txt"
    assert native._rewrite_system(spec) == prompt.read_text()
    service = writer_service.build_writer_service_config(config, tmp_path / "shared")
    assert service["model_id"] == native.MODEL
    assert service["model_revision"] == native.REVISION
    assert service["main_model_path"] == str(base)
    assert service["lora_modules"] == {"Qwen3.5-9B-Editor": str(adapter)}
    assert service["default_chat_template_kwargs"] == {"enable_thinking": False}
    assert service["temperature"] == 0
    assert service["llm_model"] == native.MODEL

    config["trajectory_rewriter"]["temperature"] = 0.6
    recovered = writer.validate_settings(config)
    assert recovered["temperature"] == 0.6
    recovery_service = writer_service.build_writer_service_config(config, tmp_path / "recovery")
    assert recovery_service["temperature"] == 0.6
