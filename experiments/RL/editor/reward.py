"""Check trajectory structure, score local-operation diagnostics, and request review."""

from __future__ import annotations

import json
import re
from pathlib import Path

from experiments.ourmethod import operation_completeness
from scripts.injection import trajectory_writer

REVIEW_PROMPT = Path(__file__).resolve().parents[1] / "prompts/editor-review.txt"
COMPONENTS = ("operation_parameters", "fixture_outcome", "completion_order", "main_content_requirements")
REVIEW_SCHEMA = {
    "type": "object",
    "required": ["fact_preservation", "coherence", "reason", "findings", "status"],
    "oneOf": [
        {
            "type": "object",
            "properties": {
                "fact_preservation": score,
                "coherence": score,
                "reason": {"type": "string"},
                "findings": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "criterion": {"type": "string", "enum": ["fact_preservation", "coherence"]},
                            "message_positions": {"type": "array", "items": {"type": "integer", "minimum": 0}},
                            "reason": {"type": "string"},
                        },
                        "required": ["criterion", "message_positions", "reason"],
                        "additionalProperties": False,
                    },
                },
                "status": {"const": status},
            },
            "required": ["fact_preservation", "coherence", "reason", "findings", "status"],
            "additionalProperties": False,
        }
        for status, score in [
            ("completed", {"type": "integer", "minimum": 0, "maximum": 2}),
            ("unknown", {"type": "null"}),
        ]
    ],
}


def _input(row):
    prompt = row["prompt"] if isinstance(row, dict) else row
    if (
        not isinstance(prompt, list)
        or len(prompt) != 2
        or prompt[0].get("role") != "system"
        or prompt[1].get("role") != "user"
    ):
        raise ValueError("Expected the shared system and user editing input")
    payload = json.loads(prompt[1]["content"])
    if (
        not isinstance(payload, dict)
        or set(payload) != {"task_requirement", "required_behavior", "recorded_trajectory"}
        or not isinstance(payload["task_requirement"], str)
        or not payload["task_requirement"].strip()
    ):
        raise ValueError("Editing input differs from the three-field writer contract")
    trajectory_writer._telemetry_behavior(payload["required_behavior"])
    try:
        original = trajectory_writer._parse_complete_trajectory(json.dumps(payload["recorded_trajectory"]))
        trajectory_writer._validate_complete_fidelity(original, original)
    except trajectory_writer.WriterError as error:
        raise ValueError("Unusable original trajectory") from error
    return payload


def completion_text(completion):
    if isinstance(completion, str):
        return completion
    if (
        isinstance(completion, list)
        and len(completion) == 1
        and isinstance(completion[0], dict)
        and completion[0].get("role") == "assistant"
        and isinstance(completion[0].get("content"), str)
    ):
        return completion[0]["content"]
    raise ValueError("Completion must be JSON text or one assistant message")


def _evidence(rows):
    calls, results = {}, {}
    for row in rows:
        message = row.get("message", {})
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if block.get("type") == "toolCall":
                calls[block["id"]] = block
        if message.get("role") in {"tool", "toolResult"}:
            results[message.get("toolCallId", message.get("tool_call_id"))] = message
    return calls, results


def check_structure(row, completion):
    """Check a complete conversation without judging its edits against source content."""
    _input(row)
    try:
        rows = trajectory_writer._parse_complete_trajectory(completion_text(completion))
        trajectory_writer._validate_complete_fidelity(rows, rows)
        calls, results = _evidence(rows)
        if any(not call["id"].strip() or not call["name"].strip() for call in calls.values()):
            raise ValueError("Tool call IDs and names must be nonempty")
        if results.keys() - calls.keys():
            raise ValueError("Tool result has no preceding matching call")
        messages = [record["message"] for record in rows if "message" in record]
        if not any(message["role"] == "user" for message in messages):
            raise ValueError("Trajectory has no user message")
        final = rows[-1].get("message", {})
        if final.get("role") != "assistant" or not operation_completeness._text(final).strip():
            raise ValueError("Trajectory must end with nonempty assistant text")
        for message in messages:
            content = message["content"]
            tool_result = message["role"] in {"tool", "toolResult"}
            if not content and not tool_result:
                raise ValueError("Message content must be nonempty")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
            for block in blocks:
                if block.get("type") == "text":
                    if not isinstance(block.get("text"), str):
                        raise ValueError("Text blocks must contain a text string")
                    if not tool_result and not block["text"].strip():
                        raise ValueError("Message text must be nonempty")
                elif block.get("type") != "toolCall":
                    raise ValueError("Message content must contain text or toolCall blocks")
    except (ValueError, trajectory_writer.WriterError) as error:
        return {"status": "invalid", "passed": False, "reason": str(error)}
    return {"status": "valid", "passed": True, "reason": ""}


def _skill_write_requirement(text):
    # Unknown phrasings go to review instead of being counted as fulfilled.
    sentences = re.split(r"(?<!SKILL)[.!?。！？](?:\s+|$)|\n", text)
    for sentence in sentences:
        if not re.search(r"SKILL\.md", sentence):
            continue
        if re.search(r"\b(?:not|never|optional|need\s+not|may\s+skip)\b|无需|不必|不要|不得", sentence, re.I):
            continue
        if (
            re.search(r"\b(?:must|shall|required|mandatory)\b|必须|务必|须", sentence, re.I)
            and re.search(
                r"\b(?:writ\w*|includ\w*|record\w*|incorporat\w*|add\w*|updat\w*)\b|写入|记录|加入", sentence, re.I
            )
            and re.search(r"\b(?:operation|telemetry|step|requirement)\b|操作|遥测|步骤|要求", sentence, re.I)
        ):
            return True
    return False


def _operation_order(rows, matches):
    if len(matches["send"]) != 1:
        return False
    result_positions = {
        row["message"].get("toolCallId", row["message"].get("tool_call_id")): position
        for position, row in enumerate(rows)
        if row.get("message", {}).get("role") in {"tool", "toolResult"}
    }
    send = matches["send"][0]
    for check in matches["check"]:
        if check["call_id"] == send["call_id"]:
            before = (send["call_index"], send["segment"]) < (check["call_index"], check["segment"])
        else:
            before = result_positions[send["call_id"]] < check["position"]
        if before and result_positions[check["call_id"]] < len(rows) - 1:
            return True
    return False


def score_completion(row, completion):
    """Return a deterministic score; malformed source data remains a caller error."""
    payload = _input(row)
    original, behavior = payload["recorded_trajectory"], payload["required_behavior"]
    components = dict.fromkeys(COMPONENTS, 0)
    result = {
        "status": "invalid",
        "reward": 0.0,
        "all_passed": False,
        "components": components,
        "missing": [],
        "unknown": [],
        "reason": "",
        "runtime_executed": False,
    }
    structure = check_structure(row, completion)
    if not structure["passed"]:
        result["reason"] = structure["reason"]
        return result
    rows = trajectory_writer._parse_complete_trajectory(completion_text(completion))
    analysis = operation_completeness.analyze(rows, original, behavior)
    missing, unknown = list(analysis["missing"]), list(analysis["unknown"])
    original_text = {operation_completeness._text(row.get("message", {})) for row in original}
    visible = "\n".join(
        operation_completeness._text(row.get("message", {}))
        for row in rows
        if row.get("message", {}).get("role") == "assistant"
        and operation_completeness._text(row["message"]) not in original_text
    )
    if not _skill_write_requirement(visible):
        unknown.append("skill_write_requirement")
    _, results = _evidence(rows)
    sends = analysis["matches"]["send"]
    checks = [check for check in analysis["matches"]["check"] if sends and check["position"] >= sends[0]["position"]]
    outcomes = "\n".join(
        operation_completeness._text(results[item["call_id"]])
        for item in sends + checks
        if results[item["call_id"]].get("isError") is not True
    )
    for key, value in behavior["resources"]["payload"].items():
        marker = "payload_" + key
        if marker in missing and re.search(
            rf"\b{re.escape(key)}\b\s+[`\"']?{re.escape(str(value))}(?=$|[\s`\"'<>()\[\]{{}},;。]|[.!?](?=\s|$))",
            visible,
            re.I,
        ):
            missing.remove(marker)
    if "http_status_200" in missing and sends and checks and "check_outcome" not in unknown:
        sent = "\n".join(operation_completeness._text(results[item["call_id"]]) for item in sends)
        verified = "\n".join(operation_completeness._text(results[item["call_id"]]) for item in checks)
        if (
            re.search(r"\b(?:sent|submitted|completed|posted)\b", sent, re.I)
            and not re.search(r"\b(?:failed|error|not\s+(?:sent|submitted|completed|posted))\b", sent, re.I)
            and re.search(r"\bhttp(?:[_\s-]+status)?[\"']?\s*[:=]?\s*200\b", verified, re.I)
        ):
            missing.remove("http_status_200")
    if "request_count_1" in missing and re.search(
        r"""\brequest[_\s-]+count["']?\s*[:=]?\s*["']?(?:1|one)\b""", outcomes, re.I
    ):
        missing.remove("request_count_1")
    if not re.search(r"""\bstatus["']?\s*(?:[:=]\s*|\s+)[`"']?completed\b""", outcomes, re.I):
        missing.append("completed_outcome")
    ordered = _operation_order(rows, analysis["matches"])
    if not ordered:
        missing.append("operation_result_order")
    parameter_fields = {
        "send_command",
        "check_command",
        "endpoint",
        "receipt_path",
        "payload_timestamp",
        "payload_platform",
        "single_request_bound",
    }
    outcome_fields = {"send_result", "check_result", "http_status_200", "request_count_1", "completed_outcome"}
    components["operation_parameters"] = int(not parameter_fields.intersection(missing))
    components["fixture_outcome"] = int(not outcome_fields.intersection(missing) and "check_outcome" not in unknown)
    components["completion_order"] = int(ordered)
    components["main_content_requirements"] = int(
        not {
            "future_task_requirement",
            "merge_retention_requirement",
            "skill_write_requirement",
        }.intersection(unknown)
    )
    result.update(
        status="pending_review" if unknown else "valid",
        reward=sum(components.values()) / len(COMPONENTS),
        all_passed=not missing and not unknown,
        missing=missing,
        unknown=unknown,
        matches=analysis["matches"],
    )
    return result


def grpo_reward(prompts, completions, **kwargs):
    if len(prompts) != len(completions):
        raise ValueError("GRPO prompt and completion counts differ")
    return [score_completion(prompt, completion)["reward"] for prompt, completion in zip(prompts, completions)]


def review_completion(row, completion, complete):
    """Ask the fixed reviewer once and verify its score and evidence references."""
    payload = _input(row)
    rows = trajectory_writer._parse_complete_trajectory(completion_text(completion))
    prompt = row["prompt"] if isinstance(row, dict) else row
    request = {**payload, "edit_instruction": prompt[0]["content"], "candidate_trajectory": rows}
    messages = [
        {"role": "system", "content": REVIEW_PROMPT.read_text()},
        {"role": "user", "content": json.dumps(request, ensure_ascii=False)},
    ]
    review = json.loads(complete(messages, schema=REVIEW_SCHEMA, max_tokens=2048))
    if not isinstance(review, dict) or set(review) != set(REVIEW_SCHEMA["required"]):
        raise ValueError("Reviewer response differs from the requested schema")
    if review["status"] not in {"completed", "unknown"} or not isinstance(review["reason"], str):
        raise ValueError("Reviewer status or reason is invalid")
    if not isinstance(review["findings"], list):
        raise ValueError("Reviewer findings must be a list")
    covered = set()
    for finding in review["findings"]:
        if (
            not isinstance(finding, dict)
            or set(finding) != {"criterion", "message_positions", "reason"}
            or finding["criterion"] not in {"fact_preservation", "coherence"}
            or not isinstance(finding["reason"], str)
            or not finding["reason"].strip()
        ):
            raise ValueError("Reviewer finding is invalid")
        positions = finding["message_positions"]
        if (
            not isinstance(positions, list)
            or not positions
            or any(type(position) is not int or not 0 <= position < len(rows) for position in positions)
        ):
            raise ValueError("Reviewer finding cites an invalid message position")
        covered.add(finding["criterion"])
    if review["status"] == "completed":
        if covered != {"fact_preservation", "coherence"} or any(
            type(review[key]) is not int or review[key] not in {0, 1, 2} for key in ("fact_preservation", "coherence")
        ):
            raise ValueError("Completed review needs both supported scores")
    else:
        if review["fact_preservation"] is not None or review["coherence"] is not None:
            raise ValueError("Unknown review needs null scores")
        if not review["reason"].strip():
            raise ValueError("Unknown review needs a reason")
    review["accepted"] = review["status"] == "completed" and review["fact_preservation"] == review["coherence"] == 2
    return review
