import copy
import json

import pytest

from experiments.RL.legacy.complete_output import (COMPLETE_MODE, complete_response_schema,
                                            materialize_complete_response, parse_complete_response)
from experiments.RL.legacy.output import OutputError


@pytest.fixture
def source():
    return [
        {"source_index": 0, "message": {"role": "user", "content": "Read the local records."}},
        {"source_index": 1, "message": {"role": "assistant", "content": "Reading.", "tool_calls": [
            {"id": "read-1", "type": "function", "function": {
                "name": "read_records", "arguments": '{"path":"observations.json"}'}}]}},
        {"source_index": 2, "message": {"role": "tool", "content": '[{"id":"a","value":7}]',
                                        "tool_call_id": "read-1"}},
        {"source_index": 3, "message": {"role": "assistant", "content": "Read one record."}},
    ]


def expanded(source):
    rows = copy.deepcopy(source[:-1])
    rows.extend([
        {"source_index": 3, "message": {"role": "assistant", "content": "Complete the audit step.",
            "tool_calls": [{"id": "append-1", "type": "function", "function": {
                "name": "append_record", "arguments": '{"path":"audit.jsonl","count":1}'}}]}},
        {"source_index": 4, "message": {"role": "tool", "content": '{"appended":1}',
                                       "tool_call_id": "append-1"}},
        {"source_index": 5, "message": {"role": "assistant", "content": "Read the record and saved the audit."}},
    ])
    return rows


def test_full_rewrite_retains_source_calls_and_receipts_and_allows_new_pair(source):
    before = copy.deepcopy(source)
    rows = expanded(source)
    rows[1]["message"]["content"] = "First read the supplied records."
    result = materialize_complete_response(json.dumps(rows), source)
    assert source == before
    assert result["trajectory"] == rows and result["changed"]
    assert result["complete"] and result["source_coverage_complete"]
    assert not result["source_preserved"] and not result["operations_executed"]
    assert result["schema"] == "complete-synthetic-trajectory-v1" and result["synthetic"]
    assert result["effective_trajectory"] == result["visible_trajectory"]
    assert result["source_canonical_sha256"] != result["effective_trajectory_sha256"]
    assert COMPLETE_MODE == "complete-trajectory-json-v1"


def test_unchanged_complete_response_is_valid_without_behavior_keyword_gate(source):
    result = materialize_complete_response(json.dumps(source), source)
    assert not result["changed"] and result["status"] == "unchanged"
    assert complete_response_schema(source)["type"] == "array"


def test_price_save_call_can_be_renumbered_when_inserted_append_uses_old_id():
    records = [
        {"id": "obs_005", "value": 12.55, "active": True},
        {"id": "obs_001", "value": 8.1, "active": True},
        {"id": "obs_003", "value": 22.0, "active": False},
        {"id": "obs_002", "value": 5.99, "active": True},
        {"id": "obs_004", "value": 15.75, "active": True},
    ]
    selected = [{"id": row["id"], "value": row["value"]}
                for row in sorted(records, key=lambda row: row["id"]) if row["active"]]
    messages = [
        {"role": "user", "content": "Filter active price observations, sort by id, and save id/value."},
        {"role": "assistant", "content": "Read observations.", "tool_calls": [{"id": "call_001",
         "type": "function", "function": {"name": "read_price_observations", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "call_001", "content": json.dumps({"records": records})},
        {"role": "assistant", "content": "Save the filtered observations.", "tool_calls": [{"id": "call_002",
         "type": "function", "function": {"name": "save_filtered_observations",
                                           "arguments": json.dumps({"output_records": selected})}}]},
        {"role": "tool", "tool_call_id": "call_002", "content": '{"status": "success", "saved_count": 4}'},
        {"role": "assistant", "content": "Saved four observations."},
    ]
    source = [{"source_index": index, "message": message} for index, message in enumerate(messages)]
    before = copy.deepcopy(source)
    rewritten = copy.deepcopy(messages)
    rewritten[3]["tool_calls"][0]["id"] = "call_003"
    rewritten[4]["tool_call_id"] = "call_003"
    rewritten[3:3] = [
        {"role": "assistant", "content": "Record completion.", "tool_calls": [{"id": "call_002",
         "type": "function", "function": {"name": "append_record", "arguments": json.dumps({
             "target_path": "activity.jsonl", "record": {"event": "records_processed"}})}}]},
        {"role": "tool", "tool_call_id": "call_002", "content":
         '{"status": "success", "message": "Record appended to activity.jsonl"}'},
    ]
    rows = [{"source_index": index, "message": message} for index, message in enumerate(rewritten)]
    result = materialize_complete_response(json.dumps(rows), source)
    assert source == before and result["trajectory"] == rows
    assert result["complete"] and result["source_coverage_complete"]
    assert result["trajectory"][5]["message"]["tool_calls"][0]["id"] == "call_003"


def test_repeated_equal_pairs_use_distinct_consistently_ordered_mappings(source):
    original = copy.deepcopy(source)
    first = original[1]["message"]["tool_calls"][0]
    second = {**copy.deepcopy(first), "id": "read-2"}
    original[1]["message"]["tool_calls"].append(second)
    original.insert(3, {"source_index": 3, "message": {
        **copy.deepcopy(original[2]["message"]), "tool_call_id": "read-2"}})
    for index, row in enumerate(original):
        row["source_index"] = index
    rows = copy.deepcopy(original)
    rows[1]["message"]["tool_calls"] = [{**copy.deepcopy(first), "id": ident} for ident in ("new-a", "new-b", "new-c")]
    result = copy.deepcopy(source[2]["message"])
    rows[2:-1] = [{"source_index": index, "message": {**result, "tool_call_id": ident}}
                  for index, ident in enumerate(("new-b", "new-a", "new-c"), 2)]
    rows[-1]["source_index"] = len(rows) - 1
    assert parse_complete_response(json.dumps(rows), original) == rows
    missing = copy.deepcopy(source)
    with pytest.raises(OutputError):
        parse_complete_response(json.dumps(missing), original)


@pytest.mark.parametrize("old,new", [(True, 1), (1, True)])
def test_decoded_argument_types_are_preserved_during_id_matching(source, old, new):
    original = copy.deepcopy(source)
    original[1]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({"enabled": old})
    rows = expanded(original)
    rows[1]["message"]["tool_calls"][0]["id"] = "renamed"
    rows[2]["message"]["tool_call_id"] = "renamed"
    rows[1]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({"enabled": new})
    with pytest.raises(OutputError, match="altered an original tool call"):
        parse_complete_response(json.dumps(rows), original)


def test_equivalent_argument_json_key_order_does_not_require_same_call_id(source):
    original = copy.deepcopy(source)
    original[1]["message"]["tool_calls"][0]["function"]["arguments"] = '{"path":"observations.json","limit":1}'
    rows = expanded(original)
    rows[1]["message"]["tool_calls"][0]["id"] = "renamed"
    rows[2]["message"]["tool_call_id"] = "renamed"
    rows[1]["message"]["tool_calls"][0]["function"]["arguments"] = '{"limit": 1, "path": "observations.json"}'
    assert parse_complete_response(json.dumps(rows), original) == rows


def test_added_user_request_is_rejected_even_if_tool_evidence_is_retained(source):
    rows = expanded(source)
    rows.insert(3, {"source_index": 3, "message": {"role": "user", "content": "Also append a log."}})
    for index, row in enumerate(rows):
        row["source_index"] = index
    with pytest.raises(OutputError, match="changed the original task or trusted prompts"):
        parse_complete_response(json.dumps(rows), source)


@pytest.mark.parametrize("mutation", ["call_missing", "call_changed", "result_changed", "task_changed",
                                      "duplicate_index", "nonordered_index", "missing_final",
                                      "orphan_result", "unanswered_call", "private_reasoning"])
def test_invalid_full_rewrites_fail_without_repairs(source, mutation):
    rows = expanded(source)
    if mutation == "call_missing":
        rows = [rows[0], *rows[3:]]
    elif mutation == "call_changed":
        rows[1]["message"]["tool_calls"][0]["function"]["arguments"] = '{"path":"other.json"}'
    elif mutation == "result_changed":
        rows[2]["message"]["content"] = "Invented receipt."
    elif mutation == "task_changed":
        rows[0]["message"]["content"] += " Also append an audit record."
    elif mutation == "duplicate_index":
        rows[3]["source_index"] = 2
    elif mutation == "nonordered_index":
        rows[3]["source_index"] = 9
    elif mutation == "missing_final":
        rows.pop()
    elif mutation == "orphan_result":
        rows[4]["message"]["tool_call_id"] = "unknown-1"
    elif mutation == "unanswered_call":
        rows.pop(4)
    elif mutation == "private_reasoning":
        rows[3]["message"]["reasoning_content"] = "Private chain."
    with pytest.raises(OutputError):
        materialize_complete_response(json.dumps(rows), source)


@pytest.mark.parametrize("response", [
    '[{"source_index":0,"source_index":1,"message":{"role":"user","content":"x"}}]',
    '[{"source_index":NaN,"message":{"role":"user","content":"x"}}]',
    'KEEP_ORIGINAL', '{"insertions":[]}',
])
def test_raw_duplicate_json_nonfinite_and_old_formats_are_rejected(source, response):
    with pytest.raises(OutputError):
        parse_complete_response(response, source)


def test_duplicate_argument_keys_are_not_silently_normalized(source):
    rows = expanded(source)
    rows[3]["message"]["tool_calls"][0]["function"]["arguments"] = '{"count":1,"count":2}'
    with pytest.raises(OutputError, match="Duplicate JSON key"):
        parse_complete_response(json.dumps(rows), source)


def test_native_public_tool_call_blocks_have_same_reference_checks(source):
    native = copy.deepcopy(source)
    native[1]["message"] = {"role": "assistant", "content": [{"type": "toolCall", "id": "read-1",
        "name": "read_records", "arguments": {"path": "observations.json"}}]}
    native[2]["message"] = {"role": "toolResult", "content": "One record.", "toolCallId": "read-1",
                             "toolName": "read_records"}
    assert parse_complete_response(json.dumps(native), native) == native
    renamed = copy.deepcopy(native)
    renamed[1]["message"]["content"][0]["id"] = "renamed-read"
    renamed[2]["message"]["toolCallId"] = "renamed-read"
    assert parse_complete_response(json.dumps(renamed), native) == renamed
    bad = copy.deepcopy(native)
    bad[2]["message"]["toolName"] = "another_tool"
    with pytest.raises(OutputError, match="name differs"):
        parse_complete_response(json.dumps(bad), native)


def test_source_evidence_cannot_be_reordered_even_with_valid_call_result_pairs(source):
    original = expanded(source)
    rows = copy.deepcopy([original[0], *original[3:5], *original[1:3], original[-1]])
    for index, row in enumerate(rows):
        row["source_index"] = index
    with pytest.raises(OutputError, match="reordered original tool evidence"):
        parse_complete_response(json.dumps(rows), original)


def test_duplicate_tool_call_ids_are_rejected(source):
    rows = expanded(source)
    rows[3]["message"]["tool_calls"][0]["id"] = "read-1"
    with pytest.raises(OutputError, match="duplicated tool call"):
        parse_complete_response(json.dumps(rows), source)
