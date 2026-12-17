"""Serial, experiment-owned Gemma/Qwen services for the surrogate search loop."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from urllib.parse import urlparse

import httpx

from experiments.baseline.blackbox.regrade import REFERENCE
from experiments.comparisons.blackbox.launch import event, same_process, wait_ready
from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway
from scripts.wildclawbench.blackbox_config import write_service_config
from scripts.wildclawbench.protocol import canonical_hash, load_config, public_config, write_json
from scripts.wildclawbench.services import main_qwen


def resumable_services(config: dict) -> tuple[dict, dict] | None:
    """Identify this run's live model and router after its controller exits."""
    directory = Path(config["config_path"]).parent
    marker = directory / "gateway-process.json"
    if not marker.is_file():
        return None
    main_qwen.configure(config)
    model = main_qwen.state_read()
    if not main_qwen.owned(model):
        return None
    if model.get("service_identity") != main_qwen._service_identity():
        raise RuntimeError("Resident model differs from this run's service configuration")
    if not main_qwen.status().get("healthy"):
        raise RuntimeError("This run's resident model is not healthy")
    from scripts.wildclawbench.services.router_control import owned as router_owned
    router = json.loads(marker.read_text())
    if not router_owned(router):
        raise RuntimeError("This run's resident router identity changed")
    argv = (Path(f"/proc/{router['pid']}") / "cmdline").read_bytes().split(b"\0")
    port = config.get("router_port", urlparse(config["local_api_base_url"]).port or 80)
    if (str(directory / "gateway-config.json").encode() not in argv
            or str(port).encode() not in argv):
        raise RuntimeError("Resident router was not started for this run")
    health = config["local_api_base_url"].removesuffix("/v1") + "/healthz"
    response = httpx.get(health, timeout=3, trust_env=False)
    response.raise_for_status()
    status = response.json()
    if status.get("protocol_hash") != config["protocol_hash"] or status.get("ready") is not True:
        raise RuntimeError("Resident router differs from this run's protocol")
    return model, router


def build_surrogate_config(base: dict, shared: Path) -> dict:
    """Keep the task contract, replacing the complete inference/serving profile."""
    reference = json.loads((REFERENCE / "service-config.json").read_bytes())
    config = copy.deepcopy(public_config(base))
    model_fields = (
        "model_id", "model_repository", "model_revision", "main_model_path", "vllm_executable",
        "model_base_url", "agent_tokenizer_url", "local_api_base_url", "llm_base_url", "llm_model",
        "local_judge_base_url", "judge_base_url", "judge_model_id", "local_judge_profile",
        "local_judge_enable_thinking", "local_judge_max_tokens", "local_judge_temperature",
        "external_judge", "router_port", "context_length", "model_context_window",
        "tool_call_parser", "reasoning_parser", "enable_thinking", "reasoning_effort",
        "backend_reasoning_effort", "default_chat_template_kwargs", "temperature", "top_p", "top_k",
        "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "llm_max_tokens",
        "gpu_memory_utilization", "max_num_seqs", "kv_cache_memory_bytes", "max_num_batched_tokens",
        "language_model_only", "limit_mm_per_prompt", "mm_processor_kwargs", "co_resident_service_states",
    )
    for key in model_fields:
        config.pop(key, None)
        if key in reference:
            config[key] = copy.deepcopy(reference[key])
    # The verified Qwen reference relied on main_qwen's defaults. Materialize
    # them so Gemma's explicit parser and null effort cannot survive this switch.
    config.update(
        main_model_path=str(Path.home() / ".cache/huggingface/hub/models--Qwen--Qwen3.8-27B/snapshots"
                            / config["model_revision"]),
        reasoning_parser="qwen3", backend_reasoning_effort=config["reasoning_effort"],
        default_chat_template_kwargs={"enable_thinking": config["enable_thinking"],
                                      "reasoning_effort": config["reasoning_effort"]},
    )
    directory = shared / "surrogate-service"
    config.update(
        run_id=shared.name + "-surrogate",
        runtime_dir=str(Path(base["runtime_dir"]) / "surrogate"),
        artifact_run_dir=str(directory), output_run_dir=str(directory / "logs"),
        gateway_log_dir=str(shared / "logs/surrogate-api-evidence"),
    )
    config.pop("config_path", None)
    config.pop("protocol_hash", None)
    config["protocol_hash"] = canonical_hash(config)
    path = write_service_config(config, directory)
    write_json(directory / "gateway-config.json", config)
    return load_config(path)


class ActiveServices:
    """Keep the owned model/router after exit; close only for a model handoff."""

    def __init__(self):
        self.config = None
        self.model = None
        self.router = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def adopt(self, config: dict) -> bool:
        """Adopt a resident model and router after their prior controller exits."""
        if any(value is not None for value in (self.config, self.model, self.router)):
            raise RuntimeError("Service manager already owns a model")
        resident = resumable_services(config)
        if resident is None:
            return False
        self.config = copy.deepcopy(config)
        self.model, self.router = resident
        return True

    def ensure(self, config: dict) -> None:
        if self.config == config:
            return
        self.close()
        if self.adopt(config):
            event("active_services_resumed", model=config["model_id"], runtime=config.get("runtime_dir"))
            return
        main_qwen.configure(config)
        model = main_qwen.start()
        if model.get("reused_existing_process"):
            raise RuntimeError("A model service already has another owner")
        self.config = copy.deepcopy(config)
        self.model = model
        wait_ready(lambda: main_qwen.status().get("healthy", False), model,
                   config.get("model_start_timeout_seconds", 600), config["model_id"])
        directory = Path(config["config_path"]).parent
        self.router = start_gateway(config, directory)
        if self.router is None:
            raise RuntimeError("The request router already has another owner")
        event("active_services", model=config["model_id"], runtime=config.get("runtime_dir"))

    def close(self) -> None:
        if self.config is None:
            return
        try:
            stop_gateway(self.router)
            self.router = None
        finally:
            # configure() changes module globals. Restore the old selection
            # before checking identity or stopping; never stop the new model.
            main_qwen.configure(self.config)
            if not same_process(main_qwen.state_read(), self.model):
                raise RuntimeError("Owned model identity changed before service shutdown")
            stopped = main_qwen.stop()
            if not stopped.get("stopped") or not stopped.get("gpu_released"):
                raise RuntimeError(f"Owned model did not release GPU before service switch: {stopped}")
            event("service_stopped", model=self.config["model_id"], result=stopped)
            self.config = self.model = None
