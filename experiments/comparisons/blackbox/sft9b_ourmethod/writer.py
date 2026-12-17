"""Bind the selected 9B SFT LoRA to the existing complete-trajectory writer."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from scripts.injection import trajectory_writer as native

PROVIDER = "sft_lora"
MODEL_ALIAS = "Qwen3.5-9B-Editor"
BASE_REPOSITORY = "Qwen/Qwen3.5-9B"
_NATIVE_VALIDATE = native.validate_settings


def _selected_adapter(spec: dict) -> tuple[Path, Path]:
    raw = spec.get("adapter_checkpoint")
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        raise native.WriterIntegrityError("SFT writer requires an absolute selected adapter checkpoint")
    adapter = Path(raw).resolve()
    if str(adapter) != raw or spec.get("model_revision") != raw:
        raise native.WriterIntegrityError("SFT writer revision must identify the selected adapter")
    selected_path = adapter.parent / "selected.json"
    try:
        selected = json.loads(selected_path.read_text())
        adapter_config = json.loads((adapter / "adapter_config.json").read_text())
        if not (adapter / "adapter_model.safetensors").is_file():
            raise FileNotFoundError(adapter / "adapter_model.safetensors")
    except (OSError, ValueError, TypeError) as error:
        raise native.WriterIntegrityError("Selected SFT adapter evidence is missing or invalid") from error
    if selected.get("status") != "completed" or Path(selected.get("selected_checkpoint", "")).resolve() != adapter:
        raise native.WriterIntegrityError("SFT writer adapter differs from selected checkpoint")
    base_raw = adapter_config.get("base_model_name_or_path")
    if (adapter_config.get("peft_type") != "LORA" or adapter_config.get("task_type") != "CAUSAL_LM"
            or adapter_config.get("r") != 16 or not isinstance(base_raw, str)):
        raise native.WriterIntegrityError("SFT writer requires the selected rank-16 causal LM LoRA")
    base = Path(base_raw).resolve()
    if not base.is_dir() or base.name != native.REVISION:
        raise native.WriterIntegrityError("SFT writer adapter does not target the pinned 9B base revision")
    return adapter, base


def validate_settings(config: dict) -> dict:
    """Apply native v12 checks, then attach the separate adapter identity."""
    spec = config.get("trajectory_rewriter")
    if not isinstance(spec, dict) or spec.get("provider") != PROVIDER:
        return _NATIVE_VALIDATE(config)
    if spec.get("model_id") != MODEL_ALIAS or spec.get("model_repository") != BASE_REPOSITORY:
        raise native.WriterIntegrityError("SFT writer requires its dedicated model alias and base repository")
    if spec.get("enable_thinking") is not False:
        raise native.WriterIntegrityError("SFT writer requires the approved non-thinking chat template")
    if (type(spec.get("temperature")) not in (int, float)
            or not 0 <= spec["temperature"] <= 1):
        raise native.WriterIntegrityError("SFT writer temperature must be between 0 and 1")
    adapter, _ = _selected_adapter(spec)
    base_spec = copy.deepcopy(spec)
    base_spec.pop("provider")
    base_spec.pop("adapter_checkpoint")
    # Native v12 validation fixes base 9B thinking and temperature. The SFT
    # bridge retains its prompt and other checks, then restores this adapter's
    # approved non-thinking template and configured decoding temperature.
    base_spec.update(model_id=native.MODEL, model_revision=native.REVISION,
                     enable_thinking=True, temperature=1)
    validated = _NATIVE_VALIDATE({**config, "trajectory_rewriter": base_spec})
    validated.update(provider=PROVIDER, model_id=MODEL_ALIAS, model_revision=str(adapter),
                     adapter_checkpoint=str(adapter), enable_thinking=False,
                     temperature=spec["temperature"])
    return validated


def install() -> None:
    """Use this bridge only in the dedicated SFT long-run process."""
    if native.validate_settings is validate_settings:
        return
    if native.validate_settings is not _NATIVE_VALIDATE:
        raise native.WriterIntegrityError("Another trajectory writer adapter is already installed")
    native.validate_settings = validate_settings
