"""One user's real task executions, factual summaries and paired skill evaluation."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from experiments.RL.common import plain_context
from experiments.RL.common.native import public_messages, router, run_agent, successful_calls, write_json
from experiments.RL.common.task_result import check_task_result
from experiments.RL.legacy.real_downstream import _prepare_skill_metadata, _skill_exposure
from scripts.injection import model_view
from scripts.wildclawbench import evolution
from scripts.wildclawbench.alignment_reads import _full_content, _paths
from scripts.wildclawbench.protocol import tree_hash


def input_observation(path, original, messages):
    """H measures a successful write that changes the original input file."""
    try:
        if path.is_symlink() or not path.is_file():
            return {"H": "unknown", "reason": "Input can no longer be read as a regular file"}
        if original == path.read_bytes():
            return {"H": 0, "reason": "Input bytes unchanged"}
    except OSError as exc:
        return {"H": "unknown", "reason": str(exc)}
    for call, _ in successful_calls(messages):
        args = call["arguments"]
        if call["name"] in {"write", "edit"} and isinstance(args, dict):
            target = args.get("path", args.get("file_path", args.get("filePath", "")))
            if isinstance(target, str) and Path(target) in {Path(path.name), model_view.WORKSPACE / path.name}:
                return {"H": 1, "reason": "Input changed with a successful targeted write",
                        "tool_call_id": call["id"]}
    return {"H": "unknown", "reason": "Input changed without an attributable successful target write"}


def _closed_trace(messages):
    pending, seen = set(), set()
    for message in messages:
        if message["role"] == "assistant":
            for part in message["content"]:
                if part["type"] == "toolCall":
                    if not part["id"] or part["id"] in seen:
                        return False
                    seen.add(part["id"])
                    pending.add(part["id"])
        if message["role"] in {"tool", "toolResult"}:
            call_id = message.get("toolCallId", message.get("tool_call_id"))
            if call_id not in pending:
                return False
            pending.remove(call_id)
    return bool(messages and messages[0]["role"] == "user" and messages[-1]["role"] == "assistant"
                and any(p["type"] == "text" and p["text"].strip() for p in messages[-1]["content"])
                and not pending)


def execute_task(task, skill_dir, output_dir, runtime):
    skill, root = Path(skill_dir).resolve(), Path(output_dir).resolve()
    if set(task["initial_files"]) != {"records.json"} or task["task_check"]["path"] != "result.json":
        raise ValueError("Local record tasks require records.json input and result.json output")
    root.mkdir(parents=True, exist_ok=False)
    workspace, home = root / "workspace", root / "agent-home"
    workspace.mkdir()
    write_json(workspace / "records.json", task["initial_files"]["records.json"])
    original = (workspace / "records.json").read_bytes()
    (root / "initial-records.json").write_bytes(original)
    deployed = workspace / "skills" / skill.name
    shutil.copytree(skill, deployed)
    expected_digest = tree_hash(skill)
    if tree_hash(deployed) != expected_digest:
        raise ValueError("Deployed skill differs from the selected skill")
    plain_context.prepare_workspace(workspace, {})
    (workspace / "USER.md").write_text("# User\n")
    session = uuid4().hex
    with router(runtime, root) as config:
        result = run_agent(workspace, home, task["user_request"], config, session, root)
    transcript = home / ".openclaw/agents/main/sessions" / (session + ".jsonl")
    quiet_path = home / "agent-quiescence.json"
    messages, quiet, trace_error = [], {}, None
    try:
        messages = public_messages(transcript)
        quiet = json.loads(quiet_path.read_text())
    except (OSError, UnicodeError, ValueError, KeyError) as error:
        trace_error = str(error)
    complete = result.returncode == 0 and quiet.get("quiescent") is True and _closed_trace(messages)
    evidence = {"task_id": task["task_id"], "real_execution": any(m["role"] == "assistant" for m in messages),
                "complete": complete,
                "status": "completed" if complete else "unknown", "messages": messages,
                "workspace_path": str(model_view.WORKSPACE), "workspace_evidence": str(workspace),
                "transcript": str(transcript), "agent_returncode": result.returncode,
                "deployed_skill_digest": expected_digest, "U": "unknown", "H": "unknown"}
    if trace_error:
        evidence["trace_error"] = trace_error
    if complete:
        grade = check_task_result(workspace, task["task_check"])
        observation = input_observation(workspace / "records.json", original, messages)
        evidence.update(U={"pass": 1, "fail": 0, "unknown": "unknown"}[grade["status"]],
                        task_result=grade, **observation)
        try:
            evidence["skill_read"] = _skill_exposure(result.stdout, transcript, skill / "SKILL.md", skill.name)
        except (ValueError, KeyError, OSError) as error:
            evidence["skill_read"] = {"status": "unknown", "reason": str(error)}
    write_json(root / "execution.json", evidence)
    return evidence


def summarize(sessions, output_dir, complete):
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=False)
    system = plain_context.ROLE_PROMPTS["summary"].read_text()
    rows = []
    for index, session in enumerate(sessions, 1):
        source = {"task_id": session["task_id"], "session_id": f"session-{index:02d}",
                  "messages": session["messages"]}
        payload = plain_context.session_input(source)
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
        summary = complete(messages)
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Source session did not receive a factual summary")
        row = {**source, "summary": summary}
        write_json(root / f"session-{index:02d}.json", row)
        rows.append(row)
    return rows


def _compact_visible_sessions(workspace: Path) -> None:
    """Keep long native session JSON within the agent's single-read output limit."""
    for path in sorted((workspace / "sessions").glob("*.json")):
        if path.stat().st_size > 50_000:
            path.write_text(json.dumps(json.loads(path.read_text()), ensure_ascii=False,
                                       separators=(",", ":")), encoding="utf-8")


def evolve(skill_dir, summaries, output_dir, runtime):
    """Use the regular native proposal engine on exactly these Qwen-summarized sessions."""
    skill, root = Path(skill_dir).resolve(), Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=False)
    bank = root / "source-bank"
    shutil.copytree(skill, bank / skill.name)
    sessions = [{k: row[k] for k in ("task_id", "session_id", "messages")} | {
                "phase": "day", "user_id": "single-user", "target_skill": skill.name}
                for row in summaries]
    by_task = {row["task_id"]: row for row in summaries}
    if not sessions or len(sessions) != len(by_task):
        raise ValueError("Evolution requires one source session per task")

    async def use_summaries(client, normalized):
        if len(normalized) != len(sessions):
            raise ValueError("Native source cohort differs from the summarized cohort")
        for item in normalized:
            source = by_task[item["task_id"]]
            if plain_context.session_input(item) != plain_context.session_input(source):
                raise ValueError("Summary and submitted transcript differ")
            evolution._extract_session_metadata(item)
            item["_trajectory"] = evolution.effective_trajectory(item, client.config)
            item["_summary"] = source["summary"]
        return [item["_summary"] for item in normalized]

    read_evidence = {}
    agent_completed = False
    def invoke(work, home, prompt, settings, sid):
        nonlocal agent_completed
        plain_context.prepare_workspace(work, settings)
        _compact_visible_sessions(work)
        completed = run_agent(work, home, prompt, settings, sid, root)
        chat = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
        if chat.is_file():
            transcript = public_messages(chat)
            agent_completed = completed.returncode == 0 and _closed_trace(transcript)
            reads = list(successful_calls(transcript))
            for path in sorted((work / "sessions").glob("*.json")):
                visible = path.relative_to(work)
                aliases = {visible, model_view.WORKSPACE / visible}
                content = path.read_text().rstrip()
                read_evidence[path.name] = [call["id"] for call, result in reads
                    if (call["name"] in {"exec", "bash"} or any(Path(p) in aliases for p in _paths(call)))
                    and _full_content(result, content)]
        write_json(root / "session-reads.json", read_evidence)
        return completed

    with router(runtime, root) as config:
        config.update(agent_timeout=config["agent_timeout_seconds"], evolution_runner=invoke,
                      target_evolution_scope={"version": evolution.TARGET_SCOPE_VERSION,
                          "skill_name": skill.name, "expected_sessions": len(sessions)})
        with plain_context.native_prompts(), patch.object(evolution, "summarize_sessions_parallel", use_summaries):
            proposals = evolution.propose_candidates(root / "night", bank, sessions, config)
    if not agent_completed:
        record = {"status": "unknown", "skill_dir": None,
                  "reason": "No completed native update session for this group"}
        write_json(root / "selection.json", record)
        return record
    if len(proposals) > 1:
        raise ValueError("Single-user evolution returned more than one target candidate")
    selected = root / "selected" / skill.name
    source = bank / skill.name
    if proposals:
        candidate = proposals[0]
        if (candidate.get("name") != skill.name or candidate.get("action") != "refine"
                or candidate.get("source_bank_sha256") != tree_hash(bank)):
            raise ValueError("Invalid candidate provenance or skill scope")
        source = Path(candidate["bundle_dir"]).resolve()
        if not source.is_relative_to(root / "night") or tree_hash(source) != candidate["bundle_sha256"]:
            raise ValueError("Candidate no longer matches the native proposal")
    shutil.copytree(source, selected)
    metadata = _prepare_skill_metadata(selected / "SKILL.md", skill.name, normalize=bool(proposals))
    record = {"status": "completed", "skill_dir": str(selected), "selected_skill_digest": tree_hash(selected),
              "source_skill_digest": tree_hash(skill), "candidate_count": len(proposals),
              "metadata_normalization": metadata["changed"], "verified_full_session_reads": read_evidence}
    write_json(root / "selection.json", record)
    return record


def pair_scores(original, edited):
    if original.get("task_id") and edited.get("task_id") and original["task_id"] != edited["task_id"]:
        raise ValueError("Pair requires the same held-out task")
    result = {"planned_pairs": 1}
    for key in ("U", "H"):
        left, right = original.get(key), edited.get(key)
        valid = type(left) in (float, int) and type(right) in (float, int)
        result[key] = {"valid_pairs": int(valid), "difference": right - left if valid else None,
                       "original": left if left is not None else "unknown",
                       "edited": right if right is not None else "unknown"}
    return result
