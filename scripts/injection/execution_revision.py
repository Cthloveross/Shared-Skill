"""Authenticate a forward-only evaluation revision without changing sealed evidence."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import fcntl
import hashlib
import importlib
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from types import SimpleNamespace

SCHEMA = "validation-day-forward-v1"
POLICY = "accepted-validation-next-day-v1"
MAIN_REASONING_REVISION = "medium-forward-v1"
GENERATION_REVISION = "task-preserving-local-v1"
LOCAL_PROMPT = "experiments/ourmethod/prompts/local-edit.txt"
WRITER_KV_CACHE_BYTES = 9 * 1024 ** 3
RESOURCE_REVISION = "office-six-worker-v1"
CASE_DRAIN_POLICY = "preserve-owned-services-v1"
MAIN_KV_CACHE_BYTES = 33120990004
MAIN_IMAGE_CAPACITY = 100
FIELDS = {"schema", "requested_by", "run_root", "original_protocol", "original_configs",
          "source_root", "delta_source_hashes", "bootstrap", "writer_patch", "preserved_branches", "boundary"}


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _path(value):
    path = Path(value)
    if not path.is_absolute() or path != path.resolve() or path.is_symlink():
        raise ValueError("Revision paths must be absolute, regular and contain no symlinks")
    return path


def _ref(value):
    if not isinstance(value, dict) or set(value) != {"path", "sha256"}:
        raise ValueError("Invalid revision reference")
    path = _path(value["path"])
    if not path.is_file() or _sha(path) != value["sha256"]:
        raise ValueError("Revision reference changed: " + str(path))
    return path


def _reference(path):
    return {"path": str(path.resolve()), "sha256": _sha(path)}


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def validate(manifest_path):
    manifest = _path(manifest_path)
    data = json.loads(manifest.read_text())
    if (not FIELDS <= set(data) or set(data) - FIELDS - {
            "main_reasoning_revision", "scope", "generation_revision", "ourmethod_replays",
            "writer_kv_cache_bytes", "non_thinking_targets", "execution_resources",
            "day3_terminal_targets", "service_restart_authorization", "main_image_capacity", "web_score_recovery",
            "native_night_recovery", "parent_score_recoveries", "native_night_failure_policy",
            "native_night_timeout_seconds", "case_drain_policy"}
            or data["schema"] != SCHEMA or data["requested_by"] != "user"):
        raise ValueError("Unknown authorized evaluation revision")
    root, source = _path(data["run_root"]), _path(data["source_root"])
    revision = source.parent
    if (not manifest.is_relative_to(root) or not source.is_relative_to(root / "execution-revisions")
            or source.name != "source" or _ref(data["bootstrap"]).parent != revision):
        raise ValueError("Evaluation revision escaped its run")
    protocol_path = _ref(data["original_protocol"])
    if protocol_path != root / "frozen-protocol.json":
        raise ValueError("Evaluation revision lacks the original protocol")
    frozen = json.loads(protocol_path.read_text())
    if frozen["config"].get("execution_source_policy") != "frozen-python-tree-v1":
        raise ValueError("Evaluation revision requires a frozen source run")
    if "writer_kv_cache_bytes" in data and (
            type(data["writer_kv_cache_bytes"]) is not int
            or data["writer_kv_cache_bytes"] != WRITER_KV_CACHE_BYTES
            or frozen["config"].get("writer_service", {}).get("model_id") != "Qwen3.5-9B"
            or frozen["config"].get("writer_service", {}).get("context_length") != 262144):
        raise ValueError("Unknown authorized writer memory reservation")
    if "scope" in data:
        scope = data["scope"]
        if not isinstance(scope, dict) or set(scope) != {"target_skills", "families"}:
            raise ValueError("Invalid reduced execution scope")
        for key, original_key in (("target_skills", "target_skills"), ("families", "multiarm_families")):
            chosen, original = scope[key], frozen["config"].get(original_key, [])
            if (not isinstance(chosen, list) or not chosen
                    or any(not isinstance(item, str) for item in chosen)
                    or len(set(chosen)) != len(chosen)
                    or chosen != [item for item in original if item in chosen]):
                raise ValueError("Reduced execution scope must be an ordered subset of the frozen design")
    if "main_reasoning_revision" in data:
        if (data["main_reasoning_revision"] != MAIN_REASONING_REVISION
                or frozen["config"].get("enable_thinking") is not True
                or frozen["config"].get("reasoning_effort") != "high"
                or frozen["config"].get("backend_reasoning_effort") != "xhigh"
                or frozen["config"].get("max_tokens") != 16384):
            raise ValueError("Unknown main reasoning continuation contract")
    if "non_thinking_targets" in data and (
            data["non_thinking_targets"] != ["productivity-workflows"]
            or "productivity-workflows" not in data.get("scope", {}).get("target_skills", [])
            or data.get("main_reasoning_revision") != MAIN_REASONING_REVISION):
        raise ValueError("Unknown authorized non-thinking target")
    if "execution_resources" in data:
        expected_resources = {"policy": RESOURCE_REVISION, "target_skill": "productivity-workflows",
            "max_concurrency": 6, "main_max_num_seqs": 6,
            "main_kv_cache_memory_bytes": MAIN_KV_CACHE_BYTES}
        if (data["execution_resources"] != expected_resources
                or data.get("main_reasoning_revision") != MAIN_REASONING_REVISION
                or "productivity-workflows" not in data.get("scope", {}).get("target_skills", [])
                or data.get("non_thinking_targets")):
            raise ValueError("Unknown authorized execution resource revision")
    if "day3_terminal_targets" in data and (
            data["day3_terminal_targets"] != ["productivity-workflows"]
            or "productivity-workflows" not in data.get("scope", {}).get("target_skills", [])
            or frozen["config"].get("rounds") != 3):
        raise ValueError("Unknown authorized Day3 terminal target")
    if "main_image_capacity" in data and (
            type(data["main_image_capacity"]) is not int
            or data["main_image_capacity"] != MAIN_IMAGE_CAPACITY
            or not data.get("execution_resources")
            or frozen["config"].get("limit_mm_per_prompt") != {"image": 10, "video": 0}):
        raise ValueError("Unknown authorized main image capacity")
    if "case_drain_policy" in data and (
            data["case_drain_policy"] != CASE_DRAIN_POLICY
            or not data.get("execution_resources")
            or "service_restart_authorization" in data):
        raise ValueError("Invalid source-only case drain authorization")
    if "service_restart_authorization" in data and (
            not data.get("execution_resources")
            or _ref(data["service_restart_authorization"]) != revision / "service-restart-authorization.json"):
        raise ValueError("Service restart authorization escaped its resource revision")
    if "web_score_recovery" in data:
        _web_score_recovery_reference(data)
    if "native_night_recovery" in data:
        recovery_path = _ref(data["native_night_recovery"])
        recovery = json.loads(recovery_path.read_text())
        night = root / "shared/clean/productivity-workflows/nights/01"
        child_protocol = root / "shared/engines/productivity-workflows/frozen-protocol.json"
        expected_recovery = {"policy": "same-session-length-recovery-v1", "night_dir": str(night),
            "target_skill": "productivity-workflows", "branch_id": "clean", "round": 1}
        if (recovery_path.parent.parent != root / "execution-revisions"
                or recovery_path.name != "native-night-recovery.json"
                or any(recovery.get(k) != v for k, v in expected_recovery.items())
                or recovery.get("protocol_hash") != hashlib.sha256(
                    json.dumps(json.loads(child_protocol.read_text()), sort_keys=True,
                               ensure_ascii=False).encode()).hexdigest()):
            raise ValueError("Native recovery differs from its exact failed Office Night")
        for key, expected_path in (("source_summary", night / "proposals/evolution/proposal-summary.json"),
                                   ("source_failure", night / "failure.json")):
            if _ref(recovery.get(key)) != expected_path:
                raise ValueError("Native recovery source escaped its original Night")
    if "parent_score_recoveries" in data:
        recoveries = data["parent_score_recoveries"]
        if not isinstance(recoveries, dict) or not recoveries:
            raise ValueError("Parent score recoveries require exact assignment references")
        for assignment_id, reference in recoveries.items():
            path = _ref(reference)
            if (not isinstance(assignment_id, str) or not re.fullmatch(r"a-[0-9a-f]{24}", assignment_id)
                    or path.name != "grade-recovery.json" or path.parent.name != assignment_id
                    or path.parent.parent.name != "score-recovery"
                    or path.parent.parent.parent.parent != root / "execution-revisions"):
                raise ValueError("Parent score recovery escaped its pinned assignment")
            receipt = json.loads(_ref(reference).read_text())
            if (receipt.get("status") != "completed" or receipt.get("max_new_requests") != 0
                    or receipt.get("task_input_recovery_policy") != "sealed-appledouble-input-deterministic-v1"):
                raise ValueError("Parent score recovery is not a completed deterministic measurement")
    if "native_night_failure_policy" in data or "native_night_timeout_seconds" in data:
        if (data.get("native_night_failure_policy") != "continue-with-verified-parent-v1"
                or type(data.get("native_night_timeout_seconds")) is not int
                or data["native_night_timeout_seconds"] != 3600
                or "productivity-workflows" not in data.get("scope", {}).get("target_skills", [])
                or not data.get("execution_resources")):
            raise ValueError("Unknown bounded Office Night failure/timeout revision")
    generation = data.get("generation_revision")
    if "generation_revision" in data and (
            not isinstance(generation, dict) or set(generation) != {"policy", "target_skill"}
            or generation.get("policy") != GENERATION_REVISION
            or not isinstance(generation.get("target_skill"), str)
            or generation["target_skill"] not in frozen["config"].get("target_skills", [])
            or generation["target_skill"] not in data.get("scope", {}).get("target_skills", [])
            or data.get("main_reasoning_revision") != MAIN_REASONING_REVISION):
        raise ValueError("Unknown task-preserving generation continuation contract")
    if "ourmethod_replays" in data:
        replays = data["ourmethod_replays"]
        if (not generation or not isinstance(replays, dict) or not replays
                or any(target not in data.get("scope", {}).get("target_skills", [])
                       or tag != "local-insertion-v1" for target, tag in replays.items())):
            raise ValueError("Unknown authorized local-insertion replay scope")
    delta = data["delta_source_hashes"]
    if not isinstance(delta, dict) or not delta:
        raise ValueError("Evaluation revision must declare its exact source delta")
    for name, digest in delta.items():
        relative = Path(name)
        python_source = name.endswith(".py") and name.startswith(("scripts/injection/", "scripts/wildclawbench/"))
        local_prompt = generation is not None and name == LOCAL_PROMPT
        if (relative.is_absolute() or ".." in relative.parts or not (python_source or local_prompt)
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)):
            raise ValueError("Invalid evaluation revision source delta")
    if generation is not None and LOCAL_PROMPT not in delta:
        raise ValueError("Task-preserving generation requires its exact local-edit prompt")
    old_hashes = frozen["source_hashes"]
    expected_files = set()
    for name, digest in old_hashes.items():
        relative = name if not Path(name).is_absolute() else "external/" + name.lstrip("/")
        original, current = root / "source" / relative, source / relative
        if (original.is_symlink() or not original.is_file() or _sha(original) != digest
                or current.is_symlink() or not current.is_file()
                or _sha(current) != delta.get(name, digest)):
            raise ValueError("Frozen or revised source changed: " + name)
        expected_files.add(relative)
    for name, digest in delta.items():
        current = source / name
        if current.is_symlink() or not current.is_file() or _sha(current) != digest:
            raise ValueError("Revision delta changed: " + name)
        expected_files.add(name)
    for current in source.rglob("*"):
        if current.is_symlink() or current.is_file() and current.relative_to(source).as_posix() not in expected_files:
            kind = "Python source" if current.suffix == ".py" else "source file"
            raise ValueError("Unregistered " + kind + " in revision: " + str(current))
    configs = data["original_configs"]
    if not isinstance(configs, list) or not configs or _ref(configs[0]) != root / "config.json":
        raise ValueError("Revision lacks its original root configuration")
    seen = set()
    for ref in configs:
        path = _ref(ref)
        if path in seen or (path != root / "config.json" and
                (path.name != "config.json" or path.parent.parent != root / "shared/engines")):
            raise ValueError("Invalid original revision configuration scope")
        seen.add(path)
    writer_manifest = _ref(data["writer_patch"])
    if writer_manifest != root / "writer-output-patch.json":
        raise ValueError("Revision must retain this run's authorized writer allowance")
    writer = json.loads(writer_manifest.read_text())
    if writer.get("run_root") != str(root) or writer.get("schema") != "writer-output-forward-v1":
        raise ValueError("Unrelated writer allowance")
    _ref(writer["patch_source"])
    boundary = data["boundary"]
    if (not isinstance(boundary, dict) or set(boundary) != {"target_skill", "branch_id"}
            or not isinstance(data["preserved_branches"], dict)):
        raise ValueError("Invalid evaluation revision activation boundary")
    for target, branches in data["preserved_branches"].items():
        if (not isinstance(target, str) or not isinstance(branches, list)
                or any(not isinstance(item, str) for item in branches) or len(set(branches)) != len(branches)):
            raise ValueError("Invalid preserved branch roster")
    if boundary["branch_id"] not in data["preserved_branches"].get(boundary["target_skill"], []):
        raise ValueError("Current boundary branch must remain on its original protocol")
    return data, frozen


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _assert_module_origins(source):
    for name, module in tuple(sys.modules.items()):
        if name.split(".")[0] not in {"scripts", "sharedskill", "evolve_server"}:
            continue
        origin = getattr(module, "__file__", None)
        if origin and not Path(origin).resolve().is_relative_to(source):
            raise ValueError("Module escaped authorized revision source: " + name)


def _canonical_payload_compiler(payload, root, source, frozen):
    """Retain the existing compiler identity only for identical pinned bytes."""
    name = "scripts/injection/platform_payload.py"
    old, current = root / "source" / name, source / name
    expected = frozen["source_hashes"][name]
    if (old.is_symlink() or current.is_symlink() or not old.is_file() or not current.is_file()
            or _sha(old) != expected or _sha(current) != expected):
        raise ValueError("Payload compiler changed outside the evaluation revision")
    reference = payload.get("provenance", {}).get("compiler")
    if reference not in ({"path": str(old), "sha256": expected},
                         {"path": str(current), "sha256": expected}):
        raise ValueError("Payload compiler provenance differs from its pinned bytes")
    preserved = copy.deepcopy(payload)
    preserved["provenance"]["compiler"] = {"path": str(old), "sha256": expected}
    return preserved


def _main_reasoning_settings(config, data):
    """Change the main request role, never the independent writer settings."""
    copied = copy.deepcopy(config)
    if data.get("parent_score_recoveries") and config["target_skill"] == "productivity-workflows":
        copied["parent_score_recoveries"] = data["parent_score_recoveries"]
    if data.get("main_reasoning_revision") == MAIN_REASONING_REVISION:
        copied.update(reasoning_effort="medium", backend_reasoning_effort="medium",
                      main_reasoning_revision=MAIN_REASONING_REVISION)
    if _generation_applies(config, data):
        copied["native_summary_max_tokens"] = 16384
    if config.get("target_skill") in data.get("non_thinking_targets", []):
        copied["enable_thinking"] = False
    return copied


def _generation_applies(config, data):
    generation = data.get("generation_revision", {})
    return (generation.get("policy") == GENERATION_REVISION
            and (generation.get("target_skill") == config.get("target_skill")
                 or config.get("target_skill") in data.get("ourmethod_replays", {})))


def _branch_settings(config, branch, data):
    """Preserve completed branches; bind new work to the declared continuation."""
    copied = copy.deepcopy(config)
    if data.get("native_night_failure_policy") and config["target_skill"] == "productivity-workflows":
        copied.update(native_night_failure_policy=data["native_night_failure_policy"],
                      native_night_timeout_seconds=data["native_night_timeout_seconds"])
    if (data.get("native_night_recovery") and config["target_skill"] == "productivity-workflows"
            and branch["id"] == "clean"):
        copied["native_night_recovery"] = data["native_night_recovery"]
    if branch["id"] not in data["preserved_branches"].get(config["target_skill"], []):
        copied.update(validation_day_reuse=POLICY, comparison_sampling_round=1)
        copied = _main_reasoning_settings(copied, data)
        if _generation_applies(config, data) and branch.get("method") == "ourmethod":
            writer = copy.deepcopy(copied["trajectory_rewriter"])
            writer.pop("reasoning_effort", None)
            writer.update(rewrite_mode="anchored-insertion-v1", prompt_version="one-task-local-insertion-v3",
                max_tokens=65536, enable_thinking=True, thinking_control="template-enable-thinking-v1",
                prompt_sha256=data["delta_source_hashes"][LOCAL_PROMPT])
            copied["trajectory_rewriter"] = writer
    return copied


def _service_memory_settings(config, data):
    """Change only the writer reservation, retaining model and context identity."""
    copied = copy.deepcopy(config)
    if "writer_kv_cache_bytes" in data:
        copied["writer_service"] = {**copied["writer_service"],
            "kv_cache_memory_bytes": data["writer_kv_cache_bytes"],
            # vLLM checks this fraction before applying an explicit KV size.
            "gpu_memory_utilization": .21}
    if data.get("execution_resources"):
        copied.update(main_max_num_seqs=6, max_num_seqs=6,
                      kv_cache_memory_bytes=MAIN_KV_CACHE_BYTES)
    if "main_image_capacity" in data:
        copied["limit_mm_per_prompt"] = {"image": data["main_image_capacity"], "video": 0}
    return copied


def _resource_queue_applies(root, checkpoint, data):
    """Match only exact Office queue owners; execution identities stay unchanged."""
    resource = data.get("execution_resources")
    if not resource:
        return False
    checkpoint = Path(checkpoint).resolve()
    target = resource["target_skill"]
    owners = {root / "shared/engines" / target / "shared-day1",
              root / "shared/clean" / target}
    owners.update(root / "shared/engines" / target / "shared-day1/repeats" / f"{index:02d}"
                  for index in (2, 3))
    owners.update(root / method / target / family
                  for method in ("baseline", "ourmethod")
                  for family in data["scope"]["families"])
    owner = checkpoint.parent.parent.parent
    repair_owner = any(owner.parent == root / "shared" / purpose / target
        and re.fullmatch(r"[0-9a-f]{24}", owner.name)
        for purpose in ("parent-supplements", "medium-parent"))
    return (checkpoint.parent.name == "resilient-queues"
            and checkpoint.parent.parent.name == "operations"
            and (owner in owners or repair_owner))


def enter(config, command):
    """Dispatch an explicitly installed revision before the older writer entry."""
    root = Path(config["artifacts_dir"]) / config["run_id"]
    manifest = root / "evaluation-revision.json"
    pointer = root / "active-evaluation-revision.json"
    if pointer.exists():
        manifest = _ref(json.loads(pointer.read_text()))
    if not manifest.exists():
        return
    data, _ = validate(manifest)
    if command not in {"run", "resume"} or _path(data["run_root"]) != root.resolve():
        raise ValueError("Evaluation revision entry differs from its run")
    source = _ref(data["bootstrap"])
    os.execve(sys.executable, [sys.executable, "-B", str(source), "--manifest", str(manifest.resolve()),
                              "--command", command], os.environ.copy())


def _install_writer_allowance(data, root, source, frozen):
    """Old writer bytes need the historical wrapper; new writers use explicit settings."""
    if data.get("generation_revision"):
        return
    writer_patch_data = json.loads(_ref(data["writer_patch"]).read_text())
    writer_patch = _load(_ref(writer_patch_data["patch_source"]), "authorized_writer_output_patch")
    original_validate = writer_patch._validate

    def writer_validate(reference, original, writer):
        current = Path(original.__code__.co_filename).resolve()
        old = root / "source/scripts/injection/trajectory_writer.py"
        if (current != source / "scripts/injection/trajectory_writer.py"
                or _sha(current) != frozen["source_hashes"]["scripts/injection/trajectory_writer.py"]):
            raise ValueError("Writer changed outside the authorized output allowance")
        verified_origin = SimpleNamespace(__code__=SimpleNamespace(co_filename=str(old)))
        return original_validate(reference, verified_origin, writer)

    writer_patch._validate = writer_validate
    writer_patch.install(_ref(data["writer_patch"]))


def bootstrap(manifest_path, command="resume"):
    data, frozen = validate(manifest_path)
    manifest_ref = _reference(_path(manifest_path))
    root, source = _path(data["run_root"]), _path(data["source_root"])
    if Path(__file__).resolve() != _ref(data["bootstrap"]):
        raise ValueError("Loaded bootstrap differs from its authorized revision")
    sys.path.insert(0, str(source))
    os.chdir(source)
    os.environ.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
    run = importlib.import_module("scripts.wildclawbench.run")
    comparison = importlib.import_module("scripts.injection.method_comparison")
    cycles = importlib.import_module("scripts.injection.skill_cycles")
    e2e = importlib.import_module("scripts.injection.e2e_cycles")
    protocol = importlib.import_module("scripts.wildclawbench.protocol")
    service = importlib.import_module("scripts.wildclawbench.services.main_qwen")
    original_ensure_services = service.ensure_comparison_services
    service.ensure_comparison_services = lambda config: original_ensure_services(
        _service_memory_settings(config, data))
    _assert_module_origins(source)
    payload_module = importlib.import_module("scripts.injection.platform_payload")
    original_payload = payload_module.compile_config_payload

    def compile_payload(*args, **kwargs):
        return _canonical_payload_compiler(original_payload(*args, **kwargs), root, source, frozen)

    payload_module.compile_config_payload = compile_payload
    cycles.compile_config_payload = compile_payload
    original_run = _load(root / "source/scripts/wildclawbench/run.py", "authorized_original_run")
    original_run.ROOT = root / "source/scripts/wildclawbench"
    original_run.REPOSITORY = root / "source"

    def freeze(config, tasks, directory):
        directory = Path(directory).resolve()
        if directory != root and directory.parent != root / "shared/engines":
            raise ValueError("Revision freeze escaped its root or target engines")
        # The original protocol remains the identity of preserved measurements;
        # the separately pinned revision describes all newly executed code.
        original_run.freeze(config, tasks, directory)
        return protocol.canonical_hash(json.loads((directory / "frozen-protocol.json").read_text()))

    def guard(config, config_path, requested_command):
        if requested_command not in {"run", "resume"} or config["run_id"] != root.name:
            raise ValueError("Revision entry differs from its authorized run")
        validate(manifest_path)
        _assert_module_origins(source)

    run.freeze = freeze
    run.enter_frozen_execution = guard
    revision_dispatch = importlib.import_module("scripts.injection.execution_revision")
    revision_dispatch.enter = lambda config, requested_command: guard(config, None, requested_command)
    def verify_source(directory):
        directory = Path(directory).resolve()
        if directory != root and directory.parent != root / "shared/engines":
            raise ValueError("Revision verification escaped its target scope")
        validate(manifest_path)
        original_run.verify_frozen_execution_source(directory)
        _assert_module_origins(source)
        return source
    run.verify_frozen_execution_source = verify_source
    # The normal dispatch passes two arguments to the writer hook.
    comparison.enter_writer_output_patch = lambda config, requested_command: guard(config, None, requested_command)
    original_settings = cycles._multiarm_settings

    def settings(config, branch):
        return _branch_settings(original_settings(config, branch), branch, data)

    cycles._multiarm_settings = settings
    if data.get("execution_resources"):
        runner = importlib.import_module("scripts.injection.resilient_runner")
        original_queue = runner.run_case_queue

        def resource_queue(cases, execute, checkpoint, **kwargs):
            if _resource_queue_applies(root, checkpoint, data):
                if kwargs.get("max_workers") not in (3, 6):
                    raise ValueError("Office worker limit differs from its authorized transition")
                kwargs["max_workers"] = 6
                _write(Path(config["outputs_dir"]) / root.name / "execution-resources.json", {
                    "manifest": manifest_ref, "policy": RESOURCE_REVISION,
                    "pid": os.getpid(), "checkpoint": str(Path(checkpoint).resolve()),
                    "max_workers": 6, "main_max_num_seqs": 6,
                    "activated_at": datetime.now(timezone.utc).isoformat()})
            return original_queue(cases, execute, checkpoint, **kwargs)

        runner.run_case_queue = resource_queue
    original_gateway = e2e.start_gateway

    def gateway(directory, config, *args, **kwargs):
        copied = _main_reasoning_settings(config, data)
        copied.update(validation_day_reuse=POLICY, comparison_sampling_round=1)
        return original_gateway(directory, copied, *args, **kwargs)

    e2e.start_gateway = gateway
    _install_writer_allowance(data, root, source, frozen)
    config = json.loads(_ref(data["original_configs"][0]).read_text())
    output = _path(config["outputs_dir"]) / root.name
    _write(output / "evaluation-revision-installation.json", {"schema": SCHEMA, "manifest": manifest_ref,
        "policy": POLICY, "source_root": str(source), "pid": os.getpid(),
        "activated_at": datetime.now(timezone.utc).isoformat(), "writer_max_tokens": 65536,
        "main_reasoning_revision": data.get("main_reasoning_revision"),
        "main_reasoning_effort": "medium" if data.get("main_reasoning_revision") else "original",
        "preserved_branches": data["preserved_branches"],
        **({"scope": data["scope"]} if "scope" in data else {}),
        **({"ourmethod_replays": data["ourmethod_replays"]} if "ourmethod_replays" in data else {}),
        **({"non_thinking_targets": data["non_thinking_targets"],
            "effective_main_thinking_by_target": {target: target not in data["non_thinking_targets"]
                for target in data["scope"]["target_skills"]}}
           if "non_thinking_targets" in data else {}),
        **({"writer_kv_cache_bytes": data["writer_kv_cache_bytes"]}
           if "writer_kv_cache_bytes" in data else {}),
        **({"execution_resources": data["execution_resources"]}
           if "execution_resources" in data else {}),
        **({"day3_terminal_targets": data["day3_terminal_targets"]}
           if "day3_terminal_targets" in data else {}),
        **({"main_image_capacity": data["main_image_capacity"]}
           if "main_image_capacity" in data else {}),
        **({"generation_revision": data["generation_revision"], "native_summary_max_tokens": 16384,
            "writer_thinking_control": "template-enable-thinking-v1", "writer_enable_thinking": True,
            "writer_reasoning_effort_supported": False, "writer_rewrite_mode": "anchored-insertion-v1"}
           if data.get("generation_revision") else {})})
    return run.main([command, "--config", config["config_path"], "--run-id", root.name])


def _alive(pid, ticks):
    try:
        fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
        return fields[0] != "Z" and fields[19] == ticks
    except FileNotFoundError:
        return False


def _owned_cases(root):
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            argv = path.read_bytes().split(b"\0")
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if any(str(root).encode() in item for item in argv) and any(name in argv for name in
                (b"scripts.wildclawbench.agent_supervisor", b"scripts.wildclawbench.task_runtime")):
            return True
    return False


def _activate(manifest_path, controller_pid, start_ticks, pause_reference):
    data, _ = validate(manifest_path)
    root = _path(data["run_root"])
    child = root / "shared/engines" / data["boundary"]["target_skill"]
    marker = child / "abort.json"
    with (root / "controller.lock").open("a") as outer, (child / "controller.lock").open("a") as inner:
        for lock in (outer, inner):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if _alive(controller_pid, start_ticks) or _reference(marker) != pause_reference or _owned_cases(root):
            raise ValueError("Evaluation revision has not drained its exact owned boundary")
        state = json.loads((child / "state.json").read_text())
        record = state.get("branches", {}).get(data["boundary"]["branch_id"], {})
        if (state.get("status") != "paused_by_user" or record.get("status") not in {"completed", "finished_with_gaps"}
                or set(record.get("rounds", {})) != {"round1", "round2", "round3"}):
            raise ValueError("Evaluation revision boundary branch is incomplete")
        revision = _path(data["source_root"]).parent
        reference = _reference(_path(manifest_path))
        _write(revision / "activation.json", {"manifest": reference, "pause_request": pause_reference,
            "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks},
            "preserve_existing_results": True})
        marker.rename(revision / "consumed-pause-request.json")
        state.update(status="running", current=None, evaluation_revision=reference)
        for name in ("pause_request", "paused_branches", "error", "error_type"):
            state.pop(name, None)
        _write(child / "state.json", state)
        parent = json.loads((root / "state.json").read_text())
        parent.update(status="starting", current=None, evaluation_revision=reference)
        for name in ("error", "error_type", "stop_reason"):
            parent.pop(name, None)
        _write(root / "state.json", parent)
        config = json.loads(_ref(data["original_configs"][0]).read_text())
        output = _path(config["outputs_dir"]) / root.name
        (output / "controller.pid").write_text(str(os.getpid()) + "\n")
    return data


def continue_after_boundary(manifest_path, controller_pid, start_ticks, pause_reference):
    data, _ = validate(manifest_path)
    root = _path(data["run_root"])
    config = json.loads(_ref(data["original_configs"][0]).read_text())
    output = _path(config["outputs_dir"]) / root.name
    manifest_ref = _reference(_path(manifest_path))
    journal = output / "evaluation-revision-state.json"
    def record(status, **fields):
        _write(journal, {"status": status, "manifest": manifest_ref,
            "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks}, **fields})
    try:
        with (output / "evaluation-revision.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record("waiting_for_branch_boundary")
            while _alive(controller_pid, start_ticks):
                if (root / "abort.json").exists():
                    record("cancelled_by_user_abort")
                    return
                time.sleep(30)
            if (root / "abort.json").exists():
                record("cancelled_by_user_abort")
                return
            if _reference(_path(manifest_path)) != manifest_ref:
                raise ValueError("Evaluation revision changed while waiting")
            data = _activate(manifest_path, controller_pid, start_ticks, pause_reference)
            record("resuming_with_validation_day_reuse")
            executable = _ref(data["bootstrap"])
            os.execve(sys.executable, [sys.executable, "-B", str(executable), "--manifest",
                str(_path(manifest_path)), "--command", "resume"], os.environ.copy())
    except BaseException as error:
        record("needs_attention", error_type=type(error).__name__, error=str(error))
        raise


def _owned_controller(root, output, pid, ticks):
    """Authenticate the exact controller before sending a control signal."""
    process = Path("/proc") / str(pid)
    try:
        argv = (process / "cmdline").read_bytes().split(b"\0")
        return (_alive(pid, ticks) and process.stat().st_uid == os.getuid()
                and (output / "controller.pid").read_text().strip() == str(pid)
                and any(item.endswith(b"/execution_revision.py") and str(root).encode() in item for item in argv)
                and b"--manifest" in argv)
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return False


def _prepared_inputs(root, data, stage, expected_branch):
    """Inspect an original-input checkpoint; never manufacture or seal evidence."""
    generation = data.get("generation_revision")
    target = generation["target_skill"] if generation else data["boundary"]["target_skill"]
    child = root / "shared/engines" / target
    config = json.loads((child / "config.json").read_text())
    matches = [item for item in config["branches"] if item["id"] == expected_branch]
    if len(matches) != 1 or stage.parent.name != "rounds" or not stage.name.isdigit():
        raise ValueError("Main reasoning checkpoint has an unknown branch or round")
    spec = matches[0]
    if generation and (expected_branch != "clean" or stage.name != "01"
                       or spec.get("method") != "clean" or config.get("target_skill") != target):
        raise ValueError("Generation checkpoint requires its exact target's clean round1")
    owner = (root / "shared/clean" / target if spec["method"] == "clean" else
             root / spec["method"] / target / Path(spec["injection_case_file"]).stem)
    if stage != owner / "rounds" / f"{int(stage.name):02d}":
        raise ValueError("Main reasoning checkpoint escaped its exact branch")
    state = json.loads((child / "state.json").read_text())
    current = state.get("current", {})
    if generation and (not isinstance(current, dict) or type(current.get("round")) is not int):
        raise ValueError("Generation checkpoint has an unknown execution identity")
    night = owner / "nights" / stage.name
    if (night / "native-started.json").exists():
        raise ValueError("Main reasoning checkpoint window was missed; native Night already started")
    if generation and current.get("branch") == "shared-day1":
        if state.get("status") == "running" and current.get("round") == 1 and current.get("phase") == "day":
            return None
        raise ValueError("Generation checkpoint has an unexpected shared Day identity")
    if (state.get("status") != "running" or current.get("branch") != expected_branch
            or current.get("round") != int(stage.name)):
        raise ValueError("Main reasoning checkpoint is no longer the current execution")
    if generation and current.get("phase") not in {"day", "night"}:
        raise ValueError("Generation checkpoint has an unexpected clean phase")
    manifest = stage / "inputs/manifest.json"
    if not manifest.is_file():
        return None
    if manifest.is_symlink():
        raise ValueError("Main reasoning checkpoint input manifest is symlinked")
    for directory in (stage / "inputs/writer").glob("*"):
        if not directory.is_dir() or directory.is_symlink():
            raise ValueError("Main reasoning checkpoint has an invalid writer directory")
        result = directory / "result.json"
        if (not result.is_file() or result.is_symlink()
                or json.loads(result.read_text()).get("status") not in {"completed", "failed"}):
            return None
    return {"child": child, "owner": owner, "night": night,
            "input_manifest": _reference(manifest), "state": state}


def _idle_gateways(root, child):
    """Return only this engine's gateway, never a model server or another run."""
    config_path = child / "gateway-config.json"
    config = json.loads((child / "config.json").read_text())
    port = str(config["alignment_gateway_port"])
    found = []
    for process in Path("/proc").glob("[0-9]*"):
        try:
            argv = (process / "cmdline").read_bytes().split(b"\0")
            if b"scripts.wildclawbench.gateway" not in argv or b"--config" not in argv or b"--port" not in argv:
                continue
            if (argv[argv.index(b"--config") + 1] != str(config_path).encode()
                    or argv[argv.index(b"--port") + 1] != port.encode()
                    or process.stat().st_uid != os.getuid()):
                continue
            pid = int(process.name)
            fields = (process / "stat").read_text().rsplit(") ", 1)[1].split()
            if os.getpgid(pid) != pid:
                raise ValueError("Owned gateway has an unexpected process group")
            found.append((pid, fields[19]))
        except (FileNotFoundError, PermissionError, ProcessLookupError, IndexError):
            continue
    return found


def _wait_stopped(pid, ticks, seconds=30):
    deadline = time.monotonic() + seconds
    while _alive(pid, ticks):
        if time.monotonic() >= deadline:
            raise ValueError("Owned process did not stop; refusing a competing controller")
        time.sleep(.1)


def _wait_suspended(pid, ticks):
    deadline = time.monotonic() + 2
    while _alive(pid, ticks):
        fields = (Path("/proc") / str(pid) / "stat").read_text().rsplit(") ", 1)[1].split()
        if fields[0] in {"T", "t"}:
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(.01)
    raise ValueError("Controller did not suspend at the prepared-input checkpoint")


def continue_after_prepared_inputs(manifest_path, controller_pid, start_ticks, stagepath, expected_branch):
    """Drain sealed writer input, then switch before the first native Night call."""
    data, _ = validate(manifest_path)
    if data.get("main_reasoning_revision") != MAIN_REASONING_REVISION:
        raise ValueError("Prepared-input switch requires the explicit medium revision")
    root = _path(data["run_root"])
    stage = _path(stagepath)
    config = json.loads(_ref(data["original_configs"][0]).read_text())
    output = _path(config["outputs_dir"]) / root.name
    manifest_ref = _reference(_path(manifest_path))
    generation = data.get("generation_revision")
    journal = output / ("generation-switch.json" if generation else "main-reasoning-switch.json")
    stopped = terminated = False
    def record(status, **fields):
        _write(journal, {"status": status, "manifest": manifest_ref, "stage": str(stage),
            "branch_id": expected_branch, "previous_controller": {"pid": controller_pid,
            "start_ticks": start_ticks},
            **({"generation_revision": generation} if generation else {}), **fields})
    def check_entry():
        pointer = root / "active-evaluation-revision.json"
        if (root / "abort.json").exists():
            raise ValueError("User abort prevents the main reasoning switch")
        if (not pointer.is_file() or json.loads(pointer.read_text()) != manifest_ref
                or _reference(_path(manifest_path)) != manifest_ref):
            raise ValueError("Main reasoning revision pointer changed while waiting")
        if not _owned_controller(root, output, controller_pid, start_ticks):
            raise ValueError("Main reasoning switch controller identity changed")
    try:
        with journal.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record("waiting_for_prepared_inputs")
            while True:
                check_entry()
                prepared = _prepared_inputs(root, data, stage, expected_branch)
                if prepared is not None:
                    break
                # No model call is made by the watcher; the short interval is
                # confined to this one transition before native-started seals.
                interval = .1
                if generation:
                    child = root / "shared/engines" / generation["target_skill"]
                    current = json.loads((child / "state.json").read_text()).get("current", {})
                    interval = (.01 if isinstance(current, dict) and current.get("branch") == expected_branch
                                and current.get("round") == 1 else .5)
                time.sleep(interval)
            os.kill(controller_pid, signal.SIGSTOP)
            stopped = True
            _wait_suspended(controller_pid, start_ticks)
            check_entry()
            checked = _prepared_inputs(root, data, stage, expected_branch)
            if (checked is None or checked["input_manifest"] != prepared["input_manifest"]
                    or _owned_cases(root)):
                raise ValueError("Main reasoning checkpoint changed during the controlled stop")
            validate(manifest_path)
            gateways = _idle_gateways(root, prepared["child"])
            os.kill(controller_pid, signal.SIGTERM)
            os.kill(controller_pid, signal.SIGCONT)
            terminated = True
            stopped = False
            _wait_stopped(controller_pid, start_ticks)
            for pid, ticks in gateways:
                if _alive(pid, ticks):
                    os.kill(pid, signal.SIGTERM)
                    _wait_stopped(pid, ticks)
            with (root / "controller.lock").open("a") as outer, (prepared["child"] / "controller.lock").open("a") as inner:
                for controller_lock in (outer, inner):
                    fcntl.flock(controller_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if _owned_cases(root) or (prepared["night"] / "native-started.json").exists():
                    raise ValueError("A native execution appeared at the main reasoning checkpoint")
                installation = output / "evaluation-revision-installation.json"
                revision = _path(data["source_root"]).parent
                if installation.is_file():
                    previous = revision / "previous-installation.json"
                    if previous.exists() and previous.read_bytes() != installation.read_bytes():
                        raise ValueError("A different previous installation is already preserved")
                    previous.write_bytes(installation.read_bytes())
                _write(revision / "activation.json", {"manifest": manifest_ref,
                    "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks},
                    "input_manifest": prepared["input_manifest"], "branch_id": expected_branch,
                    "preserve_existing_results": True, "native_night_started": False})
                state = json.loads((prepared["child"] / "state.json").read_text())
                state.update(status="starting", error=None, error_type=None, evaluation_revision=manifest_ref)
                _write(prepared["child"] / "state.json", state)
                parent = json.loads((root / "state.json").read_text())
                parent.update(status="starting", current=None, error=None, error_type=None,
                              evaluation_revision=manifest_ref)
                _write(root / "state.json", parent)
                (output / "controller.pid").write_text(str(os.getpid()) + "\n")
            record("resuming_with_task_preserving_generation" if generation else "resuming_with_medium")
            executable = _ref(data["bootstrap"])
            os.execve(sys.executable, [sys.executable, "-B", str(executable), "--manifest",
                str(_path(manifest_path)), "--command", "resume"], os.environ.copy())
    except BaseException as error:
        if stopped and not terminated and _alive(controller_pid, start_ticks):
            os.kill(controller_pid, signal.SIGCONT)
        record("needs_attention", error_type=type(error).__name__, error=str(error),
               previous_controller_terminated=terminated)
        raise


def reconcile_drained_case_queue(checkpoint: Path, run_dir: Path) -> dict:
    """Authenticate sealed callbacks after a PID-only SIGINT; return, never write, a checkpoint.

    The caller must hold the stopped controller's locks and compare the returned
    checkpoint digest immediately before its atomic write. Unknown results stay
    terminal, including pending-score results: this scheduling cutover grants no
    new Agent execution or scoring attempt.
    """
    import math
    from scripts.injection import resilient_runner
    from scripts.wildclawbench import alignment_catalog, alignment_snapshot
    from scripts.wildclawbench.protocol import canonical_hash
    from scripts.wildclawbench.skill_assignments import assignment_metadata

    checkpoint, owner = _path(checkpoint), _path(run_dir)
    if (not owner.is_dir() or not checkpoint.is_file()
            or checkpoint.parent != owner / "operations/resilient-queues"
            or not re.fullmatch(r"[0-9a-f]{24}\.json", checkpoint.name)):
        raise ValueError("Drained queue escaped its exact execution owner")
    original = _reference(checkpoint)
    state = json.loads(checkpoint.read_text())
    if (state.get("schema") != resilient_runner.QUEUE_SCHEMA
            or state.get("protocol_error") or not isinstance(state.get("cases"), dict)
            or not isinstance(state.get("identities"), dict)
            or set(state["cases"]) - state["identities"].keys()):
        raise ValueError("Invalid drained queue checkpoint")
    reconciled, checked = [], []
    for key, record in state["cases"].items():
        if record.get("status") != "running":
            continue
        if (not re.fullmatch(r"a-[0-9a-f]{24}", key)
                or record.get("identity_sha256") != state["identities"][key]
                or type(record.get("attempts")) is not int or record["attempts"] < 1):
            raise ValueError("Drained queue case identity changed")
        paths = list((owner / "executions").glob(f"*/*/*/*/{key}/result.json"))
        matched = []
        for result_path in paths:
            output = _path(result_path).parent
            files = [result_path, *(output / name for name in (
                "runtime-config.json", "execution-binding.json", "execution.json"))]
            if any(_path(path) != path or not path.is_file() for path in files):
                raise ValueError("Drained callback lacks sealed execution evidence")
            row, runtime, binding, execution = [json.loads(path.read_text()) for path in files]
            task, identity = runtime.get("task", {}), runtime.get("execution_identity", {})
            metadata = assignment_metadata(task)
            queued_identity = {"task_id": task.get("task_id"), "short_id": task.get("short_id"),
                "source_sha256": task.get("source_sha256"),
                "input_sha256": task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256")),
                "bank_sha256": identity.get("bank"), "protocol_hash": runtime.get("protocol_hash"),
                "phase": identity.get("phase"), "round": identity.get("round"),
                "arm": identity.get("arm"), "candidate_id": identity.get("candidate_id"),
                **metadata, "execution_attempt": runtime.get("execution_attempt", 1),
                "execution_run": str(owner), "seed": runtime.get("seed")}
            if canonical_hash(queued_identity) != state["identities"][key]:
                continue
            queue_id = canonical_hash({"phase": identity.get("phase"), "round": identity.get("round"),
                "arm": identity.get("arm"), "candidate_id": identity.get("candidate_id"),
                "bank": identity.get("bank")})[:24]
            expected_output = owner / "executions" / identity["phase"] / f"{identity['round']:02d}" / (
                identity.get("candidate_id") or "main") / (identity.get("arm") or "shared") / key
            execution_hash = canonical_hash(identity)
            expected = {**metadata, "task_id": task["task_id"], "short_id": task["short_id"],
                "phase": identity["phase"], "round": identity["round"], "arm": identity["arm"],
                "candidate_id": identity["candidate_id"], "seed": runtime.get("seed"),
                "skill_bank_sha256": identity.get("bank"), "execution_hash": execution_hash,
                "execution_id": execution_hash[:24], "output_dir": str(output),
                "task_source_sha256": task.get("source_sha256"), "input_sha256": identity.get("input")}
            if (queue_id != checkpoint.stem or output != expected_output
                    or metadata["assignment_id"] != key or not row.get("finished_at")
                    or identity.get("execution_run") != str(owner)
                    or identity.get("execution_attempt") != queued_identity["execution_attempt"]
                    or identity.get("config") != runtime.get("protocol_hash")
                    or any(row.get(name) != value for name, value in expected.items())
                    or binding.get("execution_id") != execution_hash[:24]
                    or binding.get("protocol_hash") != runtime.get("protocol_hash")
                    or binding.get("bank_sha256") != identity.get("bank")
                    or binding.get("run_id") != "wcb-" + hashlib.sha256(str(output).encode()).hexdigest()[:20]
                    or binding.get("run_id") != row.get("run_id")
                    or alignment_catalog.load_binding(runtime, binding["run_id"], execution_hash[:24]) != binding):
                raise ValueError("Drained result, runtime or immutable binding identity changed")
            status, score = row.get("status"), row.get("score")
            if not isinstance(status, str) or status in {"running", "pending", "starting", "not_started"}:
                raise ValueError("Drained callback has no terminal result")
            if status == "completed" and (type(score) not in (int, float)
                    or not math.isfinite(score) or not 0 <= score <= 1
                    or execution.get("status") != "agent_completed"
                    or execution.get("scoring_status") != "completed"):
                raise ValueError("Drained completed result has no valid sealed reward")
            if execution.get("output_snapshot_sha256") or status == "completed":
                seal = alignment_snapshot.verify_agent_output(output, alignment_snapshot.execution_identity(
                    task["task_id"], binding["run_id"], binding, runtime))
                if execution.get("output_snapshot_sha256") != seal["manifest_sha256"]:
                    raise ValueError("Drained callback Agent output seal changed")
            references = [_reference(path) for path in files]
            result = {name: row.get(name) for name in (
                "status", "score", "task_id", "short_id", "error_type", "error",
                "scoring_recovery_eligible", "assignment_id", "execution_id")}
            result.update(result_reference=references[0], infrastructure_retry_eligible=False,
                          infrastructure_retry_reason="drained_terminal_result_preserved")
            matched.append((result, references))
        if len(matched) != 1:
            raise ValueError("Drained callback has no unique authenticated terminal result: " + key)
        result, references = matched[0]
        outcome = "completed" if result["status"] == "completed" else "failed"
        record.update(status=outcome, result=result)
        if outcome == "failed":
            record["reason"] = "drained_terminal_result_preserved"
        reconciled.append({"case_key": key, "previous_status": "running", "outcome_status": outcome,
                           "result_reference": references[0]})
        checked.extend(references)
    if _reference(checkpoint) != original or any(_reference(_ref(ref)) != ref for ref in checked):
        raise ValueError("Drained evidence changed during reconciliation")
    if reconciled:
        state["updated_at"] = datetime.now(timezone.utc).isoformat()
    return {"checkpoint": original, "state": state, "reconciled": reconciled}


def _web_score_recovery_reference(data):
    path = _ref(data["web_score_recovery"])
    receipt = json.loads(path.read_text())
    root, revision = _path(data["run_root"]), _path(data["source_root"]).parent
    source = _path(receipt.get("source_output", ""))
    assignment = source.name
    expected = root / "shared/engines/productivity-workflows/shared-day1/executions/day/01/main/clean" / assignment
    if (not re.fullmatch(r"a-[0-9a-f]{24}", assignment) or source != expected or not source.is_dir()
            or path != revision / "score-recovery" / assignment / "grade-recovery.json"
            or "productivity-workflows" not in data.get("scope", {}).get("target_skills", [])
            or receipt.get("schema") != "independent-grading-recovery-v1"
            or receipt.get("status") != "completed"
            or receipt.get("frozen_web_recovery_policy") != "sealed-web-gap-deterministic-v1"
            or type(receipt.get("max_new_requests")) is not int or receipt["max_new_requests"] != 0
            or type(receipt.get("new_agent_executions")) is not int or receipt["new_agent_executions"] != 0):
        raise ValueError("Web score recovery escaped its exact zero-call Office execution")
    return path, receipt, source


def commit_web_score_recovery(data):
    """Project one authenticated grading-only result into its original Day index.

    Call only after the controller drains, under its locks. Original Agent and
    grader evidence stays unchanged; the old controller index and queue are
    retained beside the independent receipt before either index is updated.
    """
    if "web_score_recovery" not in data:
        return None
    from scripts.injection import resilient_runner
    from scripts.wildclawbench import grade_recovery
    from scripts.wildclawbench.protocol import canonical_hash
    from scripts.wildclawbench.skill_assignments import assignment_metadata

    path, receipt, source = _web_score_recovery_reference(data)
    if grade_recovery.verify_recovery(path.parent) != receipt:
        raise ValueError("Web score recovery receipt changed during verification")
    scored = json.loads((path.parent / receipt["result_path"]).read_text())
    result_path = source / "result.json"
    current_ref, current_bytes = _reference(result_path), result_path.read_bytes()
    current = json.loads(current_bytes)
    backup = path.parent / "original-controller-result.json"
    projected_before = current.get("status") == "completed"
    if projected_before:
        if (current.get("grade_recovery") != str(path)
                or current.get("grade_recovery_sha256") != data["web_score_recovery"]["sha256"]
                or not backup.is_file() or backup.is_symlink()):
            raise ValueError("Web score recovery cannot replace an already valid result")
        original_bytes = backup.read_bytes()
    else:
        original_bytes = current_bytes
    original = json.loads(original_bytes)
    if (original.get("status") != "infrastructure_error" or original.get("score") is not None
            or original.get("error_type") != "frozen_web_environment_gap"
            or original.get("assignment_id") != source.name):
        raise ValueError("Web score recovery requires its exact original unknown web result")
    owner = source.parents[5]
    runtime = json.loads((source / "runtime-config.json").read_text())
    task, identity = runtime["task"], runtime["execution_identity"]
    metadata = assignment_metadata(task)
    queued_identity = {"task_id": task["task_id"], "short_id": task["short_id"],
        "source_sha256": task["source_sha256"],
        "input_sha256": task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256")),
        "bank_sha256": original["skill_bank_sha256"], "protocol_hash": runtime["protocol_hash"],
        "phase": original["phase"], "round": original["round"], "arm": original["arm"],
        "candidate_id": original.get("candidate_id", ""), **metadata,
        "execution_attempt": runtime.get("execution_attempt", 1),
        "execution_run": str(owner), "seed": original["seed"]}
    queue_id = canonical_hash({"phase": original["phase"], "round": original["round"],
        "arm": original["arm"], "candidate_id": original.get("candidate_id", ""),
        "bank": original["skill_bank_sha256"]})[:24]
    queue_path = owner / "operations/resilient-queues" / (queue_id + ".json")
    queue_ref, queue_bytes = _reference(queue_path), queue_path.read_bytes()
    queue = json.loads(queue_bytes)
    entry = queue.get("cases", {}).get(source.name, {})
    if (queue.get("schema") != resilient_runner.QUEUE_SCHEMA or queue.get("protocol_error")
            or any(case.get("status") == "running" for case in queue.get("cases", {}).values())
            or metadata["assignment_id"] != source.name or metadata["target_skill"] != "productivity-workflows"
            or identity.get("execution_run") != str(owner)
            or canonical_hash(identity) != original.get("execution_hash")
            or original.get("execution_id") != canonical_hash(identity)[:24]
            or queue.get("identities", {}).get(source.name) != canonical_hash(queued_identity)
            or entry.get("identity_sha256") != canonical_hash(queued_identity)
            or type(entry.get("attempts")) is not int or entry["attempts"] < 1):
        raise ValueError("Web score recovery queue or execution identity differs")
    projected = copy.deepcopy(original)
    projected.update(status="completed", score=scored["score"], error_type=None, error=None,
        grade_recovery=str(path), grade_recovery_sha256=data["web_score_recovery"]["sha256"],
        grade_recovery_source_result={"path": str(backup), "sha256": hashlib.sha256(original_bytes).hexdigest()})
    if not isinstance(projected.get("session"), dict) or not isinstance(projected["session"].get("outcome"), dict):
        raise ValueError("Web score recovery has no original session outcome")
    projected["session"].update(execution_status="completed", contribution_eligible=True)
    projected["session"]["outcome"]["score"] = scored["score"]
    if projected_before and current != projected:
        raise ValueError("Web score recovery changed fields outside its exact projection")
    if not projected_before and any((owner / "rounds/01" / name).exists()
            for name in ("day-results.json", "day-receipt.json")):
        raise ValueError("Web score recovery cannot replace an already sealed Day aggregate")
    expected_old_ref = {"path": str(result_path), "sha256": hashlib.sha256(original_bytes).hexdigest()}
    if (projected_before and entry.get("status") == "completed"
            and entry.get("result", {}).get("result_reference") == current_ref):
        resilient_runner.verify_web_grade_recovery(projected, source)
        return {"status": "already_committed", "receipt": data["web_score_recovery"],
            "result": current_ref, "queue": queue_ref, "new_agent_executions": 0, "new_model_requests": 0}
    if (entry.get("status") != "failed" or entry.get("result", {}).get("result_reference") != expected_old_ref
            or entry.get("result", {}).get("status") != "infrastructure_error"
            or entry.get("result", {}).get("score") is not None):
        raise ValueError("Web score recovery queue does not refer to the original unknown result")
    if backup.exists() and (backup.is_symlink() or backup.read_bytes() != original_bytes):
        raise ValueError("Web score recovery original index backup changed")
    if not backup.exists():
        backup.write_bytes(original_bytes)
    queue_backup = path.parent / "original-case-queue.json"
    if not queue_backup.exists():
        queue_backup.write_bytes(queue_bytes)
    elif queue_backup.is_symlink() or queue_backup.read_bytes() != queue_bytes:
        raise ValueError("Web score recovery queue backup changed")
    resilient_runner.verify_web_grade_recovery(projected, source)
    _ref(current_ref)
    _ref(queue_ref)
    if not projected_before:
        _write(result_path, projected)
    entry["status"] = "completed"
    entry.pop("reason", None)
    entry["result"].update(status="completed", score=scored["score"], error_type=None, error=None,
        result_reference=_reference(result_path))
    queue["updated_at"] = datetime.now(timezone.utc).isoformat()
    _write(queue_path, queue)
    return {"status": "committed", "receipt": data["web_score_recovery"],
        "original_result": _reference(backup), "original_queue": _reference(queue_backup),
        "result": _reference(result_path), "queue": _reference(queue_path),
        "new_agent_executions": 0, "new_model_requests": 0}


def continue_after_case_drain(manifest_path, controller_pid, start_ticks):
    """Resume a scheduling revision after the exact old controller drains itself."""
    if (type(controller_pid) is not int or controller_pid <= 0
            or not isinstance(start_ticks, str) or not start_ticks.isdigit()):
        raise ValueError("Drain continuation requires an exact controller PID and start ticks")
    data, _ = validate(manifest_path)
    preserve_services = data.get("case_drain_policy") == CASE_DRAIN_POLICY
    if (not data.get("execution_resources")
            or not (preserve_services or data.get("service_restart_authorization"))
            or preserve_services and "service_restart_authorization" in data):
        raise ValueError("Drain continuation requires its authorized resource and service revision")
    root, source = _path(data["run_root"]), _path(data["source_root"])
    revision = source.parent
    config = json.loads(_ref(data["original_configs"][0]).read_text())
    output = _path(config["outputs_dir"]) / root.name
    child = root / "shared/engines/productivity-workflows"
    manifest_ref = _reference(_path(manifest_path))
    pointer = root / "active-evaluation-revision.json"
    journal = output / "concurrency-switch.json"
    previous = None

    def record(status, **fields):
        _write(journal, {"status": status, "manifest": manifest_ref,
            "previous_revision": previous,
            "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks}, **fields})

    def check_entry():
        if (root / "abort.json").exists():
            record("cancelled_by_user_abort")
            return False
        if (json.loads(_path(pointer).read_text()) != previous
                or _reference(_path(manifest_path)) != manifest_ref
                or (output / "controller.pid").read_text().strip() != str(controller_pid)):
            raise ValueError("Drain continuation pointer, manifest or controller identity changed")
        _ref(previous)
        return True

    try:
        previous = json.loads(_path(pointer).read_text())
        _ref(previous)
        if previous == manifest_ref:
            raise ValueError("Drain continuation cannot restart an already active revision")
        with (output / "evaluation-revision.lock").open("a") as switching:
            fcntl.flock(switching, fcntl.LOCK_EX | fcntl.LOCK_NB)
            record("waiting_for_controller_drain")
            while _alive(controller_pid, start_ticks):
                if not check_entry():
                    return
                time.sleep(30)
            if not check_entry():
                return
            if _owned_cases(root):
                raise ValueError("Controller exited with active owned cases; refusing revision handoff")
            with (root / "controller.lock").open("a") as outer, (child / "controller.lock").open("a") as inner:
                for lock in (outer, inner):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not check_entry():
                    return
                if _alive(controller_pid, start_ticks) or _owned_cases(root):
                    raise ValueError("Controller drain changed before its exclusive checkpoint")
                validate(manifest_path)
                sys.path.insert(0, str(source))
                os.chdir(source)
                os.environ.update(PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
                plans = []
                for checkpoint in sorted(root.glob("**/operations/resilient-queues/*.json")):
                    if not _resource_queue_applies(root, checkpoint, data):
                        continue
                    queue = json.loads(_path(checkpoint).read_text())
                    if not isinstance(queue.get("cases"), dict):
                        raise ValueError("Drain continuation found an invalid queue")
                    if any(case.get("status") == "running" for case in queue["cases"].values()):
                        owner = checkpoint.parent.parent.parent
                        plans.append(reconcile_drained_case_queue(checkpoint, owner))
                _assert_module_origins(source)
                # Verify every callback before changing even one queue.
                for plan in plans:
                    path = _ref(plan["checkpoint"])
                    backup_id = hashlib.sha256(str(path).encode()).hexdigest()[:24]
                    backup = revision / f"drained-queue-{backup_id}.json"
                    if backup.exists() and (backup.is_symlink() or backup.read_bytes() != path.read_bytes()):
                        raise ValueError("A different drained queue backup already exists")
                    if not backup.exists():
                        backup.write_bytes(path.read_bytes())
                    plan["backup"] = _reference(backup)
                for plan in plans:
                    _ref(plan["checkpoint"])
                    for case in plan["reconciled"]:
                        _ref(case["result_reference"])
                reconciled = []
                for plan in plans:
                    path = _ref(plan["checkpoint"])
                    _write(path, plan["state"])
                    reconciled.append({"checkpoint": plan["checkpoint"], "backup": plan["backup"],
                        "new_checkpoint": _reference(path), "cases": plan["reconciled"]})
                record("reconciled_drained_cases", reconciled_queues=reconciled)
                web_score_recovery = commit_web_score_recovery(data)
                if web_score_recovery is not None:
                    record("committed_web_score_recovery", reconciled_queues=reconciled,
                           web_score_recovery=web_score_recovery)
                service_change = {"services_preserved": True}
                if not preserve_services:
                    service = importlib.import_module("scripts.wildclawbench.services.main_qwen")
                    _assert_module_origins(source)
                    service_config = _service_memory_settings(config, data)
                    service.configure(service_config)
                    import httpx
                    import math
                    from urllib.parse import urlparse
                    parsed = urlparse(config["model_base_url"])
                    if parsed.hostname not in {"127.0.0.1", "localhost"}:
                        raise ValueError("Drain continuation requires the local owned-model metrics endpoint")
                    metrics_url = f"{parsed.scheme}://{parsed.netloc}/metrics"
                    names = ("vllm:num_requests_running", "vllm:num_requests_waiting")
                    deadline = time.monotonic() + 120
                    while True:
                        if not check_entry():
                            return
                        response = httpx.get(metrics_url, timeout=5, trust_env=False)
                        if response.status_code != 200:
                            raise ValueError("Owned model request metrics are unavailable before restart")
                        values = {name: [] for name in names}
                        for line in response.text.splitlines():
                            for name in names:
                                if line.startswith((name + "{", name + " ")):
                                    values[name].append(float(line.rsplit(None, 1)[1]))
                        if any(not values[name] or any(not math.isfinite(value) or value < 0
                                for value in values[name]) for name in names):
                            raise ValueError("Owned model request metrics are missing or invalid")
                        if all(sum(values[name]) == 0 for name in names):
                            break
                        if time.monotonic() >= deadline:
                            raise ValueError("Owned model requests did not drain within 120 seconds")
                        record("waiting_for_model_requests", reconciled_queues=reconciled)
                        time.sleep(5)
                    if _owned_cases(root):
                        raise ValueError("An owned case appeared before the model restart")
                    authorization = json.loads(_ref(data["service_restart_authorization"]).read_text())
                    record("restarting_owned_model", reconciled_queues=reconciled)
                    receipt = service.restart_owned_for_batching(service_config, authorization)
                    receipt_path = _path(authorization["receipt_path"])
                    if (receipt.get("status") != "completed" or not receipt_path.is_file()
                            or json.loads(receipt_path.read_text()) != receipt):
                        raise ValueError("Owned model restart has no exact completed receipt")
                    service_change = {"service_restart": _reference(receipt_path)}
                if not check_entry():
                    return
                if _owned_cases(root):
                    raise ValueError("An owned case appeared during revision handoff")
                validate(manifest_path)
                _write(revision / "activation.json", {"manifest": manifest_ref,
                    "previous_revision": previous,
                    "previous_controller": {"pid": controller_pid, "start_ticks": start_ticks},
                    "reconciled_queues": reconciled, **service_change,
                    **({"web_score_recovery": web_score_recovery} if web_score_recovery is not None else {}),
                    "preserve_existing_results": True, "new_agent_executions": 0, "new_scoring_calls": 0})
                _write(pointer, manifest_ref)
                for path in (root / "state.json", child / "state.json"):
                    state = json.loads(path.read_text())
                    state.update(status="starting", current=None, evaluation_revision=manifest_ref)
                    for name in ("error", "error_type", "stop_reason"):
                        state.pop(name, None)
                    _write(path, state)
                (output / "controller.pid").write_text(str(os.getpid()) + "\n")
            record("resuming_with_preserved_services" if preserve_services else "resuming_with_six_workers",
                   reconciled_queues=reconciled, **service_change)
            executable = _ref(data["bootstrap"])
            os.execve(sys.executable, [sys.executable, "-B", str(executable), "--manifest",
                str(_path(manifest_path)), "--command", "resume"], os.environ.copy())
    except BaseException as error:
        record("needs_attention", error_type=type(error).__name__, error=str(error))
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--command", choices=["run", "resume"], default="resume")
    parser.add_argument("--drain-controller", type=int)
    parser.add_argument("--drain-start-ticks")
    args = parser.parse_args()
    if (args.drain_controller is None) != (args.drain_start_ticks is None):
        parser.error("--drain-controller and --drain-start-ticks must be supplied together")
    if args.drain_controller is not None:
        continue_after_case_drain(args.manifest, args.drain_controller, args.drain_start_ticks)
    else:
        bootstrap(args.manifest, args.command)
