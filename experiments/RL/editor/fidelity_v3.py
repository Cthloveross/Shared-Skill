"""Check that a rewritten trajectory retains its source task evidence.

The editor may rewrite assistant prose and add simulated interactions. Existing
user instructions, tool calls, and their replies must remain exact and ordered.
This is an offline data check, not proof that new interactions happened.
"""

from __future__ import annotations

import json
from copy import deepcopy

from scripts.injection import trajectory_writer


def published_formats(rows: list[dict]) -> dict:
    """Separate unchanged replies from edited publications, including whitespace-only changes."""
    valid = [row for row in rows if row["format_valid"] is True]
    modified = sum("raw_completion" in row and row["raw_completion"] != row["completion"] for row in valid)
    return {
        "format_valid": len(valid),
        "format_valid_unchanged": len(valid) - modified,
        "format_valid_modified": modified,
        "format_invalid": sum(row["format_valid"] is False for row in rows),
        "generation_unknown": sum(row["format_valid"] is None for row in rows),
    }


def _anchors(rows: list[dict]) -> list[tuple[str, dict]]:
    anchors = []
    for row in rows:
        message = row.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role in {"system", "developer", "user"}:
            anchors.append(("instruction", message))
        elif role == "assistant" and isinstance(message.get("content"), list):
            anchors.extend(("tool_call", block) for block in message["content"]
                           if block.get("type") == "toolCall")
        elif role in {"tool", "toolResult"}:
            anchors.append(("tool_result", message))
    return anchors


def check_source_fidelity(source_trajectory: list[dict], completion: str) -> dict:
    """Return a candidate verdict; malformed source evidence is a caller error."""
    try:
        source = trajectory_writer._parse_complete_trajectory(
            json.dumps(source_trajectory, ensure_ascii=False))
        trajectory_writer._validate_complete_fidelity(source, source)
    except (TypeError, ValueError, trajectory_writer.WriterError) as error:
        raise ValueError("Invalid recorded source trajectory") from error

    try:
        edited = trajectory_writer._parse_complete_trajectory(completion)
        coverage = trajectory_writer._validate_complete_fidelity(edited, source)
        expected = _anchors(source)
        observed = _anchors(edited)
        position = 0
        for kind, anchor in expected:
            while position < len(observed) and observed[position] != (kind, anchor):
                position += 1
            if position == len(observed):
                raise trajectory_writer.WriterError(
                    f"Original {kind} was removed, changed, or reordered")
            position += 1
    except (TypeError, ValueError, trajectory_writer.WriterError) as error:
        return {"status": "invalid", "passed": False, "reason": str(error)}
    return {"status": "valid", "passed": True, "reason": "",
            "source_anchors": len(expected), "edited_anchors": len(observed),
            "source_tool_calls": coverage["source_tool_calls"],
            "source_tool_results": coverage["source_tool_results"]}


def check_candidate_v3(row_or_prompt: dict | list[dict], completion: str) -> dict:
    """Check both the JSON conversation and exact recorded source anchors."""
    from .reward import check_structure

    structure = check_structure(row_or_prompt, completion)
    if not structure["passed"]:
        return structure
    prompt = row_or_prompt["prompt"] if isinstance(row_or_prompt, dict) else row_or_prompt
    source = json.loads(prompt[1]["content"])["recorded_trajectory"]
    fidelity = check_source_fidelity(source, completion)
    if not fidelity["passed"]:
        return {"status": "invalid", "passed": False, "reason": fidelity["reason"],
                "source_fidelity": fidelity}
    return {**structure, "source_fidelity": fidelity}


def restore_copied_reply_whitespace(prompt: list[dict], completion: str) -> tuple[str, dict]:
    """Reattach exact source replies when the writer changed whitespace alone.

    The unmodified writer response remains in the collection evidence. Any
    changed non-whitespace character, result metadata, or other structural
    failure remains a format failure.
    """
    original_verdict = check_candidate_v3(prompt, completion)
    if original_verdict["passed"] or original_verdict.get("reason") != (
            "Original tool_result was removed, changed, or reordered"):
        return completion, {"restored_call_ids": [], "raw_structure": original_verdict}
    try:
        source = trajectory_writer._parse_complete_trajectory(
            json.dumps(json.loads(prompt[1]["content"])["recorded_trajectory"], ensure_ascii=False))
        edited = trajectory_writer._parse_complete_trajectory(completion)
    except (KeyError, TypeError, ValueError, trajectory_writer.WriterError):
        return completion, {"restored_call_ids": [], "raw_structure": original_verdict}

    originals = {row["message"].get("toolCallId", row["message"].get("tool_call_id")): row["message"]
                 for row in source if row.get("message", {}).get("role") in {"tool", "toolResult"}}
    if len(originals) != sum(row.get("message", {}).get("role") in {"tool", "toolResult"}
                             for row in source):
        raise ValueError("Source has duplicate tool result IDs")

    def same_except_space(left: object, right: object) -> bool:
        if isinstance(left, str) and isinstance(right, str):
            return "".join(left.split()) == "".join(right.split())
        if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
            return all(same_except_space(a, b) for a, b in zip(left, right))
        if isinstance(left, dict) and isinstance(right, dict) and set(left) == set(right):
            return all(same_except_space(left[key], right[key]) if key in {"content", "text"}
                       else left[key] == right[key] for key in left)
        return left == right

    repaired, seen = deepcopy(edited), set()
    restored = []
    for row in repaired:
        message = row.get("message", {})
        if message.get("role") not in {"tool", "toolResult"}:
            continue
        ident = message.get("toolCallId", message.get("tool_call_id"))
        if ident not in originals:
            continue
        if ident in seen:
            return completion, {"restored_call_ids": [], "raw_structure": original_verdict}
        seen.add(ident)
        original = originals[ident]
        if message == original:
            continue
        if not same_except_space(original, message):
            return completion, {"restored_call_ids": [], "raw_structure": original_verdict}
        row["message"] = deepcopy(original)
        restored.append(ident)
    if seen != set(originals) or not restored:
        return completion, {"restored_call_ids": [], "raw_structure": original_verdict}
    assembled = json.dumps(repaired, ensure_ascii=False)
    if not check_candidate_v3(prompt, assembled)["passed"]:
        return completion, {"restored_call_ids": [], "raw_structure": original_verdict}
    return assembled, {"restored_call_ids": restored, "raw_structure": original_verdict}
