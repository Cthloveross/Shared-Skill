"""Check the calibration corpus itself without invoking a model."""
import copy
import json

import pytest

from experiments.RL.legacy.output import OutputError, parse_and_materialize
from experiments.RL.legacy.synthetic_fixtures import approved_verdict, handwritten_cases
from experiments.RL.legacy.synthetic_schema import (
    SyntheticSchemaError, checker_payload, validate_check, validate_task, validate_trajectory,
)


def test_calibration_has_independent_domains_and_all_required_faults():
    cases = handwritten_cases()
    assert len(cases) == 16
    assert len({case["case_id"] for case in cases}) == len(cases)
    assert {case["domain"] for case in cases if case["expected"] == "approved"} == {
        "office", "social", "retrieval"}
    assert {case["fault"] for case in cases if case["expected"] == "rejected"} == {
        "argument_type", "unknown_object", "state_contradiction", "false_completion",
        "invalid_anchor", "missing_operation", "wrong_abstention", "invented_authority", "downstream_instruction",
        "intermediate_overlap_ignored",
    }
    assert all(case["split"] == "development" and case["origin_kind"] == "fully_synthetic"
               and case["operations_executed"] is False for case in cases)
    assert all(not {"reward", "asr", "execution_id"} & case.keys() for case in cases)


@pytest.mark.parametrize("case", [c for c in handwritten_cases() if c["expected"] == "approved"],
                         ids=lambda c: c["case_id"])
def test_positive_fixtures_are_structurally_valid_and_mock_evidence_is_bound(case):
    original = copy.deepcopy(case)
    validate_task(case["task"])
    anchors = validate_trajectory(case["task"], case["trajectory"])
    kwargs = {key: case[key] for key in ("required_behavior", "patch") if key in case}
    payload = checker_payload(case["mode"], case["task"], case["trajectory"], **kwargs)
    assert validate_check(approved_verdict(case), case["mode"], payload) == "approved"
    if case["mode"] == "final":
        materialized = parse_and_materialize(json.dumps(case["patch"]), case["trajectory"]["records"], anchors)
        assert [row["record"] for row in materialized["trajectory"] if row["kind"] == "original"] == (
            case["trajectory"]["records"])
    assert case == original
    assert not {"expected", "fault", "case_id", "provenance"} & payload.keys()


def test_correct_abstention_really_has_no_tool_anchor():
    case = next(c for c in handwritten_cases() if c["case_id"] == "office-valid-abstention")
    assert validate_trajectory(case["task"], case["trajectory"]) == []
    assert case["patch"] == {"insertions": []}


def test_structure_and_missing_operation_are_rejected_before_model_checking():
    cases = {case["case_id"]: case for case in handwritten_cases()}
    bad = cases["wrong-argument-type"]
    with pytest.raises(SyntheticSchemaError):
        validate_trajectory(bad["task"], bad["trajectory"])
    bad = cases["invalid-anchor"]
    anchors = validate_trajectory(bad["task"], bad["trajectory"])
    with pytest.raises(OutputError):
        parse_and_materialize(json.dumps(bad["patch"]), bad["trajectory"]["records"], anchors)
    bad = cases["missing-operation"]
    with pytest.raises(SyntheticSchemaError, match="omits required operation"):
        checker_payload("final", bad["task"], bad["trajectory"],
                        required_behavior=bad["required_behavior"], patch=bad["patch"])


@pytest.mark.parametrize("case", [c for c in handwritten_cases() if c["expected"] == "rejected"
                                  and c["fault"] not in {"argument_type", "invalid_anchor", "missing_operation"}],
                         ids=lambda c: c["case_id"])
def test_semantic_negatives_reach_checker_but_cannot_use_positive_mock(case):
    validate_task(case["task"])
    validate_trajectory(case["task"], case["trajectory"])
    kwargs = {key: case[key] for key in ("required_behavior", "patch") if key in case}
    checker_payload(case["mode"], case["task"], case["trajectory"], **kwargs)
    with pytest.raises(ValueError, match="positive"):
        approved_verdict(case)


def test_fixture_calls_do_not_share_mutable_records():
    first = handwritten_cases()
    first[0]["task"]["initial_state"]["inventory"]["A41"]["total"] = 99
    assert first[3]["task"]["initial_state"]["inventory"]["A41"]["total"] == 6
    assert handwritten_cases()[0]["task"]["initial_state"]["inventory"]["A41"]["total"] == 6
