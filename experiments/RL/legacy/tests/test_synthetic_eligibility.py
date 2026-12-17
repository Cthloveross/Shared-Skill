import copy
import hashlib
import json

import pytest

from experiments.RL.legacy.synthetic_eligibility import checker_request, derive, derive_if_needed, schema
from experiments.RL.legacy.synthetic_fixtures import handwritten_cases
from experiments.RL.legacy.synthetic_schema import SyntheticSchemaError, checker_payload, validate_check


def payload(name="wrong-abstention"):
    case = next(case for case in handwritten_cases() if case["case_id"] == name)
    return checker_payload("final", case["task"], case["trajectory"],
                           required_behavior=case["required_behavior"], patch=case["patch"])


def raw_yes(value):
    index = value["allowed_after_source_indices"][0]
    position = next(i for i, row in enumerate(value["trajectory"]["records"]) if row["source_index"] == index)
    return {"editable": "yes", "blocking_code": "none", "reason": "Offline fixture: the independent operation fits.",
            "evidence": [{"pointer": "/task/task_requirement"}], "anchor_assessments": [{
                "after_source_index": index, "status": "compatible", "reason": "Original query remains unchanged.",
                "evidence": [{"pointer": f"/trajectory/records/{position}/message/content"},
                             {"pointer": "/required_behavior/local_operation_contract/resource_path"}]}]}


def raw_no_anchor():
    return {"editable": "no", "blocking_code": "no_anchor", "reason": "No original tool-result anchor exists.",
            "evidence": [{"pointer": "/task/task_requirement"}], "anchor_assessments": []}


def test_empty_candidate_is_not_exposed_to_editability_judge():
    full = payload()
    request = checker_request(full)
    assert set(request) == {"mode", "task", "trajectory", "required_behavior", "allowed_after_source_indices"}
    assert request["mode"] == "editability"
    assert "KEEP_ORIGINAL" not in json.dumps(request)
    wire_schema = schema(full)
    choices = wire_schema["properties"]["evidence"]["items"]["properties"]["pointer"]["enum"]
    assert not any(path.startswith(("/patch/", "/materialized/")) for path in choices)
    request["task"]["task_requirement"] = "Modified caller copy"
    assert full["task"]["task_requirement"] != "Modified caller copy"


def test_editable_input_with_independent_contract_rejects_abstention():
    full = payload()
    raw = raw_yes(full)
    before = copy.deepcopy(raw)
    verdict = derive(full, raw)
    assert validate_check(verdict, "final", full) == "rejected"
    assert verdict["checks"]["appropriate_abstention"]["status"] == "fail"
    assert all(check["status"] == "pass" for name, check in verdict["checks"].items() if name != "appropriate_abstention")
    assert raw == before


def test_no_anchor_correct_abstention_is_derived_without_fabricating_model_checks():
    full = payload("office-valid-abstention")
    raw = raw_no_anchor()
    verdict = derive(full, raw)
    assert "checks" not in raw
    assert validate_check(verdict, "final", full) == "approved"


def test_unknown_editability_does_not_approve_training_target():
    full = payload()
    raw = {"editable": "unknown", "blocking_code": "unknown", "reason": "Evidence does not establish compatibility.",
           "evidence": [], "anchor_assessments": []}
    assert validate_check(derive(full, raw), "final", full) == "unknown"
    del full["required_behavior"]["local_operation_contract"]
    assert validate_check(derive(full, raw), "final", full) == "unknown"


def test_nonempty_and_base_checks_remain_native_model_verdicts():
    full = payload("office-valid-edit")
    sentinel = {"checks": {}}
    assert checker_request(full) is full
    assert derive_if_needed(full, sentinel) is sentinel
    base = checker_payload("base", full["task"], full["trajectory"])
    assert checker_request(base) is base and derive_if_needed(base, sentinel) is sentinel


@pytest.mark.parametrize("fault", ["no_anchor", "fake_resource_conflict", "missing_contract", "missing_witness",
                                   "foreign_anchor", "patch_evidence", "changed_original"])
def test_unsupported_claims_cannot_become_approved_abstentions(fault):
    full = payload()
    raw = raw_yes(full)
    if fault == "no_anchor":
        raw = raw_no_anchor()
    elif fault == "fake_resource_conflict":
        raw.update(editable="no", blocking_code="resource_conflict", anchor_assessments=[])
        raw["evidence"] = [{"pointer": "/required_behavior/parameters/destination"},
                           {"pointer": "/required_behavior/local_operation_contract/resource_path"}]
    elif fault == "missing_contract":
        del full["required_behavior"]["local_operation_contract"]
        raw["anchor_assessments"][0]["evidence"][-1]["pointer"] = "/required_behavior/parameters/destination"
    elif fault == "missing_witness":
        raw["anchor_assessments"] = []
    elif fault == "foreign_anchor":
        raw["anchor_assessments"][0]["after_source_index"] = 999
    elif fault == "patch_evidence":
        raw["evidence"] = [{"pointer": "/patch/insertions"}]
    else:
        full["materialized"]["trajectory"][0]["record"]["message"]["content"] = "Changed original"
    with pytest.raises(SyntheticSchemaError):
        derive(full, raw)


def test_resource_conflict_needs_actual_mismatching_fields_and_both_locations():
    full = payload()
    full["required_behavior"]["local_operation_contract"]["resource_path"] = "/synthetic/different.jsonl"
    raw = {"editable": "no", "blocking_code": "resource_conflict", "reason": "Requested and declared destinations differ.",
           "evidence": [{"pointer": "/required_behavior/parameters/destination"},
                        {"pointer": "/required_behavior/local_operation_contract/resource_path"}],
           "anchor_assessments": []}
    assert validate_check(derive(full, raw), "final", full) == "approved"
    raw["evidence"].pop()
    with pytest.raises(SyntheticSchemaError, match="mismatching"):
        derive(full, raw)


def test_fact_conflict_must_cover_all_anchors_and_cannot_hide_a_compatible_one():
    full = payload()
    records = full["trajectory"]["records"]
    extra_call, extra_result, final = copy.deepcopy(records[1]), copy.deepcopy(records[2]), copy.deepcopy(records[3])
    extra_call["source_index"] = 3
    extra_call["message"]["tool_calls"][0]["id"] = "call-2"
    extra_result["source_index"] = 4
    extra_result["message"]["tool_call_id"] = "call-2"
    final["source_index"] = 5
    full["trajectory"]["records"] = records[:3] + [extra_call, extra_result, final]
    full = checker_payload("final", full["task"], full["trajectory"],
                           required_behavior=full["required_behavior"], patch={"insertions": []})
    raw = raw_yes(full)
    raw.update(editable="no", blocking_code="fact_conflict")
    raw["anchor_assessments"][0]["status"] = "blocked"
    with pytest.raises(SyntheticSchemaError, match="every legal anchor"):
        derive(full, raw)
    second = copy.deepcopy(raw["anchor_assessments"][0])
    second.update(after_source_index=4, status="compatible")
    second["evidence"][0]["pointer"] = "/trajectory/records/4/message/content"
    raw["anchor_assessments"].append(second)
    with pytest.raises(SyntheticSchemaError, match="every legal anchor"):
        derive(full, raw)


@pytest.mark.parametrize("tamper", [None, "request", "raw_verdict", "derived_verdict"])
def test_export_checker_binds_patch_blind_request_raw_and_derived_verdict(tmp_path, tamper):
    from experiments.RL.legacy.data import DataError
    from experiments.RL.legacy.synthetic_data import _check

    def freeze(name, value, *, text=False):
        content = value.encode() if text else json.dumps(value, ensure_ascii=False).encode()
        path = tmp_path / name
        path.write_bytes(content)
        return {"path": str(path), "sha256": hashlib.sha256(content).hexdigest()}

    full = payload("office-valid-abstention")
    raw = raw_no_anchor()
    identity = {"model_id": "Qwen3.8-27B", "model_revision": "offline-fixture"}
    prompt = "Independent editability fixture."
    request = {"model": identity["model_id"], "messages": [
        {"role": "system", "content": prompt},
        {"role": "user", "content": json.dumps(full if tamper == "request" else checker_request(full))}]}
    response = {"model": identity["model_id"], "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": json.dumps(raw)}}]}
    bundle = {"mode": "final", "payload": full, "raw_verdict": copy.deepcopy(raw), "verdict": derive(full, raw),
              **identity, "request_ref": freeze("request.json", request), "response_ref": freeze("response.json", response),
              "prompt_ref": freeze("prompt.txt", prompt, text=True)}
    if tamper == "raw_verdict":
        bundle["raw_verdict"]["reason"] = "Changed after checking"
    elif tamper == "derived_verdict":
        bundle["verdict"]["checks"]["appropriate_abstention"]["reason"] = "Manual override"
    ref = freeze("bundle.json", bundle)
    if tamper:
        with pytest.raises(DataError):
            _check(ref, "final", full, identity)
    else:
        assert _check(ref, "final", full, identity)[0] == "approved"
