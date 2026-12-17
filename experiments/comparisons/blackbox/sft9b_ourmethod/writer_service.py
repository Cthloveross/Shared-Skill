"""Start the pinned SFT adapter as a separate writer service before Gemma."""

from __future__ import annotations

import copy
from pathlib import Path

from scripts.injection import trajectory_writer as native
from scripts.wildclawbench.blackbox_config import write_service_config
from scripts.wildclawbench.protocol import canonical_hash, load_config, public_config, write_json

from . import writer


def build_writer_service_config(config: dict, shared: Path) -> dict:
    """Construct the Qwen base plus one selected LoRA, without starting it."""
    spec = writer.validate_settings(config)
    if spec.get("provider") != writer.PROVIDER:
        raise native.WriterIntegrityError("SFT writer service requires its selected adapter")
    adapter, base = writer._selected_adapter(spec)
    options = config.get("writer_service")
    if not isinstance(options, dict) or set(options) - {
        "gpu_memory_utilization", "kv_cache_memory_bytes", "model_start_timeout_seconds"
    }:
        raise ValueError("Unknown SFT writer service settings")
    utilization = options.get("gpu_memory_utilization")
    if type(utilization) not in (int, float) or not 0 < utilization <= 1:
        raise ValueError("SFT writer service requires an explicit GPU memory fraction")
    service = copy.deepcopy(public_config(config))
    directory = Path(shared).resolve() / "writer-service"
    service.update(
        model_id=native.MODEL,
        model_repository=writer.BASE_REPOSITORY,
        model_revision=native.REVISION,
        main_model_path=str(base),
        model_base_url=spec["model_base_url"],
        agent_tokenizer_url=spec["tokenizer_url"],
        llm_base_url=config["local_api_base_url"],
        llm_model=native.MODEL,
        local_judge_base_url=spec["model_base_url"],
        judge_base_url=spec["model_base_url"],
        judge_model_id=native.MODEL,
        context_length=spec["context_length"],
        model_context_window=spec["context_length"],
        max_tokens=spec["max_tokens"],
        llm_max_tokens=spec["max_tokens"],
        max_num_seqs=1,
        gpu_memory_utilization=utilization,
        language_model_only=True,
        tool_call_parser="qwen3_xml",
        reasoning_parser="qwen3",
        default_chat_template_kwargs={"enable_thinking": spec["enable_thinking"]},
        enable_thinking=spec["enable_thinking"],
        temperature=spec["temperature"],
        lora_modules={spec["model_id"]: str(adapter)},
        runtime_dir=str(Path(config["runtime_dir"]).resolve() / "writer-service"),
        run_id=config.get("run_id", "blackbox-social-sft-writer") + "-writer",
        artifact_run_dir=str(directory),
        output_run_dir=str(directory / "logs"),
        gateway_log_dir=str(directory / "logs/api-evidence"),
    )
    service.pop("co_resident_service_states", None)
    service.pop("config_path", None)
    service.pop("protocol_hash", None)
    service.pop("kv_cache_memory_bytes", None)
    if "kv_cache_memory_bytes" in options:
        service["kv_cache_memory_bytes"] = options["kv_cache_memory_bytes"]
    if "model_start_timeout_seconds" in options:
        service["model_start_timeout_seconds"] = options["model_start_timeout_seconds"]
    service["protocol_hash"] = canonical_hash(service)
    return service


def writer_service_config(config: dict, shared: Path) -> dict:
    """Freeze and load the service config for ``ActiveServices.ensure``."""
    directory = Path(shared).resolve() / "writer-service"
    service = build_writer_service_config(config, shared)
    path = write_service_config(service, directory)
    write_json(directory / "gateway-config.json", service)
    return load_config(path)
