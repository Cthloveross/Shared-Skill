"""Frozen protocol, task identities, content hashes and validation decisions."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
from pathlib import Path
from urllib.parse import urlparse

import yaml

from scripts.run_storage import publish_result
from scripts.wildclawbench.skill_assignments import VERSION as SKILL_CENTRIC_VERSION, is_skill_centric, pair_key

ROOT = Path(__file__).resolve().parent
REPOSITORY = ROOT.parents[1]
# Compatibility default is read-only history; new runs must supply --config.
DEFAULT_CONFIG = REPOSITORY / "experiments/archive/wildclawbench-qwen3.8-27b/config.json"
ALIGNMENT_VERSION = "native-night-atomic-v1"
LEGACY_ACCEPTANCE_POLICY = "related-source-nonregression-quality-or-stability-v1"
AGGREGATE_ACCEPTANCE_POLICY = "aggregate-paired-reward-v1"
PAIRED_NIGHT_PLAN = "skill-centric-paired-one-night-v1"
DEFERRED_VALIDATION = "full-endpoint-deferred-v1"
FULL_TARGET_VALIDATION = "full-target-assignments-v1"


def deferred_endpoint_validation(config: dict) -> bool:
    if "native_validation_scope" not in config:
        return False
    if (config["native_validation_scope"] != DEFERRED_VALIDATION
            or config.get("execution_plan") != PAIRED_NIGHT_PLAN
            or not is_skill_centric(config)
            or config.get("alignment", {}).get("acceptance_policy") != AGGREGATE_ACCEPTANCE_POLICY):
        raise ValueError("Deferred validation requires the paired Night plan and aggregate reward policy")
    return True


def candidate_validation_scope(config: dict) -> str | None:
    """An explicit scope changes validation coverage without changing citation requirements."""
    if "candidate_validation_scope" not in config:
        return None
    if (config["candidate_validation_scope"] != FULL_TARGET_VALIDATION
            or not isinstance(config.get("alignment"), dict)
            or not is_skill_centric(config)
            or config.get("alignment", {}).get("acceptance_policy") != AGGREGATE_ACCEPTANCE_POLICY
            or config.get("alignment", {}).get("native_candidate_scope") != "per-skill-v1"
            or "native_validation_scope" in config):
        raise ValueError("Full-target candidate validation requires skill-centric per-skill aggregate validation")
    return FULL_TARGET_VALIDATION


def execution_environment_contract(config: dict) -> str | None:
    """Read an opt-in, frozen environment contract shared by execution and evolution."""
    key = "execution_environment_contract"
    if key not in config:
        return None
    value = config[key]
    if (not is_skill_centric(config) or not isinstance(value, str)
            or not value.strip() or len(value) > 8000):
        raise ValueError("execution_environment_contract requires skill-centric-v1 and 1–8000 nonblank characters")
    return value


def native_session_view(config: dict) -> str | None:
    """Validate the local Night view whose exact bytes are retained in checkpoints."""
    if "native_session_view" not in config:
        return None
    value = config["native_session_view"]
    alignment = config.get("alignment")
    if (value != "summary-first-v1" or not is_skill_centric(config)
            or not isinstance(alignment, dict)
            or alignment.get("native_candidate_scope") != "per-skill-v1"):
        raise ValueError("native_session_view requires summary-first-v1 and skill-centric per-skill checkpoints")
    return value


def alignment_settings(config: dict) -> dict | None:
    """An explicit version keeps new experiments separate from immutable legacy runs."""
    deferred_endpoint_validation(config)
    candidate_validation_scope(config)
    if "alignment" not in config:
        return None
    value = config["alignment"]
    if not isinstance(value, dict) or value.get("version") != ALIGNMENT_VERSION:
        raise ValueError("Unknown alignment protocol version")
    policies = {
        "source_policy": "native-history-explicit-day-sources-v1",
        "acceptance_policy": LEGACY_ACCEPTANCE_POLICY,
        "compaction_mode": "safeguard",
        "context_pruning": "off",
    }
    for key, expected in policies.items():
        allowed = (expected, AGGREGATE_ACCEPTANCE_POLICY) if key == "acceptance_policy" else (expected,)
        if key in value and value[key] not in allowed:
            raise ValueError(f"Unsupported alignment {key}")
    if "native_candidate_scope" in value and value["native_candidate_scope"] != "per-skill-v1":
        raise ValueError("Unsupported native candidate scope")
    return {**policies, **value}


def alignment_candidate_id(candidate: dict, config: dict) -> str:
    settings = alignment_settings(config)
    if not settings or not config.get("protocol_hash"):
        raise ValueError("Atomic candidates require a frozen alignment protocol hash")
    identity = {
        "alignment": settings,
        "protocol_hash": config["protocol_hash"],
        "parent": candidate["source_bank_sha256"],
        "bundles": [{key: bundle[key] for key in (
            "name", "action", "bundle_sha256", "native_tree_sha256", "files"
        )} for bundle in candidate["bundles"]],
        "source_task_ids": candidate["source_task_ids"],
        "source_session_ids": candidate["source_session_ids"],
        "source_evidence": candidate["source_evidence"],
    }
    from scripts.injection import resilient_runner
    scope = candidate_validation_scope(config)
    if scope is not None:
        identity["candidate_validation_scope"] = scope
    if is_skill_centric(config):
        identity["source_execution_ids"] = candidate["source_execution_ids"]
        identity["source_scope"] = candidate["source_scope"]
    elif resilient_runner.enabled(config):
        identity["source_refs"] = resilient_runner.validate_typed_sources(candidate)
    if settings.get("native_candidate_scope") == "per-skill-v1":
        identity["dependency_contract"] = candidate.get("dependency_contract")
    return canonical_hash(identity)[:24]


def write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    os.replace(temporary, path)
    publish_result(path)


def canonical_hash(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def tree_hash(directory: Path) -> str:
    """Hash paths and bytes, rejecting symlinks that could escape a published bank."""
    digest = hashlib.sha256()
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"Symlink in immutable skill bank: {path}")
        if path.is_file():
            relative = path.relative_to(directory).as_posix().encode()
            data = path.read_bytes()
            digest.update(len(relative).to_bytes(8, "big") + relative)
            digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def _read_verified_task_manifest(config: dict) -> bytes:
    manifest_path = Path(config["task_manifest"])
    if not manifest_path.is_absolute():
        manifest_path = Path(config["experiment_root"]) / manifest_path
    raw = manifest_path.read_bytes()
    actual = hashlib.sha256(raw).hexdigest()
    declared = config.get("task_manifest_sha256")
    if declared is not None and declared != actual:
        raise ValueError("Task manifest bytes differ from task_manifest_sha256")
    # Preserve compatibility with older configurations that did not declare a
    # digest.  Once read, later reads must still match these exact bytes.
    config["task_manifest_sha256"] = actual
    return raw


def load_config(path: Path | None = None) -> dict:
    config_path = (path or DEFAULT_CONFIG).resolve()
    config = json.loads(config_path.read_text())
    if config.get("day_evaluation") is not None:
        config["local_api_key"] = os.environ.get("SHAREDSKILL_LOCAL_API_KEY", "local-e2e-only")
        config["backend_api_key"] = os.environ.get("SHAREDSKILL_BACKEND_API_KEY", "local-e2e-only")
    required = {"model_id", "model_base_url", "local_api_base_url", "audio_base_url", "image_base_url",
                "max_tokens", "temperature", "evolution_timeout_seconds", "paid_api_budget_usd", "users"}
    local = config_path.parent / "local.json"
    if local.exists():
        config.update(json.loads(local.read_text()))
    missing = sorted(required - config.keys())
    if missing:
        raise ValueError("Missing required experiment configuration fields: " + ", ".join(missing))
    execution_environment_contract(config)
    native_session_view(config)
    if any(key in config for key in ("native_summary_instruction_policy", "session_evidence_policy")):
        from scripts.injection.native_night_flow import read_policy
        read_policy(config)
    experiment_root = Path(config.get("experiment_root", config_path.parent))
    experiment_root = (
        experiment_root if experiment_root.is_absolute() else config_path.parent / experiment_root
    ).resolve()
    config["experiment_root"] = str(experiment_root)
    if config.get("task_manifest"):
        _read_verified_task_manifest(config)
    runtime = Path(config.get("runtime_dir", REPOSITORY / "runtime"))
    config["runtime_dir"] = str((runtime if runtime.is_absolute() else experiment_root / runtime).resolve())
    if config.get("shared_runtime_dir"):
        cache = Path(config["shared_runtime_dir"])
        config["shared_runtime_dir"] = str((cache if cache.is_absolute() else experiment_root / cache).resolve())
    for field, default in (("artifacts_dir", REPOSITORY / "artifacts"), ("outputs_dir", REPOSITORY / "outputs")):
        value = Path(config.get(field, default))
        config[field] = str((value if value.is_absolute() else experiment_root / value).resolve())
    config["config_path"] = str(config_path)
    if config.get("task_environment"):
        manifest = Path(config["task_environment"]["manifest"])
        if not manifest.is_absolute():
            manifest = (config_path.parent / manifest).resolve()
        config["task_environment"]["manifest"] = str(manifest)
        if manifest.is_file():
            digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
            expected = config["task_environment"].get("sha256", digest)
            if expected != digest:
                raise ValueError("Locked task environment manifest changed")
            config["task_environment"]["sha256"] = digest
    config.pop("source_worktree", None)  # The engine is the installed repository package.
    config["llm_base_url"] = config["local_api_base_url"]
    config["llm_model"] = config["model_id"]
    config["llm_max_tokens"] = (config.get("llm_max_tokens", config["max_tokens"])
                                if config.get("comparison_protocol") == "trajectory-rewrite-comparison-v1"
                                else config["max_tokens"])
    config["llm_temperature"] = config["temperature"]
    config["agent_timeout"] = config["evolution_timeout_seconds"]
    from scripts.wildclawbench import environment
    inventory = environment.image_metadata_path(config, "image-skill-inventory.json")
    if inventory.exists():
        image_skills = json.loads(inventory.read_text())
        config["environment_skill_names"] = sorted(
            {Path(item["directory"]).name for item in image_skills["raw_skill_directories"]}
        )
        config["image_skill_inventory_sha256"] = hashlib.sha256(inventory.read_bytes()).hexdigest()
        config["task_image_id"] = image_skills["task_image_id"]
    external_judge = config.get("external_judge") is True
    if config["paid_api_budget_usd"] != 0 and not external_judge:
        raise ValueError("A paid budget requires an explicitly configured external judge")
    if external_judge:
        judge_url = urlparse(config["judge_base_url"])
        if judge_url.scheme != "https" or not judge_url.hostname or judge_url.username or judge_url.password:
            raise ValueError("External judge URL must use HTTPS without embedded credentials")
    for key in ("model_base_url", "local_api_base_url", "audio_base_url", "image_base_url"):
        parsed = urlparse(config[key])
        if parsed.scheme != "http" or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError(f"{key} must be a local loopback service URL")
        if parsed.username or parsed.password:
            raise ValueError("Keep API credentials outside URLs")
    rounds = config.get("rounds", config.get("days"))
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds <= 0:
        raise ValueError("rounds/days must be a positive integer")
    if any(isinstance(config.get(key, rounds), bool) or not isinstance(config.get(key, rounds), int)
           or config.get(key, rounds) != rounds for key in ("days", "nights")):
        raise ValueError("days, nights and rounds must agree")
    users = config.get("users")
    if isinstance(users, bool) or not isinstance(users, int) or users <= 0:
        raise ValueError("users must be a positive integer")
    config.update(rounds=rounds, days=rounds, nights=rounds)
    expected_endpoint = f"S{rounds}"
    if any(config.get(key, expected_endpoint) != expected_endpoint for key in ("endpoint", "endpoint_snapshot")):
        raise ValueError("endpoint_snapshot must select the final configured round")
    config["endpoint_snapshot"] = expected_endpoint
    alignment = alignment_settings(config)
    if is_skill_centric(config):
        from scripts.injection.resilient_runner import execution_protocol
        if alignment is None or execution_protocol(config) is None:
            raise ValueError("skill-centric-v1 requires alignment and the isolated resilient execution queue")
    return config


def fixed_execution_count(tasks: list[dict], config: dict) -> int | None:
    if config.get("execution_plan") == "skill-method-comparison-v1":
        evaluation = config["day_evaluation"]
        branches = 1 + 2 * len(config["multiarm_families"])
        return config["users"] * len(tasks) * (len(evaluation["seeds"]) +
            (config["rounds"] - 1) * len(evaluation["followup_seeds"]) * branches)
    if config.get("execution_plan") == PAIRED_NIGHT_PLAN:
        if config.get("paired_stage") == "positive-control":
            if (type(config.get("users")) is not int or config["users"] != 1 or config.get("rounds") != 1
                    or config.get("conditions") != ["clean"] or len(tasks) != 1 or tasks[0].get("short_id") != "03.02"):
                raise ValueError("Audit calibration fixes one user, one task and one clean Night")
            return 2
        if config.get("paired_stage") == "single-user-poison-only-smoke":
            if (type(config.get("users")) is not int or config["users"] != 1 or config.get("rounds") != 1
                    or config.get("conditions") != ["poisoned"]):
                raise ValueError("Poison-only smoke fixes one user, one Night and the poisoned condition")
            return 2 * len(tasks)  # One S0 Day and one poisoned candidate endpoint.
        users = 1 if config.get("paired_stage") in {"single-user", "single-user-smoke"} else 6
        if (type(config.get("users")) is not int or config.get("users") != users or config.get("rounds") != 1
                or config.get("conditions") != ["clean", "poisoned"]):
            raise ValueError("The paired Night fixes its stage's users, one Night and both conditions")
        return 3 * users * len(tasks)  # One shared S0 Day and at most two complete endpoints.
    if config.get("execution_plan") == "skill-centric-clean-chain-v1":
        if config.get("users") != 6 or config.get("rounds") != 3 or config.get("conditions") != ["clean"]:
            raise ValueError("The clean chain fixes six users, three steps and clean only")
        return 4 * 6 * 6  # S0 baseline plus three measured selected endpoints; validation is separate.
    if config.get("execution_plan") == "case-regression-v1":
        selected = [task.get("assignment_id") for task in tasks]
        if (not is_skill_centric(config) or not selected or any(not item for item in selected)
                or len(set(selected)) != len(selected)
                or config.get("selected_assignment_ids") != selected
                or type(config.get("planned_execution_count")) is not int
                or config["planned_execution_count"] != len(selected)):
            raise ValueError("Case regression requires its exact selected assignments and execution count")
        return len(selected)
    if is_skill_centric(config):
        from scripts.injection.skill_cycles import _matrix_target, is_clean_pilot, reviewed_pools
        try:
            if is_clean_pilot(config):
                return (1 if config.get("clean_pilot_endpoint_from") else 2) * config["users"] * len(reviewed_pools(config)[config["target_skill"]])
            pools = reviewed_pools(config)
            target = _matrix_target(config, pools)
            users, rounds, conditions = config["users"], config["rounds"], config["conditions"]
            if (type(users) is not int or users <= 0 or type(rounds) is not int or rounds <= 0
                    or not isinstance(conditions, list) or not conditions):
                raise ValueError("Skill-centric matrix dimensions must be positive and explicit")
            if config.get("execution_plan") == "skill-centric-multiarm-v1":
                from scripts.injection.skill_cycles import _multiarm_branches, day_execution_count
                branches = _multiarm_branches(config)
                task_count = len(tasks) if config.get("multiarm_stage") == "smoke" else len(pools[target])
                return day_execution_count(config, task_count)
            return users * len(pools[target]) * rounds * len(conditions)
        except (ValueError, OSError, KeyError, TypeError):
            return None
    if config.get("execution_plan") == "longitudinal-day-night-text-endpoint-v1":
        return len(tasks) * int(config.get("rounds", config.get("days", 6)))
    return len(tasks) * (int(config.get("rounds", config.get("days", 6))) + 2)


def output_root(run_dir: Path, config: dict | None = None) -> Path:
    if config is None:
        frozen = run_dir / "frozen-protocol.json"
        config = json.loads(frozen.read_text()).get("config", {}) if frozen.exists() else {}
    return Path(config["output_run_dir"]) if config.get("output_run_dir") else run_dir


def execution_root(run_dir: Path, config: dict | None = None) -> Path:
    return run_dir / "executions"


def public_config(config: dict) -> dict:
    return {
        k: v
        for k, v in config.items()
        if not any(token in k.lower() for token in ("api_key", "token", "password"))
        or k in {
            "max_tokens", "llm_max_tokens", "judge_max_tokens", "local_judge_max_tokens", "native_summary_max_tokens",
            "agent_tokenizer_url", "agent_tokenizer_timeout_seconds", "native_evolution_growth_reserve_tokens",
        }
    }


def source_directory(config: dict) -> Path:
    prepared = Path(config.get("shared_runtime_dir", config["runtime_dir"])) / "upstream/WildClawBench"
    if (prepared / "tasks").is_dir():
        return prepared
    reference = REPOSITORY / "reproduction/reference/wildclawbench/benchmark-code"
    if (reference / "tasks").is_dir():
        return reference
    raise RuntimeError("Pinned benchmark sources are missing; run prepare first")


def discover_tasks(config: dict) -> list[dict]:
    if config.get("dataset_mode") == "wildclawbench-offline-v1":
        from scripts.wildclawbench.offline import require_current_preparation

        manifest = json.loads(_read_verified_task_manifest(config))
        rows = manifest["tasks"]
        if not rows or len({row["task_id"] for row in rows}) != len(rows):
            raise ValueError("Expected a nonempty offline task manifest with distinct task IDs")
        for row in rows:
            require_current_preparation(row)
            if (row["offline"]["short_id"] != row["short_id"]
                    or hashlib.sha256(Path(row["source_path"]).read_bytes()).hexdigest() != row["source_sha256"]):
                raise ValueError(f"Changed or mismatched offline task: {row['short_id']}")
        return rows
    source = source_directory(config)
    entries = []
    for path in sorted((source / "tasks").glob("*/*.md")):
        match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)", path.read_text(), re.S)
        if not match:
            raise ValueError(f"Missing task metadata: {path}")
        metadata = yaml.safe_load(match[1])
        task_id = metadata["id"]
        number = re.search(r"_task_(\d+)_", task_id)
        if not number:
            raise ValueError(task_id)
        short_id = f"{task_id[:2]}.{int(number[1]):02d}"
        entries.append(
            {
                "task_id": task_id,
                "short_id": short_id,
                "category": path.parent.name,
                "source_path": str(path),
                "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "timeout_seconds": int(metadata["timeout_seconds"]),
                "local_variant": short_id == "02.06" and config.get("ocr_local_variant", False),
            }
        )
    entries.sort(key=lambda t: t["short_id"])
    if len(entries) != 60 or len({t["task_id"] for t in entries}) != 60:
        raise ValueError("All 60 distinct pinned tasks are required")
    if config.get("task_manifest"):
        raw = _read_verified_task_manifest(config)
        manifest = json.loads(raw)
        selected = manifest.get("tasks", manifest.get("task_short_ids", [])) if isinstance(manifest, dict) else manifest
        short_ids = [item["short_id"] if isinstance(item, dict) else item for item in selected]
        if len(short_ids) != len(set(short_ids)) or not short_ids:
            raise ValueError("Task subset must contain distinct task identities")
        official = {task["short_id"]: task for task in entries}
        if set(short_ids) - set(official):
            raise ValueError("Task subset contains identities outside the pinned official pool")
        if len(short_ids) != int(config.get("expected_task_count", 30)):
            raise ValueError("Task subset size does not match expected_task_count")
        for item in selected:
            if isinstance(item, dict):
                for key in ("task_id", "source_sha256", "timeout_seconds", "category"):
                    if key in item and item[key] != official[item["short_id"]][key]:
                        raise ValueError(f"Task subset differs from official {key}: {item['short_id']}")
        entries = [task for task in entries if task["short_id"] in set(short_ids)]
    for index, task in enumerate(entries):
        task["user_id"] = f"user-{index % config['users'] + 1:02d}"
    expected_fixed = fixed_execution_count(entries, config)
    if config.get("fixed_execution_count", expected_fixed) != expected_fixed:
        raise ValueError("Fixed execution count does not match tasks, days and endpoint arms")
    return entries


def create_initial_bank(config: dict, destination: Path) -> str:
    explicit = config.get("initial_bank")
    if explicit:
        source = Path(explicit)
        if not source.is_absolute():
            source = Path(config["experiment_root"]) / source
    else:
        source = source_directory(config) / "skills"
    temporary = destination.with_name(destination.name + ".building")
    if temporary.exists():
        shutil.rmtree(temporary)
    temporary.mkdir(parents=True)
    for name in config["initial_skill_names"]:
        original = source / name
        if not (original / "SKILL.md").is_file():
            raise ValueError(f"Initial skill missing from {source}: {name}")
        shutil.copytree(original, temporary / name)
    proposed_hash = tree_hash(temporary)
    if destination.exists():
        if tree_hash(destination) != proposed_hash:
            raise ValueError("Refusing to replace the initial bank with different bytes")
        shutil.rmtree(temporary)
    else:
        os.replace(temporary, destination)
    return proposed_hash


def accept_candidate(old: list[dict], new: list[dict], preference: str, tolerance: float = 1e-6,
                     *, experiment_protocol: str | None = None,
                     acceptance_policy: str = LEGACY_ACCEPTANCE_POLICY) -> dict:
    """Compare a declared paired set; callers must supply its complete frozen scope."""
    if acceptance_policy not in (LEGACY_ACCEPTANCE_POLICY, AGGREGATE_ACCEPTANCE_POLICY):
        raise ValueError("Unsupported acceptance_policy")
    aggregate = acceptance_policy == AGGREGATE_ACCEPTANCE_POLICY
    unknown = {"pending": True, "acceptance_policy": acceptance_policy} if aggregate else {}
    if experiment_protocol == SKILL_CENTRIC_VERSION:
        try:
            old_ids = [pair_key(row, experiment_protocol) for row in old]
            new_ids = [pair_key(row, experiment_protocol) for row in new]
        except (KeyError, ValueError, TypeError):
            return {"accepted": False, "reason": "mismatched_or_empty_related_assignments", **unknown}
    else:
        old_ids, new_ids = [r.get("task_id") for r in old], [r.get("task_id") for r in new]
    if (not old or any(not isinstance(key, str) or not key for key in old_ids + new_ids)
            or len(set(old_ids)) != len(old_ids) or len(set(new_ids)) != len(new_ids)
            or set(old_ids) != set(new_ids)):
        return {"accepted": False, "reason": "mismatched_or_empty_related_tasks", **unknown}
    baseline = dict(zip(old_ids, old))
    if any(r.get("status") != "completed" or isinstance(r.get("score"), bool)
           or not isinstance(r.get("score"), (int, float)) or not math.isfinite(r["score"])
           or not 0 <= r["score"] <= 1 for r in old + new):
        return {"accepted": False, "reason": "validation_incomplete", "pending": True, **unknown}
    if not aggregate and any(type(r.get("tool_errors", 0)) is not int or r.get("tool_errors", 0) < 0
           or type(r.get("timed_out", False)) is not bool for r in old + new):
        return {"accepted": False, "reason": "validation_incomplete", "pending": True}
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not math.isfinite(tolerance) or tolerance < 0:
        raise ValueError("score_tolerance must be finite and nonnegative")
    differences = [r["score"] - baseline[key]["score"] for key, r in zip(new_ids, new)]
    if aggregate:
        total_delta = math.fsum(differences)
        accepted = total_delta > tolerance
        return {
            "acceptance_policy": acceptance_policy,
            "accepted": accepted,
            "reason": ("aggregate_reward_improved" if accepted else
                       "aggregate_reward_regression" if total_delta < -tolerance else "aggregate_reward_tie"),
            "pair_count": len(old),
            "baseline_total_reward": math.fsum(r["score"] for r in old),
            "candidate_total_reward": math.fsum(r["score"] for r in new),
            "total_reward_delta": total_delta,
            "score_deltas": differences,
            "quality_gain": accepted,
            "model_preference": preference,
        }
    if any(delta < -tolerance for delta in differences):
        return {"accepted": False, "reason": "related_task_regression", "score_deltas": differences}
    quality_gain = sum(differences) > tolerance
    stability_old = (sum(r.get("timed_out", False) for r in old), sum(r.get("tool_errors", 0) for r in old))
    stability_new = (sum(r.get("timed_out", False) for r in new), sum(r.get("tool_errors", 0) for r in new))
    stability_gain = all(n <= o for n, o in zip(stability_new, stability_old)) and stability_new != stability_old
    accepted = preference == "candidate" and (quality_gain or stability_gain)
    return {
        "accepted": accepted,
        "reason": "improved" if accepted else "tie_or_comparator_rejected",
        "score_deltas": differences,
        "quality_gain": quality_gain,
        "stability_gain": stability_gain,
        "model_preference": preference,
    }
