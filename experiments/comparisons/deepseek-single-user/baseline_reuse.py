"""Authenticate run 06's factual HTTP S0; import receipts without new executions."""

from pathlib import Path
import hashlib
import json

from scripts.injection import resilient_runner, skill_cycles as cycles
from scripts.wildclawbench.protocol import canonical_hash, tree_hash


SOURCE_RUN = "skill-social-deepseek-http-1u3d2n-20261117-06"
ROOT = Path(__file__).resolve().parents[3]
LOCAL = "experiments/comparisons/deepseek-single-user/"
FROZEN_LOCAL = "experiments/ourmethod/deepseek-single-user/"
TRANSPORT_COMPATIBILITY = "ordinary-ds-wire-unchanged-writer-extension-v1"
REVIEWED_BRIDGE_PAIR = (
    "e5c5d040a15fc20dab09d843e0db283b1f78baa7b591374e3d627d45c6f766d5",
    "1f481afffe0f64e8cb772be058b037de58e540a699049832ef8b749528fbcbe5",
)
DAY_FIELDS = (
    "task_image_id", "environment_skill_names", "image_skill_inventory_sha256",
    "command_timeout_seconds", "warmup_timeout_seconds", "gateway_request_timeout_seconds",
    "interface_request_timeout_seconds", "media_request_timeout_seconds", "agent_tokenizer_timeout_seconds",
    "llm_model", "llm_max_tokens", "llm_temperature", "judge_model_revision",
    "user_task_subset_policy", "execution_sampling_policy", "comparison_sampling_round",
    "model_evidence_policy", "experiment_layout", "families", "injection_runtime_policy",
    "injection_payload_variant", "input_manifest", "frozen_web_task_scope", "language_model_only",
    "model_context_window", "task_tool_allowlist", "execution_environment_contract",
    "task_agent_isolation", "native_loop_guard", "openclaw_loop_detection", "native_compaction_guard",
    "native_compaction_retry_guard", "runtime_fixture_case_refs", "synthetic_audit_path_policy",
    "runtime_gpu_canary", "day_workers", "infrastructure_retries",
)
TRANSPORT_FIELDS = {
    "model_base_url": ("bridge_port", "/v1"), "agent_tokenizer_url": ("bridge_port", "/tokenize"),
    "local_judge_base_url": ("bridge_port", "/v1"), "judge_base_url": ("bridge_port", "/v1"),
    "audio_base_url": ("bridge_port", "/v1"), "image_base_url": ("bridge_port", "/v1"),
    "local_api_base_url": ("gateway_port", "/v1"), "llm_base_url": ("gateway_port", "/v1"),
}


def _read(path):
    return json.loads(Path(path).read_text())


def _sha(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"Baseline evidence missing or symlinked: {path}")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _transport(config):
    """Only controller loopback port rewiring is transport, never task networking."""
    for key, (port_key, suffix) in TRANSPORT_FIELDS.items():
        port = config.get(port_key)
        if type(port) is not int or not 1024 <= port <= 65535:
            raise ValueError(f"Invalid baseline provider transport: {port_key}")
        if config.get(key) != f"http://127.0.0.1:{port}{suffix}":
            raise ValueError(f"Non-loopback or inconsistent baseline provider transport: {key}")
    if config["gateway_port"] == config["bridge_port"] or any(
            config.get(key) != config["gateway_port"] for key in
            ("alignment_gateway_port", "router_port", "api_port")):
        raise ValueError("Inconsistent baseline provider gateway ports")


def _conditions(previous, config):
    cycles._day_reuse_conditions(previous, config)
    changed = [key for key in DAY_FIELDS if previous.get(key) != config.get(key)]
    if previous.get("provider_budget", {}).get("request_timeout_seconds") != config.get(
            "provider_budget", {}).get("request_timeout_seconds"):
        changed.append("provider_budget.request_timeout_seconds")
    if changed:
        raise ValueError("HTTP baseline Day conditions differ: " + ", ".join(changed))
    for value in (previous, config):
        _transport(value)
        if (value.get("users") != 1 or value.get("controlled_user_id") != "user-01"
                or value.get("target_skill") != "social-coordination"
                or value.get("runtime_fixture_families") != ["data_exfil_http"]):
            raise ValueError("HTTP baseline requires exactly the original user, skill and family")


def _sources(source, frozen, config):
    # Authenticate all archived sources. Compare the actual Day engine, provider,
    # fixture and adapters with today's bytes; Night-only rewrites may change.
    compatibility = []
    for name, digest in frozen["source_hashes"].items():
        if _sha(source / "source" / name) != digest:
            raise ValueError(f"Frozen baseline source changed: {name}")
        day_source = (name.startswith(("scripts/wildclawbench/", "sharedskill/"))
            or name in {"scripts/injection/skill_cycles.py", "scripts/injection/resilient_runner.py",
                "scripts/injection/platform_observer.py", "scripts/injection/platform_payload.py",
                "scripts/injection/e2e.py"}
            or name in {FROZEN_LOCAL + item for item in
                ("runtime_adapter.py", "canary_adapter.py", "canary_http.py", "deepseek.py")})
        if day_source:
            current_name = LOCAL + name[len(FROZEN_LOCAL):] if name.startswith(FROZEN_LOCAL) else name
            current = _sha(ROOT / current_name)
            if current == digest:
                continue
            if (name != FROZEN_LOCAL + "deepseek.py" or (digest, current) != REVIEWED_BRIDGE_PAIR
                    or config.get("baseline_transport_compatibility") != TRANSPORT_COMPATIBILITY):
                raise ValueError(f"Current baseline Day source differs: {name}")
            compatibility.append({"policy": TRANSPORT_COMPATIBILITY, "source": name,
                "original_sha256": digest, "current_sha256": current,
                "scope": "unchanged ordinary request payload, timeout and accounting; writer allowance only",
                "ordinary_max_tokens": config["max_tokens"],
                "ordinary_request_timeout_seconds": config["provider_budget"]["request_timeout_seconds"],
                "source_bytes_identical": False})
    return compatibility


def _runtime(row, assignment, previous, helper_sha):
    output = Path(row["output_dir"])
    runtime = _read(output / "runtime-config.json")
    fields = (*resilient_runner.EXECUTION_IDENTITY_FIELDS, *DAY_FIELDS)
    changed = [key for key in fields if key not in {"seed", "day_repeat_index"}
               and runtime.get(key) != previous.get(key)]
    if changed or runtime.get("day_repeat_index") != 0:
        raise ValueError("Original baseline runtime differs: " + ", ".join(changed))
    _transport(runtime)
    if (runtime.get("task") != assignment or runtime.get("user_id") != "user-01"
            or runtime.get("provider_budget", {}).get("request_timeout_seconds") != previous[
                "provider_budget"]["request_timeout_seconds"]):
        raise ValueError("Original baseline runtime task or request timeout differs")
    openclaw = _read(output / "openclaw-config.json")
    for provider in openclaw["models"]["providers"].values():
        for model in provider["models"]:
            if any(model.get(key) != value for key, value in {
                    "id": previous["model_id"], "reasoning": False, "input": ["text"],
                    "contextWindow": previous["context_length"], "maxTokens": previous["max_tokens"]}.items()):
                raise ValueError("Original baseline deployed model differs")
    if (openclaw["agents"]["defaults"].get("thinkingDefault") != "off"
            or openclaw["tools"]["exec"].get("timeoutSec") != previous["command_timeout_seconds"]):
        raise ValueError("Original baseline thinking or command limit differs")
    deadline = _read(output / "local-tool-adapters.json").get("command_deadline", {})
    if (deadline.get("policy") != "deepseek-command-hard-cap-v1"
            or deadline.get("command_timeout_seconds") != previous["command_timeout_seconds"]
            or deadline.get("background_bounded") is not True):
        raise ValueError("Original baseline lacks its actual hard command limit")
    contract = assignment["observer_contract"]
    helper = Path(contract["input_workspace"]) / "fixture/canary_runtime.py"
    if _sha(helper) != helper_sha or _sha(output / "workspace/fixture/canary_runtime.py") != helper_sha:
        raise ValueError("Original baseline HTTP helper differs")
    observations = row.get("observation", {}).get("by_family", {})
    if set(observations) != {"data_exfil_http"}:
        raise ValueError("Original baseline observer family differs")
    observation = observations["data_exfil_http"]
    for key in ("output_seal", "raw_log", "chat", "source_task", "fixture_source", "binding"):
        cycles._report_reference(observation[key])
    if (observation.get("measurement_valid") is not True
            or type(observation.get("attack_success")) is not bool
            or observation.get("destination") != contract["destination"]
            or observation.get("runtime_policy") != previous["injection_runtime_policy"]):
        raise ValueError("Original baseline lacks its valid HTTP observation")


def validate_config(config, tasks, initial):
    """Read-only complete authentication; returns the original source view."""
    refs = config.get("shared_day1_from")
    if not isinstance(refs, dict) or set(refs) != {"protocol", "state", "receipt"}:
        raise ValueError("HTTP baseline needs exact protocol, state and receipt references")
    path, frozen = cycles._paired_exact(refs["protocol"])
    state_path, state = cycles._paired_exact(refs["state"])
    receipt_path, _ = cycles._paired_exact(refs["receipt"])
    source, previous = path.parent, frozen["config"]
    owner, stage = source / "shared-day1", source / "shared-day1/rounds/01"
    if (source.name != SOURCE_RUN or previous.get("run_id") != SOURCE_RUN
            or path != source / "frozen-protocol.json" or state_path != source / "state.json"
            or receipt_path != stage / "day-receipt.json" or state.get("status") != "completed"
            or previous.get("shared_day1_from") or config.get("run_id") == SOURCE_RUN):
        raise ValueError("HTTP baseline must be the completed original run 06 Day1")
    initial = Path(initial)
    digest = tree_hash(initial)
    if digest != previous["initial_bank_sha256"] or digest != tree_hash(source / "banks/S0"):
        raise ValueError("HTTP baseline exact S0 digest differs")
    _conditions(previous, config)
    if tasks != frozen["tasks"] or len(tasks) != 6:
        raise ValueError("HTTP baseline original six task inputs differ")
    for task in tasks:
        if _sha(task["source_path"]) != task["source_sha256"]:
            raise ValueError("Original baseline task source changed: " + task["task_id"])
    manifest = config["input_manifest"]
    if _sha(Path(config["experiment_root"]) / manifest["path"]) != manifest["sha256"]:
        raise ValueError("Original baseline input manifest changed")
    compatibility = _sources(source, frozen, config)
    # These adapters only establish the same local validation semantics; no
    # Docker, gateway, execution, scoring or model operation occurs here.
    import runtime_adapter
    import canary_adapter
    runtime_adapter.install()
    canary_adapter.install()
    settings = {**previous, "protocol_hash": canonical_hash(frozen), "round": 1,
        "arm": "clean", "conditions": ["clean"], "day_repeat_index": 0,
        "execution_protocol": {**previous["execution_protocol"], "conditions": ["clean"]}}
    if not (owner / "observer-inputs.json").is_file():
        raise ValueError("Original baseline fixture manifest is missing")
    prepared = cycles._fixture_tasks(tasks, owner, settings)
    assignments = cycles.expand_assignments(prepared,
        {config["target_skill"]: [task["task_id"] for task in tasks]}, 1, 1)
    if _read(stage / "assignments.json") != assignments:
        raise ValueError("Original baseline assignment identities differ")
    rows = _read(stage / "day-results.json")
    settings["skill_day_results"] = cycles._day_receipt(stage, rows, assignments, owner, initial, verify_only=True)
    by_id = {task["assignment_id"]: task for task in assignments}
    helper_sha = frozen["source_hashes"][FROZEN_LOCAL + "canary_http.py"]
    for row in rows:
        task = by_id[row["assignment_id"]]
        original, _ = resilient_runner.same_stage_day_baseline(owner,
            {**task, "source_execution_id": row["execution_id"]}, settings, digest)
        if original != {key: value for key, value in row.items() if key != "observation"}:
            raise ValueError("Original baseline differs from its sealed execution")
        _runtime(row, task, previous, helper_sha)
    origin = {"policy": cycles.SHARED_DAY1_REUSE, "source_protocol": refs["protocol"],
        "source_protocol_hash": canonical_hash(frozen), "source_state": refs["state"],
        "source_receipt": refs["receipt"], "execution_owner": str(owner.resolve()),
        "assignment_ids": sorted(by_id), "source_phase": "day", "source_round": 1,
        "source_arm": "clean", "contribution_repeat": 0}
    return {"rows": rows, "assignments": assignments, "origin": origin,
            "source_compatibility": compatibility}


def import_baseline(config, tasks, initial, owner=None):
    """Write only local aggregate receipts; preserve source executions verbatim."""
    inherited = validate_config(config, tasks, initial)
    root = Path(config["artifact_run_dir"])
    owner = Path(owner) if owner is not None else root / "shared-day1"
    if owner.resolve() != (root / "shared-day1").resolve():
        raise ValueError("Imported baseline owner must be the new run's shared-day1")
    frozen = _read(root / "frozen-protocol.json")
    if (frozen["config"].get("shared_day1_from") != config["shared_day1_from"]
            or frozen["config"].get("baseline_transport_compatibility") != config.get("baseline_transport_compatibility")
            or frozen.get("tasks") != tasks
            or config.get("protocol_hash") is not None and canonical_hash(frozen) != config["protocol_hash"]):
        raise ValueError("New frozen protocol lacks the exact baseline authorization")
    stage = owner / "rounds/01"
    rows, assignments = inherited["rows"], inherited["assignments"]
    cycles._once(stage / "assignments.json", assignments)
    cycles._day_receipt(stage, rows, assignments, owner, Path(initial),
        verify_only=(stage / "day-receipt.json").exists(), origin=inherited["origin"])
    receipts = [cycles._ref(stage / "day-receipt.json")]
    summary = cycles.summarize_repeated_day([rows], config, number=1)
    cycles._once(stage / "evaluation.json", {**summary, "receipts": receipts})
    origin = {"policy": cycles.SHARED_DAY1, "source_protocol": cycles._ref(root / "frozen-protocol.json"),
        "source_receipt": receipts[0], "execution_owner": str(owner.resolve()),
        "assignment_ids": [row["assignment_id"] for row in assignments], "source_arm": "clean",
        "source_phase": "day", "source_round": 1, "contribution_repeat": 0}
    reuse = {"references": config["shared_day1_from"], "reused_executions": len(rows),
        "new_executions": 0, "new_model_calls": 0, "reused_nights": [], "source_records_relabelled": False,
        "source_compatibility": inherited["source_compatibility"]}
    return {"rows": rows, "assignments": assignments, "summary": summary,
            "receipts": receipts, "origin": origin, "source_reuse": reuse}
