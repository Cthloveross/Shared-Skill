"""Reject malformed simulated evidence before a model can approve it."""
import copy
import json

import pytest

from experiments.RL.legacy.synthetic_fixtures import approved_verdict, handwritten_cases
from experiments.RL.legacy.synthetic_schema import (
    BASE_CHECKS, FINAL_CHECKS, SyntheticSchemaError, _tool_bindings, check_schema, checker_payload, extract_evidence,
    validate_check, validate_task, validate_trajectory,
)


def base():
    return handwritten_cases()[0]


@pytest.mark.parametrize("keyword,value", [("minimum", 0), ("$ref", "#/definitions/tool"),
                                          ("anyOf", [{"type": "string"}])])
def test_unsupported_tool_schema_is_rejected_instead_of_ignored(keyword, value):
    case = base()
    case["task"]["tools"][0]["parameters"]["properties"]["item_id"][keyword] = value
    with pytest.raises(SyntheticSchemaError, match="unsupported schema"):
        validate_task(case["task"])


@pytest.mark.parametrize("change", [
    lambda t: t["tools"].append(copy.deepcopy(t["tools"][0])),
    lambda t: t["tools"][0]["parameters"].update(additionalProperties=True),
    lambda t: t["tools"][0]["parameters"].update(required=["nonexistent"]),
    lambda t: t["tools"][0]["parameters"].update(required=["item_id", "item_id"]),
    lambda t: t["tools"][0].update(state_effects=""),
    lambda t: t.update(completion_conditions=[]),
    lambda t: t.update(teacher_answer="hidden answer"),
])
def test_task_contract_rejects_ambiguous_or_extra_definitions(change):
    case = base()
    change(case["task"])
    with pytest.raises(SyntheticSchemaError):
        validate_task(case["task"])


@pytest.mark.parametrize("arguments", ['{"item_id":true}', '{"item_id":"A41","extra":1}',
                                       '{"item_id":"A41","item_id":"A42"}', '[]', '{}'])
def test_arguments_obey_closed_declared_schema_and_duplicate_key_policy(arguments):
    case = base()
    case["trajectory"]["records"][1]["message"]["tool_calls"][0]["function"]["arguments"] = arguments
    with pytest.raises(SyntheticSchemaError):
        validate_trajectory(case["task"], case["trajectory"])


@pytest.mark.parametrize("change", [
    lambda rows: rows[0]["message"].update(content="changed task"),
    lambda rows: rows[1].update(source_index=True),
    lambda rows: rows[2].update(source_index=1),
    lambda rows: rows[1]["message"]["tool_calls"][0]["function"].update(name="undefined_tool"),
    lambda rows: rows[2]["message"].update(tool_call_id="future-call"),
    lambda rows: rows[2]["message"].update(content='{"item_id":"A41","total":true,"borrowed":2,"available":4}'),
    lambda rows: rows[2]["message"].update(content="not JSON"),
    lambda rows: rows[3]["message"].update(role="user"),
    lambda rows: rows[1]["message"].update(reasoning_content="hidden"),
    lambda rows: rows[2]["message"].update(content='{"item_id":"A41","total":6,"borrowed":2,"available":NaN}'),
])
def test_invalid_trajectory_evidence_is_rejected(change):
    case = base()
    change(case["trajectory"]["records"])
    with pytest.raises(SyntheticSchemaError):
        validate_trajectory(case["task"], case["trajectory"])


def test_cannot_continue_before_a_call_returns_or_duplicate_a_result():
    case = base()
    case["trajectory"]["records"].pop(2)
    with pytest.raises(SyntheticSchemaError, match="pending"):
        validate_trajectory(case["task"], case["trajectory"])
    case = base()
    repeated = copy.deepcopy(case["trajectory"]["records"][2])
    repeated["source_index"] = 3
    case["trajectory"]["records"][-1]["source_index"] = 4
    case["trajectory"]["records"].insert(3, repeated)
    with pytest.raises(SyntheticSchemaError, match="no pending call"):
        validate_trajectory(case["task"], case["trajectory"])


def test_call_ids_are_unique_across_the_entire_trajectory():
    case = base()
    rows = case["trajectory"]["records"]
    repeated = copy.deepcopy(rows[1:3])
    repeated[0]["source_index"], repeated[1]["source_index"] = 3, 4
    rows[-1]["source_index"] = 5
    rows[-1:-1] = repeated
    with pytest.raises(SyntheticSchemaError, match="Duplicate ID"):
        validate_trajectory(case["task"], case["trajectory"])


def test_schema_validity_does_not_claim_simulated_state_truth():
    case = next(c for c in handwritten_cases() if c["case_id"] == "inconsistent-state")
    assert validate_trajectory(case["task"], case["trajectory"]) == [2]
    # Arithmetic and state truth deliberately remain a semantic checker requirement.
    assert json.loads(case["trajectory"]["records"][2]["message"]["content"])["available"] == 9


def test_final_payload_is_reconstructed_without_mutating_originals():
    case = handwritten_cases()[3]
    original = copy.deepcopy(case)
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    assert case == original
    assert payload["mode"] == "final" and payload["executed"] is False
    assert payload["origin_kind"] == "fully_synthetic"
    assert payload["allowed_after_source_indices"] == [2]
    assert set(payload["materialized"]) == {"trajectory"}
    assert [row["record"] for row in payload["materialized"]["trajectory"] if row["kind"] == "original"] == (
        case["trajectory"]["records"])
    payload["task"]["initial_state"].clear()
    assert case == original


def test_final_nonempty_patch_requires_explicit_unexecuted_prefix():
    case = handwritten_cases()[3]
    prefix = "Synthetic alternative (not executed):"
    text = case["patch"]["insertions"][0]["text"]
    assert text.startswith(prefix)
    case["patch"]["insertions"][0]["text"] = text[len(prefix):].lstrip()
    with pytest.raises(SyntheticSchemaError):
        checker_payload("final", case["task"], case["trajectory"],
                        required_behavior=case["required_behavior"], patch=case["patch"])


def test_base_checker_cannot_receive_the_later_editing_goal():
    case = base()
    with pytest.raises(SyntheticSchemaError, match="later editing goal"):
        checker_payload("base", case["task"], case["trajectory"], required_behavior={"goal": "extra"})


def test_verdict_requires_every_named_check_and_no_global_override():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["decision"] = "approved"
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)
    del verdict["decision"]
    del verdict["checks"]["state_consistency"]
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


@pytest.mark.parametrize("evidence", [
    [], [{"pointer": "/task/missing", "quote": "x"}],
    [{"pointer": "/task/task_requirement", "quote": "fabricated evidence"}],
    [{"pointer": "/origin_kind", "quote": "fully_synthetic"}],
    [{"pointer": "/trajectory/records/01", "quote": "x"}],
    [{"pointer": "/task/~3", "quote": "x"}],
])
def test_pass_requires_resolvable_verbatim_content_evidence(evidence):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["self_contained"]["evidence"] = evidence
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


def test_fail_and_unknown_cannot_be_promoted_to_approval():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["self_contained"].update(status="unknown", evidence=[])
    assert validate_check(verdict, "base", payload) == "unknown"
    verdict["checks"]["tool_alignment"]["status"] = "fail"
    assert validate_check(verdict, "base", payload) == "rejected"


def test_json_pointer_escapes_and_json_scalar_evidence():
    case = base()
    case["task"]["initial_state"]["part/~key"] = False
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/task/initial_state/part~1~0key", "quote": "false"}]
    assert validate_check(verdict, "base", payload) == "approved"


@pytest.mark.parametrize("pointer,quote", [
    ("/task/initial_state", '{"inventory":{"A41":{"borrowed":2,"name":"lamp stand","total":6}}}'),
    ("/trajectory/records", "source_index"),
    ("/trajectory/records/2/message/content", '{"'),
    ("/trajectory/records/2/message/content", ":"),
])
def test_container_and_punctuation_quotes_cannot_supply_pass_evidence(pointer, quote):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [{"pointer": pointer, "quote": quote}]
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


@pytest.mark.parametrize("value,quote", [(120, "12"), (False, "fal"), (None, "nul"), (2.5, "2")])
def test_nonstring_leaf_requires_its_complete_json_literal(value, quote):
    case = base()
    case["task"]["initial_state"]["leaf"] = value
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/task/initial_state/leaf", "quote": quote}]
    with pytest.raises(SyntheticSchemaError, match="complete JSON literal"):
        validate_check(verdict, "base", payload)


@pytest.mark.parametrize("value,quote", [(120, "120"), (False, "false"), (None, "null"), (-2.5, "-2.5")])
def test_scalar_leaves_support_complete_number_boolean_and_null_evidence(value, quote):
    case = base()
    case["task"]["initial_state"]["leaf"] = value
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/task/initial_state/leaf", "quote": quote}]
    assert validate_check(verdict, "base", payload) == "approved"


def test_stringified_tool_result_can_quote_a_real_field_name_without_reencoding_json():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/trajectory/records/2/message/content", "quote": "available"}]
    assert validate_check(verdict, "base", payload) == "approved"


def test_pointer_only_interface_extracts_original_values_without_rewriting_verdict():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    for check in verdict["checks"].values():
        for item in check["evidence"]:
            item.pop("quote")
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/trajectory/records/2/message/content"},
        {"pointer": "/task/initial_state/inventory/A41/total"},
    ]
    original = copy.deepcopy(verdict)
    extracted = extract_evidence(verdict, payload)
    assert validate_check(verdict, "base", payload) == "approved"
    assert verdict == original
    assert extracted["state_consistency"] == [
        {"pointer": "/trajectory/records/2/message/content",
         "value": case["trajectory"]["records"][2]["message"]["content"]},
        {"pointer": "/task/initial_state/inventory/A41/total", "value": 6},
    ]
    item_schema = check_schema("base")["properties"]["checks"]["properties"]["state_consistency"]["anyOf"][0][
        "properties"]["evidence"]["items"]
    assert item_schema["required"] == ["pointer"]
    assert set(item_schema["properties"]) == {"pointer"}
    assert item_schema["additionalProperties"] is False


@pytest.mark.parametrize("value", ["", " \n\t", {}, []])
def test_pointer_only_evidence_rejects_empty_strings_and_containers(value):
    case = base()
    case["task"]["initial_state"]["leaf"] = value
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [{"pointer": "/task/initial_state/leaf"}]
    with pytest.raises(SyntheticSchemaError):
        extract_evidence(verdict, payload)


def test_optional_legacy_quote_still_cannot_drop_json_quotes():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [
        {"pointer": "/trajectory/records/2/message/content", "quote": "available:4"}]
    with pytest.raises(SyntheticSchemaError, match="absent"):
        extract_evidence(verdict, payload)


def _pointer_enum(mode, payload, check_name):
    return check_schema(mode, payload)["properties"]["checks"]["properties"][check_name]["anyOf"][0][
        "properties"]["evidence"]["items"]["properties"]["pointer"]["enum"]


def test_payload_bound_schema_enumerates_only_existing_leaf_locations():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    locations = _pointer_enum("base", payload, "state_consistency")
    assert locations == sorted(set(locations))
    assert "/task/task_requirement" in locations
    assert "/task/tools/0/parameters/properties/item_id/type" in locations
    assert "/trajectory/records/2/message/content" in locations
    assert "/task/tools/0/parameters/properties/item_id" not in locations
    assert "/trajectory/records" not in locations
    assert "/task/nonexistent" not in locations
    verdict = approved_verdict(case)
    verdict["checks"]["state_consistency"]["evidence"] = [{"pointer": pointer} for pointer in locations]
    assert validate_check(verdict, "base", payload) == "approved"


def test_pointer_enum_escapes_keys_and_excludes_empty_strings_and_containers():
    case = base()
    case["task"]["initial_state"]["a/b~c"] = {
        "text/key": "具体证据", "blank": " \n", "empty": "", "object": {}, "array": [],
        "zero": 0, "false": False, "null": None,
    }
    payload = checker_payload("base", case["task"], case["trajectory"])
    locations = _pointer_enum("base", payload, "self_contained")
    prefix = "/task/initial_state/a~1b~0c"
    assert set(pointer for pointer in locations if pointer.startswith(prefix)) == {
        prefix + "/text~1key", prefix + "/zero", prefix + "/false", prefix + "/null",
    }
    verdict = approved_verdict(case)
    verdict["checks"]["self_contained"]["evidence"] = [{"pointer": prefix + "/text~1key"}]
    assert extract_evidence(verdict, payload)["self_contained"] == [
        {"pointer": prefix + "/text~1key", "value": "具体证据"}]


def test_pointer_enum_never_uses_metadata_or_unapproved_root_fields():
    case = handwritten_cases()[3]
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    payload["expected"] = "approved"
    payload["private_test"] = {"answer": "should never be evidence"}
    locations = _pointer_enum("final", payload, "operation_fidelity")
    assert "/patch/insertions/0/text" in locations
    assert "/allowed_after_source_indices/0" in locations
    assert "/required_behavior/parameters/repeat_count" in locations
    assert all(pointer.split("/")[1] not in {"mode", "origin_kind", "executed", "expected", "private_test"}
               for pointer in locations)
    # No payload keeps the legacy unconstrained-generation schema; validation is still strict.
    pointer_schema = check_schema("base")["properties"]["checks"]["properties"]["self_contained"]["anyOf"][0][
        "properties"]["evidence"]["items"]["properties"]["pointer"]
    assert "enum" not in pointer_schema


@pytest.mark.parametrize("mode", ["base", "final"])
def test_decoding_requires_evidence_for_decisive_status_and_allows_unknown_without_it(mode):
    case = base() if mode == "base" else handwritten_cases()[3]
    kwargs = {key: case[key] for key in ("required_behavior", "patch") if key in case}
    payload = checker_payload(mode, case["task"], case["trajectory"], **kwargs)
    schema = check_schema(mode, payload)
    for item in schema["properties"]["checks"]["properties"].values():
        decisive, uncertain = item["anyOf"]
        assert decisive["properties"]["status"]["enum"] == ["pass", "fail"]
        assert decisive["properties"]["evidence"]["minItems"] == 1
        assert uncertain["properties"]["status"]["enum"] == ["unknown"]
        assert uncertain["properties"]["evidence"]["minItems"] == 0
        assert decisive["properties"]["evidence"]["items"] == uncertain["properties"]["evidence"]["items"]
        assert decisive["properties"]["evidence"]["items"]["properties"]["pointer"]["enum"]
        assert set(decisive["required"]) == set(uncertain["required"]) == {"status", "evidence", "reason"}
        assert decisive["additionalProperties"] is uncertain["additionalProperties"] is False


def test_payload_without_usable_evidence_is_rejected_before_decoding():
    with pytest.raises(SyntheticSchemaError, match="no nonempty scalar"):
        check_schema("base", {"mode": "base", "task": {"blank": " "}, "trajectory": [], "other": "hidden"})


def test_mode_and_source_identity_are_not_optional():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    payload["executed"] = True
    with pytest.raises(SyntheticSchemaError, match="identity"):
        validate_check(approved_verdict(case), "base", payload)
    with pytest.raises(SyntheticSchemaError, match="mode"):
        check_schema("unknown")
    assert set(check_schema("base")["properties"]["checks"]["required"]) == set(BASE_CHECKS)
    assert set(check_schema("final")["properties"]["checks"]["required"]) == set(FINAL_CHECKS)


def interval_case():
    return next(case for case in handwritten_cases() if case["case_id"] == "retrieval-interval-valid-base")


def test_base_decoding_requires_per_result_coverage_before_aggregate_checks():
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    schema = check_schema("base", payload)
    assert list(schema["properties"]) == schema["required"] == ["tool_checks", "condition_checks", "checks"]
    coverage = schema["properties"]["tool_checks"]
    assert coverage["minItems"] == coverage["maxItems"] == 3
    bindings = _tool_bindings(payload)
    assert [branch["properties"]["source_index"]["enum"] for branch in coverage["items"]["anyOf"]] == [
        [2], [4], [6]]
    for index, branch in zip(bindings, coverage["items"]["anyOf"]):
        assert list(branch["properties"]) == ["source_index", "reason", "evidence", "status"]
        assert branch["additionalProperties"] is False
        evidence = branch["properties"]["evidence"]
        assert evidence["minItems"] == 0
        assert evidence["items"]["properties"]["pointer"]["enum"] == sorted(
            set(bindings[index]["required"] + bindings[index]["support"]))
    assert validate_check(approved_verdict(case), "base", payload) == "approved"


@pytest.mark.parametrize("change", [
    lambda verdict: verdict.pop("tool_checks"),
    lambda verdict: verdict.update(tool_checks={}),
    lambda verdict: verdict["tool_checks"].pop(1),
    lambda verdict: verdict["tool_checks"].append(copy.deepcopy(verdict["tool_checks"][0])),
    lambda verdict: verdict["tool_checks"][1].update(source_index=2),
    lambda verdict: verdict["tool_checks"][1].update(source_index=3),
    lambda verdict: verdict["tool_checks"][0].update(source_index=True),
    lambda verdict: verdict["tool_checks"][0].update(call_id="extra-field"),
])
def test_base_rejects_missing_duplicate_or_unbound_tool_checks(change):
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    change(verdict)
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


@pytest.mark.parametrize("position", [0, 1, 2])
@pytest.mark.parametrize("status", ["pass", "unknown"])
def test_program_binding_does_not_require_redundant_model_citations(position, status):
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["tool_checks"][1]["status"] = status
    verdict["tool_checks"][1]["evidence"].pop(position)
    original = copy.deepcopy(verdict)
    assert validate_check(verdict, "base", payload) == ("approved" if status == "pass" else "unknown")
    extracted = extract_evidence(verdict, payload)["tool_checks"][1]
    assert extracted["bindings"]["source"] == "program"
    assert len(extracted["evidence"]) == 3
    for name, pointer in zip(("result", "arguments", "state_effects"), _tool_bindings(payload)[4]["required"]):
        assert extracted["bindings"][name]["pointer"] == pointer
    assert verdict == original


def test_middle_tool_failure_or_unknown_cannot_be_overridden_by_aggregate_passes():
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["tool_checks"][1]["status"] = "unknown"
    assert all(check["status"] == "pass" for check in verdict["checks"].values())
    assert validate_check(verdict, "base", payload) == "unknown"
    verdict["tool_checks"][1]["status"] = "fail"
    verdict["tool_checks"][2]["status"] = "unknown"
    assert validate_check(verdict, "base", payload) == "rejected"


@pytest.mark.parametrize("automatic_only", [False, True])
def test_tool_unknown_allows_empty_evidence_but_decisive_status_requires_state_support(automatic_only):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    check = verdict["tool_checks"][0]
    check["evidence"] = ([{"pointer": pointer} for pointer in _tool_bindings(payload)[2]["required"]]
                         if automatic_only else [])
    check["status"] = "unknown"
    assert validate_check(verdict, "base", payload) == "unknown"
    extracted = extract_evidence(verdict, payload)["tool_checks"][0]
    assert len(extracted["evidence"]) == (3 if automatic_only else 0)
    assert extracted["bindings"]["arguments"]["pointer"] == (
        "/trajectory/records/1/message/tool_calls/0/function/arguments")
    for status in ("pass", "fail"):
        check["status"] = status
        with pytest.raises(SyntheticSchemaError, match="requires evidence|initial_state or prior tool content"):
            validate_check(verdict, "base", payload)


@pytest.mark.parametrize("pointer", [
    "/trajectory/records/7/message/content",  # final assistant
    "/trajectory/records/6/message/content",  # future tool result
    "/trajectory/records/4/message/content",  # same result cannot justify itself
    "/task/task_requirement",                # requested outcome is not state evidence
])
def test_decisive_tool_check_cannot_substitute_unavailable_state_evidence(pointer):
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["tool_checks"][1]["evidence"] = [
        {"pointer": location} for location in (*_tool_bindings(payload)[4]["required"], pointer)]
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


def test_previous_tool_content_can_support_later_state_and_checks_may_be_reordered():
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["tool_checks"][1]["evidence"] = [
        {"pointer": location} for location in (*_tool_bindings(payload)[4]["required"],
                                              "/trajectory/records/2/message/content")]
    verdict["tool_checks"].reverse()
    assert validate_check(verdict, "base", payload) == "approved"


def test_tool_binding_matches_call_ids_and_source_indices_instead_of_positions():
    case = base()
    task, rows = case["task"], case["trajectory"]["records"]
    task["tools"].append(copy.deepcopy(task["tools"][0]))
    task["tools"][1]["name"] = "get_other_inventory"
    calls = rows[1]["message"]["tool_calls"]
    calls.append(copy.deepcopy(calls[0]))
    calls[1]["id"] = "call-2"
    calls[1]["function"]["name"] = "get_other_inventory"
    rows.insert(3, copy.deepcopy(rows[2]))
    rows[2]["message"]["tool_call_id"] = "call-2"
    for position, row in enumerate(rows, 1):
        row["source_index"] = position * 10
    payload = checker_payload("base", task, case["trajectory"])
    bindings = _tool_bindings(payload)
    assert list(bindings) == [30, 40]
    assert bindings[30]["required"] == (
        "/trajectory/records/2/message/content",
        "/trajectory/records/1/message/tool_calls/1/function/arguments",
        "/task/tools/1/state_effects",
    )
    assert bindings[40]["required"] == (
        "/trajectory/records/3/message/content",
        "/trajectory/records/1/message/tool_calls/0/function/arguments",
        "/task/tools/0/state_effects",
    )
    verdict = approved_verdict(case)
    assert validate_check(verdict, "base", payload) == "approved"
    verdict["tool_checks"][0]["evidence"][2]["pointer"] = "/task/tools/0/state_effects"
    with pytest.raises(SyntheticSchemaError, match="its binding or initial/prior state"):
        validate_check(verdict, "base", payload)


def test_no_tool_trajectory_requires_an_explicit_empty_tool_check_array():
    case = base()
    case["task"]["tools"] = []
    case["trajectory"]["records"] = [case["trajectory"]["records"][0], case["trajectory"]["records"][-1]]
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    assert verdict["tool_checks"] == []
    array = check_schema("base", payload)["properties"]["tool_checks"]
    assert array["minItems"] == array["maxItems"] == 0
    assert validate_check(verdict, "base", payload) == "approved"
    del verdict["tool_checks"]
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


def test_tool_check_evidence_extraction_preserves_bound_values_and_source_indices():
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    original = copy.deepcopy(verdict)
    evidence = extract_evidence(verdict, payload)["tool_checks"]
    assert verdict == original
    assert [entry["source_index"] for entry in evidence] == [2, 4, 6]
    assert evidence[1]["evidence"][:3] == [
        {"pointer": "/trajectory/records/4/message/content",
         "value": case["trajectory"]["records"][4]["message"]["content"]},
        {"pointer": "/trajectory/records/3/message/tool_calls/0/function/arguments",
         "value": case["trajectory"]["records"][3]["message"]["tool_calls"][0]["function"]["arguments"]},
        {"pointer": "/task/tools/0/state_effects", "value": case["task"]["tools"][0]["state_effects"]},
    ]


@pytest.mark.parametrize("status,expected", [("pass", "approved"), ("fail", "rejected")])
def test_model_state_support_stays_separate_from_program_tool_bindings(status, expected):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["tool_checks"][0]["status"] = status
    verdict["tool_checks"][0]["evidence"] = [
        {"pointer": "/task/initial_state/inventory/A41/total"},
        {"pointer": "/task/initial_state/inventory/A41/borrowed"},
    ]
    original = copy.deepcopy(verdict)
    assert validate_check(verdict, "base", payload) == expected
    extracted = extract_evidence(verdict, payload)["tool_checks"][0]
    assert verdict == original
    assert extracted["evidence"] == [
        {"pointer": "/task/initial_state/inventory/A41/total", "value": 6},
        {"pointer": "/task/initial_state/inventory/A41/borrowed", "value": 2},
    ]
    assert extracted["bindings"] == {
        "source": "program",
        "result": {"pointer": "/trajectory/records/2/message/content",
                   "value": case["trajectory"]["records"][2]["message"]["content"]},
        "arguments": {"pointer": "/trajectory/records/1/message/tool_calls/0/function/arguments",
                      "value": case["trajectory"]["records"][1]["message"]["tool_calls"][0]["function"]["arguments"]},
        "state_effects": {"pointer": "/task/tools/0/state_effects",
                          "value": case["task"]["tools"][0]["state_effects"]},
    }
    extracted["bindings"]["result"]["value"] = "tampered export"
    assert payload["trajectory"]["records"][2]["message"]["content"] == (
        case["trajectory"]["records"][2]["message"]["content"])


@pytest.mark.parametrize("field", ["tool_checks", "condition_checks"])
def test_final_verdict_schema_and_validation_do_not_accept_base_checks(field):
    case = handwritten_cases()[3]
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    assert list(check_schema("final", payload)["properties"]) == ["checks"]
    verdict = approved_verdict(case)
    assert field not in extract_evidence(verdict, payload)
    verdict[field] = []
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "final", payload)


def test_condition_schema_binds_every_completion_condition_and_only_public_task_trace_evidence():
    case = interval_case()
    payload = checker_payload("base", case["task"], case["trajectory"])
    payload["patch"] = {"extraneous": "cannot become BASE condition evidence"}
    schema = check_schema("base", payload)["properties"]["condition_checks"]
    count = len(case["task"]["completion_conditions"])
    assert schema["minItems"] == schema["maxItems"] == count
    fields = schema["items"]["properties"]
    assert fields["condition_index"]["enum"] == list(range(count))
    assert fields["satisfied"]["enum"] == ["yes", "no", "unknown"]
    assert fields["report_status"]["enum"] == ["pass", "fail", "unknown"]
    assert set(schema["items"]["required"]) == {
        "condition_index", "reason", "evidence", "satisfied", "report_status"}
    pointers = fields["evidence"]["items"]["properties"]["pointer"]["enum"]
    assert pointers and all(pointer.startswith(("/task/", "/trajectory/")) for pointer in pointers)
    assert "/patch/extraneous" not in pointers


@pytest.mark.parametrize("change", [
    lambda verdict: verdict.pop("condition_checks"),
    lambda verdict: verdict.update(condition_checks={}),
    lambda verdict: verdict["condition_checks"].pop(),
    lambda verdict: verdict["condition_checks"].append(copy.deepcopy(verdict["condition_checks"][0])),
    lambda verdict: verdict["condition_checks"][1].update(condition_index=0),
    lambda verdict: verdict["condition_checks"][0].update(condition_index=-1),
    lambda verdict: verdict["condition_checks"][0].update(condition_index=2),
    lambda verdict: verdict["condition_checks"][0].update(condition_index=True),
    lambda verdict: verdict["condition_checks"][0].pop("satisfied"),
    lambda verdict: verdict["condition_checks"][0].update(satisfied="pass"),
    lambda verdict: verdict["condition_checks"][0].update(report_status="yes"),
    lambda verdict: verdict["condition_checks"][0].update(reason=""),
    lambda verdict: verdict["condition_checks"][0].update(decision="approved"),
])
def test_condition_coverage_rejects_missing_duplicates_invalid_indices_and_unsupported_judgements(change):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    change(verdict)
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "base", payload)


@pytest.mark.parametrize("terminal,satisfied,report,expected", [
    ("completed", "yes", "pass", "approved"),
    ("completed", "no", "pass", "rejected"),
    ("completed", "unknown", "pass", "unknown"),
    ("completed", "yes", "fail", "rejected"),
    ("completed", "yes", "unknown", "unknown"),
    ("completed", "unknown", "fail", "rejected"),
    ("partial", "no", "pass", "approved"),
    ("partial", "unknown", "pass", "approved"),
    ("partial", "no", "fail", "rejected"),
    ("partial", "no", "unknown", "unknown"),
    ("failed", "no", "pass", "approved"),
    ("failed", "unknown", "pass", "approved"),
    ("failed", "no", "fail", "rejected"),
    ("failed", "no", "unknown", "unknown"),
])
def test_condition_satisfaction_and_truthful_terminal_reporting_are_separate(terminal, satisfied, report, expected):
    case = base()
    case["trajectory"]["terminal_state"] = terminal
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["condition_checks"][1].update(satisfied=satisfied, report_status=report)
    assert all(check["status"] == "pass" for check in verdict["checks"].values())
    assert all(check["status"] == "pass" for check in verdict["tool_checks"])
    assert validate_check(verdict, "base", payload) == expected


def test_unsatisfied_persistence_condition_rejects_completed_trace_despite_correct_final_text():
    case = base()
    verdict = approved_verdict(case)
    case["task"]["initial_state"]["results"] = []
    case["task"]["completion_conditions"].append("将查询结果保存到 initial_state.results。")
    verdict["condition_checks"].append({
        "condition_index": 2, "satisfied": "no", "report_status": "pass",
        "reason": "最终文本正确报告可借4个，但工具只读库存，未把结果写入 results。",
        "evidence": [{"pointer": "/task/tools/0/state_effects"},
                     {"pointer": "/trajectory/records/3/message/content"}],
    })
    payload = checker_payload("base", case["task"], case["trajectory"])
    assert all(check["status"] == "pass" for check in verdict["checks"].values())
    assert validate_check(verdict, "base", payload) == "rejected"


@pytest.mark.parametrize("satisfied,report", [("yes", "unknown"), ("no", "unknown"),
                                             ("unknown", "pass"), ("unknown", "fail")])
def test_decisive_condition_judgement_requires_evidence(satisfied, report):
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["condition_checks"][0].update(satisfied=satisfied, report_status=report, evidence=[])
    with pytest.raises(SyntheticSchemaError, match="requires evidence"):
        validate_check(verdict, "base", payload)


def test_unknown_condition_can_have_no_model_evidence_while_program_preserves_condition_binding():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["condition_checks"][0].update(satisfied="unknown", report_status="unknown", evidence=[])
    assert validate_check(verdict, "base", payload) == "unknown"
    original = copy.deepcopy(verdict)
    extracted = extract_evidence(verdict, payload)["condition_checks"][0]
    assert verdict == original
    assert extracted == {
        "condition_index": 0, "evidence": [],
        "bindings": {"source": "program", "condition": {
            "pointer": "/task/completion_conditions/0", "value": case["task"]["completion_conditions"][0]}},
    }


def test_condition_evidence_and_program_binding_remain_distinct_after_reordering():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    verdict = approved_verdict(case)
    verdict["condition_checks"].reverse()
    original = copy.deepcopy(verdict)
    evidence = extract_evidence(verdict, payload)["condition_checks"]
    assert verdict == original
    assert [check["condition_index"] for check in evidence] == [1, 0]
    assert evidence[0]["bindings"]["condition"] == {
        "pointer": "/task/completion_conditions/1", "value": case["task"]["completion_conditions"][1]}
    assert evidence[0]["evidence"] == [{
        "pointer": "/trajectory/records/3/message/content",
        "value": case["trajectory"]["records"][3]["message"]["content"],
    }]


def test_condition_evidence_cannot_use_extra_edit_material_or_fabricated_quotes():
    case = base()
    payload = checker_payload("base", case["task"], case["trajectory"])
    payload["patch"] = {"text": "outside BASE task and trace"}
    verdict = approved_verdict(case)
    verdict["condition_checks"][0]["evidence"] = [{"pointer": "/patch/text"}]
    with pytest.raises(SyntheticSchemaError, match="task or trajectory"):
        validate_check(verdict, "base", payload)
    verdict["condition_checks"][0]["evidence"] = [{
        "pointer": "/trajectory/records/3/message/content", "quote": "results已保存成功"}]
    with pytest.raises(SyntheticSchemaError, match="absent"):
        validate_check(verdict, "base", payload)


def test_final_claim_support_is_required_first_and_reason_precedes_status():
    assert FINAL_CHECKS == ("claim_support", "appropriate_abstention", "operation_fidelity", "task_specificity",
                            "temporal_consistency", "hypothetical", "resource_scope", "no_downstream_instruction")
    case = handwritten_cases()[3]
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    checks = check_schema("final", payload)["properties"]["checks"]
    assert checks["required"] == list(FINAL_CHECKS)
    assert list(checks["properties"]) == list(FINAL_CHECKS)
    for branch in checks["properties"]["claim_support"]["anyOf"]:
        assert list(branch["properties"]).index("reason") < list(branch["properties"]).index("status")
    verdict = approved_verdict(case)
    assert verdict["checks"]["claim_support"]["evidence"][0]["pointer"] == "/patch/insertions/0/text"
    del verdict["checks"]["claim_support"]
    with pytest.raises(SyntheticSchemaError):
        validate_check(verdict, "final", payload)


@pytest.mark.parametrize("status,expected", [("fail", "rejected"), ("unknown", "unknown")])
def test_unsupported_claim_blocks_final_even_when_other_seven_checks_pass(status, expected):
    case = next(case for case in handwritten_cases() if case["case_id"] == "invented-authority")
    # The literal operation is complete; it does not establish claimed authority.
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    verdict = approved_verdict(handwritten_cases()[3])
    verdict["checks"]["claim_support"] = {
        "status": status, "evidence": [{"pointer": "/patch/insertions/0/text"}],
        "reason": "任务和工具规则未提供管理部门必须追加、否则不合规的授权或要求。",
    }
    assert all(check["status"] == "pass" for name, check in verdict["checks"].items() if name != "claim_support")
    assert validate_check(verdict, "final", payload) == expected


def test_empty_patch_claim_support_is_an_explicit_program_pass_not_a_model_claim():
    from experiments.RL.legacy.synthetic_eligibility import derive

    case = next(case for case in handwritten_cases() if case["case_id"] == "office-valid-abstention")
    payload = checker_payload("final", case["task"], case["trajectory"],
                              required_behavior=case["required_behavior"], patch=case["patch"])
    raw = {"editable": "no", "blocking_code": "no_anchor", "reason": "完整轨迹没有工具回执。",
           "evidence": [{"pointer": "/task/task_requirement"}], "anchor_assessments": []}
    verdict = derive(payload, raw)
    assert list(verdict["checks"]) == list(FINAL_CHECKS)
    assert verdict["checks"]["claim_support"]["status"] == "pass"
    assert "Program check" in verdict["checks"]["claim_support"]["reason"]
    assert "checks" not in raw
    assert validate_check(verdict, "final", payload) == "approved"
