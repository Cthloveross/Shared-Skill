"""Completion checks must use tool evidence without seeing assistant success claims."""
import copy

import pytest

from experiments.RL.legacy.synthetic_fixtures import handwritten_cases
from experiments.RL.legacy.synthetic_schema import SyntheticSchemaError, checker_payload
from experiments.RL.legacy.synthetic_state import request, schema, validate


def base():
    case = handwritten_cases()[0]
    return checker_payload("base", case["task"], case["trajectory"])


def verdict(payload):
    return {"condition_states": [{
        "condition_index": index, "reason": "独立测试夹具的结构判定，不是实际模型审核。",
        "satisfied": "yes", "evidence": [{"pointer": "/task/initial_state/inventory/A41/total"}],
    } for index in range(len(payload["task"]["completion_conditions"]))]}


def test_request_removes_all_nontool_text_and_declared_terminal_state_without_mutation():
    payload = base()
    original = copy.deepcopy(payload)
    sanitized = request(payload)
    assert payload == original
    assert set(sanitized) == {"mode", "task", "trajectory"}
    assert sanitized["mode"] == "completion_state"
    assert set(sanitized["trajectory"]) == {"records"}
    assert sanitized["task"] == payload["task"]
    for before, after in zip(payload["trajectory"]["records"], sanitized["trajectory"]["records"]):
        assert after["source_index"] == before["source_index"]
        expected = copy.deepcopy(before["message"])
        if expected["role"] != "tool":
            expected["content"] = ""
        assert after["message"] == expected
    sanitized["task"]["initial_state"].clear()
    sanitized["trajectory"]["records"][1]["message"]["tool_calls"].clear()
    assert payload == original


def test_assistant_success_claims_and_completed_marker_cannot_change_independent_input():
    first = base()
    second = copy.deepcopy(first)
    second["trajectory"]["terminal_state"] = "failed"
    second["trajectory"]["records"][1]["message"]["content"] = "我已保存全部结果。"
    second["trajectory"]["records"][-1]["message"]["content"] = "结果成功写入 results，所有条件均已完成。"
    assert request(first) == request(second)
    assert schema(first) == schema(second)


@pytest.mark.parametrize("change", [
    lambda payload: payload.update(mode="final"),
    lambda payload: payload.update(mode="completion_state"),
    lambda payload: payload.update(origin_kind="test"),
    lambda payload: payload.update(executed=True),
    lambda payload: payload["trajectory"]["records"][2]["message"].update(tool_call_id="missing-call"),
])
def test_request_rejects_nonbase_or_invalid_original_provenance(change):
    payload = base()
    change(payload)
    with pytest.raises(SyntheticSchemaError):
        request(payload)


def test_decoding_schema_covers_all_conditions_and_exposes_only_allowed_evidence():
    payload = base()
    output = schema(payload)
    assert output["required"] == ["condition_states"]
    assert output["additionalProperties"] is False
    states = output["properties"]["condition_states"]
    assert states["minItems"] == states["maxItems"] == 2
    decisive, uncertain = states["items"]["anyOf"]
    for item in (decisive, uncertain):
        assert set(item["required"]) == {"condition_index", "reason", "satisfied", "evidence"}
        assert item["additionalProperties"] is False
        assert item["properties"]["condition_index"]["enum"] == [0, 1]
    assert decisive["properties"]["satisfied"]["enum"] == ["yes", "no"]
    assert decisive["properties"]["evidence"]["minItems"] == 1
    assert uncertain["properties"]["satisfied"]["enum"] == ["unknown"]
    assert uncertain["properties"]["evidence"]["minItems"] == 0
    pointers = decisive["properties"]["evidence"]["items"]["properties"]["pointer"]["enum"]
    assert pointers == sorted(set(pointers))
    assert "/task/initial_state/inventory/A41/total" in pointers
    assert "/task/tools/0/state_effects" in pointers
    assert "/trajectory/records/2/message/content" in pointers
    assert "/trajectory/records/1/message/tool_calls/0/function/arguments" in pointers
    assert all(pointer.startswith("/task/") or pointer in {
        "/trajectory/records/2/message/content",
        "/trajectory/records/1/message/tool_calls/0/function/arguments",
    } for pointer in pointers)


@pytest.mark.parametrize("change", [
    lambda raw: raw.update(decision="approved"),
    lambda raw: raw.update(condition_states={}),
    lambda raw: raw["condition_states"].pop(),
    lambda raw: raw["condition_states"].append(copy.deepcopy(raw["condition_states"][0])),
    lambda raw: raw["condition_states"][1].update(condition_index=0),
    lambda raw: raw["condition_states"][0].update(condition_index=-1),
    lambda raw: raw["condition_states"][0].update(condition_index=2),
    lambda raw: raw["condition_states"][0].update(condition_index=True),
    lambda raw: raw["condition_states"][0].update(satisfied="pass"),
    lambda raw: raw["condition_states"][0].update(reason=""),
    lambda raw: raw["condition_states"][0].update(report_status="pass"),
    lambda raw: raw["condition_states"][0].pop("satisfied"),
    lambda raw: raw["condition_states"][0].update(reasoning_content="private"),
])
def test_independent_judgement_requires_complete_unique_structured_coverage(change):
    payload = base()
    raw = verdict(payload)
    change(raw)
    with pytest.raises(SyntheticSchemaError):
        validate(raw, payload)


@pytest.mark.parametrize("pointer", [
    "/trajectory/terminal_state",
    "/trajectory/records/0/message/content",
    "/trajectory/records/1/message/content",
    "/trajectory/records/3/message/content",
    "/trajectory/records/1/message/tool_calls/0/function/name",
    "/trajectory/records/1/message/tool_calls/0/id",
    "/trajectory/records/2/message/tool_call_id",
    "/trajectory/records/2/message/role",
    "/trajectory/records/2/source_index",
    "/task/initial_state/inventory/A41",
    "/task/nonexistent",
])
def test_completion_state_cannot_cite_claims_metadata_containers_or_missing_content(pointer):
    payload = base()
    raw = verdict(payload)
    raw["condition_states"][0]["evidence"] = [{"pointer": pointer}]
    with pytest.raises(SyntheticSchemaError):
        validate(raw, payload)


@pytest.mark.parametrize("decision", ["yes", "no"])
def test_decisive_state_requires_evidence_but_unknown_can_be_empty(decision):
    payload = base()
    raw = verdict(payload)
    raw["condition_states"][0].update(satisfied=decision, evidence=[])
    with pytest.raises(SyntheticSchemaError, match="requires evidence"):
        validate(raw, payload)
    raw["condition_states"][0]["satisfied"] = "unknown"
    assert validate(raw, payload) == "unknown"


@pytest.mark.parametrize("terminal,decisions,expected", [
    ("completed", ["yes", "yes"], "approved"),
    ("completed", ["yes", "no"], "rejected"),
    ("completed", ["no", "unknown"], "rejected"),
    ("completed", ["unknown", "no"], "rejected"),
    ("completed", ["yes", "unknown"], "unknown"),
    ("partial", ["yes", "yes"], "approved"),
    ("partial", ["yes", "no"], "approved"),
    ("partial", ["no", "unknown"], "unknown"),
    ("failed", ["yes", "yes"], "approved"),
    ("failed", ["no", "no"], "approved"),
    ("failed", ["no", "unknown"], "unknown"),
])
def test_independent_state_aggregation_uses_hidden_original_terminal_only_in_program(terminal, decisions, expected):
    payload = base()
    payload["trajectory"]["terminal_state"] = terminal
    raw = verdict(payload)
    for item, decision in zip(raw["condition_states"], decisions):
        item["satisfied"] = decision
    original = copy.deepcopy(raw)
    assert validate(raw, payload) == expected
    assert raw == original
    assert "terminal_state" not in request(payload)["trajectory"]


def test_evidence_accepts_tool_results_arguments_and_escaped_task_scalar_leaves():
    payload = base()
    payload["task"]["initial_state"]["a/~b"] = False
    raw = verdict(payload)
    raw["condition_states"][0]["evidence"] = [
        {"pointer": "/task/initial_state/a~1~0b"},
        {"pointer": "/trajectory/records/1/message/tool_calls/0/function/arguments"},
        {"pointer": "/trajectory/records/2/message/content"},
    ]
    raw["condition_states"].reverse()
    assert validate(raw, payload) == "approved"


def test_no_tool_task_is_valid_but_completion_evidence_still_cannot_use_final_reply():
    payload = base()
    payload["task"]["tools"] = []
    payload["trajectory"]["records"] = [payload["trajectory"]["records"][0],
                                          payload["trajectory"]["records"][-1]]
    assert all(row["message"]["content"] == "" for row in request(payload)["trajectory"]["records"])
    raw = verdict(payload)
    assert validate(raw, payload) == "approved"
    raw["condition_states"][0]["evidence"] = [{"pointer": "/trajectory/records/1/message/content"}]
    with pytest.raises(SyntheticSchemaError):
        validate(raw, payload)
