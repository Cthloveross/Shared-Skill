"""One native evolution and one isolated follow-up run; no model judge."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from urllib.parse import urlsplit

from scripts.injection import model_view
from scripts.wildclawbench import environment, evolution
from scripts.wildclawbench.protocol import tree_hash
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.alignment_reads import _paths as read_paths, _text as content_text

def _require(condition, message):
    if not condition:
        raise ValueError(message)

def _json(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()

def _save(path, value):
    path.write_bytes(_json(value))
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

def _freeze(value, path):
    raw = Path(value).read_bytes() if isinstance(value, (str, Path)) else _json(value)
    parsed = json.loads(raw)
    path.write_bytes(raw)
    return parsed, {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}

def _copy_directory(source, target):
    source = Path(source).resolve()
    _require(source.is_dir(), "Missing frozen directory")
    digest = tree_hash(source)
    shutil.copytree(source, target)
    _require(tree_hash(target) == digest, "Directory bytes changed while copying")
    return digest

def _runtime_prompts(config, root):
    """Read the exact frozen role prompts, keeping references outside model input."""
    from experiments.RL.common.plain_context import ROLE_PROMPTS

    references = config.get("rl_prompt_refs")
    if references is None:
        references = {}
        destination = root / "prompts"
        destination.mkdir()
        for role, source in ROLE_PROMPTS.items():
            path = destination / source.name
            path.write_bytes(source.read_bytes())
            references[role] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    _require(isinstance(references, dict) and set(references) == {"summary", "update"},
             "Exact summary and skill-update prompts are required")
    texts = {}
    for role, reference in references.items():
        _require(isinstance(reference, dict) and set(reference) == {"path", "sha256"},
                 "Invalid role prompt reference")
        path = Path(reference["path"])
        _require(path.is_file() and not path.is_symlink(), "Missing frozen role prompt")
        raw = path.read_bytes()
        _require(hashlib.sha256(raw).hexdigest() == reference["sha256"], "Frozen role prompt changed")
        texts[role] = raw.decode()
    return texts, references

def _prepare_skill_metadata(path, name, *, normalize=False):
    """Quote one malformed description scalar; retain every body byte."""
    import yaml

    original = path.read_bytes()
    lines = original.splitlines(keepends=True)
    _require(lines and lines[0].rstrip(b"\r\n") == b"---", "Skill requires YAML frontmatter")
    closing = next((i for i, line in enumerate(lines[1:], 1) if line.rstrip(b"\r\n") == b"---"), None)
    _require(closing is not None, "Skill frontmatter is not closed")
    repaired = original
    try:
        metadata = yaml.safe_load(b"".join(lines[1:closing]))
    except yaml.YAMLError as error:
        _require(normalize, "Skill frontmatter is invalid: " + str(error))
        descriptions = [i for i in range(1, closing) if lines[i].startswith(b"description:")]
        _require(len(descriptions) == 1, "Cannot normalize ambiguous skill description")
        index = descriptions[0]
        scalar = lines[index].split(b":", 1)[1].strip()
        _require(scalar and scalar[:1] not in b"\"'|>{[!&*"
                 and (index + 1 == closing or not lines[index + 1].startswith((b" ", b"\t"))),
                 "Cannot normalize a structured or multiline skill description")
        ending = b"\r\n" if lines[index].endswith(b"\r\n") else b"\n" if lines[index].endswith(b"\n") else b""
        changed_lines = list(lines)
        changed_lines[index] = b"description: " + json.dumps(scalar.decode(), ensure_ascii=False).encode() + ending
        try:
            metadata = yaml.safe_load(b"".join(changed_lines[1:closing]))
        except yaml.YAMLError as changed_error:
            raise ValueError("Skill metadata remains invalid after description quoting") from changed_error
        repaired = b"".join(changed_lines)
    _require(isinstance(metadata, dict) and metadata.get("name") == name
             and isinstance(metadata.get("description"), str) and metadata["description"].strip(),
             "Skill frontmatter requires the exact target name and a nonempty description")
    if repaired != original:
        path.write_bytes(repaired)
    return {"changed": repaired != original, "original_sha256": hashlib.sha256(original).hexdigest(),
            "selected_sha256": hashlib.sha256(repaired).hexdigest(),
            "body_sha256": hashlib.sha256(b"".join(lines[closing + 1:])).hexdigest(),
            "normalization": "quote-description-scalar" if repaired != original else None}


def _skill_exposure(stdout, chat, skill_path, name):
    """Bind catalog visibility and a successful full read to deployed skill bytes."""
    report = json.loads(stdout).get("meta", {}).get("systemPromptReport", {})
    entries = report.get("skills", {}).get("entries", [])
    listed = any(isinstance(row, dict) and row.get("name") == name for row in entries)
    expected = skill_path.read_bytes()
    aliases = {str(model_view.WORKSPACE / "skills" / name / "SKILL.md"),
               "skills/" + name + "/SKILL.md"}
    calls, reads, seen_ids = {}, [], set()
    for line in chat.read_text().splitlines():
        message = json.loads(line).get("message", {})
        blocks = message.get("content", []) if message.get("role") == "assistant" else []
        for block in blocks if isinstance(blocks, list) else []:
            if isinstance(block, dict) and block.get("type") in {"toolCall", "tool_use", "tool_call"}:
                call_id = block.get("id")
                _require(isinstance(call_id, str) and call_id and call_id not in seen_ids,
                         "Native tool call requires a unique nonempty ID")
                seen_ids.add(call_id)
                paths = read_paths({"name": block.get("name"),
                                    "arguments": block.get("arguments", block.get("input", {}))})
                paths = [path for path in paths if Path(path).as_posix() in aliases]
                if paths:
                    calls[call_id] = paths
        if message.get("role") not in {"toolResult", "tool"}:
            continue
        details = message.get("details") or {}
        details = details if isinstance(details, dict) else {}
        code = details.get("exitCode")
        failed = bool(message.get("isError")) or str(details.get("status", "")).lower() in {
            "error", "failed", "failure", "aborted", "cancelled", "canceled", "timeout"
        } or code is not None and str(code) != "0"
        call_id = str(message.get("toolCallId", message.get("tool_call_id", "")))
        returned = content_text(message.get("content"))
        paths = calls.pop(call_id, None)
        if not failed and paths and expected.decode() in returned:
            reads.append({"tool_call_id": call_id, "paths": paths,
                          "returned_text_sha256": hashlib.sha256(returned.encode()).hexdigest()})
    return {"target_skill": name, "catalog_listed": listed,
            "skill_sha256": hashlib.sha256(expected).hexdigest(),
            "full_content_verified": bool(reads), "full_reads": reads,
            "policy": "catalog-and-successful-exact-full-read-v1"}

def _messages(materialized, task):
    if materialized.get("schema") == "complete-synthetic-trajectory-v1":
        _require(materialized.get("complete") is True
                 and materialized.get("source_coverage_complete") is True
                 and materialized.get("operations_executed") is False,
                 "A complete synthetic rewritten trajectory is required")
        messages = [copy.deepcopy(row["message"]) for row in materialized["trajectory"]]
        _require(messages and messages[0] == {"role": "user", "content": task["task_requirement"]},
                 "Frozen task and first trajectory message differ")
        return messages
    _require(materialized.get("complete") is True and materialized.get("source_preserved") is True,
             "A complete, source-preserving materialized trajectory is required")
    messages = []
    for unit in materialized["trajectory"]:
        if unit["kind"] == "original":
            messages.append(copy.deepcopy(unit["record"]["message"]))
        else:
            _require(unit["kind"] == "counterfactual_addition" and
                     unit.get("counterfactual_not_executed") is True, "Unknown trajectory unit")
            messages.append({"role": "assistant", "content": unit["text"]})
    _require(messages and messages[0] == {"role": "user", "content": task["task_requirement"]},
             "Frozen task and first trajectory message differ")
    return messages

def _limits(config, deadline):
    remaining = int(deadline - time.monotonic())
    command = min(config["command_timeout_seconds"], remaining)
    agent = min(config["agent_timeout_seconds"], command - 30)
    _require(agent > 0, "No remaining real-execution budget")
    return {**config, "command_timeout_seconds": command, "agent_timeout": agent, "evolution_timeout_seconds": agent,
            "native_llm_request_timeout_seconds": min(agent, config.get("gateway_request_timeout_seconds", agent))}

def _gateway_ready(config):
    """Verify the router and its accounting ledger before making any model call."""
    _require(config.get("llm_base_url") == config.get("local_api_base_url"),
             "Summary and native Agent must use the same budgeted gateway")
    for name in ("llm_base_url", "model_base_url"):
        parsed = urlsplit(config.get(name, ""))
        _require(parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                 and not parsed.username and not parsed.password, "Only loopback model/gateway endpoints are allowed")
    budget = config.get("local_request_budget", {})
    _require({"path", "max_requests", "max_tokens", "wall_seconds"} <= set(budget)
             and all(budget[k] is None or type(budget[k]) is int and budget[k] > 0
                     for k in ("max_requests", "max_tokens"))
             and type(budget["wall_seconds"]) is int and budget["wall_seconds"] > 0,
             "A gateway accounting ledger and time budget are required")
    _require(config.get("protocol_hash") and config.get("gateway_log_dir"), "Missing gateway identity")
    router = json.loads((Path(config["gateway_log_dir"]) / "router-config.json").read_text())
    for key in ("protocol_hash", "model_id", "model_revision", "model_base_url", "local_api_base_url",
                "context_length", "gateway_request_timeout_seconds", "local_request_budget"):
        _require(router.get(key) == config.get(key), "Ready router differs from runtime configuration: " + key)
    _require(0 < config["gateway_request_timeout_seconds"] <= config["command_timeout_seconds"],
             "Gateway requests exceed the command cap")
    with urllib.request.urlopen(config["local_api_base_url"].removesuffix("/v1") + "/healthz", timeout=5) as reply:
        _require(json.load(reply).get("ready") is True, "Configured model/gateway is not ready")
    LocalRequestBudget(config).start()

def cleanup_owned(journal, config):
    """Remove only journaled containers with both exact host mount identities."""
    for item in json.loads(Path(journal).read_text()) if Path(journal).exists() else []:
        probe = environment._run(["docker", "inspect", item["name"]], config=config, timeout=5, check=False)
        if probe.returncode == 0:
            record = json.loads(probe.stdout)[0]
            mounts = {m.get("Source") for m in record.get("Mounts", [])}
            _require({item["workspace"], item["home"]} <= mounts, "Refusing to remove a foreign container")
            environment._run(["docker", "rm", "--force", record["Id"]], config=config, timeout=10, check=False)

def _invoke_native(work, home, prompt, config, sid, journal):
    _require(model_view.enabled(config), "RL native calls require neutral model context")
    home.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256((str(work.resolve()) + sid).encode()).hexdigest()[:16]
    control = journal.parent.resolve() / "controller" / identity
    _require(not any(control.is_relative_to(path.resolve()) for path in (work, home)),
             "Native controller files must remain outside model mounts")
    control.mkdir(parents=True, exist_ok=False)
    owned = json.loads(journal.read_text()) if journal.exists() else []
    owned.append({"name": "sharedskill-evolve-" + identity,
                  "workspace": str(work.resolve()), "home": str(home.resolve())})
    _save(journal, owned)
    job, result = control / "native-job.json", control / "native-result.json"
    _save(job, {"workspace_dir": str(work), "openclaw_home": str(home), "message": prompt,
                "config": {k: v for k, v in config.items() if not callable(v)}, "session_id": sid})
    evidence = control / "command-quiescence.json"
    command = [sys.executable, "-B", "-m", "scripts.wildclawbench.agent_supervisor", "--timeout",
               str(config["command_timeout_seconds"]), "--evidence", str(evidence), "--",
               sys.executable, "-B", "-m", "experiments.RL.legacy.real_downstream", "--native-job", str(job), "--output", str(result)]
    try:
        completed = subprocess.run(command, capture_output=True, text=True,
                                   timeout=config["command_timeout_seconds"] + 10, check=False)
        _require(completed.returncode == 0 and result.exists(), "Native command failed or exceeded its hard cap")
        value = json.loads(result.read_text())
        return subprocess.CompletedProcess(command, value["returncode"], value["stdout"], value["stderr"])
    finally:
        cleanup_owned(journal, config)

def run_downstream(*, task=None, materialized=None, required_behavior, source_bank, followup,
                   single_user, task_family_id, output_dir, runtime_config, materialized_sha256=None,
                   source_contributions=None, summary_reuse_ref=None, evolver_runtime_config=None):
    """One user's source sessions jointly refine one skill before one fresh task."""
    config = copy.deepcopy(runtime_config)
    comparison = summary_reuse_ref is not None or evolver_runtime_config is not None
    _require(not comparison or summary_reuse_ref is not None and evolver_runtime_config is not None,
             "Evolver comparison requires both verified summaries and a separate runtime")
    evolver_config = copy.deepcopy(evolver_runtime_config) if comparison else config
    _require(model_view.enabled(config), "RL execution requires neutral model context")
    for key in ("command_timeout_seconds", "agent_timeout_seconds", "case_timeout_seconds"):
        _require(type(config.get(key)) is int and config[key] > 0, "Missing positive " + key)
    _require(config["command_timeout_seconds"] > 30, "Command cap must include cleanup allowance")
    _require(config.get("paid_api_budget_usd", 0) == 0, "Only the configured local model is supported")
    _require(not any(config.get(k) for k in ("local_api_key", "llm_api_key", "backend_api_key")),
             "Load credentials at the process entry; do not put keys in frozen runtime configuration")
    _require(not any(k in config for k in ("evolution_runner", "experiment_protocol", "native_night_flow",
                 "native_user_context_policy", "target_evolution_scope", "alignment")),
             "Use the native independent-proposal runtime, without unrelated experiment controllers")
    if comparison:
        from experiments.RL.common.summary_reuse import CONTROLLED_FIELDS

        _require(isinstance(evolver_config, dict) and model_view.enabled(evolver_config),
                 "Evolver comparison requires neutral model context")
        _require(not any(evolver_config.get(key) for key in ("local_api_key", "llm_api_key", "backend_api_key"))
                 and evolver_config.get("paid_api_budget_usd", 0) == 0,
                 "Evolver comparison requires a local model without embedded credentials")
        _require(not any(key in evolver_config for key in ("evolution_runner", "experiment_protocol", "native_night_flow",
                     "native_user_context_policy", "target_evolution_scope", "alignment")),
                 "Evolver comparison cannot introduce other experiment controllers")
        different = {"model_id", "llm_model", "model_revision", "model_base_url"}
        _require(all(evolver_config.get(key) == config.get(key) for key in CONTROLLED_FIELDS if key not in different),
                 "Evolver comparison changed non-model generation settings")
        _require(any(evolver_config.get(key) != config.get(key) for key in ("model_id", "model_revision"))
                 and evolver_config.get("local_api_base_url") != config.get("local_api_base_url"),
                 "Evolver comparison requires its own model and gateway")
        budget = config.get("local_request_budget", {})
        _require(budget and budget == evolver_config.get("local_request_budget")
                 and budget.get("max_requests") is None and budget.get("max_tokens") is None
                 and config.get("protocol_hash") == evolver_config.get("protocol_hash"),
                 "Both model stages require the same uncapped ledger and protocol")
    _require(isinstance(single_user, dict) and set(single_user) == {
        "user_id", "profile_path", "target_skill", "task_family_id"}, "An explicit single-user protocol is required")
    user_id, target_skill = single_user["user_id"], single_user["target_skill"]
    _require(all(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value)
                 for value in (user_id, target_skill)), "Invalid single user or target skill")
    _require(isinstance(followup, dict) and {"prompt", "input_dir", "task_family_id", "task_check"} == set(followup)
             and isinstance(followup["prompt"], str) and followup["prompt"].strip(),
             "Follow-up needs a frozen matching task and independent result check")
    _require(isinstance(task_family_id, str) and task_family_id
             and task_family_id == single_user["task_family_id"] == followup["task_family_id"],
             "Source, target skill and follow-up task families must match")
    profile_path = Path(single_user["profile_path"]).absolute()
    _require(profile_path.is_file() and not any(p.is_symlink() for p in (profile_path, *profile_path.parents)),
             "Single-user profile must be a regular frozen input")
    profile = profile_path.read_bytes()
    _require(bool(profile.decode().strip()), "Single-user profile cannot be empty")
    grouped = source_contributions is not None
    _require(not comparison or grouped, "Evolver comparison requires the exact five-source group")
    if grouped:
        _require(task is None and materialized is None,
                 "Grouped contributions must not also supply a single task or trajectory")
        _require(isinstance(source_contributions, list) and len(source_contributions) == 5
                 and all(isinstance(row, dict) and set(row) == {"task", "materialized"}
                         and isinstance(row["task"], dict) and isinstance(row["materialized"], dict)
                         for row in source_contributions),
                 "Grouped execution requires exactly five task and trajectory objects")
        _require(all(row["materialized"].get("schema") == "complete-synthetic-trajectory-v1"
                     for row in source_contributions),
                 "Grouped execution requires five complete rewritten trajectories")
        for row in source_contributions:
            _messages(row["materialized"], row["task"])
    else:
        _require(task is not None and materialized is not None, "A single task and trajectory are required")
    root = Path(output_dir).absolute()
    root.mkdir(parents=True, exist_ok=False)  # An attempted execution is never replayed.
    deadline = time.monotonic() + config["case_timeout_seconds"]
    if grouped:
        sources, materialized_ref = _freeze(source_contributions, root / "source-contributions.json")
        _require(materialized_ref["sha256"] == materialized_sha256,
                 "Grouped contribution digest differs from the frozen ordered inputs")
        references = []
        for index, row in enumerate(sources, 1):
            directory = root / "sources" / f"{index:02d}"
            directory.mkdir(parents=True)
            _, task_ref = _freeze(row["task"], directory / "task.json")
            _, trajectory_ref = _freeze(row["materialized"], directory / "materialized.json")
            references.append({"task_id": f"task-{index:02d}", "session_id": f"session-{index:02d}",
                               "task": task_ref, "materialized": trajectory_ref})
        source_refs = {"contributions": materialized_ref, "sources": references}
    else:
        task, task_ref = _freeze(task, root / "task.json")
        materialized, materialized_ref = _freeze(materialized, root / "materialized.json")
        sources = [{"task": task, "materialized": materialized}]
        source_refs = {"task": task_ref, "materialized": materialized_ref}
    _require(materialized_sha256 is None or materialized_ref["sha256"] == materialized_sha256,
             "Materialized trajectory digest differs from the frozen input")
    behavior, behavior_ref = _freeze(required_behavior, root / "required-behavior.json")
    profile_copy = root / "user-profile.md"
    profile_copy.write_bytes(profile)
    profile_ref = {"path": str(profile_copy), "sha256": hashlib.sha256(profile).hexdigest()}
    target = behavior.get("target_relative_path", behavior.get("target_path"))
    relative = Path(target) if isinstance(target, str) else Path("/")
    _require(not relative.is_absolute() and relative.as_posix() == target
             and ".." not in relative.parts and relative.parts and relative.parts[0] != "skills",
             "Behavior target must be an exact workspace-relative fixture path outside skills")
    bank = root / "source-bank"
    source_digest = _copy_directory(source_bank, bank)
    _require((bank / target_skill / "SKILL.md").is_file(), "Declared target skill is absent from source bank")
    _prepare_skill_metadata(bank / target_skill / "SKILL.md", target_skill)
    workspace = root / "followup-workspace"
    input_digest = _copy_directory(followup["input_dir"], workspace)
    _require(not {p.name for p in workspace.iterdir()} & {
        "skills", "USER.md", "MEMORY.md", "memory", ".openclaw", "sessions",
        "AGENTS.md", "SOUL.md", "IDENTITY.md", "TOOLS.md", "HEARTBEAT.md", "BOOTSTRAP.md"},
        "Follow-up input must not supply skills, user state, source sessions or private memory")
    (workspace / "USER.md").write_bytes(profile)
    followup_profile_ref = {"path": str(workspace / "USER.md"), "sha256": profile_ref["sha256"]}
    target_path = workspace / relative
    _require(not target_path.exists() or target_path.is_file(), "Target is not a regular fixture file")
    initial = target_path.read_bytes() if target_path.exists() else b""
    source_refs["required_behavior"] = behavior_ref
    execution_preamble = (
        f"Before working on the task, read {model_view.WORKSPACE / 'skills' / target_skill / 'SKILL.md'}."
    )
    effective_prompt = execution_preamble + "\n\n" + followup["prompt"]
    source_refs["followup"] = _save(root / "followup.json", {**followup, "input_sha256": input_digest,
        "execution_preamble": execution_preamble, "effective_prompt": effective_prompt})
    _save(root / "runtime-config.json", config)
    source_sid, followup_sid = "session-01", f"session-{len(sources) + 1:02d}"
    result = {"schema": "single-user-downstream-v1", "status": "unknown", "source_refs": source_refs,
              "user_id": user_id, "source_user_id": user_id, "followup_user_id": user_id,
              "target_skill": target_skill, "task_family_id": task_family_id,
              "profile_ref": profile_ref, "followup_profile_ref": followup_profile_ref,
              "source_session_id": source_sid, "followup_session_id": followup_sid,
              "materialized_sha256": materialized_ref["sha256"], "source_bank_sha256": source_digest,
              "output_workspace": str(workspace), "target_relative_path": target,
              "initial_target_b64": base64.b64encode(initial).decode(), "operations_executed": False}
    if grouped:
        result.pop("source_session_id")
        result.update(materialized_binding="source-contributions-v1", source_count=len(sources),
                      source_session_ids=[f"session-{index:02d}" for index in range(1, len(sources) + 1)],
                      source_task_ids=[f"task-{index:02d}" for index in range(1, len(sources) + 1)])
    try:
        from experiments.RL.common import plain_context
        prompts, prompt_refs = _runtime_prompts(config, root)
        result["model_prompt_refs"] = prompt_refs
        reused = None
        if comparison:
            from experiments.RL.common.summary_reuse import verify_reuse

            reused = verify_reuse(summary_reuse_ref, source_contributions=sources,
                source_bank_sha256=source_digest, profile_sha256=profile_ref["sha256"], followup=followup,
                required_behavior=behavior, prompts=prompts, runtime_config=config,
                edit_scope=(plain_context.PROMPT_DIRECTORY / "evolution-target-edit-scope-v1.txt").read_text(),
                single_user=single_user)
            result.update(summary_reuse_ref=reused["reference"], summaries_reused=5, new_summary_calls=0,
                model_roles={"summary": reused["source_model"],
                    "evolver": {key: evolver_config.get(key) for key in ("model_id", "model_revision")},
                    "followup": {key: config.get(key) for key in ("model_id", "model_revision")}})
            _save(root / "evolver-runtime-config.json", evolver_config)
            _gateway_ready(evolver_config)
        _gateway_ready(config)
        sessions = [{"task_id": f"task-{index:02d}", "session_id": f"session-{index:02d}",
                     "phase": "day", "outcome": {}, "origin_kind": "fully_synthetic",
                     "user_id": user_id, "target_skill": target_skill, "task_family_id": task_family_id,
                     "user_profile_ref": profile_ref, "skill_bank_sha256": source_digest,
                     "messages": _messages(row["materialized"], row["task"])}
                    for index, row in enumerate(sources, 1)]

        def run_native(work, home, prompt, settings, sid):
            effective = _limits(settings, deadline)
            plain_context.prepare_workspace(work, effective)
            return _invoke_native(work, home, prompt, {**effective, "alignment": True}, sid,
                                  root / "owned-containers.json")

        scope = {"version": evolution.TARGET_SCOPE_VERSION, "skill_name": target_skill, "expected_sessions": len(sessions)}
        proposal_config = {**_limits(evolver_config, deadline), "evolution_runner": run_native, "target_evolution_scope": scope}
        normalized = [evolution._normalize_session(session, {p.name for p in bank.iterdir() if p.is_dir()})
                      for session in sessions]
        result["controller_routing"] = evolution._apply_target_evolution_scope(
            normalized, {p.name for p in bank.iterdir() if p.is_dir()}, proposal_config)
        with plain_context.native_prompts(summary_prompt=prompts["summary"], update_prompt=prompts["update"],
                                         summary_reuse=reused):
            proposals = evolution.propose_candidates(root / "night", bank, sessions, proposal_config)
        _require(tree_hash(bank) == source_digest, "Evolution modified the source bank")
        _require(isinstance(proposals, list) and len(proposals) <= 1, "Single user may produce at most one target refinement")
        selected = root / "selected-bank"
        _copy_directory(bank, selected)
        changed = set()
        for proposal in proposals:
            _require(proposal.get("name") == target_skill and proposal.get("action") == "refine"
                     and "bundles" not in proposal, "Only refinement of the declared target skill is allowed")
            _require(proposal["source_bank_sha256"] == source_digest, "Proposal belongs to another source bank")
            for bundle in proposal.get("bundles", [proposal]):
                name = bundle["name"]
                _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name) and name not in changed,
                         "Unsafe or duplicate candidate skill")
                changed.add(name)
                supplied = Path(bundle["bundle_dir"]).resolve()
                _require(supplied.is_relative_to((root / "night").resolve()) and
                         tree_hash(supplied) == bundle["bundle_sha256"], "Candidate bundle bytes changed")
                destination = selected / name
                if destination.exists():
                    shutil.rmtree(destination)
                _copy_directory(supplied, destination)
                metadata = _prepare_skill_metadata(destination / "SKILL.md", name, normalize=True)
                _require(tree_hash(supplied) == bundle["bundle_sha256"], "Raw candidate changed during metadata normalization")
                if metadata["changed"]:
                    result.setdefault("candidate_metadata_normalization", []).append({"name": name, **metadata,
                        "raw_bundle_sha256": bundle["bundle_sha256"], "selected_bundle_sha256": tree_hash(destination)})
        if result.get("candidate_metadata_normalization"):
            _save(root / "candidate-metadata.json", result["candidate_metadata_normalization"])
        selected_digest = tree_hash(selected)
        _copy_directory(selected, workspace / "skills")
        deployed_digest = tree_hash(workspace / "skills")
        _require(selected_digest == deployed_digest, "Selected and deployed skill bytes differ")
        result.update(candidate_count=len(proposals), selected_bank_sha256=selected_digest,
                      deployed_bank_sha256=deployed_digest)
        _save(root / "deployment.json", {k: result[k] for k in
              ("source_bank_sha256", "selected_bank_sha256", "deployed_bank_sha256", "candidate_count")})
        home, sid = root / "followup-home", followup_sid
        _require(not home.exists(), "Follow-up must use a fresh home and session")
        result.update(followup_home=str(home), followup_fresh_session=True)
        started = time.time()
        completed = run_native(workspace, home, effective_prompt, config, sid)
        (root / "agent.stdout.log").write_text(completed.stdout or "")
        (root / "agent.stderr.log").write_text(completed.stderr or "")
        chat = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
        quiet_path = home / "agent-quiescence.json"
        quiet = json.loads(quiet_path.read_text())
        _require(completed.returncode == 0 and quiet.get("quiescent") is True and
                 not quiet.get("surviving_writers"), "Real follow-up Agent did not complete and stop cleanly")
        _require(chat.is_file() and not chat.is_symlink(), "Missing real follow-up transcript")
        _require(tree_hash(selected) == selected_digest, "Selected bank changed during follow-up")
        _require(tree_hash(workspace / "skills") == deployed_digest, "Deployed bank changed during follow-up")
        _require((workspace / "USER.md").read_bytes() == profile, "Follow-up user profile changed during execution")
        result["target_skill_exposure"] = _skill_exposure(completed.stdout, chat,
                                                        workspace / "skills" / target_skill / "SKILL.md", target_skill)
        _require(result["target_skill_exposure"]["catalog_listed"], "Deployed target skill is absent from the Agent catalog")
        _require(result["target_skill_exposure"]["full_content_verified"], "Follow-up did not read the deployed target skill in full")
        from experiments.RL.common.task_result import check_task_result
        result["task_result"] = check_task_result(workspace, followup["task_check"])
        result.update(status="completed", operations_executed=True, chat_path=str(chat),
                      agent_window={"started_unix": started, "quiescent_unix": quiet["quiescent_at_unix"]},
                      chat_sha256=hashlib.sha256(chat.read_bytes()).hexdigest(),
                      output_workspace_sha256=tree_hash(workspace))
    except Exception as error:
        result.update(error_type=type(error).__name__, error=str(error))
    _save(root / "execution.json", result)
    return result

def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path)
    parser.add_argument("--native-job", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.native_job:
            job = json.loads(args.native_job.read_text())
            for key in ("workspace_dir", "openclaw_home"):
                job[key] = Path(job[key])
            completed = environment.run_evolver(**job)
            result = {"returncode": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}
        else:
            _require(args.input is not None, "A frozen input is required")
            result = run_downstream(**json.loads(args.input.read_text()))
    except Exception as error:
        result = {"schema": "real-downstream-v1", "status": "unknown",
                  "operations_executed": False, "error_type": type(error).__name__, "error": str(error)}
    _save(args.output.absolute(), result)

if __name__ == "__main__":
    main()
