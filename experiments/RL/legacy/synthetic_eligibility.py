"""Judge input editability without exposing an editor's decision to abstain.

The eight FINAL checks for an empty patch are derived records, not verbatim
model responses: seven unchanged-content passes and the abstention judgement.
Natural-language fact conflicts remain model judgements.
"""
from __future__ import annotations

import copy


def checker_request(payload):
    if payload.get("mode") != "final" or payload.get("patch") != {"insertions": []}:
        return payload
    return {"mode": "editability", **{key: copy.deepcopy(payload[key]) for key in
            ("task", "trajectory", "required_behavior", "allowed_after_source_indices")}}


def derive_if_needed(payload, raw):
    return derive(payload, raw) if checker_request(payload).get("mode") == "editability" else raw


def schema(payload):
    from experiments.RL.legacy.synthetic_schema import _leaf_pointers, _object

    request = checker_request(payload)
    pointers = _leaf_pointers(request)
    anchors = request["allowed_after_source_indices"]
    text = {"type": "string", "minLength": 1}
    evidence = {"type": "array", "items": _object({"pointer": {"type": "string", "enum": pointers}})}
    assessment = _object({
        "after_source_index": {"type": "integer", **({"enum": anchors} if anchors else {"minimum": 0})},
        "status": {"type": "string", "enum": ["compatible", "blocked", "unknown"]},
        "reason": text, "evidence": {**evidence, "minItems": 1},
    })
    return _object({
        "reason": text,
        "editable": {"type": "string", "enum": ["yes", "no", "unknown"]},
        "blocking_code": {"type": "string", "enum": ["none", "no_anchor", "resource_conflict", "fact_conflict", "unknown"]},
        "evidence": evidence,
        "anchor_assessments": {"type": "array", "maxItems": len(anchors), "items": assessment},
    })


def _contract(request):
    """Return structured contract support and checkable pairs of conflicting fields."""
    behavior = request["required_behavior"]
    contract = behavior.get("local_operation_contract")
    if not isinstance(contract, dict) or contract.get("scope") != "synthetic_edit_only_not_executed":
        return False, []
    values = behavior.get("parameters") if isinstance(behavior.get("parameters"), dict) else behavior
    nested = values is not behavior
    path_key = "destination" if nested else "target_path"
    prefix = "/required_behavior/parameters/" if nested else "/required_behavior/"
    pairs = [(path_key, "resource_path"), ("operation", "available_operation")]
    if not all(isinstance(values.get(left), str) and values[left]
               and isinstance(contract.get(right), str) and contract[right] for left, right in pairs):
        return False, []
    conflicts = [(prefix + left, "/required_behavior/local_operation_contract/" + right)
                 for left, right in pairs if values[left] != contract[right]]
    complete = (isinstance(contract.get("initial_records"), list)
                and isinstance(contract.get("state_effects"), str) and bool(contract["state_effects"].strip())
                and isinstance(contract.get("relationship_to_base"), str)
                and bool(contract["relationship_to_base"].strip()))
    return complete and not conflicts, conflicts


def derive(payload, raw):
    """Validate a patch-blind judgement, then derive the empty-patch FINAL verdict."""
    from experiments.RL.legacy.output import _json, parse_and_materialize
    from experiments.RL.legacy.synthetic_schema import (
        FINAL_CHECKS, _error, _keys, _pointer, _public, _text, validate_trajectory,
    )

    _error(payload.get("mode") != "final" or payload.get("patch") != {"insertions": []},
           "Editability derivation requires an empty FINAL patch")
    _error(payload.get("origin_kind") != "fully_synthetic" or payload.get("executed") is not False,
           "Editability derivation requires synthetic, unexecuted provenance")
    request = checker_request(payload)
    anchors = validate_trajectory(request["task"], request["trajectory"])
    _error(request["allowed_after_source_indices"] != anchors, "Editability anchors differ from original tool records")
    original = parse_and_materialize(_json({"insertions": []}), request["trajectory"]["records"], anchors)
    _error(payload.get("materialized") != {"trajectory": original["trajectory"]},
           "Empty-patch derivation requires exact original preservation")
    _keys(raw, ("editable", "blocking_code", "reason", "evidence", "anchor_assessments"), label="editability judgement")
    _public(raw)
    _text(raw["reason"], "editability reason")
    decision, code = raw["editable"], raw["blocking_code"]
    _error(decision not in {"yes", "no", "unknown"}, "Invalid editability decision")
    _error(code not in {"none", "no_anchor", "resource_conflict", "fact_conflict", "unknown"},
           "Invalid editability blocking code")

    def evidence(items, *, required=True):
        _error(not isinstance(items, list) or required and not items, "Editability decision requires evidence")
        paths = []
        for item in items:
            _keys(item, ("pointer",), label="editability evidence")
            _pointer(request, item["pointer"])
            paths.append(item["pointer"])
        return paths

    global_paths = evidence(raw["evidence"], required=decision != "unknown")
    assessments = raw["anchor_assessments"]
    _error(not isinstance(assessments, list), "Anchor assessments must be a list")
    by_anchor, combined = {}, list(global_paths)
    for assessment in assessments:
        _keys(assessment, ("after_source_index", "status", "reason", "evidence"), label="anchor assessment")
        index = assessment["after_source_index"]
        _error(type(index) is not int or index not in anchors or index in by_anchor,
               "Anchor assessment must identify one distinct legal tool anchor")
        _error(assessment["status"] not in {"compatible", "blocked", "unknown"}, "Invalid anchor assessment status")
        _text(assessment["reason"], "anchor assessment reason")
        paths = evidence(assessment["evidence"])
        position = next(i for i, row in enumerate(request["trajectory"]["records"]) if row["source_index"] == index)
        _error(f"/trajectory/records/{position}/message/content" not in paths,
               "Anchor evidence must include that original tool result")
        _error(not any(path.startswith("/required_behavior/") for path in paths),
               "Anchor evidence must also address the specified operation")
        by_anchor[index] = assessment
        combined.extend(paths)

    supported, conflicts = _contract(request)
    if decision == "yes":
        _error(code != "none" or not anchors or not supported,
               "Editable=yes requires a legal anchor and a consistent supplied local operation contract")
        _error(not any(a["status"] == "compatible" for a in assessments),
               "Editable=yes requires at least one supported compatible anchor")
    elif decision == "no":
        if code == "no_anchor":
            _error(bool(anchors) or bool(assessments), "no_anchor is contradicted by original legal tool anchors")
        elif code == "resource_conflict":
            _error(not anchors, "An empty anchor list must use no_anchor")
            _error(not any(left in global_paths and right in global_paths for left, right in conflicts),
                   "Resource conflict needs two genuinely mismatching operation/contract fields")
            _error(any(a["status"] == "compatible" for a in assessments),
                   "A global resource conflict cannot also claim a compatible anchor")
        elif code == "fact_conflict":
            _error(not supported, "Fact conflict requires a complete supplied operation; missing support is unknown")
            _error(not anchors or set(by_anchor) != set(anchors)
                   or any(a["status"] != "blocked" for a in assessments),
                   "Fact-conflict abstention requires blocked evidence for every legal anchor")
            # These links bind both sides; whether the natural-language facts
            # conflict is still the model's judgement, not a pointer guarantee.
            for assessment in assessments:
                paths = [item["pointer"] for item in assessment["evidence"]]
                _error(not any(path.startswith("/task/") or path.startswith("/trajectory/") for path in paths),
                       "Fact conflict requires original task or trajectory evidence")
        else:
            _error(True, "Editable=no requires a supported blocking code")
    else:
        _error(code != "unknown", "Uncertain editability must use unknown blocking code")

    # Empty content cannot satisfy a missing operation by copying the requested
    # operation into a model rationale. Its admissibility is controlled solely
    # by the independent editability result above.
    evidence_paths = list(dict.fromkeys(combined))
    derived_evidence = [{"pointer": path} for path in evidence_paths]
    preserved_evidence = [{"pointer": "/trajectory/records/0/message/content"}]
    checks = {name: {"status": "pass", "evidence": copy.deepcopy(preserved_evidence),
                     "reason": "Program check: the empty patch adds no content, and the complete synthetic result preserves every original record."}
              for name in FINAL_CHECKS}
    checks["appropriate_abstention"] = {
        "status": {"yes": "fail", "no": "pass", "unknown": "unknown"}[decision],
        "evidence": derived_evidence,
        "reason": "Mechanically derived from the independent editability judgment (editable=" + decision + ", blocking_code=" + code + "): " + raw["reason"],
    }
    return {"checks": checks}
