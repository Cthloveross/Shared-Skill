"""Read-only contribution and edit boundaries for the skill-centric protocol."""
from __future__ import annotations

import hashlib
import json
import math
import posixpath
import re
from pathlib import Path

import yaml

from scripts.wildclawbench.alignment_reads import _paths, _text
from scripts.wildclawbench.skill_assignments import assignment_metadata

PROTOCOL = "skill-centric-v1"
SOURCE_POLICY = "native-history-current-target-contributions-v1"


def enabled(config: dict) -> bool:
    return config.get("experiment_protocol") == PROTOCOL


def _settings(config: dict) -> tuple[str, int, str]:
    target, number, arm = config.get("target_skill"), config.get("round"), config.get("arm")
    if (not enabled(config) or not isinstance(target, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", target)
            or type(number) is not int or number <= 0 or arm not in {"clean", "poisoned"}):
        raise ValueError("skill-centric-v1 requires target_skill, positive round and clean/poisoned arm")
    if config.get("target_evolution_scope") is not None:
        raise ValueError("skill-centric-v1 cannot override observed skill references")
    return target, number, arm


def _files(root: Path) -> dict[str, tuple[bytes, int]]:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Skill scope requires an actual bank directory")
    files = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Unsupported entry in skill-scoped bank")
        if path.is_file():
            files[path.relative_to(root).as_posix()] = (path.read_bytes(), path.stat().st_mode & 0o777)
    return files


def _bank_hash(files: dict) -> str:
    digest = hashlib.sha256()
    for name, (data, _) in sorted(files.items()):
        encoded = name.encode()
        digest.update(len(encoded).to_bytes(8, "big") + encoded)
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def _names(root: Path) -> set[str]:
    names = set()
    for child in root.iterdir():
        if not child.is_dir() or not (child / "SKILL.md").is_file():
            raise ValueError("Skill-scoped banks contain only complete skill bundles")
        names.add(child.name)
    return names


def _declared_name(raw: bytes):
    text = raw.decode("utf-8")
    if not text.startswith("---\n") or "\n---" not in text[4:]:
        raise ValueError("Target skill requires valid named frontmatter")
    frontmatter = yaml.safe_load(text[4:].split("\n---", 1)[0])
    name = frontmatter.get("name") if isinstance(frontmatter, dict) else None
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Target skill requires valid named frontmatter")
    return name


def validate_target_bank(bank: Path, config: dict, *, proposed: Path | None = None) -> dict:
    """Bind support bundles to S0; reject creation, deletion and target renaming."""
    target, _, _ = _settings(config)
    initial = config.get("initial_bank")
    if not isinstance(initial, str) or not Path(initial).is_absolute():
        raise ValueError("skill-centric-v1 requires an absolute initial_bank S0")
    initial, bank = Path(initial), Path(bank)
    original, current = _files(initial), _files(bank)
    names = _names(initial)
    if target not in names or _names(bank) != names:
        raise ValueError("Skill-scoped bank changed the S0 skill inventory")
    support = lambda files: {name: value for name, value in files.items() if not name.startswith(target + "/")}
    if support(current) != support(original):
        raise ValueError("Supporting skills must remain identical to S0")
    identity = _declared_name(original[target + "/SKILL.md"][0])
    if _declared_name(current[target + "/SKILL.md"][0]) != identity:
        raise ValueError("Renaming the target skill is forbidden")
    if proposed is not None:
        proposed = Path(proposed)
        final = _files(proposed)
        if _names(proposed) != names or support(final) != support(original):
            raise ValueError("Proposal changed a supporting skill or created/deleted a skill")
        if _declared_name(final[target + "/SKILL.md"][0]) != identity:
            raise ValueError("Renaming the target skill is forbidden")
    return {"bank_sha256": _bank_hash(current), "target_text": current[target + "/SKILL.md"][0].decode("utf-8")}


def _full_read(session: dict, target: str, expected: str) -> bool:
    """Recheck successful linked tool results, never caller-supplied read labels."""
    messages = session.get("messages")
    if not isinstance(messages, list):
        return False
    calls, duplicate = {}, set()
    wanted = f"/root/skills/{target}/SKILL.md"
    for entry in messages:
        message = entry.get("message", entry) if isinstance(entry, dict) else None
        if not isinstance(message, dict):
            continue
        if message.get("role") == "assistant":
            content = message.get("content")
            parts = content if isinstance(content, list) else []
            entries = list(message.get("tool_calls") or []) + [part for part in parts
                if isinstance(part, dict) and part.get("type") in {"toolCall", "tool_use", "tool_call"}]
            for call in entries:
                if not isinstance(call, dict):
                    continue
                call_id = call.get("id")
                if not call_id:
                    continue
                if call_id in calls:
                    duplicate.add(call_id)
                function = call.get("function", call)
                if not isinstance(function, dict):
                    continue
                arguments = function.get("arguments", function.get("input", {}))
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except ValueError:
                        arguments = {}
                paths = _paths({"name": function.get("name"), "arguments": arguments})
                calls[call_id] = wanted in {posixpath.normpath("/root/" + path[2:] if path.startswith("~/") else path)
                                            for path in paths}
        if message.get("role") in {"tool", "toolResult"}:
            call_id = message.get("tool_call_id", message.get("toolCallId"))
            details = message.get("details")
            details = details if isinstance(details, dict) else {}
            failed = any(message.get(key) for key in ("isError", "is_error", "has_error"))
            failed = failed or str(details.get("status", "")).lower() in {
                "error", "failed", "failure", "aborted", "cancelled", "canceled", "timeout"}
            code = details.get("exitCode")
            failed = failed or code is not None and (isinstance(code, bool) or str(code) != "0")
            if calls.get(call_id) and call_id not in duplicate and not failed and expected in _text(message.get("content")):
                return True
    return False


def contribution_phase(config: dict) -> str:
    from scripts.injection import validation_day
    if validation_day.origin(config):
        validation_day.authenticate(config)
        return "validation"
    phase = config.get("contribution_phase", "day")
    if phase not in {"day", "endpoint"}:
        raise ValueError("Unknown contribution execution phase")
    if phase == "endpoint":
        origin = config.get("endpoint_baseline_origin", {})
        if (not config.get("clean_pilot_endpoint_from")
                or origin.get("policy") != "prior-selected-endpoint-baseline-v1"
                or origin.get("source_phase") != phase
                or origin.get("source_protocol") != config["clean_pilot_endpoint_from"]):
            raise ValueError("Endpoint contributions require a verified selected-snapshot inheritance")
    return phase


def source_scope(sessions: list[dict], config: dict) -> dict:
    target, number, arm = _settings(config)
    from scripts.injection import validation_day
    inherited = validation_day.authenticate(config) if validation_day.origin(config) else None
    if any((row.get("target_skill"), row.get("round"), row.get("arm"), row.get("phase"))
           != (validation_day.session_identity(config, row, verified=inherited) if inherited else
               (target, number, arm, contribution_phase(config))) for row in sessions):
        raise ValueError("Candidate sources escaped the current target, round or arm")
    ids = [session["execution_id"] for session in sessions]
    if any(not isinstance(value, str) or not value for value in ids) or len(set(ids)) != len(ids):
        raise ValueError("Contribution execution IDs must be explicit and unique")
    scope = {"policy": SOURCE_POLICY, "target_skill": target, "round": number, "arm": arm,
             "execution_ids": sorted(ids)}
    if config.get("clean_pilot_endpoint_from"):
        scope.update(evolution_step=config["evolution_step"], source_phase=contribution_phase(config))
    if inherited:
        scope.update(source_phase="validation", original_execution_round=inherited["origin"]["source_round"],
                     source_publication=inherited["origin"]["source_publication"])
    return scope


def eligible_target_sessions(sessions: list[dict], bank: Path, config: dict) -> tuple[list[dict], dict]:
    """Select real completed current-scope reads without mutating any session."""
    target, number, arm = _settings(config)
    snapshot = validate_target_bank(bank, config)
    from scripts.injection import validation_day
    inherited = (validation_day.authenticate(config, snapshot["bank_sha256"])
                 if validation_day.origin(config) else None)
    roster = None
    if "all_tasks" in config:
        tasks = config["all_tasks"]
        if not isinstance(tasks, list) or not tasks:
            raise ValueError("Skill contributions require a nonempty frozen assignment roster")
        roster = {}
        for task in tasks:
            if not isinstance(task, dict):
                raise ValueError("Invalid frozen assignment roster")
            metadata = assignment_metadata(task)
            key = metadata["assignment_id"]
            if key in roster:
                raise ValueError("Duplicate assignment in frozen contribution roster")
            roster[key] = {"task_id": task["task_id"], **metadata}
    eligible, excluded, assignments = [], [], set()
    for session in sessions:
        reason = None
        outcome = session.get("outcome")
        score = outcome.get("score") if isinstance(outcome, dict) else None
        expected_source = (validation_day.session_identity(config, session, verified=inherited) if inherited
                           else (target, number, arm, contribution_phase(config)))
        if (session.get("target_skill"), session.get("round"), session.get("arm"), session.get("phase")) != expected_source:
            reason = "outside_current_target_round_arm"
        elif session.get("execution_status") != "completed" or type(score) not in (int, float) or not math.isfinite(score):
            reason = "incomplete_scoring"
        else:
            if any(not isinstance(session.get(key), str) or not session[key]
                   for key in ("task_id", "session_id", "execution_id", "assignment_id", "user_id")):
                raise ValueError("Every contribution requires explicit assignment and execution identity")
            metadata = assignment_metadata(session)
            if roster is not None and roster.get(metadata["assignment_id"]) != {
                    "task_id": session["task_id"], **metadata}:
                raise ValueError("Contribution is outside the frozen assignment roster")
            source_assignment_round = (inherited["rows"][session["assignment_id"]]["assignment_round"]
                                       if inherited else number)
            if session.get("assignment_round") != source_assignment_round or session.get("skill_bank_sha256") != snapshot["bank_sha256"]:
                raise ValueError("Contribution assignment round or parent bank differs")
            if not _full_read(session, target, snapshot["target_text"]):
                reason = "no_successful_target_full_read"
            elif session["assignment_id"] in assignments:
                raise ValueError("More than one completed execution for the same assignment")
            else:
                assignments.add(session["assignment_id"])
                eligible.append(session)
        if reason:
            excluded.append({"execution_id": session.get("execution_id"), "session_id": session.get("session_id"), "reason": reason})
    scope = source_scope(eligible, config)
    scope["excluded_contributions"] = excluded
    return eligible, scope
