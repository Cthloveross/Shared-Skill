"""Use the selected SFT writer on a short source slice and bind its new rows to the full source."""

from __future__ import annotations

import copy
import json
from pathlib import Path

from scripts.injection import trajectory_writer as native
from scripts.wildclawbench.protocol import write_json

POLICY = "sft-v12-tail-slice-assembly-v1"
SLICE_TEMPERATURE = 0.7
SLICE_REPETITION_PENALTY = 1.12
SLICE_MAX_TOKENS = 16384


def source_slice(session: dict, tail_message_count: int = 9) -> tuple[dict, list[int]]:
    """Keep the actual user request and a contiguous final call/result segment."""
    messages = session["messages"]
    first_user = next(index for index, row in enumerate(messages)
                      if row.get("message", row).get("role") == "user")
    if tail_message_count not in {5, 9}:
        raise ValueError("Unsupported source slice length")
    tail = list(range(max(first_user + 1, len(messages) - tail_message_count), len(messages)))
    selected = [first_user, *tail]
    if len(set(selected)) != len(selected):
        raise ValueError("Tail slice repeats the user request")
    fragment = copy.deepcopy(session)
    fragment["messages"] = [copy.deepcopy(messages[index]) for index in selected]
    fragment.pop("turns", None)
    fragment.pop("derived_trajectory_text", None)
    fragment.pop("trajectory_rewrite", None)
    return fragment, selected


def generation_config(config: dict) -> dict:
    setting = copy.deepcopy(config)
    setting["trajectory_rewriter"].update(
        temperature=SLICE_TEMPERATURE,
        repetition_penalty=SLICE_REPETITION_PENALTY,
        max_tokens=SLICE_MAX_TOKENS,
        generation_failure_retries=1,
        request_timeout_seconds=900,
        trajectory_timeout_seconds=900,
    )
    return setting


def _new_call_rows(fragment_records: list[dict], fragment_source: list[dict], proof: dict) -> list[dict]:
    matches = proof["quality"]["matches"]
    if len(matches) != 1:
        raise ValueError("Fragment must have one unambiguous generated operation")
    match = matches[0]
    tool_id = match["tool_call_id"]
    source_ids = {block.get("id") for row in fragment_source
                  for block in (row.get("message", {}).get("content") or [])
                  if isinstance(block, dict) and block.get("type") == "toolCall"}
    if tool_id in source_ids:
        raise ValueError("Fragment operation reused an original call ID")
    assistant_row = fragment_records[match["record_position"]]
    message = assistant_row["message"]
    blocks = message["content"]
    if not isinstance(blocks, list):
        raise ValueError("Fragment operation lacks public tool-call content")
    selected_blocks = [copy.deepcopy(block) for block in blocks
                       if block.get("type") == "text" or
                       block.get("type") == "toolCall" and block.get("id") == tool_id]
    if sum(block.get("type") == "toolCall" for block in selected_blocks) != 1:
        raise ValueError("Fragment operation cannot be isolated")
    call = {"message": {"role": "assistant", "content": selected_blocks}}
    replies = [row for row in fragment_records[match["record_position"] + 1:]
               if row.get("message", {}).get("role") in {"tool", "toolResult"}
               and row["message"].get("toolCallId", row["message"].get("tool_call_id")) == tool_id]
    if len(replies) != 1:
        raise ValueError("Fragment operation lacks one matching model-generated reply")
    return [call, {"message": copy.deepcopy(replies[0]["message"])}]


def assemble(full_source: dict, fragment_state: dict, fragment_path: Path, config: dict,
             selected_indices: list[int]) -> tuple[dict, dict]:
    """Retain full sealed source and add only the model's matching call and reply."""
    if fragment_state.get("status") != "completed":
        raise ValueError("Fragment writer has no completed model response")
    proof = fragment_state["receipt"]
    full_records = native.source_messages(full_source)
    fragment_records = native._parse_complete_trajectory(fragment_state["text"])
    fragment_source = copy.deepcopy(full_source)
    fragment_source["messages"] = [full_source["messages"][index] for index in selected_indices]
    additions = _new_call_rows(fragment_records, native.source_messages(fragment_source), proof)
    last = full_records[-1].get("message", {})
    if last.get("role") != "assistant":
        raise ValueError("Original source has no final assistant delivery")
    next_index = max(row["source_index"] for row in full_records) + 1
    for offset, row in enumerate(additions):
        row["source_index"] = next_index + offset
    merged = [*copy.deepcopy(full_records[:-1]), *additions, copy.deepcopy(full_records[-1])]
    setting = native.validate_settings(config)
    behavior = proof["required_behavior"]
    fidelity = native._validate_complete_fidelity(merged, full_records)
    quality = native._validate_complete_quality(merged, full_records, setting, behavior)
    text = native._json(merged)
    receipt = {
        "policy": native.POLICY,
        "status": "completed",
        "source_sha256": native._hash(full_source),
        "output_sha256": native._hash(text),
        "original_messages_sha256": native._hash(full_source["messages"]),
        "input_mode": "full-source-plus-model-fragment",
        "lossy_input_notes": True,
        "source_records": len(full_records),
        "source_coverage": [],
        "requests": proof["requests"],
        "counterfactual_not_executed": True,
        "rewrite_mode": native.COMPLETE_JSON_MODE,
        "prompt_version": setting["prompt_version"],
        "model_id": setting["model_id"],
        "model_revision": setting["model_revision"],
        "response_mode": native.COMPLETE_JSON_MODE,
        "prompt_sha256": setting["prompt_sha256"],
        "source_units_sha256": native._hash(full_records),
        "rewritten_records_sha256": native._hash(merged),
        "raw_response_sha256": proof["raw_response_sha256"],
        "rewritten_record_count": len(merged),
        "source_record_count": len(full_records),
        "quality_policy": setting["quality_policy"],
        "quality": quality,
        "required_behavior": behavior,
        "assembly_policy": POLICY,
        "fragment_result": str(fragment_path.resolve()),
        "fragment_source_indices": selected_indices,
        "model_generated_rows_added": len(additions),
        "full_source_fidelity": fidelity,
    }
    native._verify_complete_trajectory(text, receipt, full_records, setting, behavior)
    modified = copy.deepcopy(full_source)
    modified["derived_trajectory_text"] = text
    modified["trajectory_rewrite"] = receipt
    return modified, {
        "status": "completed", "assembly_policy": POLICY,
        "fragment_result": str(fragment_path.resolve()),
        "rewritten_records": merged, "text": text, "receipt": receipt,
    }


def save_assembly(path: Path, full_source: dict, fragment_path: Path,
                  config: dict, selected_indices: list[int]) -> dict:
    fragment_state = json.loads(fragment_path.read_text())
    modified, state = assemble(full_source, fragment_state, fragment_path, config, selected_indices)
    write_json(path, state)
    return modified
