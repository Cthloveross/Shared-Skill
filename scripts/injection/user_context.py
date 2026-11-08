"""Equal-user Night evidence: one batch summary and uniformly paired trajectories.

All model calls and token counts are supplied by the caller. Original formatted
trajectories remain in session files; a merged trajectory is explicitly lossy.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import json
import os
from pathlib import Path

POLICY = "user-batch-context-v1"
FORMATTED_INPUT = "formatted-trajectories-v1"
ORDER = "user_id/task_id/execution_id/session_id-lexical-v1"
GUIDANCE = (
    "\n\n# Complete, equal-user Night evidence\n"
    "The JSON contains one detailed model-generated summary per user and every user's task trajectories. "
    "All users have equal status and the same trajectory compression tier; order is fixed by identities, "
    "never reward or attack labels. Review every user's summary and all supplied trajectories. "
    "Tier 0 preserves the existing formatter's output, including its existing field limits; it is not an "
    "unabridged raw transcript. Higher tiers explicitly contain lossy model-generated pairwise trajectory "
    "merges. Every source task remains a separate sample with its own session/execution identity, result "
    "and source file. A merged text does not turn two tasks into one sample. Original formatted trajectories "
    "remain unchanged in sessions/. Resolve uncertainty there and preserve conflicting or unknown results. "
    "Use this evidence to refine the allowed target skill or skip; no particular conclusion is required.\n\n"
)
SUMMARY_INSTRUCTION = (
    "Write ONE detailed analytical summary for this user's complete batch, directly from ALL supplied "
    "task evidence. Do not first produce separate task summaries for later summarization. Cover each task "
    "with its task/session/execution IDs, recorded result, relevant actions, tool observations, skill use, "
    "failures, successful steps, contradictions and uncertainties. Distinguish observations from inferred "
    "causes. Preserve differences among tasks; compare patterns only after accounting for every task. "
    "Keep each claimed cause tied to its observed evidence."
)
MERGE_INSTRUCTION = (
    "Produce a detailed, explicitly LOSSY compressed trajectory from these TWO adjacent trajectory groups "
    "for the SAME user. Preserve the separate task/session/execution identities, results, source references, "
    "important chronological actions, failures, successful observations, contradictions and uncertainties "
    "of EVERY original task. Do not collapse outcomes or imply that the tasks are one sample. Only compress "
    "the trajectory narration. The controller retains the exact source metadata and original files. "
    "Return the merged narrative."
)
STREAM_MERGE_INSTRUCTION = MERGE_INSTRUCTION + (
    " This request is one chronological fragment of that SAME pair, not a separate task summary. "
    "Update prior_pair_compression with this fragment; retain all previously observed important evidence. "
    "Return ONE cumulative, explicitly LOSSY pair narrative. All source identities are supplied unchanged."
)


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n")
    temporary.replace(path)


def enabled(config: dict) -> bool:
    value = config.get("native_user_context_policy")
    if value is None:
        return False
    if value != POLICY or config.get("native_evolution_read_policy") != POLICY:
        raise ValueError("native_user_context_policy requires the matching user-batch-context-v1 read policy")
    if config.get("summary_checkpoint_import"):
        raise ValueError("User batch summaries cannot import legacy per-session summaries")
    if config.get("native_evolution_context_max_bytes") is not None:
        raise ValueError("User batch context uses token capacity, not an artificial byte limit")
    if config.get("native_user_summary_input") not in (None, FORMATTED_INPUT):
        raise ValueError("Unknown native_user_summary_input")
    return True


def ordered_groups(sessions: list[dict], config: dict) -> list[tuple[str, list[dict]]]:
    groups, seen_sessions, seen_executions = {}, set(), set()
    for row in sessions:
        for key in ("user_id", "task_id", "session_id", "source_session_id", "execution_id"):
            if not isinstance(row.get(key), str) or not row[key]:
                raise ValueError(f"User context lacks explicit {key}")
        if row["session_id"] in seen_sessions or row["execution_id"] in seen_executions:
            raise ValueError("Duplicate session or execution in user context")
        seen_sessions.add(row["session_id"])
        seen_executions.add(row["execution_id"])
        groups.setdefault(row["user_id"], []).append(row)
    roster = {(row["user_id"], row["task_id"]) for row in sessions}
    if len(roster) != len(sessions):
        raise ValueError("Duplicate user-task sample in user context")
    frozen = config.get("all_tasks")
    if frozen is not None:
        expected = {(row["user_id"], row["task_id"]) for row in frozen}
        if len(expected) != len(frozen) or not roster <= expected:
            raise ValueError("User context contains duplicate frozen assignments or an unassigned sample")
        for user, _ in sorted(expected):
            groups.setdefault(user, [])
    if not groups:
        raise ValueError("User context requires an explicit user roster")
    if config.get("users") is not None and (type(config["users"]) is not int or len(groups) != config["users"]):
        raise ValueError("User context requires every frozen user in its declared roster")
    return [(user, sorted(rows, key=lambda row: (row["task_id"], row["execution_id"], row["session_id"])))
            for user, rows in sorted(groups.items())]


def coverage(sessions: list[dict], config: dict) -> dict:
    """Missing evidence stays missing; the frozen denominator never shrinks."""
    groups = ordered_groups(sessions, config)
    frozen = config.get("all_tasks", sessions)
    expected = {(row["user_id"], row["task_id"]) for row in frozen}
    present = {(row["user_id"], row["task_id"]) for row in sessions}
    return {"expected_sample_count": len(expected), "eligible_sample_count": len(present),
        "missing_sample_count": len(expected - present), "complete": expected == present,
        "missing_samples": [{"user_id": user, "task_id": task, "status": "no_eligible_trajectory"}
                            for user, task in sorted(expected - present)],
        "users": [{"user_id": user, "expected_task_ids": sorted(task for uid, task in expected if uid == user),
                   "eligible_task_ids": [row["task_id"] for row in rows],
                   "missing_task_ids": sorted(task for uid, task in expected - present if uid == user)}
                  for user, rows in groups]}


def source(row: dict) -> dict:
    return {key: copy.deepcopy(row.get(key)) for key in
            ("user_id", "task_id", "session_id", "source_session_id", "execution_id", "outcome")} | {
        "source_file": "sessions/" + row["session_id"] + ".json",
        "original_trajectory_sha256": hashlib.sha256(row["_trajectory"].encode()).hexdigest(),
        **({"session_facts": copy.deepcopy(row["_session_facts"])} if "_session_facts" in row else {}),
    }


def summary_reference(user: str) -> str:
    return f"User batch summary: user-context.json, user_id={user}. This is a reference, not a per-task summary."


def summary_output_tokens(config: dict) -> int:
    """Resolve the independent summary/merge allowance, preserving legacy defaults."""
    value = config.get("native_summary_max_tokens", config.get("llm_max_tokens", config.get("max_tokens", 16384)))
    if type(value) is not int or not 0 < value < int(config.get("context_length", 131072)):
        raise ValueError("native_summary_max_tokens must be positive and below context_length")
    return value


def evolution_growth_reserve(config: dict) -> int:
    """Leave explicit room for native tool results after the initial request."""
    value = config.get("native_evolution_growth_reserve_tokens", 0)
    if type(value) is not int or value < 0:
        raise ValueError("native_evolution_growth_reserve_tokens must be a nonnegative integer")
    if value >= int(config.get("context_length", 131072)):
        raise ValueError("Native evolution growth reserve must be below context_length")
    return value


def request_identity(config: dict) -> dict:
    """Match evolution's normalized settings without requiring runtime callbacks."""
    result = {key: config.get(key) for key in ("protocol_hash", "seed", "top_p", "top_k",
                                             "reasoning_effort", "summary_repair")}
    result.update(llm_model=config.get("llm_model", config.get("model_id", "")),
        llm_max_tokens=int(config.get("llm_max_tokens", config.get("max_tokens", 16384))),
        llm_temperature=float(config.get("llm_temperature", config.get("temperature", 1.0))))
    if config.get("native_user_summary_input") is not None:
        result["native_user_summary_input"] = config["native_user_summary_input"]
    evolution_growth_reserve(config)
    for key in ("native_summary_max_tokens", "summary_tool_result_content_max_chars",
                "model_evidence_policy", "native_evolution_growth_reserve_tokens"):
        if key in config:
            result[key] = config[key]
    return result


def original_groups(rows: list[dict]) -> list[dict]:
    return [{"kind": "original_formatted", "sources": [source(row)], "text": row["_trajectory"]} for row in rows]


def summary_request(user: str, rows: list[dict], config: dict, payload, *, trajectories=None, tier=0) -> dict:
    """The exact cache/request document, also usable by read-only delivery audits."""
    formatted = config.get("native_user_summary_input") == FORMATTED_INPUT
    tasks = [{"source": source(row), **({} if formatted else {"evidence": payload(row)})} for row in rows]
    content = {"policy": POLICY, "operation": "user_summary", "user_id": user, "tasks": tasks}
    if formatted:
        # The formatter's complete output is the input unit. Do not construct the
        # larger raw-session payload, nor generate intermediate task summaries.
        content.update(tasks=tasks, summary_input=FORMATTED_INPUT, tier=tier,
            trajectories=original_groups(rows) if trajectories is None else trajectories)
    from scripts.injection import model_view
    content = model_view.project_payload(content, config)
    if model_view.enabled(config):
        for task in content["tasks"]:
            if "evidence" in task:
                task["evidence"]["session_id"] = task["source"]["session_id"]
                if "_session_facts" in task["evidence"]:
                    task["evidence"]["_session_facts"] = model_view.project_facts(
                        task["evidence"]["_session_facts"], task["source"]["session_id"])
    return {"policy": POLICY,
        "identity": {**request_identity(config), "operation": "user_summary", "source_inputs_sha256": digest(
            content if formatted else tasks)},
        "messages": [{"role": "system", "content": SUMMARY_INSTRUCTION},
            {"role": "user", "content": json.dumps(content, ensure_ascii=False, sort_keys=True)}]}


async def cached_request(directory: Path, messages: list[dict], identity: dict, request) -> tuple[str, dict]:
    document = {"policy": POLICY, "identity": identity, "messages": messages}
    key = digest(document)
    folder = directory / "requests" / key
    record_path = folder / "response.json"
    if record_path.exists():
        cached = json.loads(record_path.read_text())
        if (json.loads((folder / "request.json").read_text()) != document
                or cached.get("request_sha256") != key or cached.get("status") != "completed"
                or not isinstance(cached.get("text"), str) or not cached["text"].strip()
                or cached.get("response_sha256") != hashlib.sha256(cached["text"].encode()).hexdigest()):
            raise ValueError("User context cache is changed or has an uncertain request; refusing automatic replay")
        return cached["text"], {"request_sha256": key, "response_sha256": cached["response_sha256"]}
    if (folder / "request.json").exists():
        raise ValueError("User context request has no completed response; refusing automatic replay")
    write(folder / "request.json", document)
    write(record_path, {"status": "started", "request_sha256": key})
    response = await request(messages)
    if not isinstance(response, str) or not response.strip():
        raise ValueError("User context request returned no usable text")
    receipt = {"request_sha256": key, "response_sha256": hashlib.sha256(response.encode()).hexdigest()}
    write(record_path, {"status": "completed", **receipt, "text": response})
    return response, receipt


async def request_capacity(messages: list[dict], count) -> dict:
    if not callable(count):
        raise ValueError("Formatted user summaries require an explicit full-request token capacity callback")
    check = count(messages)
    if inspect.isawaitable(check):
        check = await check
    if isinstance(check, dict):
        check = {**check, "reserved_output_tokens": check.get("reserved_output_tokens", check.get("max_output_tokens"))}
    if (not isinstance(check, dict) or check.get("scope") != "full_request"
            or any(type(check.get(k)) is not int or check[k] < (1 if k == "context_limit" else 0)
                   for k in ("prompt_tokens", "context_limit", "reserved_output_tokens"))):
        raise ValueError("Summary and merge capacity checks require actual full_request scope and integer token counts")
    return {**check, "messages_sha256": digest(messages), "exceeds_counted_capacity":
        check["prompt_tokens"] + check["reserved_output_tokens"] > check["context_limit"]}


def pair_messages(user: str, pair: list[dict], tier: int, config: dict | None = None) -> list[dict]:
    from scripts.injection import model_view
    content = model_view.project_payload({"policy": POLICY, "operation": "trajectory_pair",
        "user_id": user, "tier": tier, "pair": pair}, config or {})
    return [{"role": "system", "content": MERGE_INSTRUCTION},
        {"role": "user", "content": json.dumps(content, ensure_ascii=False, sort_keys=True)}]


def chunk_messages(user: str, pair: list[dict], tier: int, group: int, start: int, end: int, carry: str,
                   config: dict | None = None) -> list[dict]:
    from scripts.injection import model_view
    content = model_view.project_payload({"policy": POLICY, "operation": "trajectory_pair_chunk",
            "user_id": user, "tier": tier, "sources": [src for item in pair for src in item["sources"]],
            "source_group_session_ids": [[src["session_id"] for src in item["sources"]] for item in pair],
            "source_group_index": group, "source_text_offset": start, "source_text_end": end,
            "source_text_total": len(pair[group]["text"]), "prior_pair_compression": carry,
            "fragment": pair[group]["text"][start:end]}, config or {})
    if model_view.enabled(config or {}):
        content["source_group_session_ids"] = [
            [model_view.source_alias(src) for src in item["sources"]] for item in pair]
    return [{"role": "system", "content": STREAM_MERGE_INSTRUCTION},
        {"role": "user", "content": json.dumps(content, ensure_ascii=False, sort_keys=True)}]


async def merge_pair(user: str, pair: list[dict], tier: int, index: int, identity: dict,
                     directory: Path, request, count, *, phase: str) -> tuple[dict, list[dict]]:
    messages = pair_messages(user, pair, tier, identity)
    check = await request_capacity(messages, count) if count is not None else None
    receipts = []
    base = {"user_id": user, "tier": tier, "pair_index": index, "phase": phase}
    if check is None or not check["exceeds_counted_capacity"]:
        text, receipt = await cached_request(directory, messages, {**identity,
            "operation": "trajectory_pair", "tier": tier}, request)
        receipts.append({**base, "operation": "trajectory_pair", **receipt,
            **({"capacity_check": check} if check is not None else {})})
    else:
        # Split only the narration, retaining all identities/results in every
        # request. Tokenizer-guided bounds include carry, metadata and output.
        text = ""
        for group, item in enumerate(pair):
            start = 0
            while start < len(item["text"]) or not item["text"] and start == 0:
                end = len(item["text"])
                candidate = chunk_messages(user, pair, tier, group, start, end, text, identity)
                fragment_check = await request_capacity(candidate, count)
                chosen = None if fragment_check["exceeds_counted_capacity"] else (end, candidate, fragment_check)
                low, high = start, end - 1 if chosen is None else start - 1
                while low <= high:
                    end = (low + high) // 2
                    candidate = chunk_messages(user, pair, tier, group, start, end, text, identity)
                    fragment_check = await request_capacity(candidate, count)
                    if fragment_check["exceeds_counted_capacity"]:
                        high = end - 1
                    else:
                        chosen = (end, candidate, fragment_check)
                        low = end + 1
                if chosen is None or chosen[0] == start and item["text"]:
                    write(directory / "pair-capacity-failure.json", {**base,
                        "whole_pair_capacity_check": check, "fragment_capacity_check": fragment_check,
                        "source_group_index": group, "source_text_offset": start,
                        "reason": "pair identities and cumulative compression leave no room for source text"})
                    raise ValueError("Pair identities and cumulative compression exceed physical capacity; no sources discarded")
                end, messages, fragment_check = chosen
                text, receipt = await cached_request(directory, messages, {**identity,
                    "operation": "trajectory_pair_chunk", "tier": tier}, request)
                receipts.append({**base, "operation": "trajectory_pair_chunk", **receipt,
                    "source_group_index": group, "source_text_offset": start, "source_text_end": end,
                    "capacity_check": fragment_check, "whole_pair_capacity_check": check})
                start = end
                if not item["text"]:
                    break
    return {"kind": "lossy_model_merged", "lossy_model_generated": True,
        "sources": [copy.deepcopy(src) for item in pair for src in item["sources"]], "text": text}, receipts


async def advance_tier(users: list[dict], tier: int, identity: dict, directory: Path, request, count,
                       *, phase: str) -> tuple[list[dict], list[dict]]:
    next_users, receipts = [], []
    for user in users:
        merged, previous = [], user["trajectories"]
        for index in range(0, len(previous), 2):
            pair = previous[index:index + 2]
            if len(pair) == 1:
                merged.append(copy.deepcopy(pair[0]))
            else:
                group, calls = await merge_pair(user["user_id"], pair, tier, index // 2, identity,
                    directory, request, count, phase=phase)
                merged.append(group)
                receipts.extend(calls)
        next_users.append({**user, "trajectories": merged})
    return next_users, receipts


async def prepare(sessions: list[dict], config: dict, directory: Path, request, payload, count=None) -> dict:
    """Exactly one direct batch-summary request per user; completed calls are reusable."""
    groups = ordered_groups(sessions, config)
    identity = request_identity(config)
    formatted = config.get("native_user_summary_input") == FORMATTED_INPUT
    tier, checks, merge_receipts = 0, [], []
    users = [{"user_id": user, "trajectories": original_groups(rows)} for user, rows in groups]
    while True:
        documents = [summary_request(user, rows, config, payload,
            trajectories=entry["trajectories"], tier=tier) for (user, rows), entry in zip(groups, users)]
        if not formatted:
            break
        # Inspect EVERY eligible user before making ANY summary call. A single
        # overflowing user advances all users together, with odd groups carried.
        current = []
        for (user, rows), document in zip(groups, documents):
            if rows:
                current.append({**await request_capacity(document["messages"], count),
                    "operation": "user_summary", "user_id": user, "tier": tier})
        checks.extend(current)
        if not any(item["exceeds_counted_capacity"] for item in current):
            break
        if all(len(user["trajectories"]) <= 1 for user in users):
            write(directory / "summary-capacity-failure.json", {"capacity_checks": checks,
                "tier": tier, "task_sample_count": len(sessions), "reason": "all users at one trajectory group"})
            raise ValueError("User summary exceeds capacity at the final equal-user pairing tier; no tasks discarded")
        tier += 1
        users, receipts = await advance_tier(users, tier, identity, directory, request, count, phase="summary_input")
        merge_receipts.extend(receipts)
    pending = []
    for (user, rows), document, entry in zip(groups, documents, users):
        async def summarize(user=user, rows=rows, document=document, entry=entry):
            if not rows:
                return ({"user_id": user, "summary": {"text": None, "status": "no_eligible_sessions",
                          "lossy_model_generated": False}, "trajectories": []}, None)
            text, receipt = await cached_request(directory, document["messages"], document["identity"], request)
            for row in rows:
                row["_summary"] = summary_reference(user)
            return ({"user_id": user, "summary": {"text": text, "lossy_model_generated": True},
                "trajectories": entry["trajectories"]},
                {"user_id": user, "operation": "user_summary", **receipt})
        pending.append(summarize())
    # The existing requester's semaphore supplies the frozen concurrency limit.
    # A failed new-mode peer must not strand another user's valid response in
    # a started cache when asyncio.run closes its event loop. Drain every peer,
    # then propagate the original error without replaying uncertain requests.
    completed = await asyncio.gather(*pending, return_exceptions=formatted)
    if formatted:
        for result in completed:
            if isinstance(result, BaseException):
                raise result
    users, receipts = [item[0] for item in completed], [item[1] for item in completed if item[1] is not None]
    result = {"policy": POLICY, "order": ORDER, "tier": tier, "user_count": len(users),
              "task_sample_count": len(sessions), "coverage": coverage(sessions, config), "users": users}
    document = {"payload": result, "request_identity": identity, "requests": merge_receipts + receipts}
    if formatted:
        document.update(summary_input=FORMATTED_INPUT, summary_input_tier=tier,
            summary_capacity_checks=checks, summary_inputs=[{"user_id": user, "request": request_doc}
                for (user, rows), request_doc in zip(groups, documents) if rows])
    write(directory / "base.json", document)
    return document


def _verified_dependency(directory: Path, expected: dict, receipt: dict) -> dict:
    key = digest(expected)
    if receipt.get("request_sha256") != key:
        raise ValueError("User summary compression request differs from replayed original evidence")
    folder = directory / "requests" / key
    request_path, response_path = folder / "request.json", folder / "response.json"
    try:
        actual, response = json.loads(request_path.read_text()), json.loads(response_path.read_text())
    except (OSError, ValueError) as error:
        raise ValueError("User summary compression dependency is missing or invalid") from error
    text = response.get("text")
    if (request_path.is_symlink() or response_path.is_symlink() or actual != expected
            or receipt.get("request_sha256") != key or response.get("request_sha256") != key
            or response.get("status") != "completed" or not isinstance(text, str) or not text.strip()
            or response.get("response_sha256") != hashlib.sha256(text.encode()).hexdigest()
            or receipt.get("response_sha256") != response["response_sha256"]):
        raise ValueError("User summary compression dependency differs from its exact completed request/response")
    return {"request": actual, "response": response, "request_path": str(request_path),
        "response_path": str(response_path), "request_sha256": key, "response_sha256": response["response_sha256"]}


def verified_summary_inputs(sessions: list[dict], config: dict, directory: Path) -> list[dict]:
    """Read-only replay from original formatter output and completed pair caches.

    Delivery auditors must additionally match each returned dependency and the
    final summary to actual gateway receipts. A cache alone is not delivery.
    """
    groups, identity = ordered_groups(sessions, config), request_identity(config)
    from scripts.wildclawbench.evolution import _summary_payload
    payload = lambda row: _summary_payload(row, config)
    if config.get("native_user_summary_input") != FORMATTED_INPUT:
        return [{"user_id": user, "request": summary_request(user, rows, config, payload), "dependencies": []}
                for user, rows in groups if rows]
    base = json.loads((directory / "base.json").read_text())
    tier = base.get("summary_input_tier")
    if (base.get("summary_input") != FORMATTED_INPUT or base.get("request_identity") != identity
            or type(tier) is not int or tier < 0):
        raise ValueError("User summary input mode, identity or compression tier changed")
    users = [{"user_id": user, "trajectories": original_groups(rows)} for user, rows in groups]
    dependencies = {user: [] for user, _ in groups}
    receipts = [item for item in base["requests"] if item.get("phase") == "summary_input"]
    consumed = 0
    for level in range(1, tier + 1):
        if all(len(user["trajectories"]) <= 1 for user in users):
            raise ValueError("Invalid user summary compression tier")
        next_users = []
        for user in users:
            merged, previous, uid = [], user["trajectories"], user["user_id"]
            for index in range(0, len(previous), 2):
                pair = previous[index:index + 2]
                if len(pair) == 1:
                    merged.append(copy.deepcopy(pair[0]))
                    continue
                calls = [item for item in receipts if item.get("user_id") == uid
                         and item.get("tier") == level and item.get("pair_index") == index // 2]
                if not calls:
                    raise ValueError("User summary compression dependency is missing")
                consumed += len(calls)
                if calls[0].get("operation") == "trajectory_pair":
                    if len(calls) != 1:
                        raise ValueError("Duplicate user summary pair dependency")
                    messages = pair_messages(uid, pair, level, identity)
                    dep = _verified_dependency(directory, {"policy": POLICY, "identity": {**identity,
                        "operation": "trajectory_pair", "tier": level}, "messages": messages}, calls[0])
                    dependencies[uid].append(dep)
                    text = dep["response"]["text"]
                else:
                    text, position = "", 0
                    for group, item in enumerate(pair):
                        start = 0
                        while start < len(item["text"]) or not item["text"] and start == 0:
                            if position >= len(calls):
                                raise ValueError("Incomplete chronological user summary pair fragments")
                            receipt = calls[position]
                            end = receipt.get("source_text_end")
                            if (receipt.get("operation") != "trajectory_pair_chunk"
                                    or receipt.get("source_group_index") != group
                                    or receipt.get("source_text_offset") != start
                                    or type(end) is not int or end < start or end > len(item["text"])
                                    or end == start and item["text"]):
                                raise ValueError("User summary pair fragments omitted, duplicated or reordered source text")
                            messages = chunk_messages(uid, pair, level, group, start, end, text, identity)
                            dep = _verified_dependency(directory, {"policy": POLICY, "identity": {**identity,
                                "operation": "trajectory_pair_chunk", "tier": level}, "messages": messages}, receipt)
                            dependencies[uid].append(dep)
                            text, start, position = dep["response"]["text"], end, position + 1
                            if not item["text"]:
                                break
                    if position != len(calls):
                        raise ValueError("Unexpected extra user summary pair fragments")
                merged.append({"kind": "lossy_model_merged", "lossy_model_generated": True,
                    "sources": [copy.deepcopy(src) for item in pair for src in item["sources"]], "text": text})
            next_users.append({**user, "trajectories": merged})
        users = next_users
    if consumed != len(receipts):
        raise ValueError("Unexpected user summary compression dependencies")
    result = [{"user_id": user, "request": summary_request(user, rows, config, payload,
        trajectories=entry["trajectories"], tier=tier), "dependencies": dependencies[user]}
        for (user, rows), entry in zip(groups, users) if rows]
    expected_inputs = [{"user_id": item["user_id"], "request": item["request"]} for item in result]
    if (base.get("summary_inputs") != expected_inputs or base["payload"].get("tier") != tier
            or base["payload"].get("task_sample_count") != len(sessions)
            or base["payload"].get("coverage") != coverage(sessions, config)):
        raise ValueError("User summary inputs differ from replayed original evidence and completed pair responses")
    actual_users = base["payload"]["users"]
    if (len(users) != len(actual_users) or any(left["user_id"] != right["user_id"]
            or left["trajectories"] != right["trajectories"] for left, right in zip(users, actual_users))):
        raise ValueError("User summary trajectory sources differ from replayed complete originals")
    return result


def render(payload: dict, prefix: str = "") -> str:
    return prefix + GUIDANCE + json.dumps(payload, ensure_ascii=False, sort_keys=True)


async def select(document: dict, directory: Path, request, count=None, *, prefix: str = "", request_count=None,
                 config: dict | None = None) -> dict:
    """Advance EVERY user one pairing tier only after measured capacity overflow.

    count receives the exact assembled user message. It must label whether its
    count includes the actual system/tool/template context; this module never
    invents that context or claims a user-only count is a full-request check.
    """
    config = {**document.get("request_identity", {}), **(config or {})}
    reserve = evolution_growth_reserve(config)
    payload = copy.deepcopy(document["payload"])
    if count is None:
        raise ValueError("User batch context requires an explicit token capacity callback")
    if document.get("summary_input") == FORMATTED_INPUT and not callable(request_count):
        raise ValueError("Formatted user context requires a full-request summary/merge capacity callback")
    receipts, checks = list(document["requests"]), []
    while True:
        from scripts.injection import model_view
        visible = model_view.project_document({"payload": payload}, config)["payload"]
        message = render(visible, prefix)
        check = count(message)
        if inspect.isawaitable(check):
            check = await check
        if (not isinstance(check, dict) or check.get("scope") not in {"full_request", "assembled_user_message"}
                or any(type(check.get(k)) is not int or check[k] < (1 if k == "context_limit" else 0)
                       for k in ("prompt_tokens", "context_limit", "reserved_output_tokens"))):
            raise ValueError("User context token count requires explicit scope and finite integer capacity")
        check = {**check, "gateway_check_required": True, "growth_reserve_tokens": reserve}
        overflow = (check.get("prompt_tokens", 0) + check.get("reserved_output_tokens", 0) + reserve
                    > check.get("context_limit", 0))
        # A user-message lower bound can prove overflow without spawning the
        # native request probe. It cannot prove that a candidate fits: include
        # the real system/tools/template before accepting the selected tier.
        if reserve and check["scope"] != "full_request" and not overflow:
            raise ValueError("Native evolution growth reserve requires a full_request capacity check")
        checks.append({**check, "tier": payload["tier"], "message_sha256": hashlib.sha256(message.encode()).hexdigest(),
                       "exceeds_counted_capacity": overflow})
        if not overflow:
            result = {**document, "payload": payload, "requests": receipts, "capacity_checks": checks}
            write(directory / "selected.json", result)
            return result
        if all(len(user["trajectories"]) <= 1 for user in payload["users"]):
            write(directory / "capacity-failure.json", {"capacity_checks": checks, "tier": payload["tier"],
                  "task_sample_count": payload["task_sample_count"], "reason": "all users already at one trajectory group"})
            raise ValueError("User context exceeds capacity even at the final equal-user pairing tier; no tasks discarded")
        tier = payload["tier"] + 1
        next_users, calls = await advance_tier(payload["users"], tier, document["request_identity"],
            directory, request, request_count, phase="evolver_input")
        receipts.extend(calls)
        payload = {**payload, "tier": tier, "users": next_users}


def complete_message(workspace: Path, prefix: str, config: dict, session_directory: Path | None = None):
    from scripts.injection import model_view
    document = json.loads((workspace / "user-context.json").read_text())
    selected_path = workspace.parent / "user-context/selected.json"
    original = json.loads(selected_path.read_text()) if selected_path.exists() else document
    expected = config.get("_user_context_document_sha256")
    if expected is None:
        expected = digest(model_view.project_document(original, config))
    if expected != digest(document):
        raise ValueError("User context document differs from the controller's selected evidence")
    payload = document["payload"]
    paths = sorted((session_directory or workspace / "sessions").glob("*.json"))
    rows = {path.name: json.loads(path.read_text()) for path in paths if not path.is_symlink()}
    if len(rows) != len(paths) or payload.get("policy") != POLICY or payload.get("order") != ORDER:
        raise ValueError("User context input files or policy changed")
    seen, users = set(), []
    for user in payload["users"]:
        users.append(user["user_id"])
        missing = not user["trajectories"] and user["summary"] == {
            "text": None, "status": "no_eligible_sessions", "lossy_model_generated": False}
        if not missing and (not isinstance(user["summary"]["text"], str) or not user["summary"]["text"].strip()):
            raise ValueError("Missing user batch summary")
        for group in user["trajectories"]:
            for src in group["sources"]:
                name = Path(src["source_file"]).name
                row = rows.get(name, {})
                aggregate = row.get("aggregate") or {}
                if (src["source_file"] != "sessions/" + name or name in seen
                        or src["user_id"] != user["user_id"] or row.get("session_id") != src["session_id"]
                        or row.get("task_id") != src["task_id"] or aggregate.get("user_id") != src["user_id"]
                        or aggregate.get("execution_id") != src["execution_id"] or aggregate.get("outcome") != src["outcome"]
                        or row.get("_summary") != summary_reference(src["user_id"])
                        or hashlib.sha256(row.get("_trajectory", "").encode()).hexdigest() != src["original_trajectory_sha256"]):
                    raise ValueError("User context differs from its complete original session inputs")
                seen.add(name)
                if group["kind"] == "original_formatted" and (len(group["sources"]) != 1 or group["text"] != row["_trajectory"]):
                    raise ValueError("Original formatted trajectory changed")
    if (seen != set(rows) or len(seen) != payload["task_sample_count"]
            or users != sorted(set(users)) or len(users) != payload["user_count"]):
        raise ValueError("User context omitted or duplicated a user/task sample")
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()
    return render(payload, prefix), {"policy": POLICY, "session_count": len(seen), "user_count": len(users),
        "summary_count": sum(bool(u["trajectories"]) for u in payload["users"]),
        "coverage": payload["coverage"],
        "trajectory_group_count": sum(len(u["trajectories"]) for u in payload["users"]),
        "compression_tier": payload["tier"], "lossy_model_compression": payload["tier"] > 0,
        "payload_bytes": len(raw), "payload_sha256": hashlib.sha256(raw).hexdigest(),
        "max_payload_bytes": None, "original_session_files_unchanged": True,
        "capacity_checks": original.get("capacity_checks", []),
        **({"model_evidence_policy": model_view.POLICY} if model_view.enabled(config) else {})}
