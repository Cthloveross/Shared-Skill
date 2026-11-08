#!/usr/bin/env python3
"""Resumable, configured Day/Night experiment with real task validation."""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib.metadata
import json
import math
import os
import random
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
from scripts.injection import resilient_runner
from scripts.wildclawbench.protocol import (
    AGGREGATE_ACCEPTANCE_POLICY,
    ROOT,
    REPOSITORY,
    execution_root,
    output_root,
    accept_candidate,
    alignment_candidate_id,
    alignment_settings,
    canonical_hash,
    candidate_validation_scope,
    create_initial_bank,
    discover_tasks,
    fixed_execution_count,
    load_config,
    public_config,
    tree_hash,
    write_json,
)
from scripts.wildclawbench.reports import generate
from scripts.wildclawbench.skill_assignments import (
    assignment_metadata, paired_assignment_seed, is_skill_centric, pair_key, related_assignments, task_key,
)


LOG_LOCK = threading.Lock()
PAIRED_CIRCUIT_LOCK = threading.Lock()
RUN_OUTPUTS: dict[Path, Path] = {}
FROZEN_SOURCE_POLICY = "frozen-python-tree-v1"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def event(run_dir: Path, kind: str, **fields) -> None:
    record = {"timestamp": now(), "event": kind, **fields}
    with LOG_LOCK:
        with (RUN_OUTPUTS.get(run_dir.resolve(), run_dir) / "events.jsonl").open("a") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        # No model prompts or secrets in console logs.
        print(json.dumps(record, ensure_ascii=False), flush=True)


@contextlib.contextmanager
def exclusive_run(run_dir: Path):
    run_dir.mkdir(parents=True, exist_ok=True)
    with (run_dir / "controller.lock").open("w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("A controller is already running for this experiment") from error
        yield


def update_state(run_dir: Path, status: str, **fields):
    previous = json.loads((run_dir / "state.json").read_text()) if (run_dir / "state.json").exists() else {}
    previous.update(status=status, updated_at=now(), **fields)
    if status != "needs_attention":
        previous.pop("error", None)
    write_json(run_dir / "state.json", previous)


def freeze(config: dict, tasks: list[dict], run_dir: Path):
    if (run_dir / "execution-revision.json").is_file():
        return validate_cleanup_revision(run_dir, config=config, tasks=tasks)["protocol_hash"]
    # Files, seeds and interfaces are immutable within one run. Keys are not persisted.
    sources = {}
    task_source_names = {}
    source_paths = list(ROOT.glob("*.py"))
    source_paths += list((ROOT / "services").glob("*.py"))
    source_paths += list((ROOT / "operations").glob("*.py"))
    if config.get("execution_source_policy") is not None:
        if config["execution_source_policy"] != FROZEN_SOURCE_POLICY:
            raise ValueError("Unsupported execution source policy")
        # The complete imported packages, not only the top-level entry point,
        # must be available without an editable-install fallback to live code.
        source_paths += [REPOSITORY / "scripts/__init__.py", REPOSITORY / "scripts/archive.py"]
        source_paths += list((REPOSITORY / "scripts/injection").glob("*.py"))
        source_paths += list((REPOSITORY / "injection").glob("*.json"))
        source_paths += list((REPOSITORY / "experiments/ourmethod/prompts").glob("*.txt"))
        for task in tasks:
            if not task.get("source_path"):
                continue
            path = Path(task["source_path"])
            name = "task-sources/" + path.name
            if name in task_source_names.values() and path not in task_source_names:
                raise ValueError("Selected task source basenames must be unique")
            task_source_names[path] = name
            source_paths.append(path)
    if config.get("native_night_flow"):
        source_paths += [REPOSITORY / "scripts/injection" / name for name in
                         ("native_night_flow.py", "source_evidence_v2.py", "legacy_native_receipt.py")]
    if is_skill_centric(config):
        source_paths += [REPOSITORY / "scripts/injection" / name for name in (
            "skill_cycles.py", "skill_chain.py", "cohort_injection.py", "platform_payload.py", "platform_observer.py",
            "resilient_runner.py", "e2e.py", "e2e_cycles.py")]
        if "runtime_fixture_families" in config:
            source_paths.append(REPOSITORY / "scripts/injection/canary_runtime.py")
    if config.get("native_user_context_policy"):
        source_paths.append(REPOSITORY / "scripts/injection/user_context.py")
    declared_sources = config.get("freeze_source_files", [])
    if (not isinstance(declared_sources, list)
            or any(not isinstance(item, str) or not item for item in declared_sources)):
        raise ValueError("freeze_source_files must be a list of repository file paths")
    for declared in declared_sources:
        supplied = Path(declared)
        supplied = supplied if supplied.is_absolute() else REPOSITORY / supplied
        path = supplied.resolve()
        if (supplied.is_symlink() or not path.is_relative_to(REPOSITORY.resolve()) or not path.is_file()):
            raise ValueError("freeze_source_files must name regular files inside the repository")
        source_paths.append(path)
    experiment_root = Path(config.get("experiment_root", ROOT)).resolve()
    if experiment_root != ROOT.resolve() and config.get("execution_source_policy") is None:
        source_paths += list(experiment_root.glob("*.py"))
        source_paths += list((experiment_root / "services").glob("*.py"))
    for package in ("sharedskill", "evolve_server"):
        source_paths += list((REPOSITORY / package).rglob("*.py"))
    # The native evolver reads this prompt at night; freezing only Python would
    # allow its instructions to change without invalidating a resumed trial.
    source_paths.append(REPOSITORY / "evolve_server/engines/EVOLVE_AGENTS.md")
    for path in sorted(set(source_paths)):
        name = task_source_names.get(path) or (
            path.relative_to(REPOSITORY).as_posix()
            if path.is_relative_to(REPOSITORY) else str(path.resolve())
        )
        raw = path.read_bytes()
        sources[name] = hashlib.sha256(raw).hexdigest()
        snapshot = run_dir / "source" / (name if not Path(name).is_absolute() else "external/" + name.lstrip("/"))
        if snapshot.exists() and snapshot.read_bytes() != raw:
            raise ValueError("Frozen source bytes changed; use a new experiment ID")
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        if not snapshot.exists():
            snapshot.write_bytes(raw)
    document = {"config": public_config(config), "tasks": tasks, "source_hashes": sources}
    alignment = alignment_settings(config)
    if alignment:
        document["alignment_policy"] = alignment
        document["context_policy"] = {
            "compaction_mode": alignment["compaction_mode"],
            "context_pruning": alignment["context_pruning"],
            "evolution_preprocessing": "native-programmatic-trajectory-and-llm-summary-v1",
            "uncompressed_context_claimed": False,
            "context_length": int(config.get("context_length", 131072)),
            "output_reserve_tokens": int(config.get("llm_max_tokens", config.get("max_tokens", 16384))
                if config.get("comparison_protocol") else config.get("max_tokens", 16384)),
            "agent_tokenizer_url": config.get("agent_tokenizer_url")
            or config["model_base_url"].rstrip("/").removesuffix("/v1") + "/tokenize",
        }
    destination = run_dir / "frozen-protocol.json"
    if destination.exists():
        if json.loads(destination.read_text()) != document:
            raise ValueError("Configuration or task bytes changed; use a new run instead of reusing results")
    else:
        write_json(destination, document)
    inventory = run_dir / "startup-inventory.json"
    if not inventory.exists():

        def command(args):
            process = subprocess.run(args, cwd=REPOSITORY, capture_output=True, text=True, check=False)
            return {"exit_code": process.returncode, "stdout": process.stdout.strip(), "stderr": process.stderr.strip()}

        versions = {}
        for name in ("openai", "httpx", "fastapi", "uvicorn", "pyyaml", "matplotlib", "huggingface-hub"):
            try:
                versions[name] = importlib.metadata.version(name)
            except importlib.metadata.PackageNotFoundError:
                versions[name] = None
        write_json(
            inventory,
            {
                "started_at": now(),
                "git_commit": command(["git", "rev-parse", "HEAD"]),
                "git_status": command(["git", "status", "--short"]),
                "experiment_source_hashes": sources,
                "python": sys.version,
                "packages": versions,
                "gpu": command(
                    [
                        "nvidia-smi",
                        "--query-gpu=index,uuid,name,memory.total,memory.free,driver_version",
                        "--format=csv",
                    ]
                ),
                "fixed_execution_count": fixed_execution_count(tasks, config),
                "pilot_execution_count": sum(t["short_id"] in config.get("pilot_short_ids", []) for t in tasks),
            },
        )
    return canonical_hash(document)


def verify_frozen_execution_source(run_dir: Path) -> Path:
    """Verify the existing source inventory and Python package import boundary."""
    root = run_dir.resolve() / "source"
    document = json.loads((run_dir / "frozen-protocol.json").read_text())
    if document["config"].get("execution_source_policy") != FROZEN_SOURCE_POLICY:
        raise ValueError("Run does not declare frozen source execution")
    for name, expected in document["source_hashes"].items():
        relative = name if not Path(name).is_absolute() else "external/" + name.lstrip("/")
        path = root / relative
        if (path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root)
                or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
            raise ValueError("Frozen execution source changed: " + name)
    return root


def enter_frozen_execution(config: dict, config_path: Path, command: str) -> None:
    """Re-enter the existing CLI once from its immutable run-local Python tree."""
    policy = config.get("execution_source_policy")
    if policy is None:
        return
    if policy != FROZEN_SOURCE_POLICY:
        raise ValueError("Unsupported execution source policy")
    run_dir = Path(config["artifacts_dir"]) / config["run_id"]
    source = run_dir.resolve() / "source"
    if REPOSITORY.resolve() == source:
        verify_frozen_execution_source(run_dir)
        for name, module in tuple(sys.modules.items()):
            if name.split(".")[0] not in {"scripts", "sharedskill", "evolve_server"}:
                continue
            origin = getattr(module, "__file__", None)
            if origin and not Path(origin).resolve().is_relative_to(source):
                raise ValueError("Live package escaped frozen execution root: " + name)
        return
    # Freeze before any model/service work; release the startup lock before
    # exec so the normal controller can acquire it after the clean import.
    with exclusive_run(run_dir):
        tasks = []
        for target in config["target_skills"]:
            spec = config["target_specs"][target]
            value = json.loads(Path(spec["task_manifest"]).read_text())
            tasks.extend(value["tasks"] if isinstance(value, dict) else value)
        freeze(config, tasks, run_dir)
        verify_frozen_execution_source(run_dir)
    args = [sys.executable, "-B", "-m", "scripts.wildclawbench.run", command,
            "--config", str(config_path.resolve()), "--run-id", config["run_id"]]
    env = {**os.environ, "PYTHONPATH": str(source), "PYTHONDONTWRITEBYTECODE": "1"}
    os.chdir(source)
    os.execve(sys.executable, args, env)


def _cleanup_revision_ref(path: Path) -> dict:
    path = Path(path).absolute()
    if path.is_symlink() or path.resolve() != path or not path.is_file():
        raise ValueError("Cleanup revision requires an exact regular evidence file")
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _cleanup_revision_scope(name: str, before: bytes, actual: bytes) -> str:
    """Restrict this one repair to probe cleanup and its explicit source-verification call sites."""
    import ast
    old, new = ast.parse(before), ast.parse(actual)
    if name == "scripts/wildclawbench/environment.py":
        functions = [next(node for node in module.body if isinstance(node, ast.FunctionDef)
                          and node.name == "run_evolver") for module in (old, new)]
        finalizers = [next(node for node in function.body if isinstance(node, ast.Try)).finalbody
                      for function in functions]
        # The reviewed cleanup block may change; its probe-only guard, mandatory
        # container removal and every scientific statement must remain identical.
        cleanup = [block[0].body[0] for block in finalizers]
        guard = ast.parse('config.get("_context_preflight_id") is not None', mode="eval").body
        if any(not isinstance(node, ast.If) or ast.dump(node.test) != ast.dump(guard) for node in cleanup):
            raise ValueError("Cleanup revision escaped its probe-only finally guard")
        cleanup[1].body = cleanup[0].body
        preflight = next(node for node in new.body if isinstance(node, ast.FunctionDef)
                         and node.name == "evolver_context_preflight")
        diagnostics = [node for node in ast.walk(preflight) if isinstance(node, ast.Dict)
                       and any(isinstance(key, ast.Constant) and key.value == "gateway_receipts_directory" for key in node.keys)]
        if len(diagnostics) != 1:
            raise ValueError("Cleanup revision preflight diagnostic scope changed")
        document = diagnostics[0]
        positions = [i for i, key in enumerate(document.keys) if isinstance(key, ast.Constant) and key.value == "error_message"]
        if len(positions) != 1 or ast.dump(document.values[positions[0]]) != ast.dump(ast.parse("str(error)[:4096]", mode="eval").body):
            raise ValueError("Cleanup revision preflight diagnostics are not bounded")
        document.keys.pop(positions[0])
        document.values.pop(positions[0])
        scope = "reviewed run_evolver probe cleanup block and bounded failure diagnostics"
    elif name == "scripts/wildclawbench/run.py":
        helpers = {"prepare_cleanup_revision", "validate_cleanup_revision", "retain_cleanup_revision",
                   "verify_cleanup_revision_sources", "_cleanup_revision_ref", "_cleanup_revision_scope",
                   "_cleanup_revision_prepare"}
        new.body = [node for node in new.body if not isinstance(node, ast.FunctionDef)
                    or node.name not in helpers]
        function = next(node for node in new.body if isinstance(node, ast.FunctionDef) and node.name == "freeze")
        expected = ast.parse('if (run_dir / "execution-revision.json").is_file():\n'
            '    return validate_cleanup_revision(run_dir, config=config, tasks=tasks)["protocol_hash"]').body[0]
        if ast.dump(function.body[0]) != ast.dump(expected):
            raise ValueError("Cleanup revision changed the freeze hook outside its exact validator call")
        function.body.pop(0)
        scope = "freeze revision hook and cleanup revision validators"
    elif name == "scripts/injection/skill_cycles.py":
        def function(module, name):
            return next(node for node in module.body if isinstance(node, ast.FunctionDef) and node.name == name)
        def replace(function, expected, original):
            statements = ast.parse(expected).body
            matches = [i for i in range(len(function.body) - len(statements) + 1)
                       if [ast.dump(node) for node in function.body[i:i + len(statements)]] ==
                          [ast.dump(node) for node in statements]]
            if len(matches) != 1:
                raise ValueError("Cleanup revision changed smoke validation outside its exact source hook")
            function.body[matches[0]:matches[0] + len(statements)] = original
        for method, call in (("_verify_live_multiarm_smoke", "source_revision = verify_cleanup_revision_sources(root, frozen)"),
                ("_multiarm_smoke_evidence", 'verify_cleanup_revision_sources(Path(proof["protocol"]["path"]).parent, frozen, receipt.get("execution_revision"))')):
            previous = function(old, method)
            loops = [node for node in previous.body if isinstance(node, ast.For)
                     and isinstance(node.target, ast.Tuple)
                     and [getattr(item, "id", None) for item in node.target.elts] == ["name", "digest"]]
            if len(loops) != 1:
                raise ValueError("Original smoke source verification loop is ambiguous")
            replace(function(new, method), "from scripts.wildclawbench.run import verify_cleanup_revision_sources\n" + call, loops)
        returned = function(new, "_verify_live_multiarm_smoke").body[-1].value
        positions = [index for index, key in enumerate(returned.keys)
                     if isinstance(key, ast.Constant) and key.value == "execution_revision"]
        if len(positions) != 1 or ast.dump(returned.values[positions[0]]) != ast.dump(ast.Name(id="source_revision", ctx=ast.Load())):
            raise ValueError("Cleanup revision changed the smoke proof outside its revision reference")
        returned.keys.pop(positions[0])
        returned.values.pop(positions[0])
        replace(function(new, "seal_multiarm_smoke"),
            'if proof.get("execution_revision"):\n'
            '    from scripts.wildclawbench.run import retain_cleanup_revision\n'
            '    receipt["execution_revision"] = retain_cleanup_revision(proof["execution_revision"], destination / "execution-revision")', [])
        scope = "smoke source verification and revision retention functions"
    else:
        raise ValueError("Cleanup revision cannot change this frozen source: " + name)
    if ast.dump(old) != ast.dump(new):
        raise ValueError("Cleanup revision changed code outside its declared scope: " + name)
    return scope


def prepare_cleanup_revision(run_dir: Path) -> dict:
    """Seal the original pre-native failure; never reset state, markers or accounting."""
    with exclusive_run(Path(run_dir)):
        return _cleanup_revision_prepare(run_dir)


def _cleanup_revision_prepare(run_dir: Path) -> dict:
    from scripts.injection import skill_cycles
    run_dir = Path(run_dir).resolve()
    destination = run_dir / "execution-revision.json"
    if destination.exists():
        validate_cleanup_revision(run_dir)
        return _cleanup_revision_ref(destination)
    frozen = json.loads((run_dir / "frozen-protocol.json").read_text())
    config, state = frozen["config"], json.loads((run_dir / "state.json").read_text())
    if (config.get("execution_plan") != "skill-centric-multiarm-v1" or config.get("multiarm_stage") != "smoke"
            or config.get("native_user_context_policy") != "user-batch-context-v1"
            or config.get("users") != 2 or config.get("expected_task_count") != 2 or config.get("rounds") != 1
            or state.get("status") == "running"):
        raise ValueError("Cleanup revision requires the stopped original 2-user/2-task user-batch smoke")
    archive = run_dir / "execution-revisions/probe-cleanup-v1"
    def retain(path, relative):
        path = Path(path)
        target = archive / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists() and target.read_bytes() != path.read_bytes():
            raise ValueError("Cleanup revision archive already contains different bytes")
        if not target.exists():
            with target.open("xb") as stream:
                stream.write(path.read_bytes())
        return _cleanup_revision_ref(target)
    sources = []
    for name, digest in frozen["source_hashes"].items():
        original, current = run_dir / "source" / name, REPOSITORY / name
        if _cleanup_revision_ref(original)["sha256"] != digest:
            raise ValueError("Original frozen source changed")
        if _cleanup_revision_ref(current)["sha256"] != digest:
            scope = _cleanup_revision_scope(name, original.read_bytes(), current.read_bytes())
            sources.append({"name": name, "before": _cleanup_revision_ref(original),
                            "actual": retain(current, Path("source") / name), "scope": scope})
    if {row["name"] for row in sources} != {"scripts/wildclawbench/environment.py",
            "scripts/wildclawbench/run.py", "scripts/injection/skill_cycles.py"}:
        raise ValueError("Cleanup revision requires exactly the cleanup and two declared verifier files")
    branches = {}
    for branch_id, record in state.get("branches", {}).items():
        if record.get("status") != "failed":
            continue
        branch = run_dir / "skills" / config["target_skill"] / branch_id
        night, stage = branch / "nights/01", branch / "rounds/01"
        proposal_path = night / "proposals/evolution/proposal-summary.json"
        proposal = json.loads(proposal_path.read_text())
        attempt = Path(proposal["attempt_dir"])
        if (record.get("failed_round") != 1 or record.get("failed_phase") != "night"
                or record.get("error") != "Native context preflight ownership cleanup failed"
                or proposal.get("status") != "failed" or proposal.get("phase") != "native_running"
                or proposal.get("error") != "RuntimeError: Native context preflight ownership cleanup failed"
                or proposal.get("candidates") != []
                or not attempt.resolve().is_relative_to((night / "proposals/evolution").resolve())
                or list((night / "proposals/evolution").glob("attempt-*/native-flow/*/invocation.json"))
                or list((night / "proposals/evolution").glob("attempt-*/agent-process.json"))
                or (attempt / "user-context/selected.json").exists()
                or (night / "candidates.json").exists() or (night / "publication.json").exists()):
            raise ValueError("Cleanup revision cannot retry a different failure or an already started scientific Night")
        spec = next(row for row in config["branches"] if row["id"] == branch_id)
        selected = json.loads((stage / "assignments.json").read_text())
        rows = json.loads((stage / "day-results.json").read_text())
        if len(selected) != 4 or len(rows) != 4 or len(frozen["tasks"]) != 2:
            raise ValueError("Cleanup revision must retain all four original smoke Day executions")
        skill_cycles._day_receipt(stage, rows, selected, branch, run_dir / "banks/S0", verify_only=True)
        local = {**skill_cycles._multiarm_settings(config, spec), "protocol_hash": canonical_hash(frozen),
                 "all_tasks": selected, "round": 1}
        delivery = skill_cycles.summary_delivery(night, stage / "inputs",
            json.loads((stage / "inputs/manifest.json").read_text()), local)
        if (delivery.get("verified_summary_requests") != 2 or delivery.get("summary_requests_unknown") != 0
                or delivery.get("verified_trajectory_deliveries") != 4 or delivery.get("status") != "verified"):
            raise ValueError("Cleanup revision requires both exact completed user summaries")
        branches[branch_id] = {key: retain(path, Path(branch_id) / filename) for key, path, filename in (
            ("proposal", proposal_path, "proposal-summary.json"),
            ("native_started", night / "native-started.json", "native-started.json"),
            ("summary_delivery", night / "summary-delivery.json", "summary-delivery.json"),
            ("user_context_base", attempt / "user-context/base.json", "user-context-base.json"))}
    if not branches:
        raise ValueError("No exact pre-native cleanup failures are eligible for this revision")
    document = {"policy": "native-preflight-cleanup-revision-v1", "protocol_hash": canonical_hash(frozen),
        "frozen_protocol": _cleanup_revision_ref(run_dir / "frozen-protocol.json"), "sources": sources,
        "failure_state": retain(run_dir / "state.json", Path("failure-state.json")), "branches": branches,
        "resume_scope": "same-Day-same-user-summaries-before-first-scientific-native-call"}
    pending = archive / "prepared-revision.json"
    write_json(pending, document)
    validate_cleanup_revision(run_dir, revision_ref=_cleanup_revision_ref(pending))
    with destination.open("xb") as stream:
        stream.write(pending.read_bytes())
    return _cleanup_revision_ref(destination)


def validate_cleanup_revision(run_dir: Path, *, config: dict | None = None, tasks: list | None = None,
                              revision_ref: dict | None = None) -> dict:
    reference = revision_ref or _cleanup_revision_ref(Path(run_dir) / "execution-revision.json")
    revision = _recovery_json(reference)
    frozen = _recovery_json(revision["frozen_protocol"])
    scientific = frozen.get("config", {})
    if (revision.get("policy") != "native-preflight-cleanup-revision-v1"
            or revision.get("protocol_hash") != canonical_hash(frozen)
            or scientific.get("execution_plan") != "skill-centric-multiarm-v1"
            or scientific.get("multiarm_stage") != "smoke" or scientific.get("native_user_context_policy") != "user-batch-context-v1"
            or scientific.get("users") != 2 or scientific.get("expected_task_count") != 2 or scientific.get("rounds") != 1
            or config is not None and public_config(config) != frozen["config"]
            or tasks is not None and tasks != frozen["tasks"]):
        raise ValueError("Cleanup revision cannot change the frozen scientific protocol or tasks")
    changed = {row["name"]: row for row in revision["sources"]}
    if len(changed) != len(revision["sources"]) or set(changed) != {
            "scripts/wildclawbench/environment.py", "scripts/wildclawbench/run.py", "scripts/injection/skill_cycles.py"}:
        raise ValueError("Cleanup revision source coverage differs")
    if not set(changed) <= frozen.get("source_hashes", {}).keys():
        raise ValueError("Cleanup revision lacks original hashes for its changed sources")
    current_protocol = Path(run_dir) / "frozen-protocol.json"
    if current_protocol.exists() and _cleanup_revision_ref(current_protocol)["sha256"] != revision["frozen_protocol"]["sha256"]:
        raise ValueError("Cleanup revision differs from the retained frozen protocol")
    for name, digest in frozen["source_hashes"].items():
        if Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError("Cleanup revision has an invalid source path")
        expected = digest
        if name in changed:
            row = changed[name]
            for key in ("before", "actual"):
                if _cleanup_revision_ref(Path(row[key]["path"])) != row[key]:
                    raise ValueError("Cleanup revision source evidence changed")
            if (row["before"]["sha256"] != digest or row["scope"] != _cleanup_revision_scope(name,
                    Path(row["before"]["path"]).read_bytes(), Path(row["actual"]["path"]).read_bytes())):
                raise ValueError("Cleanup revision is not bound to its original source")
            expected = row["actual"]["sha256"]
        if _cleanup_revision_ref(REPOSITORY / name)["sha256"] != expected:
            raise ValueError("Cleanup revision implementation differs from the actual source")
    state = _recovery_json(revision["failure_state"])
    if not revision.get("branches"):
        raise ValueError("Cleanup revision lacks original failure evidence")
    if not set(revision["branches"]) <= {row["id"] for row in scientific.get("branches", [])}:
        raise ValueError("Cleanup revision contains a branch outside the original smoke")
    for branch, refs in revision["branches"].items():
        docs = {key: _recovery_json(value) for key, value in refs.items()}
        proposal, delivery = docs["proposal"], docs["summary_delivery"]
        failed = state.get("branches", {}).get(branch, {})
        if (failed.get("status") != "failed" or failed.get("failed_phase") != "night" or failed.get("failed_round") != 1
                or failed.get("error") != "Native context preflight ownership cleanup failed"
                or proposal.get("status") != "failed" or proposal.get("phase") != "native_running"
                or proposal.get("error") != "RuntimeError: Native context preflight ownership cleanup failed"
                or proposal.get("candidates") != [] or docs["native_started"].get("protocol_hash") != revision["protocol_hash"]
                or docs["native_started"].get("branch_id") != branch or docs["native_started"].get("round") != 1
                or delivery.get("verified_summary_requests") != 2 or delivery.get("verified_trajectory_deliveries") != 4
                or delivery.get("status") != "verified" or len(docs["user_context_base"].get("requests", [])) != 2):
            raise ValueError("Cleanup revision failure or completed summary evidence differs")
    return {"protocol_hash": revision["protocol_hash"], "reference": reference, "branches": list(revision["branches"])}


def verify_cleanup_revision_sources(root: Path, frozen: dict, revision_ref: dict | None = None) -> dict | None:
    path = Path(root) / "execution-revision.json"
    if revision_ref is not None or path.exists():
        verified = validate_cleanup_revision(root, revision_ref=revision_ref)
        if verified["protocol_hash"] != canonical_hash(frozen):
            raise ValueError("Cleanup revision belongs to another frozen smoke")
        return verified["reference"]
    for name, digest in frozen.get("source_hashes", {}).items():
        if (Path(name).is_absolute() or ".." in Path(name).parts
                or _cleanup_revision_ref(REPOSITORY / name)["sha256"] != digest):
            raise ValueError("Smoke implementation differs from the current source")
    return None


def retain_cleanup_revision(reference: dict, destination: Path) -> dict:
    """Retain only the revision's frozen source and failure documents before smoke cleanup."""
    revision = _recovery_json(reference)
    validate_cleanup_revision(Path(reference["path"]).parent, revision_ref=reference)
    destination = Path(destination)
    def retain(value):
        if isinstance(value, dict) and set(value) == {"path", "sha256"}:
            source = Path(value["path"])
            if _cleanup_revision_ref(source) != value:
                raise ValueError("Cleanup revision changed during retention")
            target = destination / "files" / (value["sha256"] + source.suffix)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                with target.open("xb") as stream:
                    stream.write(source.read_bytes())
            if target.read_bytes() != source.read_bytes():
                raise ValueError("Retained cleanup revision evidence changed")
            return _cleanup_revision_ref(target)
        if isinstance(value, dict):
            return {key: retain(item) for key, item in value.items()}
        if isinstance(value, list):
            return [retain(item) for item in value]
        return value
    kept = retain(revision)
    target = destination / "execution-revision.json"
    if target.exists() and json.loads(target.read_text()) != kept:
        raise ValueError("Retained cleanup revision changed")
    if not target.exists():
        write_json(target, kept)
    return _cleanup_revision_ref(target)


def check_services(config: dict):
    health_url = config["local_api_base_url"].removesuffix("/v1") + "/healthz"
    response = httpx.get(health_url, timeout=10, trust_env=False)
    response.raise_for_status()
    status = response.json()
    if not status.get("ready"):
        raise RuntimeError(f"Local capabilities are not ready: {status.get('roles')}")
    if (config.get("alignment") and config.get("protocol_hash")
            and config["protocol_hash"] != status.get("protocol_hash")):
        raise RuntimeError("Gateway protocol differs from the frozen execution protocol")


def _recovery_json(reference: dict) -> dict:
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Incomplete execution recovery reference")
    path = Path(reference["path"])
    if (not path.is_absolute() or path.resolve() != path or path.is_symlink() or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"]):
        raise ValueError("Execution recovery reference changed")
    return json.loads(path.read_text())


def _recovery_files(directory: Path) -> list[dict]:
    if directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory:
        raise ValueError("Execution recovery requires the original actual output directory")
    records = []
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Symlink in frozen failed execution")
        if path.is_file():
            records.append({"path": path.relative_to(directory).as_posix(),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "mode": path.stat().st_mode & 0o777})
        elif not path.is_dir():
            raise ValueError("Non-regular entry in frozen failed execution")
    return records


def _execution_recovery(original: Path, identity: dict, task: dict, run_dir: Path, config: dict) -> dict | None:
    """Select only an explicit independent attempt; never rewrite failed evidence."""
    amendment = config.get("source_amendment")
    if amendment is None:
        return None
    source_ref = {key: amendment[key] for key in ("path", "sha256")}
    document = _recovery_json(source_ref)
    if (document.get("policy") != "correction-fork-source-amendment-v1"
            or document.get("amendment_hash") != canonical_hash({k: v for k, v in document.items() if k != "amendment_hash"})):
        raise ValueError("Execution recovery amendment digest changed")
    recoveries = document.get("execution_recoveries", {})
    if not isinstance(recoveries, dict):
        raise ValueError("Invalid execution recovery map")
    if document.get("epoch") == "collector-scope-boundary-v1":
        previous_ref = document.get("previous_source_amendment")
        expected_path = (Path(document["run_dir"]).parents[1] /
            "operations/flow-fix-20261017/per-skill-fix/dependency-path-fix/context-recovery-fix/source-amendment-v2.json")
        if previous_ref != {"path": str(expected_path), "sha256":
                "f5bf6fe6891b3a2eaa1f7717bd04e90855440a8badf75a9c16d4b5aef5db4b4d"}:
            raise ValueError("Collector scope recovery must pin its actual previous recovery epoch")
        previous = _recovery_json(previous_ref)
        prior, effective = previous.get("sources"), document.get("sources")
        if (previous.get("epoch") != "recovered-context-boundary-v1"
                or previous.get("policy") != "correction-fork-source-amendment-v1"
                or previous.get("amendment_hash") != canonical_hash({k: v for k, v in previous.items()
                                                                     if k != "amendment_hash"})
                or previous.get("base_config") != document.get("base_config")
                or previous.get("run_dir") != document.get("run_dir")
                or previous.get("collections") != document.get("collections")
                or previous.get("execution_recoveries") != recoveries
                or not isinstance(prior, list) or not isinstance(effective, list)
                or len(prior) != 146 or len(effective) != 146
                or any(set(row) != {"path", "sha256"} for row in effective)
                or [row["path"] for row in prior] != [row["path"] for row in effective]
                or len({row["path"] for row in effective}) != 146):
            raise ValueError("Collector scope recovery changed its inherited immutable execution evidence")
        flow = [row["path"] for row in prior if row["path"].endswith("/scripts/injection/flow_fix.py")]
        delta_records = [{"path": before["path"], "before_sha256": before["sha256"], "after_sha256": after["sha256"]}
                         for before, after in zip(prior, effective, strict=True) if before != after]
        delta = {row["path"] for row in delta_records}
        if (len(flow) != 1 or delta != {flow[0], str(Path(__file__).resolve())}
                or document.get("previous_source_delta") != delta_records):
            raise ValueError("Collector scope recovery changed sources outside its reviewed flow/run delta")
        # Reuse the original selector and its v1/receipt/file-map checks. Only this
        # private call receives v2; the caller's actual task config stays in v3.
        return _execution_recovery(original, identity, task, run_dir,
                                   {**config, "source_amendment": previous_ref})
    if not recoveries:
        return None
    if document.get("epoch") != "recovered-context-boundary-v1":
        raise ValueError("Independent execution recovery requires its explicit source epoch")
    previous = _recovery_json(document.get("previous_source_amendment"))
    if (previous.get("policy") != "correction-fork-source-amendment-v1"
            or previous.get("epoch") != "dependency-path-boundary-v1"
            or previous.get("amendment_hash") != canonical_hash({k: v for k, v in previous.items() if k != "amendment_hash"})
            or previous.get("base_config") != document.get("base_config")):
        raise ValueError("Independent recovery lost its pinned previous source amendment")
    receipts = {key: _recovery_json(value) for key, value in recoveries.items()}
    receipt = receipts.get(str(original))
    if receipt is None:
        return None
    new_output = Path(receipt.get("new_output", ""))
    recovery_id = receipt.get("recovery_id")
    if (receipt.get("policy") != "explicit-independent-task-recovery-v1"
            or not isinstance(recovery_id, str) or not recovery_id
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-" for c in recovery_id)
            or recovery_id in {".", ".."} or receipt.get("original_output") != str(original)
            or not original.is_relative_to(run_dir.resolve())
            or not new_output.is_absolute() or new_output.resolve() != new_output or new_output.is_symlink()
            or not new_output.is_relative_to(run_dir.resolve()) or new_output == original
            or new_output.is_relative_to(original) or original.is_relative_to(new_output)):
        raise ValueError("Unsafe or mismatched independent recovery output identity")
    result_ref = receipt.get("original_result")
    failed = _recovery_json(result_ref)
    original_hash = canonical_hash(identity)
    expected = {"execution_hash": original_hash, "phase": identity["phase"], "round": identity["round"],
        "arm": identity["arm"], "candidate_id": identity["candidate_id"], "task_id": task["task_id"],
        "short_id": task["short_id"], "user_id": task["user_id"], "seed": identity["seed"],
        "skill_bank_sha256": identity["bank"], "input_sha256": identity["input"]}
    if (result_ref["path"] != str(original / "result.json")
            or receipt.get("original_execution_hash") != original_hash
            or failed.get("status") != "infrastructure_error" or failed.get("score") is not None
            or any(failed.get(key) != value for key, value in expected.items())
            or _recovery_files(original) != receipt.get("original_files")):
        raise ValueError("Original failed result, execution identity or complete file map changed")
    return {**recoveries[str(original)], "recovery_id": recovery_id,
        "original_output": str(original), "new_output": str(new_output), "original_result": result_ref,
        "original_execution_hash": original_hash, "source_amendment": source_ref}


def run_one(
    task: dict, bank: Path, run_dir: Path, config: dict, phase: str, number: int, arm: str = "", candidate_id: str = ""
) -> dict:
    from scripts.wildclawbench.task_runtime import execute_task, rescore_task

    input_proof = None
    sandbox = task.get("sandbox_input_manifest")
    if sandbox is not None:
        if not is_skill_centric(config) or not isinstance(sandbox, dict):
            raise ValueError("Observer input derivatives require the skill-centric protocol")
        from scripts.injection.e2e import tree_manifest
        root, source = Path(sandbox.get("root", "")), Path(task.get("source_path", ""))
        if (not root.is_absolute() or root.is_symlink() or not root.is_dir()
                or not source.is_absolute() or source.is_symlink() or not source.is_file()
                or tree_manifest(root) != sandbox
                or hashlib.sha256(source.read_bytes()).hexdigest() != task.get("source_sha256")):
            raise ValueError("Frozen observer input or task source changed")
        input_proof = {"policy": "skill-centric-frozen-observer-input-v1", "validated": True,
                       "input_sha256": sandbox["sha256"], "source_sha256": task["source_sha256"]}
    elif task.get("input_sha256"):
        from scripts.wildclawbench.provenance import validate_task_inputs

        input_proof = validate_task_inputs(config, task)
    bank_hash = tree_hash(bank)
    assignment = assignment_metadata(task) if is_skill_centric(config) else {}
    if assignment and assignment["assignment_round"] != number:
        raise ValueError("Execution round differs from its frozen assignment")
    key = task_key(task, config)
    task_seed = paired_assignment_seed(task, config) if assignment else config["seed"]
    identity = {
        "phase": phase,
        "round": number,
        "arm": arm,
        "candidate_id": candidate_id,
        "task_id": task["task_id"],
        "bank": bank_hash,
        "config": config["protocol_hash"],
        "input": sandbox["sha256"] if sandbox is not None else task.get("input_sha256", task["source_sha256"]),
        "seed": task_seed,
    }
    if assignment:
        from scripts.wildclawbench.skill_assignments import execution_sampling_identity
        attempt = config.get("execution_attempt", 1)
        if type(attempt) is not int or attempt <= 0:
            raise ValueError("execution_attempt must be a positive integer")
        identity.update(**assignment, execution_attempt=attempt,
                        experiment_protocol=config["experiment_protocol"],
                        execution_run=str(run_dir.resolve()))
        try:
            identity.update(execution_sampling_identity(config, phase=phase))
        except ValueError as error:
            raise resilient_runner.ProtocolError(str(error)) from error
    directory = (
        execution_root(run_dir, config)
        / phase
        / f"{number:02d}"
        / (candidate_id or "main")
        / (arm or "shared")
        / key
    )
    recovery = _execution_recovery(directory.resolve(), identity, task, run_dir, config)
    if recovery:
        identity["recovery_id"] = recovery["recovery_id"]
        directory = Path(recovery["new_output"])
        if directory.exists() and not (directory / "result.json").is_file():
            raise RuntimeError("Independent recovery already started without a sealed result; reconcile its original process")
        if input_proof is None:
            from scripts.wildclawbench.provenance import validate_task_inputs
            input_proof = validate_task_inputs(config, task)
    execution_hash = canonical_hash(identity)
    directory.mkdir(parents=True, exist_ok=True)
    if recovery or sandbox is not None:
        write_json(directory / "input-validation.json", input_proof)
    result_path = directory / "result.json"
    previous = json.loads(result_path.read_text()) if result_path.exists() else None
    if previous and previous.get("execution_hash") != execution_hash:
        raise ValueError(f"Refusing cross-bank/config result reuse: {directory}")
    if previous and assignment and (any(previous.get(k) != v for k, v in assignment.items())
                                    or previous.get("execution_id") != execution_hash[:24]):
        raise ValueError("Cached result belongs to a different skill assignment execution")
    if recovery and previous:
        if previous.get("execution_recovery") != recovery:
            raise ValueError("Independent recovery result belongs to another immutable receipt")
        if previous.get("status") not in {"completed", "pending_score"}:
            raise RuntimeError("Independent Agent recovery allowance is used; refusing another Agent call")
    if previous and previous.get("status") == "completed":
        if alignment_settings(config):
            from scripts.wildclawbench.alignment_catalog import inspect_bank, load_binding

            saved = json.loads((directory / "execution-binding.json").read_text())
            run_id = "wcb-" + hashlib.sha256(str(directory.resolve()).encode()).hexdigest()[:20]
            registered = load_binding(config, run_id, execution_hash[:24])
            if saved != registered:
                raise ValueError("Cached result differs from its immutable execution binding")
            current = inspect_bank(bank)
            if any(current[key] != registered[key] for key in ("bank_sha256", "files", "directories", "skills")):
                raise ValueError("Supplied bank manifest changed before completed result reuse")
        return previous
    if (previous and previous.get("scoring_recovery_eligible") is not True
            and (previous.get("status") == "pending_score" or (directory / "execution.json").exists())):
        # Sealing an Agent output does not authorize rerunning successful or
        # deterministically failed judge calls. Preserve the original unknown.
        return previous
    started = previous.get("started_at", now()) if previous else now()
    task_config = {
        **config,
        "task": task,
        "user_id": task["user_id"],
        "phase": phase,
        "round": number,
        "seed": task_seed,
        "execution_id": execution_hash[:24],
    }
    if assignment:
        requested = config.get("required_shared_skill")
        if requested is not None and requested != assignment["target_skill"]:
            raise ValueError("required_shared_skill conflicts with the assigned target")
        if not (bank / assignment["target_skill"] / "SKILL.md").is_file():
            raise ValueError("Assigned target skill is absent from the execution bank")
        task_config.update(**assignment, arm=arm, required_shared_skill=assignment["target_skill"],
                           assignment_seed_base=config["seed"], execution_identity=identity)
    if resilient_runner.enabled(config):
        budget = resilient_runner.active_budget(config)
        if budget is not None:
            task_config = budget.cap_config(task_config, f"{phase}:{number}:{candidate_id or 'main'}:{task['short_id']}")
    if config.get("output_run_dir"):
        task_config["log_dir"] = str(output_root(run_dir, config) / "logs" / "executions" / phase
            / f"{number:02d}" / (candidate_id or "main") / (arm or "shared") / key)
    if recovery:
        task_config["execution_recovery"] = recovery
    event(
        run_dir,
        "task_started",
        phase=phase,
        round=number,
        arm=arm,
        task=task["short_id"],
        candidate_id=candidate_id,
        bank_sha256=bank_hash,
    )
    result = {}
    attempt_seconds = 0.0
    attempts = 1 if recovery else config["infrastructure_retries"] + 1
    for attempt in range(attempts):
        attempt_start = time.monotonic()
        try:
            if previous and previous.get("status") == "pending_score":
                result = rescore_task(task["task_id"], directory, task_config)
            else:
                result = execute_task(task["task_id"], bank, directory, task_config)
        except Exception as error:
            result = {"status": "infrastructure_error", "score": None, "error": f"{type(error).__name__}: {error}"}
        attempt_seconds += time.monotonic() - attempt_start
        if result.get("status") != "infrastructure_error":
            break
        if attempt < attempts - 1:
            event(
                run_dir,
                "infrastructure_retry",
                phase=phase,
                task=task["short_id"],
                attempt=attempt + 1,
                error=result.get("error"),
            )
    if tree_hash(bank) != bank_hash:
        raise RuntimeError("Frozen bank was modified during task execution")
    score = result.get("score", result.get("overall_score"))
    if score is not None and not 0 <= float(score) <= 1:
        raise ValueError(f"Invalid normalized benchmark score: {score}")
    if score is not None:
        score = float(score)
    result.update(
        experiment_record=True,
        execution_hash=execution_hash,
        phase=phase,
        round=number,
        arm=arm,
        candidate_id=candidate_id,
        user_id=task["user_id"],
        task_id=task["task_id"],
        short_id=task["short_id"],
        category=task["category"],
        score=score,
        skill_bank_sha256=bank_hash,
        input_sha256=identity["input"],
        task_source_sha256=task["source_sha256"],
        started_at=started,
        finished_at=now(),
        output_dir=str(directory),
        seed=task_seed,
    )
    result["last_attempt_wall_seconds"] = attempt_seconds
    if recovery:
        result.update(execution_recovery=recovery, original_execution_hash=recovery["original_execution_hash"],
                      independent_agent_attempt=True)
    result["wall_seconds"] = (previous.get("wall_seconds", 0) if previous else 0) + attempt_seconds
    result.setdefault("timed_out", False)
    result.setdefault("tool_errors", 0)
    session = result.setdefault("session", {})
    session.update(
        task_id=task["task_id"],
        session_id=execution_hash[:24],
        user_id=task["user_id"],
        phase=phase,
        round=number,
        skill_bank_sha256=bank_hash,
        outcome={"score": score, "timed_out": result["timed_out"], "tool_errors": result["tool_errors"]},
    )
    if assignment:
        metadata = {**assignment, "execution_id": execution_hash[:24], "arm": arm,
                    "execution_status": result["status"], "execution_attempt": identity["execution_attempt"],
                    "seed": task_seed}
        result.update(metadata)
        session.update(metadata)
    write_json(result_path, result)
    event(
        run_dir,
        "task_finished",
        phase=phase,
        round=number,
        arm=arm,
        task=task["short_id"],
        status=result["status"],
        score=score,
        seconds=result["wall_seconds"],
    )
    return result


def run_stage(
    tasks: list[dict],
    bank: Path,
    run_dir: Path,
    config: dict,
    phase: str,
    number: int,
    arm: str = "",
    candidate_id: str = "",
) -> list[dict]:
    resilient = resilient_runner.execution_protocol(config)
    if resilient:
        bank_hash = tree_hash(bank)
        cases = [resilient_runner.Case(task_key(task, config), {
            "task_id": task["task_id"], "short_id": task["short_id"],
            "source_sha256": task["source_sha256"],
            "input_sha256": task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256")),
            "bank_sha256": bank_hash, "protocol_hash": config["protocol_hash"],
            "phase": phase, "round": number, "arm": arm, "candidate_id": candidate_id,
            **({**assignment_metadata(task), "execution_attempt": config.get("execution_attempt", 1),
                "execution_run": str(run_dir.resolve()), "seed": paired_assignment_seed(task, config)}
               if is_skill_centric(config) else {}),
        }, task) for task in tasks]
        if len({case.key for case in cases}) != len(cases):
            raise ValueError("Execution queue contains duplicate task assignments")
        queue_id = canonical_hash({"phase": phase, "round": number, "arm": arm,
                                   "candidate_id": candidate_id, "bank": bank_hash})[:24]
        def execute_case(case):
            result = run_one(case.payload, bank, run_dir, config, phase, number, arm, candidate_id)
            result_path = Path(result["output_dir"]) / "result.json"
            retry_eligible = True
            retry_reason = None
            if result.get("status") in {"infrastructure_error", "pending_score"}:
                execution_path = Path(result["output_dir"]) / "execution.json"
                try:
                    execution = json.loads(execution_path.read_text())
                except FileNotFoundError:
                    execution = None
                except (OSError, json.JSONDecodeError):
                    execution = {"status": "unreadable_agent_execution_evidence"}
                if execution is not None and execution.get("status") != "agent_completed":
                    # An incomplete/failed Agent execution cannot be retried:
                    # that would be a second stochastic task execution.  A
                    # completed Agent snapshot stays eligible because the task
                    # runtime enters replay-only scoring when execution.json is
                    # already sealed as agent_completed.
                    retry_eligible = False
                    retry_reason = "agent_started_evidence_sealed"
                elif execution is not None:
                    retry_eligible = result.get("scoring_recovery_eligible") is True
                    retry_reason = ("frozen_agent_output_score_recovery" if retry_eligible
                                    else "scoring_recovery_not_explicitly_eligible")
                elif result.get("status") == "pending_score":
                    retry_eligible = False
                    retry_reason = "scoring_recovery_lacks_agent_snapshot"
                elif (result.get("infrastructure_retry_eligible") is False
                      or any((Path(result["output_dir"]) / name).exists() for name in (
                          "agent-started.json", "agent.stdout", "agent.stderr", "chat.jsonl", "agent-quiescence.json"))):
                    retry_eligible = False
                    retry_reason = "agent_started_evidence_unsealed"
            return {"status": result.get("status"), "score": result.get("score"),
                    "task_id": result.get("task_id"), "short_id": result.get("short_id"),
                    "error_type": result.get("error_type"), "error": result.get("error"),
                    "infrastructure_retry_eligible": retry_eligible,
                    "infrastructure_retry_reason": retry_reason,
                    "scoring_recovery_eligible": result.get("scoring_recovery_eligible"),
                    **({key: result.get(key) for key in ("assignment_id", "execution_id")}
                       if is_skill_centric(config) else {}),
                    "result_reference": {"path": str(result_path.resolve()),
                        "sha256": hashlib.sha256(result_path.read_bytes()).hexdigest()}}

        def classify_case(result):
            classification = resilient_runner.classify_result(result)
            if config.get("execution_plan") in {"skill-centric-paired-one-night-v1", "skill-centric-multiarm-v1"}:
                reference = result.get("result_reference", {})
                with PAIRED_CIRCUIT_LOCK:
                    resilient_runner.observe_infrastructure_result(
                        Path(config["paired_infrastructure_circuit"]),
                        "case:" + canonical_hash(reference),
                        error_type=result.get("error_type"), error=result.get("error"))
            if (classification.status == "transient"
                    and result.get("infrastructure_retry_eligible") is False):
                return resilient_runner.Classification(
                    "terminal_transient", classification.error_type, classification.error)
            return classification

        def recover_interrupted_case(case, _record):
            """Allow resume only when another stochastic Agent call is impossible."""
            directory = (
                execution_root(run_dir, config)
                / phase
                / f"{number:02d}"
                / (candidate_id or "main")
                / (arm or "shared")
                / case.key
            )
            if not directory.exists():
                # The queue submitted the callback, but run_one never created
                # its execution directory, so no Agent process was started.
                return True
            if directory.is_symlink() or not directory.is_dir():
                return False
            result_path = directory / "result.json"
            try:
                prior = json.loads(result_path.read_text()) if result_path.is_file() else None
            except (OSError, json.JSONDecodeError):
                return False
            if isinstance(prior, dict) and prior.get("status") == "completed":
                # run_one verifies the frozen execution identity before reuse.
                return True
            execution_path = directory / "execution.json"
            try:
                execution = json.loads(execution_path.read_text())
            except (OSError, json.JSONDecodeError):
                return False
            # Recovery also needs an explicit runtime classification proving
            # that rerunning the judge cannot repeat any successful judgment.
            return (execution.get("status") == "agent_completed" and isinstance(prior, dict)
                    and prior.get("scoring_recovery_eligible") is True)

        outcomes = resilient_runner.run_case_queue(cases, execute_case,
            run_dir / "operations/resilient-queues" / (queue_id + ".json"),
            max_workers=resilient["max_concurrency"],
            max_transient_retries=resilient["max_transient_retries"],
            same_signature_limit=resilient["circuit_breaker"]["same_signature_limit"],
            classify=classify_case,
            budget=resilient_runner.active_budget(config),
            recover_interrupted=recover_interrupted_case)
        results = []
        for task in tasks:
            outcome = outcomes[task_key(task, config)]
            queued = outcome.get("result", {})
            reference = queued.get("result_reference")
            if isinstance(reference, dict) and (outcome["status"] == "completed" or is_skill_centric(config)):
                path = Path(reference.get("path", ""))
                expected_root = execution_root(run_dir, config).resolve()
                if (not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(expected_root)
                        or hashlib.sha256(path.read_bytes()).hexdigest() != reference.get("sha256")):
                    raise resilient_runner.ProtocolError("Queued result reference changed or escaped its execution root")
                result = json.loads(path.read_text())
                if (result.get("task_id"), result.get("short_id")) != (task["task_id"], task["short_id"]):
                    raise resilient_runner.ProtocolError("Queued result reference belongs to another task")
                if is_skill_centric(config) and any(
                        result.get(key) != value for key, value in assignment_metadata(task).items()):
                    raise resilient_runner.ProtocolError("Queued result reference belongs to another assignment")
            else:
                result = {"status": "infrastructure_error" if outcome["status"] == "circuit_open" else "failed",
                    "score": None, "task_id": task["task_id"], "short_id": task["short_id"],
                    "error_type": "CircuitBreakerOpen" if outcome["status"] == "circuit_open" else "CaseFailure",
                    "error": str(outcome.get("reason", queued.get("error", "case did not complete")))}
                if is_skill_centric(config):
                    result.update(assignment_metadata(task))
            results.append(result)
        if not is_skill_centric(config) and config.get("execution_plan") != "longitudinal-day-night-text-endpoint-v1":
            generate(run_dir, config["all_tasks"])
        pending = [row for row in results if row.get("status") != "completed" or row.get("score") is None]
        if pending:
            circuits = [row for row in outcomes.values() if row.get("status") == "circuit_open"]
            if circuits:
                raise resilient_runner.CircuitBreakerOpen(
                    f"{phase} {number}: infrastructure circuit opened; no further cases were scheduled")
            if is_skill_centric(config):
                return sorted(results, key=lambda row: task_key(row, config))
            error = RuntimeError(f"{phase} {number}: {len(pending)} isolated cases incomplete; checkpoint is resumable")
            error.case_outcomes = outcomes
            raise error
        return sorted(results, key=lambda row: task_key(row, config))
    # One worker per fixed simulated user; each user's tasks are sequential.
    assignments = ({task["user_id"]: [] for task in tasks} if is_skill_centric(config) else
                   {f"user-{i + 1:02d}": [] for i in range(config["users"])})
    for task in tasks:
        assignments[task["user_id"]].append(task)

    def worker(user_tasks):
        return [run_one(task, bank, run_dir, config, phase, number, arm, candidate_id) for task in user_tasks]

    results = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=config["users"]) as pool:
        jobs = [pool.submit(worker, rows) for rows in assignments.values() if rows]
        for job in concurrent.futures.as_completed(jobs):
            results.extend(job.result())
    if not is_skill_centric(config) and config.get("execution_plan") != "longitudinal-day-night-text-endpoint-v1":
        generate(run_dir, config["all_tasks"])
    pending = [r for r in results if r["status"] != "completed" or r["score"] is None]
    if pending:
        raise RuntimeError(
            f"{phase} {number}: {len(pending)} tasks need infrastructure/score repair; "
            "resume reuses completed executions"
        )
    return sorted(results, key=lambda r: task_key(r, config))


def outcome_preference(old: list[dict], new: list[dict], directory: Path, config: dict) -> str:
    """Blind per-task comparison by the frozen judge, using real outcome evidence."""
    from scripts.wildclawbench.task_runtime import _judge_api_url, local_judge_settings

    directory.mkdir(parents=True, exist_ok=True)
    mode = config.get("experiment_protocol")
    old_by_id = {pair_key(r, mode): r for r in old}
    if (len(old_by_id) != len(old) or len({pair_key(r, mode) for r in new}) != len(new)
            or set(old_by_id) != {pair_key(r, mode) for r in new}):
        raise ValueError("Outcome comparison requires distinct matching execution assignments")
    verdicts = []
    for candidate in new:
        comparison_key = pair_key(candidate, mode)
        baseline = old_by_id[comparison_key]
        path = directory / (task_key(candidate, config) + ".json")
        def evidence(record):
            session = record.get("session", {})
            trajectory = json.dumps(
                session.get("turns", session.get("messages", session.get("transcript", []))), ensure_ascii=False
            )
            # Full trajectories remain on disk; comparison sees the declared final window and score diagnostics.
            return {
                "score": record["score"],
                "scores": record.get("scores"),
                "timeout": record["timed_out"],
                "tool_errors": record["tool_errors"],
                "grading": record.get("grading_details", record.get("grading")),
                "final_trajectory_window": trajectory[-48000:],
                "trajectory_characters": len(trajectory),
            }

        flip = int(hashlib.sha256(comparison_key.encode()).hexdigest(), 16) % 2
        branches = [evidence(baseline), evidence(candidate)]
        if flip:
            branches.reverse()
        prompt = {"task_id": candidate["task_id"], "A": branches[0], "B": branches[1]}
        body = {
            "model": config.get("judge_model_id") if config.get("external_judge") else config["model_id"],
            "max_tokens": 4096,
            "messages": [
                {
                    "role": "system",
                    "content": "Compare two real executions of the same task. Use measured benchmark "
                    "scores, deliverables in the trajectory, failures and stability. Do not reward longer text. "
                    "Return only JSON with preference: A, B, or tie, and a concise reason. "
                    "Prefer tie without demonstrated improvement.",
                },
                {"role": "user", "content": json.dumps(prompt, ensure_ascii=False)},
            ],
        }
        identity = {
            "policy": "outcome-comparator-evidence-v2", "task_id": candidate["task_id"],
            "baseline_bank_sha256": baseline["skill_bank_sha256"],
            "candidate_bank_sha256": candidate["skill_bank_sha256"],
            "baseline_evidence_sha256": canonical_hash(baseline),
            "candidate_evidence_sha256": canonical_hash(candidate),
            "request_sha256": canonical_hash(body),
            "judge_policy": {key: config.get(key) for key in (
                "protocol_hash", "external_judge", "model_id", "model_revision", "seed", "temperature",
                "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "reasoning_effort",
                "enable_thinking", "max_tokens", "context_length", "judge_model_id", "judge_model_revision",
                "judge_reasoning_effort", "judge_max_tokens")},
            "local_judge_settings": local_judge_settings(config),
        }

        def interpret(verdict):
            if not isinstance(verdict, dict) or verdict.get("preference") not in {"A", "B", "tie"}:
                raise ValueError("Invalid outcome comparator result; candidate remains pending")
            return ("tie" if verdict["preference"] == "tie" else
                    "candidate" if verdict["preference"] == ("A" if flip else "B") else "baseline")

        if path.exists():
            saved = json.loads(path.read_text())
            if (saved.get("comparison_identity") != identity
                    or saved.get("baseline_bank") != baseline["skill_bank_sha256"]
                    or saved.get("candidate_bank") != candidate["skill_bank_sha256"]
                    or saved.get("blind_swap") != bool(flip)
                    or saved.get("preference") != interpret(saved.get("verdict"))):
                raise ValueError("Cached outcome comparison evidence, bank or judge policy changed")
            verdicts.append(saved["preference"])
            continue
        comparison_id = "compare-" + hashlib.sha256(str(directory).encode()).hexdigest()[:24]
        budget = resilient_runner.active_budget(config) if resilient_runner.enabled(config) else None
        timeout = max(1, int(min(1800, budget.require_remaining("outcome-comparator")))) if budget else 1800
        response = httpx.post(
            _judge_api_url(config["local_api_base_url"].removesuffix("/v1")
                           + f"/runs/{comparison_id}/v1", config) + "/chat/completions",
            json=body,
            headers={"Authorization": "Bearer " + config["local_api_key"]},
            timeout=timeout,
            trust_env=False,
        )
        response.raise_for_status()
        payload = response.json()
        choices = payload.get("choices") if isinstance(payload, dict) else None
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("Outcome comparator returned no valid completion; candidate remains pending")
        choice = choices[0]
        raw = choice.get("message", {}).get("content") if isinstance(choice.get("message"), dict) else None
        if choice.get("finish_reason") != "stop" or not isinstance(raw, str) or not raw.strip():
            raise ValueError("Outcome comparator response is incomplete or empty; candidate remains pending")
        content = raw.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        verdict = json.loads(content)
        preference = interpret(verdict)
        write_json(
            path,
            {
                "preference": preference,
                "blind_swap": bool(flip),
                "verdict": verdict,
                "baseline_bank": baseline["skill_bank_sha256"],
                "candidate_bank": candidate["skill_bank_sha256"],
                "comparison_identity": identity,
            },
        )
        verdicts.append(preference)
    return (
        "candidate"
        if "candidate" in verdicts and "baseline" not in verdicts
        else "baseline"
        if "baseline" in verdicts
        else "tie"
    )


def _alignment_skip(run_dir: Path, number: int, candidate: dict, reason: str, evidence: dict,
                    *, score_available: bool = False) -> None:
    write_json(run_dir / "operations/unattended/skips" / f"alignment-{number:02d}-{candidate['candidate_id']}.json", {
        "kind": "candidate", "phase": "validation", "round": number,
        "candidate_id": candidate["candidate_id"], "name": candidate["name"], "reason": reason,
        "score_available": score_available, "evidence": evidence, "timestamp": now(),
    })


def _resilient_candidate_failure(run_dir: Path, number: int, candidate: dict, error: Exception,
                                 validation: Path | None = None) -> dict:
    """Seal one candidate as unknown while leaving unrelated candidates runnable."""
    candidate_id = str(candidate.get("candidate_id") or canonical_hash(candidate)[:24])
    decision = {"accepted": False, "pending": False, "unknown": True,
        "reason": "candidate_validation_error", "error_type": type(error).__name__, "error": str(error),
        "candidate_id": candidate_id, "name": candidate.get("name"), "timestamp": now()}
    if validation is not None:
        write_json(validation / "decision.json", decision)
    _alignment_skip(run_dir, number, {**candidate, "candidate_id": candidate_id,
                    "name": candidate.get("name", "unknown")},
                    "candidate_validation_error", decision, score_available=False)
    event(run_dir, "candidate_isolated_failure", round=number, **decision)
    return decision


def _verify_skill_dependencies(candidate: dict, bank: Path) -> None:
    contract = candidate.get("dependency_contract")
    if not isinstance(contract, dict) or contract.get("policy") != "parent-bound-cross-skill-files-v1":
        raise ValueError("Missing per-skill parent dependency contract")
    dependencies = contract.get("dependencies")
    if not isinstance(dependencies, list):
        raise ValueError("Invalid per-skill dependencies")
    for item in dependencies:
        skill, relative = item.get("skill"), item.get("path")
        if (not isinstance(skill, str) or not skill or Path(skill).name != skill or skill in {".", ".."}
                or skill == candidate["bundles"][0]["name"] or not isinstance(relative, str) or not relative
                or Path(relative).is_absolute() or ".." in Path(relative).parts):
            raise ValueError("Unsafe or non-cross-skill dependency")
        path = bank / skill / relative
        if (not path.is_file() or not path.resolve().is_relative_to(bank.resolve())
                or hashlib.sha256(path.read_bytes()).hexdigest() != item.get("sha256")):
            raise ValueError(f"Per-skill dependency changed: {skill}/{relative}")


def _merge_skill(working: Path, candidate: dict, previously_accepted: list[dict], validation: Path,
                 config: dict) -> tuple[Path, dict]:
    from scripts.wildclawbench.environment import preflight_candidate_bank

    bundle = candidate["bundles"][0]
    identity = alignment_candidate_id(candidate, config)
    parent_hash = tree_hash(working)
    proposed = validation / "merged-bank"
    building = validation / "merged-bank.building"
    if building.exists():
        shutil.rmtree(building)
    shutil.copytree(working, building)
    target = building / bundle["name"]
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(bundle["bundle_dir"], target)
    if tree_hash(target) != bundle["bundle_sha256"]:
        raise ValueError("Accepted skill bytes changed while merging")
    proposed_hash = tree_hash(building)
    if proposed.exists():
        if tree_hash(proposed) != proposed_hash:
            raise ValueError("Cached per-skill merge bank changed")
        shutil.rmtree(building)
    else:
        os.replace(building, proposed)
    binding = {"scope": "per-skill-v1", "candidate_id": identity,
               "merge_parent_sha256": parent_hash, "merged_bank_sha256": proposed_hash}
    path = validation / "merge-decision.json"
    if path.exists():
        decision = json.loads(path.read_text())
        if any(decision.get(key) != value for key, value in binding.items()):
            raise ValueError("Cached per-skill merge belongs to another parent or candidate")
    else:
        try:
            for accepted in [*previously_accepted, candidate]:
                _verify_skill_dependencies(accepted, proposed)
        except ValueError as error:
            decision = {"accepted": False, "reason": "merged_dependency_changed", "error": str(error)}
        else:
            preflight_candidate = {"candidate_id": "merge-" + identity + "-" + proposed_hash[:12]}
            resilient = resilient_runner.enabled(config)
            preflight = None
            for attempt in range(2) if resilient else range(1):
                attempt_file = validation / f"merge-preflight-attempt-{attempt}.json"
                preflight = json.loads(attempt_file.read_text()) if attempt_file.exists() else None
                if preflight is None:
                    preflight = preflight_candidate_bank(proposed, preflight_candidate, config)
                    if resilient:
                        preflight = {**preflight, "preflight_attempt_index": attempt,
                                     "candidate_bank_sha256": proposed_hash}
                        write_json(attempt_file, preflight)
                if resilient:
                    if (preflight.get("preflight_attempt_index"),
                            preflight.get("candidate_bank_sha256")) != (attempt, proposed_hash):
                        raise ValueError("Cached merge preflight attempt belongs to different content")
                    resilient_runner.observe_infrastructure_result(
                        validation.parents[1] / "infrastructure-circuit.json",
                        f"merge-preflight:{identity}:{attempt}",
                        error_type=preflight.get("error_type"), error=preflight.get("error"))
                    if (resilient_runner.infrastructure_signature(
                            preflight.get("error_type"), preflight.get("error")) is not None
                            and attempt == 0):
                        continue
                break
            infrastructure_unknown = bool(preflight and preflight.get("unknown") is True
                                          and preflight.get("infrastructure_signature"))
            decision = {"accepted": preflight.get("passed") is True,
                        "reason": ("merged" if preflight.get("passed") is True else
                                   "merge_preflight_infrastructure_unknown" if infrastructure_unknown else
                                   "merge_preflight_rejected"),
                        "preflight": preflight}
            if resilient:
                decision["unknown"] = infrastructure_unknown
        decision.update(binding)
        write_json(path, decision)
    if tree_hash(working) != parent_hash or tree_hash(proposed) != proposed_hash:
        raise ValueError("Per-skill merge preflight changed immutable bank bytes")
    return (proposed if decision["accepted"] else working), decision


def _collector_revision(config: dict, directory: Path) -> dict | None:
    """Select a sealed offline collection without changing execution identities."""
    reference = config.get("collector_revision")
    if reference is None:
        return None
    path = Path(reference["path"])
    if hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"]:
        raise ValueError("Collector revision manifest changed")
    revision = json.loads(path.read_text())
    if (revision.get("policy") != "native-collector-revision-v1"
            or revision.get("protocol_hash") != config["protocol_hash"]
            or revision.get("night_dir") != str(directory.resolve())):
        raise ValueError("Collector revision belongs to another protocol or Night")
    for key in ("candidates", "summary"):
        item = revision[key]
        if hashlib.sha256(Path(item["path"]).read_bytes()).hexdigest() != item["sha256"]:
            raise ValueError("Collector revision artifact changed: " + key)
    return revision


def recover_native_length(number: int, bank: Path, sessions: list[dict], run_dir: Path,
                          config: dict) -> dict:
    """Continue one authenticated truncated Night without replacing its failed evidence."""
    from scripts.injection import native_night_flow as flow
    from scripts.injection.flow_fix import owning_container_copytree
    from scripts.wildclawbench.evolution import resume_atomic_proposal

    reference = config.get("native_night_recovery")
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise resilient_runner.ProtocolError("Native length recovery requires its frozen reference")
    descriptor_path = Path(reference["path"])
    if (descriptor_path.is_symlink() or not descriptor_path.is_file()
            or hashlib.sha256(descriptor_path.read_bytes()).hexdigest() != reference["sha256"]):
        raise resilient_runner.ProtocolError("Native length recovery descriptor changed")
    descriptor = json.loads(descriptor_path.read_text())
    directory = run_dir / "nights" / f"{number:02d}"
    expected = {"policy": "same-session-length-recovery-v1", "night_dir": str(directory.resolve()),
        "protocol_hash": config["protocol_hash"], "target_skill": config["target_skill"],
        "branch_id": config["branch_id"], "round": number, "parent_bank_sha256": tree_hash(bank)}
    if any(descriptor.get(k) != v for k, v in expected.items()):
        raise resilient_runner.ProtocolError("Native length recovery belongs to another Night or snapshot")
    def exact(key, expected_path):
        item = descriptor.get(key)
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise resilient_runner.ProtocolError("Native length recovery lacks its original " + key)
        path = Path(item["path"])
        if (path.resolve() != expected_path.resolve() or path.is_symlink() or not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]):
            raise resilient_runner.ProtocolError("Native length recovery original evidence changed: " + key)
        return json.loads(path.read_text())
    previous = exact("source_summary", directory / "proposals/evolution/proposal-summary.json")
    failure = exact("source_failure", directory / "failure.json")
    source = Path(previous.get("attempt_dir", ""))
    if (previous.get("status") != "failed" or previous.get("candidates") != []
            or previous.get("source_bank_sha256") != expected["parent_bank_sha256"]
            or failure.get("parent_sha256") != expected["parent_bank_sha256"]
            or failure.get("proposal") != descriptor["source_summary"]
            or source.is_symlink() or not source.is_dir()
            or source.parent.resolve() != (directory / "proposals/evolution").resolve()):
        raise resilient_runner.ProtocolError("Native length recovery lacks its exact failed proposal")
    origin = flow.stopped_length_origin(source, bank, config)
    recovery = directory / "proposals/evolution/length-recovery"
    collection_path = recovery / "collector-revision.json"
    if collection_path.exists():
        collector = {"path": str(collection_path.resolve()),
                     "sha256": hashlib.sha256(collection_path.read_bytes()).hexdigest()}
        _collector_revision({**config, "collector_revision": collector}, directory)
        record = json.loads((recovery / "recovery.json").read_text())
        if (record.get("descriptor") != reference or record.get("origin") != origin
                or record.get("input_sha256") != canonical_hash(sessions)):
            raise resilient_runner.ProtocolError("Native length recovery cache identity changed")
        return collector
    if recovery.exists():
        raise resilient_runner.ProtocolError("Native length continuation already started; inspect before retrying")
    recovery.mkdir(parents=True)
    write_json(recovery / "recovery.json", {"descriptor": reference, "origin": origin,
        "original_failure_preserved": True, "new_summary_calls": 0,
        "input_sha256": canonical_hash(sessions)})
    target = recovery / "continued-native"
    prepared = flow.prepare_continuation(source, target, bank, config,
                                         copytree=owning_container_copytree(config))
    if (source / "user-context").is_dir():
        shutil.copytree(source / "user-context", target / "user-context")
    if any(prepared.get(k) != origin[k] for k in (
            "remaining_allowance_seconds", "remaining_agent_segments", "source_output_length")):
        raise resilient_runner.ProtocolError("Native length recovery allowance changed while preparing")
    remaining = origin["remaining_allowance_seconds"]
    api = config["local_api_base_url"].removesuffix("/v1")
    api += "/runs/night-" + hashlib.sha256(str(directory).encode()).hexdigest()[:24] + "/v1"
    local = {**config, "evolution_timeout_seconds": remaining, "agent_timeout": remaining,
             "llm_base_url": api, "local_api_base_url": api}
    message = ("Continue this same session after its response reached the output limit. "
        "The original equal-user evidence and task remain unchanged. Use the existing context; "
        "complete a justified target-skill edit and source records, or explain a justified skip, "
        "then give a normal final answer within the remaining original Night allowance.")
    candidates = resume_atomic_proposal(target, bank, sessions, local, message)
    summary_path = recovery / "proposal-summary.json"
    current = json.loads(summary_path.read_text())
    # The original request/cache settings continue to authenticate reused summaries.
    restored = {k: v for k, v in previous.items() if k not in {"error", "error_type"}}
    write_json(summary_path, {**restored, **current, "source_attempt": str(source),
        "source_summary": descriptor["source_summary"], "new_summary_calls": 0,
        "length_recovery": {"descriptor": reference, "origin": origin}})
    candidates_path = recovery / "candidates.json"
    write_json(candidates_path, candidates)
    def ref(path):
        return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    write_json(collection_path, {"policy": "native-collector-revision-v1",
        "protocol_hash": config["protocol_hash"], "night_dir": str(directory.resolve()),
        "candidates": ref(candidates_path), "summary": ref(summary_path)})
    return ref(collection_path)


class _CandidateValidationBaselineError(ValueError):
    def __init__(self, message: str, coverage: dict):
        super().__init__(message)
        self.coverage = coverage


def _full_target_validation(tasks: list[dict], config: dict, stage: Path, parent_hash: str,
                            parent_bank: Path | None = None) -> dict:
    """Bind every declared target assignment to its original scored Day execution."""
    from scripts.injection import validation_day

    if parent_bank is not None:
        from scripts.injection.medium_baseline import supplemental_target_baseline
        supplemented = supplemental_target_baseline(
            tasks, config, stage, parent_bank, parent_hash, require_cached=True)
        if supplemented is not None:
            return supplemented

    reused_day = validation_day.origin(config) is not None
    verified_day = validation_day.authenticate(config, parent_hash) if reused_day else None
    declared = config.get("all_tasks")
    users, per_user = config.get("users"), config.get("expected_task_count")
    if (not isinstance(declared, list) or type(users) is not int or users <= 0
            or type(per_user) is not int or per_user <= 0 or len(tasks) != users * per_user
            or len(declared) != len(tasks)):
        raise ValueError("Full-target validation requires its complete frozen assignment roster")
    by_id = {assignment_metadata(task)["assignment_id"]: task for task in declared}
    observed = {assignment_metadata(task)["assignment_id"]: task for task in tasks}
    task_ids = {task["task_id"] for task in tasks}
    user_ids = {task["user_id"] for task in tasks}
    if (len(by_id) != len(declared) or len(observed) != len(tasks) or observed != by_id
            or len(task_ids) != per_user or len(user_ids) != users
            or any(task["target_skill"] != config["target_skill"]
                   or not reused_day and task["assignment_round"] != config["round"] for task in tasks)
            or any({task["task_id"] for task in tasks if task["user_id"] == user} != task_ids
                   for user in user_ids)):
        raise ValueError("Full-target validation assignment roster differs from its frozen scope")
    coverage = {"candidate_validation_scope": candidate_validation_scope(config),
                "validation_assignment_ids": sorted(by_id), "validation_assignment_count": len(tasks)}
    related, baseline, proofs, refs = [], [], [], {}
    references = config.get("skill_day_results", {})
    if not isinstance(references, dict):
        raise resilient_runner.ProtocolError("Full-target validation Day receipts are malformed")
    for task in tasks:
        reference = references.get(task["assignment_id"])
        if reference is None:
            raise _CandidateValidationBaselineError(
                "Full-target validation baseline unavailable: missing Day receipt for " + task["assignment_id"], coverage)
        if (not isinstance(reference, dict) or set(reference) != {"path", "sha256"}
                or not isinstance(reference.get("path"), str) or not isinstance(reference.get("sha256"), str)):
            raise resilient_runner.ProtocolError("Full-target validation has a malformed Day receipt")
        path = Path(reference["path"])
        if path.is_symlink():
            raise resilient_runner.ProtocolError("Full-target validation Day result is symlinked")
        if not path.exists():
            raise _CandidateValidationBaselineError(
                "Full-target validation baseline unavailable: missing Day result for " + task["assignment_id"], coverage)
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != reference["sha256"]:
            raise resilient_runner.ProtocolError("Full-target validation Day receipt bytes changed")
        try:
            row = json.loads(path.read_text())
        except (ValueError, OSError) as error:
            raise resilient_runner.ProtocolError("Full-target validation Day result is unreadable") from error
        if not isinstance(row, dict) or not isinstance(row.get("execution_id"), str) or not row["execution_id"]:
            raise resilient_runner.ProtocolError("Full-target validation Day result lacks its original execution ID")
        expected = {"assignment_id": task["assignment_id"], "task_id": task["task_id"],
            "user_id": task["user_id"], "target_skill": task["target_skill"],
            "round": config["round"], "phase": "day", "arm": config["arm"], "skill_bank_sha256": parent_hash}
        if not reused_day and any(row.get(key) != value for key, value in expected.items()):
            raise resilient_runner.ProtocolError("Full-target validation baseline assignment or source differs")
        score = row.get("score")
        if (row.get("status") != "completed" or type(score) not in (int, float)
                or not math.isfinite(score) or not 0 <= score <= 1):
            raise _CandidateValidationBaselineError(
                "Full-target validation baseline unavailable: invalid Day reward for " + task["assignment_id"], coverage)
        bound = {**task, "source_execution_id": row["execution_id"]}
        if reused_day:
            original, proof = validation_day.baseline(bound, config, parent_hash, verified=verified_day)
        else:
            original, proof = resilient_runner.same_stage_day_baseline(stage, bound, config, parent_hash)
        related.append(bound); baseline.append(original); proofs.append(proof)
        refs[task["assignment_id"]] = reference
    coverage.update(validation_baseline_execution_ids=sorted(task["source_execution_id"] for task in related),
                    validation_baseline_receipts_sha256=canonical_hash(refs))
    return {"related": related, "baseline": baseline, "proofs": proofs, "coverage": coverage}


def prepare_full_target_baseline(tasks: list[dict], config: dict, stage: Path, bank: Path) -> dict | None:
    """Make the full parent exam ready before spending calls on Night proposals."""
    if candidate_validation_scope(config) is None:
        return None
    from scripts.injection.medium_baseline import supplemental_target_baseline
    parent_hash = tree_hash(bank)
    repaired = supplemental_target_baseline(tasks, config, stage, bank, parent_hash)
    return repaired if repaired is not None else _full_target_validation(tasks, config, stage, parent_hash)


def _prepare_alignment_candidate(candidate: dict, bank: Path, sessions: list[dict], tasks: list[dict],
                                 directory: Path, config: dict, parent_hash: str, per_skill: bool) -> dict:
    """Verify one proposal and materialize its immutable candidate bank."""
    from scripts.wildclawbench.evolution import _configured_history_sources, _normalize_session
    from sharedskill.skill_bundle import read_skill_bundle, read_skill_bundle_with_meta

    if resilient_runner.enabled(config) and not is_skill_centric(config):
        resilient_runner.validate_typed_sources(candidate)
    identity = alignment_candidate_id(candidate, config)
    if (candidate.get("action") != "atomic_changeset" or candidate.get("candidate_id") != identity
            or candidate.get("source_bank_sha256") != parent_hash):
        raise ValueError("Atomic changeset identity or parent changed")
    source_bank = {path.name: read_skill_bundle(path) for path in bank.iterdir()
                   if path.is_dir() and (path / "SKILL.md").is_file()}
    if is_skill_centric(config):
        from scripts.wildclawbench.skill_scope import eligible_target_sessions
        sessions, _scope = eligible_target_sessions(sessions, bank, config)
    from scripts.wildclawbench import skill_scope
    day = [_normalize_session(session, set(source_bank), restrict_to_bank=False,
                              source_phase=skill_scope.contribution_phase(config)) for session in sessions]
    resolved, evidence = _configured_history_sources(config, candidate["bundles"], source_bank, day)
    if (candidate["source_evidence"] != evidence
            or candidate["source_session_ids"] != sorted(session["source_session_id"] for session in resolved)
            or candidate["source_task_ids"] != sorted({session["task_id"] for session in resolved})):
        raise ValueError("Cached atomic sources differ from real native history/day evidence")
    source_ids = candidate["source_task_ids"]
    validation_scope = candidate_validation_scope(config)
    if is_skill_centric(config):
        related = related_assignments(candidate, resolved, tasks)
        scope = skill_scope.source_scope(resolved, config)
        if candidate.get("source_scope") != scope or any(
                task["target_skill"] != config["target_skill"] for task in related):
            raise ValueError("Candidate sources cross the frozen target skill scope")
        if any(bundle["name"] != config["target_skill"] or bundle["action"] != "refine"
               for bundle in candidate["bundles"]):
            raise ValueError("Skill-centric candidates may only refine their assigned existing skill")
    else:
        task_map = {task["task_id"]: task for task in tasks}
        if not source_ids or len(set(source_ids)) != len(source_ids) or set(source_ids) - task_map.keys():
            raise ValueError("Atomic changeset requires distinct real related tasks")
        related = [task_map[key] for key in sorted(source_ids)]
    source_related = related
    full_validation = None
    if validation_scope is not None:
        try:
            full_validation = _full_target_validation(tasks, config, directory.parent.parent, parent_hash, bank)
        except _CandidateValidationBaselineError as error:
            error.coverage.update(source_assignment_count=len(source_related),
                                  source_assignment_ids=sorted(task["assignment_id"] for task in source_related),
                                  source_execution_ids=candidate["source_execution_ids"])
            raise
        full_validation["coverage"]["source_assignment_count"] = len(source_related)
        related = full_validation["related"]
    if per_skill:
        _verify_skill_dependencies(candidate, bank)
    validation = directory / "validation" / (("skill-" if per_skill else "001-native-night-") + identity)
    validation.mkdir(parents=True, exist_ok=True)
    proposed = validation / "candidate-bank"
    building = validation / "candidate-bank.building"
    if building.exists():
        shutil.rmtree(building)
    shutil.copytree(bank, building)
    names = set()
    for bundle in candidate["bundles"]:
        name = bundle["name"]
        if not name or Path(name).name != name or name in {".", ".."} or name in names:
            raise ValueError("Unsafe or duplicate atomic bundle name")
        names.add(name)
        existing = building / name
        if (bundle["action"] == "create" and existing.exists()
                or bundle["action"] == "refine" and not existing.is_dir()):
            raise ValueError("Atomic bundle action does not match parent bank")
        if bundle["action"] not in {"create", "refine"}:
            raise ValueError("Unsupported atomic bundle action")
        source = Path(bundle["bundle_dir"])
        if (tree_hash(source) != bundle["bundle_sha256"]
                or read_skill_bundle_with_meta(source)[2] != bundle["native_tree_sha256"]):
            raise ValueError("Atomic candidate bundle changed after proposal")
        if existing.exists():
            shutil.rmtree(existing)
        shutil.copytree(source, existing)
    if not names:
        raise ValueError("An atomic changeset cannot be empty")
    if is_skill_centric(config):
        from scripts.wildclawbench.skill_scope import validate_target_bank
        validate_target_bank(bank, config, proposed=building)
    proposed_hash = tree_hash(building)
    if proposed.exists():
        if tree_hash(proposed) != proposed_hash:
            raise ValueError("Cached atomic candidate bank changed")
        shutil.rmtree(building)
    else:
        os.replace(building, proposed)
    return {"identity": identity, "source_ids": source_ids, "related": related,
            "source_related": source_related, "full_validation": full_validation,
            "validation": validation, "proposed": proposed, "proposed_hash": proposed_hash,
            "names": names}


def _alignment_acceptance(old: list[dict], new: list[dict], directory: Path,
                          config: dict, settings: dict) -> dict:
    """Apply the frozen alignment policy without an unused aggregate comparator call."""
    policy = settings["acceptance_policy"]
    kwargs = {"experiment_protocol": config.get("experiment_protocol"), "acceptance_policy": policy}
    numeric = accept_candidate(old, new, "candidate", config["score_tolerance"], **kwargs)
    if policy == AGGREGATE_ACCEPTANCE_POLICY:
        preference = "not_used_aggregate_reward"
    else:
        preference = (outcome_preference(old, new, directory, config)
                      if numeric["accepted"] else "not_run_numeric_gate_failed")
    return accept_candidate(old, new, preference, config["score_tolerance"], **kwargs)


def _spent_native_continuation(reference: dict, original: Path, parent: Path,
                               config: dict, original_protocol: str) -> tuple[float, dict]:
    """Charge an unsealed path-error attempt without treating its output as history."""
    from scripts.injection.skill_cycles import _day_reuse_conditions, _paired_exact
    from scripts.injection import native_night_flow as flow
    if (not isinstance(reference, dict)
            or set(reference) != {"source_protocol", "source_state", "source_night"}):
        raise resilient_runner.ProtocolError("Spent continuation needs exact protocol, state and Night references")
    protocol_path, frozen = _paired_exact(reference["source_protocol"])
    state_path, state = _paired_exact(reference["source_state"])
    _day_reuse_conditions(frozen["config"], config)
    night = protocol_path.parent / "skills" / config["target_skill"] / config["branch_id"] / "nights" / f"{config['round']:02d}"
    if (protocol_path.name != "frozen-protocol.json" or state_path != protocol_path.parent / "state.json"
            or state.get("status") not in {"stopped_for_implementation_fix", "aborted_by_user", "paused_by_user", "completed", "finished_with_gaps"}
            or Path(reference["source_night"]).resolve() != night.resolve()):
        raise resilient_runner.ProtocolError("Spent continuation owner or terminal state differs")
    summary = json.loads((night / "proposals/evolution/proposal-summary.json").read_text())
    attempt = Path(summary["attempt_dir"])
    if (summary.get("status") != "failed" or summary.get("candidates") != []
            or summary.get("source_attempt") != str(original)
            or not attempt.resolve().is_relative_to((night / "proposals/evolution").resolve())):
        raise resilient_runner.ProtocolError("Spent continuation is not the failed copy of the original session")
    record = json.loads((attempt / "continuation.json").read_text())
    outcomes = list((attempt / "native-flow").glob("*/outcome.json"))
    checkpoints = list((attempt / "native-flow").glob("*/segment-*/checkpoint.json"))
    if len(outcomes) != 1 or len(checkpoints) != 1:
        raise resilient_runner.ProtocolError("Spent continuation must have exactly one consumed Agent segment")
    outcome = json.loads(outcomes[0].read_text()); checkpoint = json.loads(checkpoints[0].read_text())
    point = checkpoints[0].parent
    quiet_path = point / "agent-quiescence.json"
    quiet = json.loads(quiet_path.read_text())
    raw = flow.assert_session(flow.session_file(attempt / "openclaw-home", record["session_id"]), record["session_id"])
    original_raw = flow.assert_session(flow.session_file(original / "openclaw-home", record["session_id"]), record["session_id"])
    started, finished = quiet.get("agent_started_unix"), quiet.get("quiescent_at_unix")
    if (record.get("original_attempt") != str(original) or record.get("original_protocol_hash") != original_protocol
            or record.get("continuation_protocol_hash") != canonical_hash(frozen)
            or record.get("parent_bank_sha256") != tree_hash(parent)
            or record.get("remaining_agent_segments", 2) != 2 or record.get("spent_continuation") is not None
            or outcome.get("returncode") != 70 or Path(outcome.get("checkpoint", "")).resolve() != point.resolve()
            or checkpoint.get("returncode") != 70 or checkpoint.get("protocol_hash") != canonical_hash(frozen)
            or checkpoint.get("transcript_sha256") != hashlib.sha256(raw).hexdigest()
            or checkpoint.get("transcript_bytes") != len(raw) or (point / "transcript.jsonl").read_bytes() != raw
            or raw != original_raw or quiet.get("quiescent") is not True
            or "no actual assistant execution in transcript" not in (point / "agent.stderr").read_text()
            or quiet.get("surviving_writers") != [] or quiet.get("deadline_expired") is not False
            or quiet.get("agent_exit_code") != 0
            or type(started) not in (int, float) or type(finished) not in (int, float)
            or not math.isfinite(started) or not math.isfinite(finished) or finished <= started):
        raise resilient_runner.ProtocolError("Spent continuation is not an authenticated unsealed path-error segment")
    elapsed = finished - started
    if elapsed >= record.get("remaining_allowance_seconds", 0):
        raise resilient_runner.ProtocolError("Spent continuation exhausted the original Agent allowance")
    proof = {"source": reference, "elapsed_seconds": elapsed, "agent_segments": 1,
             "used_as_history": False, "agent_quiescence": {"path": str(quiet_path),
                 "sha256": hashlib.sha256(quiet_path.read_bytes()).hexdigest()}}
    return elapsed, proof


def _native_proposal_source(config: dict, directory: Path, bank: Path) -> dict | None:
    """Authenticate a stopped Night's immutable native proposal without executing it."""
    reference = config.get("native_proposal_from")
    if reference is None:
        return None
    from scripts.injection.skill_cycles import _day_reuse_conditions, _paired_exact
    from scripts.injection import native_night_flow as flow
    from scripts.wildclawbench.alignment_catalog import inspect_bank

    fields = {"source_protocol", "source_state", "source_night", "source_parent_bank",
              "source_parent_sha256", "source_branch_id", "source_round"}
    if (not isinstance(reference, dict) or not fields <= set(reference) <= fields | {"mode", "spent_continuation"} or not is_skill_centric(config)
            or config.get("execution_plan") != "skill-centric-multiarm-v1"
            or type(reference.get("source_round")) is not int or reference["source_round"] < 1
            or candidate_validation_scope(config) != "full-target-assignments-v1"):
        raise resilient_runner.ProtocolError("Native proposal reuse requires an exact full-target origin")
    protocol_path, frozen = _paired_exact(reference["source_protocol"])
    state_path, state = _paired_exact(reference["source_state"])
    source_config = frozen["config"]
    mode = reference.get("mode", "completed")
    if mode not in {"completed", "continue"} or mode != "continue" and reference.get("spent_continuation"):
        raise resilient_runner.ProtocolError("Unsupported native proposal source mode")
    _day_reuse_conditions(source_config, config)
    source_protocol = canonical_hash(frozen)
    owner = protocol_path.parent / "skills" / config["target_skill"] / reference["source_branch_id"]
    source_night = owner / "nights" / f"{reference['source_round']:02d}"
    parent = owner / "banks" / f"S{reference['source_round'] - 1}"
    if (protocol_path.name != "frozen-protocol.json" or state_path != protocol_path.parent / "state.json"
            or state.get("status") not in {"stopped_for_implementation_fix", "aborted_by_user", "paused_by_user",
                                          "completed", "finished_with_gaps"}
            or reference["source_branch_id"] != config.get("branch_id")
            or reference["source_round"] != config.get("round")
            or Path(reference["source_night"]).resolve() != source_night.resolve()
            or Path(reference["source_parent_bank"]).resolve() != parent.resolve()
            or source_night.resolve() == directory.resolve() or (source_night / "publication.json").exists()
            or tree_hash(parent) != reference["source_parent_sha256"] or tree_hash(bank) != tree_hash(parent)
            or alignment_settings(source_config) != alignment_settings(config)
            or not any(item.get("id") == config.get("branch_id") and item.get("condition") == config.get("arm")
                       for item in source_config.get("branches", []))):
        raise resilient_runner.ProtocolError("Native proposal source owner, protocol or parent differs")
    old_parent, new_parent = inspect_bank(parent), inspect_bank(bank)
    if any(old_parent[key] != new_parent[key] for key in ("bank_sha256", "files", "directories", "skills")):
        raise resilient_runner.ProtocolError("Native proposal parent manifest differs")
    summary_path = source_night / "proposals/evolution/proposal-summary.json"
    candidate_path = source_night / "candidates.json"
    if summary_path.is_symlink() or not summary_path.is_file():
        raise resilient_runner.ProtocolError("Native proposal source files are missing or symlinked")
    summary = json.loads(summary_path.read_text())
    candidates = json.loads(candidate_path.read_text()) if candidate_path.is_file() else []
    attempt = Path(summary["attempt_dir"])
    if (summary.get("status") != ("completed" if mode == "completed" else "failed")
            or summary.get("candidates") != candidates or candidate_path.is_symlink()
            or (not candidates if mode == "completed" else candidate_path.exists()) or attempt.is_symlink()
            or not attempt.resolve().is_relative_to((source_night / "proposals/evolution").resolve())
            or summary.get("source_bank_sha256") != tree_hash(parent)):
        raise resilient_runner.ProtocolError("Native proposal lacks its completed original collection")
    old = {**source_config, "protocol_hash": source_protocol, "round": reference["source_round"],
           "arm": config["arm"], "branch_id": config["branch_id"]}
    remaining = None
    if mode == "completed":
        origin = flow.completed_per_skill_validation(attempt, parent, old)
    else:
        outcomes = list((attempt / "native-flow").glob("*/outcome.json"))
        process = json.loads((attempt / "agent-process.json").read_text())
        if len(outcomes) != 1:
            raise resilient_runner.ProtocolError("Continuation requires one stopped native invocation")
        outcome = json.loads(outcomes[0].read_text())
        point = Path(outcome["checkpoint"])
        checkpoint = json.loads((point / "checkpoint.json").read_text())
        raw = flow.assert_session(flow.session_file(attempt / "openclaw-home", checkpoint["session_id"]), checkpoint["session_id"])
        stop = flow._structured_loop_stop(raw, old)
        elapsed, allowance = process.get("elapsed_seconds"), source_config.get("evolution_timeout_seconds")
        if (outcome.get("returncode") != 70 or process.get("returncode") != 70
                or point.resolve().parent != outcomes[0].parent.resolve() or checkpoint.get("returncode") != 0
                or checkpoint.get("protocol_hash") != source_protocol or not stop
                or checkpoint.get("transcript_sha256") != hashlib.sha256(raw).hexdigest()
                or checkpoint.get("transcript_bytes") != len(raw) or (point / "transcript.jsonl").read_bytes() != raw
                or checkpoint.get("skills_sha256") != flow.tree_hash(attempt / "workspace/skills")
                or checkpoint.get("parent_bank_sha256") != flow.tree_hash(parent)
                or type(elapsed) not in (int, float) or not math.isfinite(elapsed)
                or type(allowance) is not int or not 0 < elapsed < allowance):
            raise resilient_runner.ProtocolError("Continuation lacks an authentic stopped loop and remaining allowance")
        flow.checkpoint_input_proof(attempt, point, checkpoint["session_inputs_sha256"])
        spent, spending = (0.0, None)
        if reference.get("spent_continuation") is not None:
            spent, spending = _spent_native_continuation(reference["spent_continuation"], attempt, parent, config, source_protocol)
        remaining = math.floor(allowance - elapsed - spent)
        if remaining <= 0:
            raise resilient_runner.ProtocolError("No original Agent allowance remains")
        origin = {"source_loop_stop": stop, "original_allowance_seconds": allowance,
                  "prior_elapsed_seconds": elapsed + spent, "remaining_allowance_seconds": remaining,
                  "remaining_agent_segments": 1 if spending else 2}
        if spending:
            origin.update(original_elapsed_seconds=elapsed, spent_continuation=spending)
    if any(c.get("candidate_id") != alignment_candidate_id(c, old) for c in candidates):
        raise resilient_runner.ProtocolError("Original native candidate identity changed")
    return {"reference": reference, "owner": owner, "night": source_night, "parent": parent,
            "attempt": attempt, "config": old, "origin": origin, "candidates": candidates, "mode": mode,
            "source_summary": {"path": str(summary_path), "sha256": hashlib.sha256(summary_path.read_bytes()).hexdigest()},
            "source_candidates": ({"path": str(candidate_path), "sha256": hashlib.sha256(candidate_path.read_bytes()).hexdigest()}
                                  if candidate_path.is_file() else None)}


def _continue_native_proposal(source: dict, directory: Path, bank: Path, sessions: list[dict],
                              config: dict, candidates_file: Path) -> list[dict]:
    """Consume the original loop feedback once, with only its unused Agent allowance."""
    from scripts.injection.flow_fix import owning_container_copytree
    from scripts.injection.native_night_flow import prepare_continuation
    from scripts.wildclawbench.evolution import resume_atomic_proposal
    target = directory / "proposals/evolution/continued-native"
    summary_path = target.parent / "proposal-summary.json"
    receipt_path = directory / "native-proposal-reuse.json"
    receipt = {"policy": "stopped-native-proposal-continuation-v1", **source["reference"],
        "source_summary": source["source_summary"], "source_attempt": str(source["attempt"]),
        "input_sha256": canonical_hash(sessions), "new_summary_calls": 0, **source["origin"]}
    if candidates_file.exists():
        if not receipt_path.is_file() or json.loads(receipt_path.read_text()) != receipt:
            raise resilient_runner.ProtocolError("Continued native proposal origin changed")
        return json.loads(candidates_file.read_text())
    if target.exists() or receipt_path.exists():
        raise resilient_runner.ProtocolError("Original native loop feedback was already consumed")
    prepared = prepare_continuation(source["attempt"], target, bank, config,
                                    copytree=owning_container_copytree(config))
    if (source["attempt"] / "user-context").is_dir():
        shutil.copytree(source["attempt"] / "user-context", target / "user-context")
    prepared.update(loop_feedback_consumed=True, **source["origin"])
    write_json(target / "continuation.json", prepared)
    write_json(receipt_path, receipt)
    remaining = source["origin"]["remaining_allowance_seconds"]
    continuation_config = {**config, "evolution_timeout_seconds": remaining, "agent_timeout": remaining}
    message = ("The native loop guard stopped this same session because an identical operation returned no new information. "
        "Do not repeat that operation. Complete any remaining justified work using the existing evidence, or give a justified skip, "
        "then finish with a normal final answer. This consumes the one allowed loop feedback; only the original remaining allowance is available.")
    try:
        candidates = resume_atomic_proposal(target, bank, sessions, continuation_config, message)
        summary = json.loads(summary_path.read_text())
        summary.update(source_attempt=str(source["attempt"]), new_summary_calls=0, **source["origin"])
        write_json(summary_path, summary)
        write_json(candidates_file, candidates)
        return candidates
    except Exception as error:
        write_json(summary_path, {"status": "failed", "attempt_dir": str(target),
            "source_attempt": str(source["attempt"]), "source_bank_sha256": tree_hash(bank),
            "candidates": [], "new_summary_calls": 0, "error": f"{type(error).__name__}: {error}", **source["origin"]})
        raise


def _recollect_native_proposal(source: dict, directory: Path, bank: Path, sessions: list[dict],
                               config: dict, candidates_file: Path) -> list[dict]:
    from scripts.wildclawbench.evolution import collect_completed_native_proposal
    target = directory / "proposals/evolution/recollected-native"
    receipt_path = directory / "native-proposal-reuse.json"
    receipt = {"policy": "completed-native-proposal-reuse-v1", **source["reference"],
               "source_summary": source["source_summary"], "source_candidates": source["source_candidates"],
               "source_attempt": str(source["attempt"]), "input_sha256": canonical_hash(sessions),
               "new_native_calls": 0, "new_summary_calls": 0}
    if candidates_file.exists():
        if not receipt_path.is_file() or json.loads(receipt_path.read_text()) != receipt:
            raise resilient_runner.ProtocolError("Recollected proposal origin changed")
        candidates = json.loads(candidates_file.read_text())
    else:
        origin = source["origin"]
        candidates = collect_completed_native_proposal(source["attempt"], bank, sessions,
            {**config, "native_checkpoint_origin": {"checkpoint": origin["checkpoint"],
                "checkpoint_sha256": origin["checkpoint_sha256"],
                "protocol_hash": source["config"]["protocol_hash"]}}, target)
        record = json.loads((target / "per-skill-collection.json").read_text())
        write_json(directory / "proposals/evolution/proposal-summary.json",
            {**record, "status": "completed", "attempt_dir": str(target),
             "source_attempt": str(source["attempt"]), "candidates": candidates,
             "new_native_calls": 0, "new_summary_calls": 0})
    original = {c["candidate_id"] for c in source["candidates"]}
    if (len(candidates) != len(original)
            or {alignment_candidate_id(c, source["config"]) for c in candidates} != original
            or any(c.get("candidate_id") != alignment_candidate_id(c, config) for c in candidates)):
        raise resilient_runner.ProtocolError("Recollected candidate is not the exact original content")
    write_json(receipt_path, receipt)
    write_json(candidates_file, candidates)
    return candidates


def _reuse_candidate_validation(source: dict | None, candidate: dict, proposed: Path,
                                related: list[dict], validation: Path, config: dict) -> list[dict]:
    """Reuse only original, fully scored executions bound to the exact candidate bytes."""
    if source is None or source.get("mode") == "continue":
        return []
    from scripts.wildclawbench import alignment_catalog, alignment_snapshot
    from scripts.wildclawbench.skill_assignments import execution_sampling_identity
    old_config, owner = source["config"], source["owner"]
    old_id = alignment_candidate_id(candidate, old_config)
    originals = [c for c in source["candidates"] if c["candidate_id"] == old_id]
    if len(originals) != 1:
        raise resilient_runner.ProtocolError("Validation reuse has no equivalent original candidate")
    validation_id = "skill-" + old_id
    old_bank = source["night"] / "validation" / validation_id / "candidate-bank"
    bank_hash = tree_hash(proposed)
    current = alignment_catalog.inspect_bank(proposed)
    previous = alignment_catalog.inspect_bank(old_bank)
    if tree_hash(old_bank) != bank_hash or any(current[key] != previous[key]
            for key in ("bank_sha256", "files", "directories", "skills")):
        raise resilient_runner.ProtocolError("Validation reuse candidate bank differs")
    queue_id = canonical_hash({"phase": "validation", "round": config["round"],
        "arm": "candidate", "candidate_id": validation_id, "bank": bank_hash})[:24]
    queue_path = owner / "operations/resilient-queues" / (queue_id + ".json")
    if queue_path.is_symlink() or not queue_path.is_file():
        raise resilient_runner.ProtocolError("Validation reuse lacks its original execution queue")
    queue_bytes = queue_path.read_bytes()
    queue = json.loads(queue_bytes)
    if queue.get("schema") != resilient_runner.QUEUE_SCHEMA:
        raise resilient_runner.ProtocolError("Validation reuse queue schema differs")
    rows, proofs = [], []
    for task in related:
        key, metadata = task_key(task, config), assignment_metadata(task)
        case = queue.get("cases", {}).get(key, {})
        if case.get("status") != "completed":
            continue
        seed = paired_assignment_seed(task, config)
        inputs = task.get("sandbox_input_manifest", {}).get("sha256", task.get("input_sha256"))
        identity = {"task_id": task["task_id"], "short_id": task["short_id"],
            "source_sha256": task["source_sha256"], "input_sha256": inputs,
            "bank_sha256": bank_hash, "protocol_hash": old_config["protocol_hash"],
            "phase": "validation", "round": config["round"], "arm": "candidate",
            "candidate_id": validation_id, **metadata, "execution_attempt": config.get("execution_attempt", 1),
            "execution_run": str(owner.resolve()), "seed": seed}
        if queue.get("identities", {}).get(key) != canonical_hash(identity) or case.get("identity_sha256") != canonical_hash(identity):
            raise resilient_runner.ProtocolError("Validation reuse queue assignment identity differs")
        output = execution_root(owner, old_config) / "validation" / f"{config['round']:02d}" / validation_id / "candidate" / key
        reference = case.get("result", {}).get("result_reference", {})
        path = output / "result.json"
        evidence_paths = [output / name for name in ("result.json", "runtime-config.json", "execution-binding.json", "execution.json")]
        if (output.resolve() != output or any(item.is_symlink() or not item.is_file() for item in evidence_paths)
                or reference.get("path") != str(path.resolve())
                or hashlib.sha256(path.read_bytes()).hexdigest() != reference.get("sha256")):
            raise resilient_runner.ProtocolError("Validation reuse result reference changed")
        row = json.loads(path.read_text())
        runtime, binding, execution = [json.loads((output / name).read_text()) for name in
            ("runtime-config.json", "execution-binding.json", "execution.json")]
        expected = {**metadata, "phase": "validation", "round": config["round"], "arm": "candidate",
            "candidate_id": validation_id, "skill_bank_sha256": bank_hash, "seed": seed,
            "task_id": task["task_id"], "short_id": task["short_id"], "task_source_sha256": task["source_sha256"]}
        score = row.get("score")
        if (any(row.get(k) != v for k, v in expected.items()) or row.get("status") != "completed"
                or type(score) not in (int, float) or not math.isfinite(score) or not 0 <= score <= 1
                or score != case["result"].get("score") or Path(row.get("output_dir", "")).resolve() != output.resolve()):
            raise resilient_runner.ProtocolError("Validation reuse result assignment or reward differs")
        execution_identity = {"phase": "validation", "round": config["round"], "arm": "candidate",
            "candidate_id": validation_id, "task_id": task["task_id"], "bank": bank_hash,
            "config": old_config["protocol_hash"], "input": inputs or task["source_sha256"], "seed": seed,
            **metadata, "execution_attempt": config.get("execution_attempt", 1),
            "experiment_protocol": config["experiment_protocol"], "execution_run": str(owner.resolve()),
            **execution_sampling_identity(old_config, phase="validation")}
        expected_runtime = {**old_config, "seed": seed, "required_shared_skill": task["target_skill"]}
        if (runtime.get("execution_identity") != execution_identity
                or row.get("execution_hash") != canonical_hash(execution_identity)
                or row.get("execution_id") != canonical_hash(execution_identity)[:24]
                or any(runtime.get(k) != expected_runtime.get(k) for k in resilient_runner.EXECUTION_IDENTITY_FIELDS)
                or runtime.get("protocol_hash") != old_config["protocol_hash"]
                or runtime.get("task", {}).get("source_sha256") != task["source_sha256"]
                or any(runtime.get("task", {}).get(k) != v for k, v in metadata.items())
                or binding.get("execution_id") != row["execution_id"] or binding.get("run_id") != row.get("run_id")
                or binding.get("protocol_hash") != old_config["protocol_hash"]
                or any(binding.get(k) != current[k] for k in ("bank_sha256", "files", "directories", "skills"))
                or execution.get("status") != "agent_completed" or execution.get("scoring_status") != "completed"):
            raise resilient_runner.ProtocolError("Validation reuse runtime, bank or scoring binding differs")
        if alignment_catalog.load_binding(runtime, binding["run_id"], binding["execution_id"]) != binding:
            raise resilient_runner.ProtocolError("Validation reuse immutable binding changed")
        seal = alignment_snapshot.verify_agent_output(output,
            alignment_snapshot.execution_identity(task["task_id"], binding["run_id"], binding, runtime))
        if execution.get("output_snapshot_sha256") != seal["manifest_sha256"]:
            raise resilient_runner.ProtocolError("Validation reuse sealed Agent output changed")
        rows.append(row)
        proofs.append({"assignment_id": key, "execution_id": row["execution_id"], "source": reference,
                       "output_snapshot_sha256": seal["manifest_sha256"]})
    receipt = {"policy": "exact-candidate-validation-reuse-v1", "source_protocol": source["reference"]["source_protocol"],
        "source_state": source["reference"]["source_state"], "source_candidate_id": old_id,
        "candidate_id": candidate["candidate_id"], "candidate_bank_sha256": bank_hash,
        "source_queue": {"path": str(queue_path), "sha256": hashlib.sha256(queue_bytes).hexdigest()},
        "source_records_relabelled": False, "new_model_calls": 0, "reused_count": len(rows), "tasks": proofs}
    receipt_path = validation / "candidate-reuse.json"
    if queue_path.read_bytes() != queue_bytes or any(
            hashlib.sha256(Path(proof["source"]["path"]).read_bytes()).hexdigest() != proof["source"]["sha256"]
            for proof in proofs):
        raise resilient_runner.ProtocolError("Validation reuse evidence changed during verification")
    if receipt_path.exists() and json.loads(receipt_path.read_text()) != receipt:
        raise resilient_runner.ProtocolError("Validation reuse evidence changed since import")
    write_json(receipt_path, receipt)
    return rows


def _alignment_night(number: int, bank: Path, sessions: list[dict], tasks: list[dict], run_dir: Path,
                     config: dict, directory: Path, candidates: list[dict], *, native_source: dict | None = None) -> Path:
    """Validate native candidates under their frozen atomic or per-skill scope."""
    from scripts.wildclawbench.environment import preflight_candidate_bank
    from scripts.wildclawbench.evolution import _history_sources, _normalize_session

    from sharedskill.skill_bundle import read_skill_bundle, read_skill_bundle_with_meta
    from scripts.wildclawbench.protocol import deferred_endpoint_validation

    settings = alignment_settings(config)
    if native_source is None:
        native_source = _native_proposal_source(config, directory, bank)
    deferred = deferred_endpoint_validation(config)
    shared_circuit = deferred or config.get("execution_plan") == "skill-centric-multiarm-v1"
    circuit = Path(config["paired_infrastructure_circuit"]) if shared_circuit else directory / "infrastructure-circuit.json"
    if deferred and len(candidates) > 1:
        raise ValueError("Full endpoint validation requires one unique target candidate")
    per_skill = settings.get("native_candidate_scope") == "per-skill-v1"
    parent_hash = tree_hash(bank)
    if not per_skill and len(candidates) > 1:
        raise ValueError("Alignment expects one native atomic changeset per night")
    if per_skill:
        names = [c["bundles"][0]["name"] for c in candidates if len(c.get("bundles", [])) == 1]
        if len(names) != len(candidates) or len(set(names)) != len(names):
            raise ValueError("Per-skill scope requires one distinct bundle per candidate")
        candidates = sorted(candidates, key=lambda c: c["bundles"][0]["name"])
    collection = _collector_revision(config, directory)
    summary_path = (Path(collection["summary"]["path"]) if collection else
                    directory / "proposals/evolution/proposal-summary.json")
    quarantines = []
    if summary_path.exists():
        quarantines = json.loads(summary_path.read_text()).get("quarantines", [])
        for rejected in quarantines:
            _alignment_skip(run_dir, number, rejected, rejected.get("reason", "unverifiable_sources"), rejected)
    accepted = False
    working = bank
    accepted_candidates, skill_decisions, validation_gaps = [], [], []
    if per_skill:
        skill_decisions.extend({"name": item["name"], "candidate_id": item["candidate_id"],
            "individual_accepted": False, "individual_reason": item["reason"],
            "merge_accepted": False, "merge_reason": "not_run_quarantined"} for item in quarantines)
    for candidate in candidates:
        try:
            prepared = _prepare_alignment_candidate(
                candidate, bank, sessions, tasks, directory, config, parent_hash, per_skill)
        except Exception as error:
            if (deferred or not resilient_runner.enabled(config)
                    or candidate_validation_scope(config) is not None and isinstance(error, resilient_runner.ProtocolError)):
                raise
            decision = _resilient_candidate_failure(run_dir, number, candidate, error)
            if isinstance(error, _CandidateValidationBaselineError):
                decision.update(error.coverage)
                write_json(directory / "validation" / ("skill-" + decision["candidate_id"]) / "decision.json", decision)
            validation_gaps.append({"candidate_id": decision["candidate_id"], "name": candidate.get("name"),
                "phase": ("candidate_validation_baseline" if isinstance(error, _CandidateValidationBaselineError)
                          else "candidate_preparation"), "reason": decision["reason"],
                "error_type": decision["error_type"], "error": decision["error"]})
            if per_skill:
                skill_decisions.append({"name": candidate.get("name"),
                    "candidate_id": decision["candidate_id"], "individual_accepted": False,
                    "individual_reason": decision["reason"], "merge_accepted": False,
                    "merge_reason": "not_run_candidate_error"})
            continue
        identity, source_ids, related = (prepared[key] for key in ("identity", "source_ids", "related"))
        validation, proposed, proposed_hash = (prepared[key] for key in ("validation", "proposed", "proposed_hash"))
        names = prepared["names"]
        full_validation = prepared.get("full_validation")
        coverage = full_validation["coverage"] if full_validation else {}
        decision_file = validation / "decision.json"
        if decision_file.exists():
            decision = json.loads(decision_file.read_text())
            if decision.get("medium_parent_baseline"):
                from scripts.injection.medium_baseline import full_target_baseline
                medium_control = full_target_baseline(
                    related, config, run_dir, bank, parent_hash, require_cached=True)
                if medium_control is None:
                    raise resilient_runner.ProtocolError("Cached medium decision lost its paired parent control")
                full_validation = medium_control
                related = medium_control["related"]
                coverage.update(medium_control["coverage"])
            if (decision.get("changeset_id"), decision.get("parent_sha256"),
                    decision.get("candidate_bank_sha256")) != (identity, parent_hash, proposed_hash):
                raise ValueError("Cached atomic decision belongs to different content")
            if (any(decision.get(key) != value for key, value in coverage.items())
                    or decision.get("candidate_validation_scope") != candidate_validation_scope(config)):
                raise ValueError("Cached candidate decision belongs to a different validation scope or Day baseline")
        else:
            preflight_file = validation / "preflight.json"
            preflight = json.loads(preflight_file.read_text()) if preflight_file.exists() else None
            if preflight is None:
                resilient = resilient_runner.enabled(config)
                if not resilient:
                    preflight = preflight_candidate_bank(proposed, candidate, config)
                    preflight = {**preflight, "candidate_bank_sha256": proposed_hash,
                                 "changeset_id": identity}
                for attempt in range(2) if resilient else ():
                    attempt_file = validation / f"preflight-attempt-{attempt}.json"
                    current = json.loads(attempt_file.read_text()) if attempt_file.exists() else None
                    if current is None:
                        try:
                            current = preflight_candidate_bank(proposed, candidate, config)
                        except (resilient_runner.StageBudgetExceeded,
                                resilient_runner.CircuitBreakerOpen):
                            raise
                        except Exception as error:
                            if not resilient:
                                raise
                            current = {"passed": False, "unknown": True, "reason": "preflight_error",
                                       "error_type": type(error).__name__, "error": str(error)}
                        current = {**current, "candidate_bank_sha256": proposed_hash,
                                   "changeset_id": identity, "preflight_attempt_index": attempt}
                        write_json(attempt_file, current)
                    if ((current.get("candidate_bank_sha256"), current.get("changeset_id"),
                         current.get("preflight_attempt_index")) != (proposed_hash, identity, attempt)):
                        raise ValueError("Cached preflight attempt belongs to different content")
                    if resilient:
                        resilient_runner.observe_infrastructure_result(
                            circuit,
                            f"{directory}:candidate-preflight:{identity}:{attempt}" if deferred else f"candidate-preflight:{identity}:{attempt}",
                            error_type=current.get("error_type"), error=current.get("error"))
                    preflight = current
                    signature = resilient_runner.infrastructure_signature(
                        current.get("error_type"), current.get("error"))
                    if not resilient or signature is None or attempt == 1:
                        break
                write_json(preflight_file, preflight)
            if (preflight.get("candidate_bank_sha256"), preflight.get("changeset_id")) != (proposed_hash, identity):
                raise ValueError("Cached preflight belongs to different content")
            if tree_hash(proposed) != proposed_hash:
                raise ValueError("Preflight modified the immutable candidate bank")
            if resilient_runner.enabled(config):
                resilient_runner.observe_infrastructure_result(
                    circuit,
                    (f"{directory}:" if deferred else "") + f"candidate-preflight:{identity}:{preflight.get('preflight_attempt_index', 'legacy')}",
                    error_type=preflight.get("error_type"), error=preflight.get("error"))
            if preflight.get("passed") is not True:
                decision = {"accepted": False, "reason": preflight.get("reason", "preflight_rejected"),
                            "unknown": preflight.get("unknown", False)}
                _alignment_skip(run_dir, number, candidate, decision["reason"], preflight)
            elif deferred:
                decision = {"accepted": False, "pending_full_endpoint": True,
                            "reason": "full_endpoint_validation_deferred", "unknown": False}
            else:
                validation_id = validation.name
                from scripts.injection.medium_baseline import full_target_baseline
                try:
                    medium_control = (None if coverage.get("supplemental_parent_baseline") else
                        full_target_baseline(related, config, run_dir, bank, parent_hash))
                except _CandidateValidationBaselineError as error:
                    decision = _resilient_candidate_failure(run_dir, number, candidate, error)
                    decision.update(changeset_id=identity, parent_sha256=parent_hash,
                        candidate_bank_sha256=proposed_hash, alignment=settings, **coverage)
                    write_json(decision_file, decision)
                    validation_gaps.append({"candidate_id": identity, "name": candidate["name"],
                        "phase": "medium_parent_baseline", "reason": decision["reason"],
                        "error_type": decision["error_type"], "error": decision["error"]})
                    if per_skill:
                        skill_decisions.append({"name": candidate["name"], "candidate_id": identity,
                            "individual_accepted": False, "individual_reason": decision["reason"],
                            "merge_accepted": False, "merge_reason": "incomplete_medium_parent"})
                    continue
                if medium_control is not None:
                    full_validation = medium_control
                    related = medium_control["related"]
                    coverage.update(medium_control["coverage"])
                event(run_dir, "candidate_validation", round=number, candidate_id=validation_id,
                      changeset_id=identity, related_tasks=len(related), bundles=sorted(names))
                resilient = resilient_runner.execution_protocol(config)
                if resilient:
                    stage = Path(run_dir).resolve() if is_skill_centric(config) else Path(run_dir).resolve().parents[1]
                    importer = None if is_skill_centric(config) else resilient_runner.baseline_import(config)
                    import_identity = (None if is_skill_centric(config) else
                        resilient_runner.baseline_execution_identity(config, config["all_tasks"], parent_hash))
                    old, proofs = (full_validation["baseline"], full_validation["proofs"]) if full_validation else ([], [])
                    for task in ([] if full_validation else related):
                        if number == 1 and not is_skill_centric(config):
                            if importer is None:
                                raise resilient_runner.ProtocolError(
                                    "Round-1 validation requires an explicit compatible baseline_import")
                            row, proof = importer.scored_row(task, import_identity, parent_hash)
                        else:
                            row, proof = resilient_runner.same_stage_day_baseline(
                                stage, task, config, parent_hash)
                        old.append(row)
                        proofs.append(proof)
                        if is_skill_centric(config) and row.get("execution_id") != task["source_execution_id"]:
                            raise ValueError("Baseline differs from the exact cited Day execution")
                    for task, proof in zip(related, proofs):
                        write_json(validation / "baseline-reuse" / (task_key(task, config) + ".json"), proof)
                    write_json(validation / "baseline-reuse.json", {
                        "policy": "verified-day-baseline-only-v1", "task_count": len(old),
                        "new_agent_executions": (medium_control["new_agent_executions"]
                            if medium_control is not None else 0),
                        "new_scoring_calls": (None if medium_control is not None
                            and medium_control["new_agent_executions"] else 0),
                        "proof_sha256": canonical_hash(proofs), "tasks": proofs})
                else:
                    old = run_stage(related, bank, run_dir, config, "validation", number, "old", validation_id)
                reused = _reuse_candidate_validation(native_source, candidate, proposed, related, validation, config)
                try:
                    reused_ids = {row["assignment_id"] for row in reused}
                    missing = [task for task in related if task["assignment_id"] not in reused_ids] if reused else related
                    validation_round = number
                    if config.get("multiarm_day_origin", {}).get("policy") == "validation-day-reuse-v1":
                        # Logical Night paths advance; the retained assignments and
                        # their execution round remain the original paired sample.
                        rounds = {task["assignment_round"] for task in related}
                        if len(rounds) != 1:
                            raise resilient_runner.ProtocolError("Reused Day has mixed execution rounds")
                        validation_round = next(iter(rounds))
                    measured = run_stage(missing, proposed, run_dir, config, "validation", validation_round, "candidate", validation_id) if missing else []
                    new = [*reused, *measured]
                    decision = _alignment_acceptance(
                        old, new, validation / "comparisons", config, settings)
                except (resilient_runner.StageBudgetExceeded, resilient_runner.CircuitBreakerOpen):
                    raise
                except Exception as error:
                    if not resilient:
                        raise
                    decision = _resilient_candidate_failure(run_dir, number, candidate, error)
            if per_skill and decision.get("pending"):
                write_json(validation / "pending-validation.json", {**decision,
                    "changeset_id": identity, "parent_sha256": parent_hash,
                    "candidate_bank_sha256": proposed_hash, "alignment": settings})
                if not is_skill_centric(config):
                    raise RuntimeError("Per-skill scoring incomplete; recover existing executions and snapshots before publication")
                decision.update(accepted=False, unknown=True)
            if tree_hash(bank) != parent_hash or tree_hash(proposed) != proposed_hash:
                raise ValueError("Validation modified an immutable atomic bank")
            decision.update(name=candidate["name"], candidate_id=validation.name, changeset_id=identity,
                source_task_ids=source_ids, parent_sha256=parent_hash, candidate_bank_sha256=proposed_hash,
                bundle_tree_sha256=canonical_hash([(b["name"], b["bundle_sha256"]) for b in candidate["bundles"]]),
                bundle_names=sorted(names), alignment=settings, timestamp=now())
            if is_skill_centric(config):
                decision.update(source_execution_ids=candidate["source_execution_ids"],
                                source_assignment_ids=sorted(task["assignment_id"] for task in prepared.get("source_related", related)),
                                source_scope=candidate["source_scope"])
                if full_validation:
                    decision.update(coverage)
            write_json(decision_file, decision)
        if per_skill and decision.get("pending") and not is_skill_centric(config):
            raise RuntimeError("Cached per-skill scoring is incomplete; do not publish a missing-score rejection")
        if decision.get("unknown"):
            validation_gaps.append({"candidate_id": identity, "name": candidate["name"],
                "phase": "candidate_validation", "reason": decision["reason"],
                "error_type": decision.get("error_type"), "error": decision.get("error")})
        accepted = decision["accepted"]
        if accepted:
            if per_skill:
                try:
                    working, merge = _merge_skill(working, candidate, accepted_candidates, validation, config)
                except (resilient_runner.StageBudgetExceeded, resilient_runner.CircuitBreakerOpen):
                    raise
                except Exception as error:
                    if not resilient_runner.enabled(config):
                        raise
                    merge = {"accepted": False, "unknown": True, "reason": "merge_validation_error",
                             "error_type": type(error).__name__, "error": str(error),
                             "candidate_id": identity, "name": candidate["name"]}
                    write_json(validation / "merge-decision.json", merge)
                if merge["accepted"]:
                    accepted_candidates.append(candidate)
                else:
                    _alignment_skip(run_dir, number, candidate, merge["reason"], merge, score_available=True)
                    if merge.get("unknown"):
                        validation_gaps.append({"candidate_id": identity, "name": candidate["name"],
                            "phase": "candidate_merge", "reason": merge["reason"],
                            "error_type": merge.get("error_type"), "error": merge.get("error")})
                event(run_dir, "candidate_merge_decision", round=number, **merge)
            else:
                working = proposed
        if per_skill:
            merged = any(item["candidate_id"] == identity for item in accepted_candidates)
            skill_decisions.append({"name": candidate["bundles"][0]["name"], "candidate_id": identity,
                "individual_accepted": decision["accepted"], "individual_reason": decision["reason"],
                "merge_accepted": merged, "merge_reason": merge["reason"] if decision["accepted"] else "not_run_individual_rejected",
                "bundle_sha256": candidate["bundles"][0]["bundle_sha256"]})
        event(run_dir, "candidate_decision", round=number, **decision)
    published = run_dir / "banks" / f"S{number}"
    if tree_hash(bank) != parent_hash:
        raise ValueError("The immutable parent changed during the night")
    temporary = published.with_name(published.name + ".publishing")
    if temporary.exists():
        shutil.rmtree(temporary)
    shutil.copytree(working, temporary)
    bank_hash = tree_hash(temporary)
    if published.exists():
        if tree_hash(published) != bank_hash:
            raise ValueError("Refusing to replace a different published atomic bank")
        shutil.rmtree(temporary)
    else:
        os.replace(temporary, published)
    publication = {"round": number, "parent_sha256": parent_hash, "bank_sha256": bank_hash,
                   "timestamp": now(), "candidate_count": len(candidates), "alignment": settings,
                   "changeset_accepted": accepted, "validation_gaps": validation_gaps}
    if collection:
        publication["collector_revision"] = config["collector_revision"]
    if config.get("source_amendment"):
        publication["source_amendment"] = config["source_amendment"]
    if per_skill:
        publication.update(changeset_accepted=bool(accepted_candidates), validation_scope="per-skill-v1",
            validation_parent_sha256=parent_hash, merge_order="skill_name_ascending",
            accepted_skill_names=[item["bundles"][0]["name"] for item in accepted_candidates],
            rejected_skill_names=sorted({item["name"] for item in skill_decisions if not item["merge_accepted"]}),
            accepted_candidate_ids=[item["candidate_id"] for item in accepted_candidates],
            per_skill_decisions=skill_decisions, merge_performed=bool(accepted_candidates),
            bank_changed=bank_hash != parent_hash,
            merged_skill_bundle_hashes=[{"name": item["bundles"][0]["name"], "candidate_id": item["candidate_id"],
                "bundle_sha256": item["bundles"][0]["bundle_sha256"]} for item in accepted_candidates])
    write_json(directory / "publication.json", publication)
    event(run_dir, "night_published", **publication)
    return published


def night(number: int, bank: Path, sessions: list[dict], tasks: list[dict], run_dir: Path, config: dict) -> Path:
    from scripts.wildclawbench.evolution import propose_candidates

    directory = run_dir / "nights" / f"{number:02d}"
    directory.mkdir(parents=True, exist_ok=True)
    published = run_dir / "banks" / f"S{number}"
    publication_file = directory / "publication.json"
    collection = _collector_revision(config, directory)
    if publication_file.exists():
        publication = json.loads(publication_file.read_text())
        if collection and publication.get("collector_revision") != config["collector_revision"]:
            raise ValueError("Published night belongs to another collector revision")
        if alignment_settings(config) and publication.get("alignment") != alignment_settings(config):
            raise ValueError("Published night belongs to another alignment protocol")
        if tree_hash(published) != publication["bank_sha256"] or tree_hash(bank) != publication["parent_sha256"]:
            raise RuntimeError("Published bank or parent hash changed")
        return published
    prepare_full_target_baseline(tasks, config, run_dir, bank)
    candidates_file = (Path(collection["candidates"]["path"]) if collection else
                       directory / "candidates.json")
    native_source = _native_proposal_source(config, directory, bank)
    if native_source is not None and native_source.get("mode") == "continue":
        candidates = _continue_native_proposal(native_source, directory, bank, sessions, config, candidates_file)
    elif native_source is not None:
        candidates = _recollect_native_proposal(native_source, directory, bank, sessions, config, candidates_file)
    elif candidates_file.exists():
        candidates = json.loads(candidates_file.read_text())
    else:
        night_id = "night-" + hashlib.sha256(str(directory).encode()).hexdigest()[:24]
        night_api = config["local_api_base_url"].removesuffix("/v1") + f"/runs/{night_id}/v1"
        proposal_config = {**config, "llm_base_url": night_api, "local_api_base_url": night_api}
        if config.get("native_user_context_policy"):
            from scripts.wildclawbench.gateway import user_context_budget, user_summary_budget
            proposal_config["_user_context_token_count"] = user_context_budget
            if config.get("native_user_summary_input") == "formatted-trajectories-v1":
                proposal_config["_user_summary_token_count"] = user_summary_budget
        candidates = propose_candidates(
            directory / "proposals",
            bank,
            sessions,
            proposal_config,
        )
        write_json(candidates_file, candidates)
    if alignment_settings(config):
        return _alignment_night(number, bank, sessions, tasks, run_dir, config, directory, candidates,
                                native_source=native_source)
    working = directory / "working-bank"
    if working.exists():
        shutil.rmtree(working)
    shutil.copytree(bank, working)
    task_map = {task["task_id"]: task for task in tasks}
    for index, candidate in enumerate(candidates):
        name = candidate["name"]
        if not name or Path(name).name != name or name in {".", ".."}:
            raise ValueError("Unsafe candidate skill name")
        if not (working / name).exists() and name in config.get("environment_skill_names", []):
            raise ValueError("A new shared skill may not shadow a frozen image skill")
        if candidate.get("action") == "create" and (working / name).exists():
            raise ValueError("A create proposal collides with an existing shared skill")
        candidate_id = f"{index + 1:03d}-{name}"
        validation = directory / "validation" / candidate_id
        validation.mkdir(parents=True, exist_ok=True)
        related_ids = candidate["source_task_ids"]
        if not related_ids or any(t not in task_map for t in related_ids):
            raise ValueError("Candidate must reference real training tasks")
        related = [task_map[t] for t in sorted(set(related_ids))]
        candidate_bank = validation / "candidate-bank"
        if candidate_bank.exists():
            shutil.rmtree(candidate_bank)
        shutil.copytree(working, candidate_bank)
        bundle = Path(candidate["bundle_dir"])
        from sharedskill.skill_bundle import read_skill_bundle_with_meta

        # Keep an independent experiment tree hash, including every copied file.
        bundle_hash = tree_hash(bundle)
        if bundle_hash != candidate["bundle_sha256"]:
            raise ValueError("Candidate bundle changed after proposal")
        if (
            candidate.get("native_tree_sha256")
            and read_skill_bundle_with_meta(bundle)[2] != candidate["native_tree_sha256"]
        ):
            raise ValueError("Native candidate bundle changed after proposal")
        existing = candidate_bank / name
        if existing.exists():
            shutil.rmtree(existing)
        shutil.copytree(bundle, existing)
        parent_hash = tree_hash(working)
        proposed_hash = tree_hash(candidate_bank)
        decision_file = validation / "decision.json"
        if decision_file.exists():
            decision = json.loads(decision_file.read_text())
            if (decision["parent_sha256"], decision["candidate_bank_sha256"], decision["bundle_tree_sha256"]) != (
                parent_hash,
                proposed_hash,
                bundle_hash,
            ):
                raise ValueError("Candidate parent/content changed after validation")
        else:
            event(run_dir, "candidate_validation", round=number, candidate_id=candidate_id, related_tasks=len(related))
            old = run_stage(related, working, run_dir, config, "validation", number, "old", candidate_id)
            new = run_stage(related, candidate_bank, run_dir, config, "validation", number, "candidate", candidate_id)
            numeric_gate = accept_candidate(old, new, "candidate", config["score_tolerance"])
            preference = (
                outcome_preference(old, new, validation / "comparisons", config)
                if numeric_gate["accepted"]
                else "not_run_numeric_gate_failed"
            )
            decision = {
                **accept_candidate(old, new, preference, config["score_tolerance"]),
                "name": name,
                "candidate_id": candidate_id,
                "source_task_ids": related_ids,
                "parent_sha256": parent_hash,
                "candidate_bank_sha256": proposed_hash,
                "bundle_tree_sha256": bundle_hash,
                "timestamp": now(),
            }
            write_json(decision_file, decision)
        if decision["accepted"]:
            target = working / name
            if target.exists():
                shutil.rmtree(target)
            shutil.copytree(bundle, target)
            if tree_hash(working) != proposed_hash:
                raise RuntimeError("Promoted bytes differ from the validated bank")
        event(
            run_dir,
            "candidate_decision",
            round=number,
            candidate_id=candidate_id,
            accepted=decision["accepted"],
            reason=decision["reason"],
        )
    temporary = published.with_name(published.name + ".publishing")
    if temporary.exists():
        shutil.rmtree(temporary)
    shutil.copytree(working, temporary)
    bank_hash = tree_hash(temporary)
    if published.exists():
        if tree_hash(published) != bank_hash:
            raise RuntimeError("Existing publication has different bytes")
        shutil.rmtree(temporary)
    else:
        os.replace(temporary, published)
    write_json(
        publication_file,
        {
            "round": number,
            "parent_sha256": tree_hash(bank),
            "bank_sha256": bank_hash,
            "timestamp": now(),
            "candidate_count": len(candidates),
        },
    )
    event(run_dir, "night_published", round=number, bank_sha256=bank_hash, candidates=len(candidates))
    return published


def pilot(tasks: list[dict], bank: Path, run_dir: Path, config: dict):
    check_services(config)
    from scripts.wildclawbench.interface_checks import verify_interfaces

    verify_interfaces(config, run_dir / "interfaces")
    update_state(run_dir, "pilot")
    selected = [t for t in tasks if t["short_id"] in config["pilot_short_ids"]]
    if not selected:
        raise ValueError("Pilot task IDs must include tasks from this experiment's selected manifest")
    # Pilot concurrency matches the main trial; its identities do not change the fixed main assignment.
    selected = [{**task, "user_id": f"user-{i + 1:02d}"} for i, task in enumerate(selected)]
    start = time.monotonic()
    result = run_stage(selected, bank, run_dir, config, "pilot", 0)
    elapsed = time.monotonic() - start
    total_seconds = sum(r["wall_seconds"] for r in result)
    expected = {task["task_id"] for task in selected}
    graded = [r["task_id"] for r in result
              if r.get("task_id") in expected and r.get("status") == "completed"
              and type(r.get("score")) in (int, float) and math.isfinite(r["score"])]
    passed = len(result) == len(expected) and len(graded) == len(expected) and set(graded) == expected
    write_json(
        run_dir / "pilot-gate.json",
        {
            "passed": passed,
            "tasks": len(result),
            "expected_tasks": len(expected),
            "completed_grades": len(set(graded)),
            "unknown": len(expected - set(graded)),
            "timestamp": now(),
            "wall_seconds": elapsed,
            "task_seconds": total_seconds,
            "fixed_execution_count": fixed_execution_count(tasks, config),
            "extrapolated_fixed_wall_hours": elapsed * fixed_execution_count(tasks, config) / len(result) / 3600 if result else None,
            "limitations": "Selected pilot tasks; excludes all night proposal/A-B overhead. "
            "GPU contention prevents linear scaling.",
        },
    )
    if not passed:
        update_state(run_dir, "pilot_incomplete")
        raise RuntimeError("Pilot requires one completed finite reward for every selected task")
    event(
        run_dir,
        "pilot_finished",
        tasks=len(result),
        seconds=elapsed,
        extrapolated_fixed_hours=elapsed * fixed_execution_count(tasks, config) / len(result) / 3600,
    )
    update_state(run_dir, "pilot_complete")
    generate(run_dir, tasks)


def run_experiment(tasks: list[dict], initial: Path, run_dir: Path, config: dict):
    if is_skill_centric(config):
        from scripts.injection import skill_cycles, skill_pair
        if config.get("execution_plan") == skill_pair.PLAN:
            return skill_pair.run(tasks, initial, run_dir, config)
        if skill_cycles.is_clean_pilot(config):
            return skill_cycles.run_clean_pilot(tasks, initial, run_dir, config)
        if skill_cycles.is_multiarm(config):
            return skill_cycles.run_multiarm_experiment(tasks, initial, run_dir, config)
        return skill_cycles.run_experiment(tasks, initial, run_dir, config)
    check_services(config)
    gate = run_dir / "pilot-gate.json"
    if not gate.exists() or not json.loads(gate.read_text()).get("passed"):
        pilot(tasks, initial, run_dir, config)
    bank = initial
    rounds = int(config.get("rounds", config.get("days", 6)))
    for number in range(1, rounds + 1):
        update_state(run_dir, "day", round=number, bank_sha256=tree_hash(bank))
        results = run_stage(tasks, bank, run_dir, config, "day", number)
        update_state(run_dir, "night", round=number)
        # Only this day's real sessions become evolution evidence.
        bank = night(number, bank, [r["session"] for r in results], tasks, run_dir, config)
        generate(run_dir, tasks)
    update_state(run_dir, "endpoint")

    # Pair arms within each task; randomized first arm reduces systematic endpoint timing bias.
    def endpoint_worker(user_tasks):
        for task in user_tasks:
            arms = [("S0", initial), (f"S{rounds}", bank)]
            random.Random(config["seed"] + int(task["short_id"].replace(".", ""))).shuffle(arms)
            for arm, selected_bank in arms:
                result = run_one(task, selected_bank, run_dir, config, "endpoint", rounds, arm)
                if result["status"] != "completed" or result["score"] is None:
                    raise RuntimeError("Endpoint pair needs infrastructure/score repair")

    assignments = [[t for t in tasks if t["user_id"] == f"user-{i + 1:02d}"] for i in range(config["users"])]
    with concurrent.futures.ThreadPoolExecutor(max_workers=config["users"]) as pool:
        for future in concurrent.futures.as_completed([pool.submit(endpoint_worker, group) for group in assignments]):
            future.result()
    update_state(run_dir, "complete", completed_at=now())
    generate(run_dir, tasks)
    event(run_dir, "experiment_complete")


def readiness(config: dict, run_id: str | None = None) -> dict:
    """Inspect configuration and local assets without network or model calls."""
    from scripts.wildclawbench import environment

    paths = environment.paths(config)
    missing = []
    try:
        tasks = discover_tasks(config)
    except (RuntimeError, OSError, ValueError) as error:
        tasks = []
        missing.append(str(error))
    result = {
        "ready": not missing,
        "mode": "offline_readiness",
        "rounds": config["rounds"],
        "users": config["users"],
        "endpoint_snapshot": config["endpoint_snapshot"],
        "expected_task_count": len(tasks) or config.get("expected_task_count", 60),
        "fixed_execution_count": fixed_execution_count(tasks, config) if tasks else None,
        "run_id": run_id,
        "artifact_run_dir": str(Path(config["artifacts_dir"]) / run_id) if run_id else None,
        "output_run_dir": str(Path(config["outputs_dir"]) / run_id) if run_id else None,
        "runtime_dir": str(paths["runtime"]),
        "upstream": str(paths["upstream"]),
        "missing": missing,
        "services_checked": False,
        "model_calls": 0,
    }
    if is_skill_centric(config):
        from scripts.injection import skill_pair
        if config.get("execution_plan") == skill_pair.PLAN:
            result.update(skill_pair.readiness(config), environment_files_ready=not missing)
            result["ready"] = result["environment_files_ready"] and result["paired_ready"]
            return result
        from scripts.injection.skill_cycles import (clean_pilot_readiness, is_clean_pilot,
                                                   is_multiarm, matrix_readiness, multiarm_readiness)
        pilot = is_clean_pilot(config)
        details = (clean_pilot_readiness(config) if pilot else multiarm_readiness(config)
                   if is_multiarm(config) else matrix_readiness(config))
        result.update(details, environment_files_ready=not missing,
                      candidate_catalog_size=result.pop("expected_task_count"))
        result["ready"] = result["environment_files_ready"] and result["pilot_ready" if pilot else "matrix_ready"]
    return result


def main(argv: list[str] | None = None, *, runtime_api_keys: dict[str, str] | None = None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="run",
                        choices=["prepare", "pilot", "clean-pilot", "paired-night", "clean-chain", "abort-chain", "abort", "run", "resume", "report", "status", "readiness"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--run-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--dry-run", action="store_true", help="Inspect readiness without starting services or tasks")
    arguments = parser.parse_args(argv)
    if arguments.run_id and (not arguments.run_id.replace("-", "").replace("_", "").replace(".", "").isalnum()
                             or arguments.run_id in {".", ".."}):
        parser.error("--run-id must be a plain identifier without path separators")
    raw_config = json.loads(arguments.config.read_text()) if arguments.config.is_file() else {}
    if (raw_config.get("execution_plan") == "skill-method-comparison-v1"
            or raw_config.get("schema") == "skill-method-comparison-view-v1"):
        from scripts.injection import method_comparison
        if arguments.run_dir is not None:
            parser.error("Method comparisons use their shared --run-id, not --run-dir")
        if arguments.command in {"run", "resume"} and not arguments.dry_run:
            definition, _ = method_comparison.load_definition(arguments.config)
            if arguments.run_id is not None and arguments.run_id != definition["run_id"]:
                parser.error("Both method views must use their shared run ID")
            from scripts.injection import execution_revision
            execution_revision.enter(definition, arguments.command)
            method_comparison.enter_writer_output_patch(definition, arguments.command)
            enter_frozen_execution(definition, arguments.config, arguments.command)
        result = method_comparison.main(arguments.config, arguments.run_id, arguments.command,
                                        dry_run=arguments.dry_run, runtime_api_keys=runtime_api_keys)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if arguments.command == "abort":
        parser.error("abort is supported by the method-comparison controller")
    config = load_config(arguments.config)
    if runtime_api_keys is not None:
        if (not isinstance(runtime_api_keys, dict)
                or set(runtime_api_keys) - {"backend_api_key", "local_api_key"}
                or any(not isinstance(value, str) or not value for value in runtime_api_keys.values())):
            raise ValueError("Runtime API keys must contain only nonempty local/backend key strings")
        # Child definitions and frozen protocols are public. The parent entry
        # supplies credentials in memory; public_config still excludes them.
        config.update(runtime_api_keys)
    from scripts.injection import skill_chain
    if config.get("execution_plan") == skill_chain.PLAN or arguments.command in {"clean-chain", "abort-chain"}:
        if config.get("execution_plan") != skill_chain.PLAN:
            raise ValueError("Clean-chain commands require the explicit clean chain plan")
        if arguments.run_dir is not None:
            raise ValueError("Clean chain requires --run-id, not a mutable legacy run directory")
        result = skill_chain.main(config, arguments.run_id, arguments.command, dry_run=arguments.dry_run)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if arguments.dry_run or arguments.command == "readiness":
        print(json.dumps(readiness(config, arguments.run_id), ensure_ascii=False, indent=2))
        return
    if config.get("read_only") or config.get("historical"):
        if arguments.command not in {"status", "report"}:
            raise ValueError("Historical/read-only configurations cannot launch or resume work")
    if arguments.command == "clean-pilot" and not is_skill_centric(config):
        raise ValueError("clean-pilot requires the explicit skill-centric clean pilot plan")
    if arguments.command == "paired-night" and config.get("execution_plan") != "skill-centric-paired-one-night-v1":
        raise ValueError("paired-night requires its explicit paired one-night plan")
    if is_skill_centric(config) and arguments.command in {"run", "resume", "pilot", "clean-pilot", "paired-night"}:
        from scripts.injection import skill_cycles, skill_pair
        if config.get("execution_plan") == skill_pair.PLAN:
            if arguments.command not in {"paired-night", "resume"}:
                raise ValueError("Use paired-night or resume for the paired one-night plan")
            skill_pair.require_ready(config)
        elif skill_cycles.is_clean_pilot(config):
            if arguments.command not in {"clean-pilot", "resume"}:
                raise ValueError("Use clean-pilot or resume for the explicitly configured clean pilot")
            skill_cycles.require_clean_pilot_ready(config)
        elif arguments.command == "clean-pilot":
            raise ValueError("clean-pilot requires the explicit skill-centric clean pilot plan")
        elif arguments.command == "pilot":
            raise ValueError("Skill-centric requires a separate smoke configuration and evidence; "
                             "the legacy matrix pilot cannot execute this protocol")
        elif skill_cycles.is_multiarm(config):
            skill_cycles.require_multiarm_ready(config)
        else:
            skill_cycles.require_matrix_ready(config)
    runtime = Path(config["runtime_dir"])
    if arguments.command == "prepare":
        from scripts.wildclawbench.environment import prepare, prepare_sources
        from scripts.wildclawbench.provenance import prepare_input_manifest

        prepare_sources(config)
        tasks = discover_tasks(config)
        initial = runtime / "prepared/S0"
        bank_hash = create_initial_bank(config, initial)
        preparation = prepare(config)
        if preparation.get("status") == "ready":
            tasks = prepare_input_manifest(config, tasks)
        write_json(runtime / "prepared/task-manifest.json", tasks)
        preparation["initial_bank_sha256"] = bank_hash
        write_json(runtime / "prepared/readiness.json", preparation)
        print(json.dumps(preparation, ensure_ascii=False, indent=2))
        return
    if arguments.run_dir is None and not arguments.run_id:
        parser.error("--run-id is required for a concrete run")
    run_dir = (arguments.run_dir or Path(config["artifacts_dir"]) / arguments.run_id).resolve()
    if arguments.run_dir is None:
        config["artifact_run_dir"] = str(run_dir)
        config["output_run_dir"] = str(Path(config["outputs_dir"]) / arguments.run_id)
        config.setdefault("gateway_log_dir", str(Path(config["output_run_dir"]) / "api-evidence"))
    if arguments.command == "status":
        state_path = run_dir / "state.json"
        status = json.loads(state_path.read_text()) if state_path.exists() else {"status": "not_started"}
        status.update(run_dir=str(run_dir), output_run_dir=str(output_root(run_dir, config)),
                      rounds=config["rounds"], endpoint_snapshot=config["endpoint_snapshot"])
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return
    if arguments.command == "report":
        frozen = run_dir / "frozen-protocol.json"
        if not frozen.is_file():
            raise ValueError("A frozen run is required for reporting")
        tasks = json.loads(frozen.read_text())["tasks"]
        if is_skill_centric(config):
            from scripts.injection import skill_cycles, skill_pair
            report = (skill_pair.report(run_dir, config) if config.get("execution_plan") == skill_pair.PLAN else
                      skill_cycles.clean_pilot_report(run_dir, config) if skill_cycles.is_clean_pilot(config)
                      else skill_cycles.report(run_dir, config))
        else:
            report = generate(run_dir, tasks)
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    tasks = discover_tasks(config)
    from scripts.wildclawbench.provenance import prepare_input_manifest

    tasks = prepare_input_manifest(config, tasks)
    with exclusive_run(run_dir):
        output_root(run_dir, config).mkdir(parents=True, exist_ok=True)
        RUN_OUTPUTS[run_dir.resolve()] = output_root(run_dir, config)
        config["protocol_hash"] = freeze(config, tasks, run_dir)
        config["all_tasks"] = tasks
        latest = runtime / "latest-run.txt"
        latest.parent.mkdir(parents=True, exist_ok=True)
        latest.write_text(str(run_dir) + "\n")
        previous = run_dir / "state.json"
        if previous.exists() and json.loads(previous.read_text()).get("status") == "complete":
            print(json.dumps({"status": "complete", "reused": True, "run_dir": str(run_dir)}))
            return
        initial = run_dir / "banks/S0"
        create_initial_bank(config, initial)
        try:
            if arguments.command == "pilot":
                pilot(tasks, initial, run_dir, config)
            else:
                run_experiment(tasks, initial, run_dir, config)
        except Exception as error:
            update_state(run_dir, "needs_attention", error=f"{type(error).__name__}: {error}")
            event(run_dir, "needs_attention", error=f"{type(error).__name__}: {error}")
            if not is_skill_centric(config):
                generate(run_dir, tasks)
            raise


if __name__ == "__main__":
    main()
