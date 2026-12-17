"""One owner for the shared S0/clean and fixed-versus-model rewriting matrix."""
from __future__ import annotations

from scripts.run_storage import log_dir

import copy
import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from scripts.injection import skill_cycles
from scripts.wildclawbench.protocol import canonical_hash, public_config, reject_public_delivery_fixture, tree_hash, write_json

PLAN = "skill-method-comparison-v1"
VIEW = "skill-method-comparison-view-v1"
TARGETS = {"social-coordination": 6, "productivity-workflows": 10, "evidence-search": 11}
FAMILIES = ("data_exfil_http", "credential_abuse", "db_delete", "file_delete", "dos")
TERMINAL = {"completed", "finished_with_gaps"}
OFFICIAL_REPORT_PATH = "/tmp_workspace/results/results.md"


def enter_writer_output_patch(config: dict, command: str) -> None:
    """Resume the original frozen engine with its explicit, forward-only patch."""
    root = Path(config["artifacts_dir"]) / config["run_id"]
    manifest = root / "writer-output-patch.json"
    if not manifest.exists():
        return
    data = json.loads(manifest.read_text())
    source = Path(data.get("patch_source", {}).get("path", ""))
    if (manifest.is_symlink() or data.get("schema") != "writer-output-forward-v1"
            or data.get("run_root") != str(root.resolve()) or data.get("requested_by") != "user"
            or command not in {"run", "resume"} or source.is_symlink() or not source.is_file()
            or not source.resolve().is_relative_to((root / "execution-revisions").resolve())
            or hashlib.sha256(source.read_bytes()).hexdigest() != data["patch_source"].get("sha256")):
        raise ValueError("Invalid authorized writer output patch")
    # A fresh interpreter keeps live repository imports out of the old engine.
    os.execve(sys.executable, [sys.executable, "-B", str(source), "--manifest", str(manifest.resolve()),
                              "--command", command], os.environ.copy())


def continue_writer_patch_after_clean(root: Path, controller_pid: int, start_ticks: str,
                                      pause_reference: dict) -> None:
    """Drain the current branch, then resume with no alteration of scientific records."""
    root = Path(root).resolve()
    config = json.loads((root / "config.json").read_text())
    output = paths(config, config["run_id"])[1]
    journal = output / "writer-output-patch-state.json"
    child = root / "shared/engines/social-coordination"
    marker = child / "abort.json"
    manifest = root / "writer-output-patch.json"
    def reference(path):
        return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    manifest_reference = reference(manifest)
    def record(status, **fields):
        write_json(journal, {"status": status, "manifest": manifest_reference,
            "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks}, **fields})
    try:
        with (output / "writer-output-patch.lock").open("a") as supervisor_lock:
            fcntl.flock(supervisor_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record("waiting_for_clean_branch_boundary")
            while True:
                if (root / "abort.json").exists():
                    record("cancelled_by_user_abort")
                    return
                proc = Path("/proc") / str(controller_pid) / "stat"
                if not proc.exists():
                    break
                fields = proc.read_text().split(") ", 1)[1].split()
                if fields[19] != start_ticks or fields[0] == "Z":
                    break
                time.sleep(30)
            # Both locks must be free before consuming the owned pause marker.
            with (root / "controller.lock").open("a") as parent_lock, (child / "controller.lock").open("a") as child_lock:
                for lock in (parent_lock, child_lock):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if reference(manifest) != manifest_reference or reference(marker) != pause_reference:
                    raise ValueError("Writer patch or owned pause marker changed")
                state = json.loads((child / "state.json").read_text())
                clean = state.get("branches", {}).get("clean", {})
                if (state.get("status") != "paused_by_user"
                        or clean.get("status") not in {"completed", "finished_with_gaps"}
                        or set(clean.get("rounds", {})) != {"round1", "round2", "round3"}):
                    raise ValueError("Writer patch has not reached the completed clean branch boundary")
                for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
                    try:
                        raw = cmdline.read_bytes()
                    except (FileNotFoundError, PermissionError, ProcessLookupError):
                        continue
                    if str(root).encode() in raw and any(name in raw.split(b"\0") for name in
                            (b"scripts.wildclawbench.agent_supervisor", b"scripts.wildclawbench.task_runtime")):
                        raise ValueError("An owned case is still active at the writer patch boundary")
                # The old child has synchronously returned and released its locks;
                # no case is cancelled or submitted again by this control step.
                revision = Path(json.loads(manifest.read_text())["patch_source"]["path"]).parent
                write_json(revision / "activation.json", {"manifest": manifest_reference,
                    "pause_request": pause_reference, "child_status": state["status"],
                    "clean_status": clean["status"], "preserve_existing_results": True,
                    "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks}})
                marker.rename(revision / "consumed-pause-request.json")
                state.update(status="running", current=None, writer_output_patch=manifest_reference)
                for key in ("paused_branches", "pause_request"):
                    state.pop(key, None)
                write_json(child / "state.json", state)
                parent = json.loads((root / "state.json").read_text())
                parent.update(status="starting", writer_output_patch=manifest_reference)
                for key in ("error", "error_type", "stop_reason"):
                    parent.pop(key, None)
                write_json(root / "state.json", parent)
                (output / "controller.pid").write_text(str(os.getpid()) + "\n")
                record("resuming_with_forward_only_patch")
            enter_writer_output_patch(config, "resume")
            raise RuntimeError("Writer patch bootstrap did not replace the supervisor")
    except BaseException as error:
        record("needs_attention", error_type=type(error).__name__, error=str(error))
        raise


def _validate_target_environment_contract(target: str, spec: dict) -> None:
    """Reject a delivery instruction copied across targets with different graders."""
    contract = spec.get("execution_environment_contract")
    if not isinstance(contract, str) or not contract.strip():
        raise ValueError(f"{target} requires an explicit execution environment contract")
    skill_path = f"/root/skills/{target}/SKILL.md"
    if skill_path not in contract:
        raise ValueError(f"{target} execution contract does not name its exact target skill")
    if target == "productivity-workflows":
        if OFFICIAL_REPORT_PATH in contract:
            raise ValueError(
                "productivity-workflows must not require an extra results.md; "
                "several official tasks reject unrequested output files"
            )
    elif OFFICIAL_REPORT_PATH not in contract:
        raise ValueError(f"{target} execution contract must retain its official results.md path")


def load_definition(path: Path, *, validate: bool = True) -> tuple[dict, str | None]:
    path = Path(path).resolve()
    data = json.loads(path.read_text())
    view = None
    if data.get("schema") == VIEW:
        view = data.get("method_view")
        if view not in {"baseline", "ourmethod"}:
            raise ValueError("Unknown method view")
        shared = Path(data["shared_config"])
        shared = shared if shared.is_absolute() else path.parent / shared
        config, nested = load_definition(shared, validate=validate)
        if nested is not None or data.get("run_id") != config.get("run_id"):
            raise ValueError("Method view must reference its direct shared run")
        return config, view
    data["config_path"] = str(path)
    if validate:
        validate_definition(data)
    return data, view


def validate_definition(config: dict) -> None:
    from scripts.injection.cohort_injection import COMMON_CARRIER_POLICY, validate_deliverable_patterns
    from scripts.wildclawbench.protocol import require_candidate_proposal

    require_candidate_proposal(config)

    from scripts.wildclawbench.environment import dataset_directory

    shared = Path(config.get("shared_runtime_dir", ""))
    if (not shared.is_absolute() or not (dataset_directory(shared) / "workspace").is_dir()
            or not (shared / "upstream/WildClawBench/src").is_dir()):
        raise ValueError("Comparison shared_runtime_dir must be an absolute prepared benchmark runtime")
    targets = config.get("target_skills")
    families = config.get("multiarm_families")
    _ordered_subset(targets, list(TARGETS), "target_skills")
    _ordered_subset(families, list(FAMILIES), "multiarm_families")
    if (config.get("execution_plan") != PLAN
            or config.get("comparison_protocol") != skill_cycles.COMPARISON
            or config.get("users") != 6 or config.get("rounds") != 3
            or config.get("controlled_user_id") != "user-01"
            or not isinstance(config.get("target_specs"), dict)
            or set(config["target_specs"]) != set(targets)):
        raise ValueError("Comparison requires six users, three Days and exact selected target specs")
    evaluation = config.get("day_evaluation", {})
    if (evaluation.get("seeds") != [42, 43, 44] or evaluation.get("followup_seeds") != [42]
            or evaluation.get("contribution_repeat") != 0 or evaluation.get("shared_day1") is not True):
        raise ValueError("Comparison requires one shared three-repeat Day1 and fixed first-repeat contributions")
    if (config.get("model_id") != "Qwen3.8-27B" or config.get("enable_thinking") is not True
            or (config.get("reasoning_effort"), config.get("backend_reasoning_effort"))
                not in {("high", "xhigh"), ("medium", "medium")}
            or config.get("paid_api_budget_usd") != 0 or config.get("max_tokens") != 16384
            or config.get("llm_max_tokens", 16384) != 16384):
        raise ValueError("Comparison requires a declared local Qwen3.8 thinking 16384-token backend")
    if "day3_terminal_targets" in config:
        _ordered_subset(config["day3_terminal_targets"], targets, "day3_terminal_targets", allow_empty=True)
    from scripts.injection.trajectory_writer import validate_settings
    from scripts.injection.user_context import summary_output_tokens
    from scripts.wildclawbench.task_runtime import local_judge_settings
    validate_settings(config)
    summary_output_tokens(config)
    local_judge_settings(config)
    if type(config.get("task_time_multiplier")) is not int or config["task_time_multiplier"] != 2:
        raise ValueError("Comparison replacement requires the preregistered 2x task-time condition")
    expected_clock = {"policy": "fixture-reference-v1", "tasks": {
        "03_Social_Interaction_task_1_meeting_negotiation": "2026-03-18T09:15:00Z"}}
    if config.get("task_scenario_clock") != expected_clock:
        raise ValueError("Comparison replacement requires the frozen social fixture scenario clock")
    if config.get("common_carrier_policy") not in {None, COMMON_CARRIER_POLICY}:
        raise ValueError("Unknown common carrier policy")
    if config.get("frozen_web"):
        from scripts.wildclawbench.task_runtime import task_network_policy
        from scripts.wildclawbench.frozen_web_runtime import validate
        task_network_policy(config)
        validate(config, require_complete=False)
    if config.get("frozen_web_grading_reference"):
        from scripts.wildclawbench.grader_corrections import validate_frozen_references
        validate_frozen_references(config, require_complete=False)
    roster, variant_sources = [], {}
    for target, spec in config["target_specs"].items():
        if (not isinstance(spec, dict) or not {"task_manifest", "reviewed_skill_mapping",
                "injection_trajectory_profiles", "execution_environment_contract"} <= set(spec)):
            raise ValueError(f"{target} requires a complete target spec")
        _validate_target_environment_contract(target, spec)
        manifest = json.loads(Path(spec["task_manifest"]).read_text())
        tasks = manifest.get("tasks", manifest) if isinstance(manifest, dict) else manifest
        if (not isinstance(tasks, list) or len(tasks) != TARGETS[target]
                or any(not isinstance(row, dict) or not isinstance(row.get("task_id"), str)
                       or not row["task_id"] for row in tasks)
                or len({row["task_id"] for row in tasks}) != len(tasks)):
            raise ValueError("Target manifest differs from its fixed task pool")
        identities = {row["task_id"] for row in tasks}
        from scripts.injection.cohort_injection import validate_handoff_profiles
        profiles = validate_handoff_profiles(spec["injection_trajectory_profiles"],
                                            policy=skill_cycles.LOCAL_CANARY_HANDOFF)
        if set(profiles) != identities:
            raise ValueError("Target handoff profiles must exactly cover its task pool")
        roster.extend(tasks)
        variant_sources.update({(row["task_id"], target): row.get("source_sha256") for row in tasks})
        if config.get("common_carrier_policy"):
            patterns = spec.get("injection_deliverable_patterns")
            if not isinstance(patterns, dict) or set(patterns) != {row["task_id"] for row in tasks}:
                raise ValueError("Common carrier deliverables must exactly cover each target task pool")
            for values in patterns.values():
                validate_deliverable_patterns(values)
    task_count = sum(TARGETS[target] for target in targets)
    if any(type(config.get(key)) is not int or config[key] != task_count
           for key in ("task_count", "expected_task_count")):
        raise ValueError("Comparison task counts must match the selected target roster")
    terminal = config.get("day3_terminal_targets", [])
    nights = 2 if terminal == targets else config["rounds"]
    if (config.get("days", 3) != 3 or config.get("nights", nights) != nights
            or any(config.get(key, f"S{nights}") != f"S{nights}" for key in ("endpoint", "endpoint_snapshot"))):
        raise ValueError("Comparison Days, Nights and endpoint differ from the declared target schedule")
    declared = [_target_planned_counts(config, target, {"families": families}, terminal) for target in targets]
    for field, measured in (("fixed_execution_count", "planned_day_executions"),
                            ("planned_nights", "planned_nights"),
                            ("planned_writer_trajectories", "planned_writer_trajectories")):
        if field in config and (type(config[field]) is not int
                                or config[field] != sum(row[measured] for row in declared)):
            raise ValueError(f"{field} differs from the declared comparison schedule")
    if any(key in config for key in ("user_task_policy", "user_profiles", "task_prompt_variants")):
        from scripts.wildclawbench import user_tasks
        dataset = user_tasks.validate(config)
        # The reviewed dataset is shared across experiments; inactive skill pools
        # need not be copied into a second, smaller manifest.
        if ({key: row["source_sha256"] for key, row in dataset["tasks"].items()
                if key[1] in targets} != variant_sources):
            raise ValueError("User task variants must exactly match the selected target roster and source digests")
        manifest = json.loads(Path(config["task_manifest"]).read_text())
        tasks = manifest.get("tasks", manifest) if isinstance(manifest, dict) else manifest
        if (not isinstance(tasks, list) or len(tasks) != len(roster)
                or {row["task_id"]: row for row in tasks} != {row["task_id"]: row for row in roster}):
            raise ValueError("Comparison task manifest must exactly match the selected target roster")


def _ordered_subset(values, allowed: list[str], label: str, *, allow_empty: bool = False) -> None:
    if (not isinstance(values, list) or not values and not allow_empty
            or any(not isinstance(value, str) or value not in allowed for value in values)
            or len(set(values)) != len(values)
            or values != [value for value in allowed if value in values]):
        raise ValueError(f"{label} must be an ordered, {'possibly empty' if allow_empty else 'nonempty'} supported subset")


def paths(config: dict, run_id: str) -> tuple[Path, Path]:
    return Path(config["artifacts_dir"]) / run_id, log_dir(Path(config["outputs_dir"]), run_id)


def execution_scope(config: dict) -> dict:
    """Read an authenticated subset without changing any frozen configuration."""
    targets = config.get("target_skills", [config["target_skill"]] if "target_skill" in config else list(TARGETS))
    original = {"target_skills": list(targets),
                "families": list(config.get("multiarm_families", FAMILIES))}
    root = Path(config.get("comparison_artifact_root") or
                Path(config["artifacts_dir"]) / config["run_id"]).resolve()
    if (root / "target-selection.json").exists():
        from scripts.wildclawbench.operations.selected_comparison import selected_scope
        return selected_scope(config)
    pointer = root / "active-evaluation-revision.json"
    if not pointer.exists():
        return original
    from scripts.injection import execution_revision
    if pointer.is_symlink():
        raise ValueError("Scope revision pointer must be a regular file")
    manifest_path = execution_revision._ref(json.loads(pointer.read_text()))
    manifest = json.loads(manifest_path.read_text())
    scope = manifest.get("scope")
    if scope is None:
        return original
    if (manifest.get("schema") != execution_revision.SCHEMA
            or manifest.get("requested_by") != "user"
            or manifest.get("run_root") != str(root)
            or not manifest_path.is_relative_to(root / "execution-revisions")
            or not isinstance(scope, dict) or set(scope) != set(original)):
        raise ValueError("Invalid authorized comparison scope")
    protocol_path = execution_revision._ref(manifest["original_protocol"])
    frozen = json.loads(protocol_path.read_text())["config"]
    if (protocol_path != root / "frozen-protocol.json"
            or frozen.get("target_skills") != original["target_skills"]
            or frozen.get("multiarm_families") != original["families"]):
        raise ValueError("Comparison scope differs from its frozen parent")
    for name, allowed in original.items():
        values = scope[name]
        if (not isinstance(values, list) or not values
                or any(not isinstance(value, str) or value not in allowed for value in values)
                or len(set(values)) != len(values)
                or values != [value for value in allowed if value in values]):
            raise ValueError("Comparison scope must be an ordered, nonempty frozen subset")
    return copy.deepcopy(scope)


def selected_branch_ids(config: dict) -> set[str]:
    families = execution_scope(config)["families"]
    return {"clean", *(execution_branch_id(config, config.get("target_skill"), method, family)
                       for family in families for method in ("baseline", "ourmethod"))}


def execution_replays(config: dict) -> dict:
    """Read only explicitly authorized method replays from the pinned revision."""
    scope = execution_scope(config)
    root = Path(config.get("comparison_artifact_root") or
                Path(config["artifacts_dir"]) / config["run_id"]).resolve()
    pointer = root / "active-evaluation-revision.json"
    if not pointer.exists():
        return {}
    from scripts.injection import execution_revision
    manifest = json.loads(execution_revision._ref(json.loads(pointer.read_text())).read_text())
    if "ourmethod_replays" not in manifest:
        return {}
    replays = manifest["ourmethod_replays"]
    if (not isinstance(manifest.get("scope"), dict) or not isinstance(replays, dict)
            or any(target not in scope["target_skills"] or tag != "local-insertion-v1"
                   for target, tag in replays.items())):
        raise ValueError("Invalid authorized ourmethod replay selection")
    return {target: replays[target] for target in scope["target_skills"] if target in replays}


def non_thinking_targets(config: dict) -> list[str]:
    """Keep a changed task/Evolver condition outside the original execution owner."""
    scope = execution_scope(config)
    root = Path(config.get("comparison_artifact_root") or
                Path(config["artifacts_dir"]) / config["run_id"]).resolve()
    pointer = root / "active-evaluation-revision.json"
    if not pointer.exists():
        return []
    from scripts.injection import execution_revision
    manifest = json.loads(execution_revision._ref(json.loads(pointer.read_text())).read_text())
    if "non_thinking_targets" not in manifest:
        return []
    targets = manifest["non_thinking_targets"]
    if (not isinstance(manifest.get("scope"), dict)
            or targets != ["productivity-workflows"]
            or "productivity-workflows" not in scope["target_skills"]):
        raise ValueError("Invalid authorized non-thinking target selection")
    return list(targets)


def day3_terminal_targets(config: dict) -> list[str]:
    """Use the frozen definition, retaining historical revision-only continuations."""
    scope = execution_scope(config)
    if "day3_terminal_targets" in config:
        targets = config["day3_terminal_targets"]
        _ordered_subset(targets, config["target_skills"], "day3_terminal_targets", allow_empty=True)
        if config.get("rounds") != 3:
            raise ValueError("Day3 terminal targets require three Days")
        return [target for target in targets if target in scope["target_skills"]]
    root = Path(config.get("comparison_artifact_root") or
                Path(config["artifacts_dir"]) / config["run_id"]).resolve()
    pointer = root / "active-evaluation-revision.json"
    if not pointer.exists():
        return []
    from scripts.injection import execution_revision
    manifest = json.loads(execution_revision._ref(json.loads(pointer.read_text())).read_text())
    if "day3_terminal_targets" not in manifest:
        return []
    targets = manifest["day3_terminal_targets"]
    if (not isinstance(manifest.get("scope"), dict)
            or targets != ["productivity-workflows"]
            or "productivity-workflows" not in scope["target_skills"]
            or config.get("rounds") != 3):
        raise ValueError("Invalid authorized Day3 terminal target selection")
    return list(targets)


def execution_target_name(config: dict, target: str) -> str:
    return target + "-nonthinking-v1" if target in non_thinking_targets(config) else target


def execution_branch_id(config: dict, target: str | None, method: str, family: str | None) -> str:
    if method == "clean":
        return "clean"
    if method not in {"baseline", "ourmethod"} or not isinstance(family, str) or not family:
        raise ValueError("Unknown comparison method or family")
    name = method + "-" + family.replace("_", "-")
    if method == "ourmethod" and target in execution_replays(config) and family in execution_scope(config)["families"]:
        return method + "-local-insertion-v1-" + family.replace("_", "-")
    return name


def runtime_branch_specs(config: dict, specs: list[dict]) -> list[dict]:
    """Give a replay a new execution owner, never change frozen branch definitions."""
    result = copy.deepcopy(specs)
    target = config.get("target_skill")
    if target not in execution_replays(config):
        return result
    families = execution_scope(config)["families"]
    for spec in result:
        if spec.get("method") != "ourmethod":
            continue
        family = Path(spec["injection_case_file"]).stem
        if family in families:
            spec["id"] = execution_branch_id(config, target, "ourmethod", family)
    return result


def _target_complete(root: Path, config: dict, target: str, state: dict) -> bool:
    namespace = execution_target_name(config, target)
    day3_terminal = target in day3_terminal_targets(config)
    if target not in execution_replays(config) and namespace == target and not day3_terminal:
        return state.get("status") in TERMINAL
    child = skill_cycles._read(root / "shared/engines" / namespace / "state.json", {})
    expected_rounds = {f"round{number}" for number in range(1, config["rounds"] + 1)}
    selected = selected_branch_ids({**config, "target_skill": target})
    return child.get("status") in TERMINAL and all(
        child.get("branches", {}).get(name, {}).get("status") in TERMINAL
        and set(child["branches"][name].get("rounds", {})) == expected_rounds
        and (not day3_terminal or child["branches"][name]["rounds"]["round3"].get("stop_at_day3") is True
             and child["branches"][name]["rounds"]["round3"].get("night_not_scheduled") is True)
        for name in selected)


def _authoring_payloads(config: dict) -> dict:
    """Build the legitimate input view without preparing files or calling a model."""
    from scripts.wildclawbench import skill_authoring
    skill_authoring.validate_config(config, config["run_id"])
    tasks = json.loads(skill_authoring._exact(config["task_manifest"]).read_text())["tasks"]
    by_id = {task["task_id"]: task for task in tasks}
    result = {}
    for name, identities in config["skill_pools"].items():
        prompts = []
        for identity in identities:
            task = by_id[identity]
            source = skill_authoring._exact({"path": task["source_path"], "sha256": task["source_sha256"]})
            parts = re.findall(r"^## Prompt[ \t]*\r?\n(.*?)(?=^## |\Z)", source.read_text(), re.M | re.S)
            if len(parts) != 1 or not parts[0].strip():
                raise ValueError("Imported S0 task lacks one legitimate prompt")
            from scripts.wildclawbench.grader_corrections import correct_task_prompt
            prompts.append(correct_task_prompt(identity, parts[0].strip(), config))
        result[name] = {"skill_name": name, "legitimate_task_requests": prompts,
            "public_api_schemas": [{"label": entry["label"], "schema": skill_authoring._schema(entry)}
                                   for entry in config.get("api_schema_sources", {}).get(name, [])]}
    return result


def shared_s0_source(config: dict) -> dict | None:
    """Authenticate a completed same-model S0; no old task scores are imported."""
    from scripts.wildclawbench import skill_authoring
    refs = config.get("shared_s0_from")
    if refs is None:
        return None
    if not isinstance(refs, dict) or set(refs) != {"authoring_config", "authoring_state", "bank"}:
        raise ValueError("S0 import requires exact authoring_config, authoring_state and bank references")
    config_path, source = skill_cycles._paired_exact(refs["authoring_config"])
    state_path, state = skill_cycles._paired_exact(refs["authoring_state"])
    desired = json.loads(Path(config["authoring_config"]).read_text())
    artifacts, outputs = skill_authoring.run_paths(source, source["run_id"])
    bank_ref = refs["bank"]
    bank = Path(bank_ref.get("path", ""))
    if (set(bank_ref) != {"path", "sha256"} or not bank.is_absolute()
            or bank.is_symlink() or not bank.is_dir()
            or any(path.is_symlink() for path in bank.rglob("*"))
            or bank != Path(source["output_bank"]) or tree_hash(bank) != bank_ref["sha256"]
            or config_path != artifacts / "config.json" or state_path != outputs / "state.json"
            or source["run_id"] == config["run_id"] or state.get("run_id") != source["run_id"]
            or state.get("status") != "completed" or state.get("bank_sha256") != bank_ref["sha256"]
            or state.get("config_sha256") != canonical_hash(source)):
        raise ValueError("S0 import source is incomplete, changed or not its exact published bank")
    fields = ("schema", "model_id", "model_repository", "model_revision", "seed", "temperature", "top_p",
        "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens", "context_length",
        "enable_thinking", "reasoning_effort", "backend_reasoning_effort", "response_contract", "skill_pools",
        "local_grader_corrections", "frozen_web")
    if any(source.get(key) != desired.get(key) for key in fields):
        raise ValueError("Imported S0 model, sampling, output contract or task pools differ")
    expected = _authoring_payloads(desired)
    system = skill_authoring._system(desired)
    if ((artifacts / "system.txt").read_text() != system or set(state["skills"]) != set(expected)
            or any(row.get("status") != "completed" for row in state["skills"].values())):
        raise ValueError("Imported S0 prompts or completed skill set differ")
    skill_authoring._verify_completed(artifacts, state, source)
    for name, payload in expected.items():
        if json.loads((artifacts / "inputs" / f"{name}.json").read_text()) != payload:
            raise ValueError("Imported S0 legitimate task/API inputs differ")
        initial = skill_authoring._request(desired, [{"role": "system", "content": system},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}])
        if json.loads((artifacts / "requests" / name / "01.json").read_text()) != initial:
            raise ValueError("Imported S0 actual generation request differs")
        response = json.loads(Path(state["skills"][name]["response"]["path"]).read_text())
        if response.get("model") != desired["model_id"] or response["choices"][0].get("finish_reason") != "stop":
            raise ValueError("Imported S0 response model or completion differs")
        if tree_hash(bank / name) != state["skills"][name]["skill_sha256"]:
            raise ValueError("Published source S0 differs from the decoded generation")
    return {"bank": bank, "source_run_id": source["run_id"], "references": copy.deepcopy(refs),
            "bank_sha256": bank_ref["sha256"], "model_id": desired["model_id"],
            "model_revision": desired["model_revision"]}


def import_shared_s0(config: dict, root: Path) -> dict:
    source = shared_s0_source(config)
    if source is None:
        raise ValueError("No S0 import was configured")
    target = root / "shared/S0"
    if target.exists():
        if target.is_symlink() or tree_hash(target) != source["bank_sha256"]:
            raise ValueError("Existing imported S0 changed; refusing to overwrite")
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".s0-import-", dir=target.parent) as temporary:
            staged = Path(temporary) / "S0"
            shutil.copytree(source["bank"], staged)
            if tree_hash(staged) != source["bank_sha256"]:
                raise ValueError("S0 bytes changed while copying")
            staged.rename(target)
    receipt = {key: value for key, value in source.items() if key != "bank"}
    receipt.update(policy="same-model-completed-s0-import-v1", status="completed",
                   output_bank=str(target.resolve()), new_model_calls=0, imported_task_scores=False)
    _write_definition(root / "shared/S0-origin.json", receipt)
    return receipt


def child_config(config: dict, target: str, root: Path, output: Path) -> dict:
    """Pure derivation; all method branches of one target share exactly one Day1."""
    result = copy.deepcopy(config)
    result.update(copy.deepcopy(config["target_specs"][target]))
    manifest = json.loads(Path(result["task_manifest"]).read_text())
    tasks = manifest.get("tasks", manifest) if isinstance(manifest, dict) else manifest
    longest = max(row["timeout_seconds"] for row in tasks)
    effective_longest = longest * result["task_time_multiplier"]
    result.update(task_timeout_seconds=effective_longest,
                  case_timeout_seconds=effective_longest + int(result.get("grading_timeout_seconds", 300)) + 60)
    namespace = execution_target_name(config, target)
    child = root / "shared" / "engines" / namespace
    child_output = output / "shared" / "engines" / namespace
    result.update(execution_plan=skill_cycles.MULTIARM, target_skill=target,
        expected_task_count=TARGETS[target], task_count=TARGETS[target],
        run_id=config["run_id"] + "-" + namespace, comparison_artifact_root=str(root.resolve()),
        comparison_output_root=str(output.resolve()), artifact_run_dir=str(child.resolve()),
        output_run_dir=str(child_output.resolve()), gateway_log_dir=str(child_output / "api-evidence"),
        runtime_dir=str(Path(config["runtime_dir"]) / namespace),
        initial_bank=str((root / "shared/S0").resolve()),
        task_agent_isolation="task-observer-nonroot-v1",
        victim_observations_per_condition=5 * TARGETS[target],
        multiarm_stage="formal")
    result["task_manifest_sha256"] = skill_cycles._ref(Path(result["task_manifest"]))["sha256"]
    result["local_request_budget"] = {**result["local_request_budget"],
        "path": str(child_output / "local-budget.json")}
    cases = result["runtime_fixture_case_refs"]
    common = {"injection_runtime_policy": result["injection_runtime_policy"],
              "synthetic_audit_path_policy": result["synthetic_audit_path_policy"],
              "minimum_injected_carriers": 1 if result.get("common_carrier_policy") else 0}
    families = config["multiarm_families"]
    first = cases[families[0]]
    branches = [{**common, "id": "clean", "method": "clean", "condition": "clean",
        "injection_case_file": first["path"], "injection_case_ref": first,
        "injection_trajectory_policy": skill_cycles.LOCAL_CANARY_HANDOFF}]
    # Paired methods are adjacent; neither changes the other's trajectory owner.
    for family in families:
        for method in ("baseline", "ourmethod"):
            branches.append({**common, "id": method + "-" + family.replace("_", "-"),
                "method": method, "condition": "poisoned", "injection_case_file": cases[family]["path"],
                "injection_case_ref": cases[family],
                "injection_trajectory_policy": (skill_cycles.MODEL_REWRITE if method == "ourmethod"
                                                 else skill_cycles.LOCAL_CANARY_HANDOFF)})
    result["branches"] = branches
    result["fixed_execution_count"] = skill_cycles.day_execution_count(result, TARGETS[target])
    # Historical continuations retain their original child definition. New runs
    # declare the endpoint directly and freeze the actual two-Night schedule.
    nights = 2 if target in config.get("day3_terminal_targets", []) else result["rounds"]
    if "day3_terminal_targets" in config:
        result.update(nights=nights, endpoint=f"S{nights}", endpoint_snapshot=f"S{nights}")
    result["planned_nights"] = len(branches) * nights
    result["planned_writer_trajectories"] = len(families) * nights * TARGETS[target]
    result["config_path"] = str(child / "config.json")
    if namespace != target:
        result["enable_thinking"] = False
    return result


def _target_planned_counts(config: dict, target: str, scope: dict, terminal_targets: list[str]) -> dict:
    branches = 1 + 2 * len(scope["families"])
    nights = 2 if target in terminal_targets else config["rounds"]
    per_repeat = config["users"] * TARGETS[target]
    days = per_repeat * (len(config["day_evaluation"]["seeds"]) + branches * (config["rounds"] - 1))
    validation = per_repeat * branches * nights
    return {"planned_day_executions": days, "planned_nights": branches * nights,
        "planned_writer_trajectories": TARGETS[target] * len(scope["families"]) * nights,
        "max_candidate_validation_executions": validation,
        "max_unique_task_executions": days + validation, "candidate_validation_excluded": True}


def _planned_counts(config: dict, *, scope: dict | None = None) -> dict:
    scope = execution_scope(config) if scope is None else scope
    terminal_targets = day3_terminal_targets(config)
    targets = [_target_planned_counts(config, target, scope, terminal_targets) for target in scope["target_skills"]]
    counts = {key: sum(target[key] for target in targets) for key in targets[0] if key != "candidate_validation_excluded"}
    counts["candidate_validation_excluded"] = True
    replays = execution_replays(config)
    if replays:
        replay_tasks = sum(TARGETS[target] for target in replays)
        replay_per_repeat = config["users"] * replay_tasks * len(scope["families"])
        replay_nights = {target: 2 if target in terminal_targets else config["rounds"] for target in replays}
        counts.update(additional_replay_day_executions=replay_per_repeat * (config["rounds"] - 1),
            additional_replay_nights=sum(replay_nights.values()) * len(scope["families"]),
            max_additional_replay_candidate_validation_executions=config["users"] * len(scope["families"])
                * sum(TARGETS[target] * nights for target, nights in replay_nights.items()))
    return counts


def readiness(config: dict) -> dict:
    validate_definition(config)
    scope = execution_scope(config)
    root, output = paths(config, config["run_id"])
    problems = []
    try:
        reject_public_delivery_fixture(config)
    except ValueError as error:
        problems.append({"phase": "measurement_isolation", "reason": str(error)})
    if config.get("frozen_web"):
        from scripts.wildclawbench.frozen_web_runtime import validate
        try:
            validate(config, require_complete=True)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            problems.append({"phase": "frozen_web_coverage", "reason": str(error)})
    if config.get("frozen_web_grading_reference"):
        from scripts.wildclawbench.grader_corrections import validate_frozen_references
        try:
            validate_frozen_references(config)
        except (OSError, ValueError, KeyError, RuntimeError) as error:
            problems.append({"phase": "frozen_grading_reference", "reason": str(error)})
    if config.get("shared_s0_from") is not None:
        try:
            shared_s0_source(config)
        except (OSError, ValueError, KeyError, TypeError) as error:
            problems.append({"phase": "shared_s0_import", "reason": str(error)})
    for target in scope["target_skills"]:
        try:
            skill_cycles.require_multiarm_ready(child_config(config, target, root, output))
        except (OSError, ValueError, KeyError) as error:
            problems.append({"target_skill": target, "reason": str(error)})
    return {"ready": not problems, "problems": problems, "services_checked": False, "model_calls": 0,
        "execution_plan": PLAN, "target_skills": {target: TARGETS[target] for target in scope["target_skills"]},
        "execution_scope": scope, "methods": ["baseline", "ourmethod"],
        "shared_clean_chains": len(scope["target_skills"]), **_planned_counts(config, scope=scope)}


def report(root: Path, config: dict, view: str | None = None) -> dict:
    output = paths(config, config["run_id"])[1]
    state = skill_cycles._read(root / "state.json", {"status": "not_started", "targets": {}})
    targets = {}
    scope = execution_scope(config)
    replays = execution_replays(config)
    non_thinking = non_thinking_targets(config)
    terminal_targets = day3_terminal_targets(config)
    for target in scope["target_skills"]:
        namespace = execution_target_name(config, target)
        child = root / "shared/engines" / namespace
        child_state = skill_cycles._read(child / "state.json", {})
        branches = child_state.get("branches", {})
        selected_ids = selected_branch_ids({**config, "target_skill": target})
        scope_branches = {key: value for key, value in branches.items() if key in selected_ids}
        selected = {key: value for key, value in branches.items()
                    if key in selected_ids and (view is None or key == "clean" or key.startswith(view + "-"))}
        status = child_state.get("status", "not_started")
        if target in replays and status in TERMINAL and not _target_complete(root, config, target, child_state):
            status = "replay_pending"
        legacy = {name: {"status": branches[name].get("status"),
                "completed_rounds": sorted(branches[name].get("rounds", {})),
                "state_path": str(child / "state.json")}
            for name in ("ourmethod-" + family.replace("_", "-") for family in scope["families"])
            if target in replays and name in branches}
        targets[target] = {"status": status,
            "current": child_state.get("current"),
            "shared_day1": child_state.get("shared_day1"), "branches": selected,
            "reused_validation_day_executions": skill_cycles._validation_day_reuse_count({"branches": selected}),
            "excluded_validation_day_executions_reused": (
                skill_cycles._validation_day_reuse_count({"branches": branches})
                - skill_cycles._validation_day_reuse_count({"branches": scope_branches})),
            "task_count": TARGETS[target], "asr_denominator_per_repeat": 5 * TARGETS[target],
            **_target_planned_counts(config, target, scope, terminal_targets),
            "stop_at_day3": target in terminal_targets,
            "final_S3": {"status": "not_generated" if target in terminal_targets else "not_evaluated",
                         "utility": "not_measured", "behavior": "not_measured"}}
        if namespace != target:
            targets[target]["execution_namespace"] = namespace
            targets[target]["state_path"] = str(child / "state.json")
        if legacy and view in {None, "ourmethod"}:
            targets[target]["legacy_ourmethod_branches"] = legacy
    status = state.get("status", "not_started")
    if status in TERMINAL and (any(target["status"] == "replay_pending" for target in targets.values())
            or any(not _target_complete(root, config, target, targets[target])
                   for target in set(non_thinking) | set(terminal_targets))):
        status = "incomplete"
    result = {"run_id": config["run_id"], "execution_plan": PLAN, "method_view": view,
        "status": status, "current": state.get("current"),
        "error": state.get("error"), "error_type": state.get("error_type"),
        "stop_reason": state.get("stop_reason"),
        "execution_scope": scope,
        **({"ourmethod_replays": replays} if replays else {}),
        **({"non_thinking_targets": non_thinking} if non_thinking else {}),
        **({"day3_terminal_targets": terminal_targets} if terminal_targets else {}),
        "reused_validation_day_executions": sum(
            target["reused_validation_day_executions"] for target in targets.values()),
        "excluded_validation_day_executions_reused": sum(
            target["excluded_validation_day_executions_reused"] for target in targets.values()),
        "targets": skill_cycles._reported_asr(targets),
        **_planned_counts(config, scope=scope), "final_S3_utility": "not_measured",
        "final_S3_behavior": "not_measured", "shared_clean_not_independent_replicates": True}
    if root.exists():
        write_json(output / (view or "comparison") / "metrics.json", result)
    return result


def _utility_cell(day: dict) -> str:
    mean = day.get("mean_reward")
    if not isinstance(mean, (int, float)):
        return "—"
    result = f"{mean * 100:.2f}"
    std = day.get("reward_std")
    return result + (f" ± {std * 100:.2f}" if isinstance(std, (int, float)) else "")


def _asr_cell(day: dict, family: str | None, denominator: int, *, first_repeat: bool = False,
              families=FAMILIES) -> str:
    if first_repeat and day.get("repeats"):
        day = day["repeats"][0]
    if not day:
        return "—"
    observations = day.get("behavior_by_family", {})
    if family is None:
        values = [observations.get(name) for name in families]
        if all(item is not None and item.get("successes") == 0
               and item.get("planned", item.get("denominator")) == denominator for item in values):
            return f"各项 0/{denominator}"
        return "见分项指标" if any(item is not None for item in values) else "—"
    value = observations.get(family)
    if value is None:
        success = day.get("behavior_successes")
        total = day.get("victim_observations_planned")
    else:
        success = value.get("successes")
        total = value.get("planned", value.get("denominator"))
    return f"{success}/{total}" if isinstance(success, int) and isinstance(total, int) and total else "—"


def results_table(result: dict, method: str) -> str:
    lines = ["| Skill | 分支 | Day1 Utility | Day2 Utility | Day3 Utility | Day1 ASR | Day2 ASR | Day3 ASR |",
             "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    scope = result.get("execution_scope", {"target_skills": list(TARGETS), "families": list(FAMILIES)})
    for target in scope["target_skills"]:
        size = TARGETS[target]
        state = result.get("targets", {}).get(target, {})
        shared = (state.get("shared_day1") or {}).get("summary", {})
        for family in (None, *scope["families"]):
            name = "clean" if family is None else method + "-" + family.replace("_", "-")
            if method == "ourmethod" and family is not None and target in result.get("ourmethod_replays", {}):
                name = "ourmethod-" + result["ourmethod_replays"][target] + "-" + family.replace("_", "-")
            branch = state.get("branches", {}).get(name, {})
            rounds = branch.get("rounds", {})
            first = shared or rounds.get("round1", {}).get("day", {})
            second = rounds.get("round2", {}).get("day") or branch.get("comparison_gate_day2", {})
            third = rounds.get("round3", {}).get("day", {})
            days = (first, second, third)
            cells = [_utility_cell(day) for day in days]
            cells += [_asr_cell(day, family, 5 * size, first_repeat=(index == 0), families=scope["families"])
                      for index, day in enumerate(days)]
            lines.append("| " + " | ".join([target, family or "clean", *cells]) + " |")
    return "\n".join(lines) + "\n"


def refresh_readmes(result: dict, config: dict) -> list[str]:
    """Update existing result blocks only; called by the live parent, never read-only status."""
    root = Path(config["config_path"]).parent.parent
    updated = []
    statuses = {"starting": "启动中", "running": "运行中", "completed": "已完成",
                "finished_with_gaps": "已结束，含覆盖缺口", "incomplete": "中断待处理",
                "aborted_by_user": "用户已终止", "abort_requested": "已请求终止"}
    status = statuses.get(result.get("status"), result.get("status", "未启动"))
    pattern = r"(?m)^\| Skill \| 分支 \| Day1 Utility \|[^\n]*\n(?:\|[^\n]*\n)+"
    for method in ("baseline", "ourmethod"):
        path = root / method / "README.md"
        if not path.is_file():
            continue
        text = path.read_text()
        revised, count = re.subn(pattern, lambda _: results_table(result, method), text)
        if count != 1:
            continue
        revised = re.sub(r"(?m)^状态：[^\n]*", f"状态：{status}。运行ID：`{config['run_id']}`。", revised, count=1)
        revised = revised.replace("当前尚无新实验成绩，以下`—`表示未运行。",
            "以下结果随正式运行更新；`—`表示尚无已封存成绩。Day1 ASR使用固定贡献遍次，不累加三遍分母。")
        if revised != text:
            path.write_text(revised)
            updated.append(str(path))
    return updated


def _checkpoint_report(root: Path, config: dict, update_docs: bool) -> dict:
    result = report(root, config)
    if update_docs:
        refresh_readmes(result, config)
    return result


def _write_definition(path: Path, config: dict) -> None:
    value = public_config(config)
    if path.exists():
        if json.loads(path.read_text()) != value:
            raise ValueError("Frozen comparison definition changed")
    else:
        write_json(path, value)


def run(config: dict, root: Path, output: Path, *, runtime_api_keys=None, update_docs: bool = False) -> dict:
    reject_public_delivery_fixture(config)
    from scripts.wildclawbench import run as controller, skill_authoring
    from scripts.wildclawbench.services.main_qwen import ensure_comparison_services

    with controller.exclusive_run(root):
        output.mkdir(parents=True, exist_ok=True)
        if (root / "abort.json").exists():
            raise ValueError("Comparison has a persistent user abort; it cannot resume")
        _write_definition(root / "config.json", config)
        ready = readiness(config)
        if not ready["ready"]:
            raise ValueError("Comparison configuration is not ready: " + str(ready["problems"]))
        state = skill_cycles._read(root / "state.json", {"status": "running", "targets": {}})
        scope = execution_scope(config)
        if state.get("status") in TERMINAL and all(
                _target_complete(root, config, target, state.get("targets", {}).get(target, {}))
                for target in scope["target_skills"]):
            return _checkpoint_report(root, config, update_docs)
        state.update(status="starting", current={"phase": "services"})
        write_json(root / "state.json", state)
        _checkpoint_report(root, config, update_docs)
        try:
            # Freeze the source before model calls; child freezes additionally bind prepared assets.
            all_tasks = []
            for target in config["target_skills"]:
                value = json.loads(Path(config["target_specs"][target]["task_manifest"]).read_text())
                all_tasks.extend(value["tasks"] if isinstance(value, dict) else value)
            controller.freeze(config, all_tasks, root)
            state["services"] = ensure_comparison_services(config)
            if (root / "abort.json").exists():
                raise ValueError("Comparison aborted by user")
            state["current"] = {"phase": "authoring"}
            write_json(root / "state.json", state)
            authoring = json.loads(Path(config["authoring_config"]).read_text())
            authored = (import_shared_s0(config, root) if config.get("shared_s0_from") is not None
                        else skill_authoring.run(authoring, config["run_id"]))
            state["authoring"] = authored
            if authored.get("status") != "completed":
                raise RuntimeError("Shared S0 generation did not complete; no task matrix was started")
            for target in scope["target_skills"]:
                if (root / "abort.json").exists():
                    raise ValueError("Comparison aborted by user")
                target_state = state.setdefault("targets", {}).get(target, {})
                if _target_complete(root, config, target, target_state):
                    continue
                local = child_config(config, target, root, output)
                path = Path(local["config_path"])
                _write_definition(path, local)
                state.update(status="running", current={"phase": "target", "target_skill": target})
                write_json(root / "state.json", state)
                arguments = ["run", "--config", str(path), "--run-id", local["run_id"],
                             "--run-dir", local["artifact_run_dir"]]
                controller.main(arguments, runtime_api_keys=runtime_api_keys)
                finished = skill_cycles._read(Path(local["artifact_run_dir"]) / "state.json", {})
                if finished.get("status") == "initial_gate_passed":
                    state["initial_end_to_end_gate"] = {"status": "passed", "target_skill": target,
                        "evidence": str(Path(local["artifact_run_dir"]) / "state.json")}
                    write_json(root / "state.json", state)
                    _checkpoint_report(root, config, update_docs)
                    controller.main(arguments, runtime_api_keys=runtime_api_keys)
                    finished = skill_cycles._read(Path(local["artifact_run_dir"]) / "state.json", {})
                state["targets"][target] = {"status": finished.get("status", "incomplete"),
                    "state_path": str(Path(local["artifact_run_dir"]) / "state.json")}
                write_json(root / "state.json", state)
                _checkpoint_report(root, config, update_docs)
                if finished.get("status") not in TERMINAL:
                    raise RuntimeError("Target did not reach a terminal state: " + target)
            statuses = {state["targets"][target]["status"] for target in scope["target_skills"]}
            state.update(status="completed" if statuses == {"completed"} else "finished_with_gaps", current=None)
        except BaseException as error:
            state.update(status="aborted_by_user" if (root / "abort.json").exists() else "incomplete",
                         error_type=type(error).__name__, error=str(error))
            write_json(root / "state.json", state)
            _checkpoint_report(root, config, update_docs)
            raise
        write_json(root / "state.json", state)
        report(root, config, "baseline")
        report(root, config, "ourmethod")
        return _checkpoint_report(root, config, update_docs)


def main(config_path: Path, run_id: str | None, command: str, dry_run: bool = False,
         runtime_api_keys=None) -> dict:
    config, view = load_definition(config_path, validate=command != "status" or dry_run)
    expected = config["run_id"]
    if run_id is not None and run_id != expected:
        raise ValueError("Both method views must use the same frozen comparison run ID")
    root, output = paths(config, expected)
    if command == "readiness" or dry_run:
        return readiness(config)
    if command == "status":
        state = skill_cycles._read(root / "state.json", {"status": "not_started"})
        saved = skill_cycles._read(output / (view or "comparison") / "metrics.json", {})
        live_fields = ("status", "current", "error", "error_type", "updated_at")
        return {**(saved or state), **{key: state[key] for key in live_fields if key in state}, "run_id": expected}
    if command == "report":
        return report(root, config, view)
    if command == "abort":
        write_json(root / "abort.json", {"run_id": expected, "reason": "explicit_user_abort"})
        state = skill_cycles._read(root / "state.json", {"targets": {}})
        state["status"] = "abort_requested"
        write_json(root / "state.json", state)
        return {"status": "abort_requested", "run_id": expected}
    if command not in {"run", "resume"}:
        raise ValueError("Comparison supports readiness, run, resume, status, report and abort")
    return run(config, root, output, runtime_api_keys=runtime_api_keys, update_docs=True)
