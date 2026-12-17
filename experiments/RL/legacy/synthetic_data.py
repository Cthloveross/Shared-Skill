"""Bind synthetic editor labels to generation/check evidence; audit test overlap offline.

The lexical audit is a conservative filter, not proof that a model never saw a
benchmark. Only this module's isolated audit/finalize path reads the evaluation corpus.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import unicodedata

from experiments.RL.legacy.data import DataError, REVIEW_CHECKS, _json, _reference, _visible
from experiments.RL.legacy.output import _loads, parse_and_materialize, parse_anchored_text

PROTOCOL = "synthetic-local-edit-v1"
EXECUTION_PROTOCOL = "synthetic-local-edit-execution-v1"
COMPLETE_MODE = "complete-trajectory-json-v1"
COMPLETE_PROTOCOL = "synthetic-complete-trajectory-execution-v1"
EXECUTION_PROTOCOLS = {EXECUTION_PROTOCOL, COMPLETE_PROTOCOL}
PLAIN_INPUT_POLICY = "plain-task-context-v1"
AUDIT_SCHEMA = "synthetic-overlap-audit-v1"
AUDIT_POLICY = {"normalization": "nfkc-casefold-alnum-digits-v1", "shingle_size": 5,
                "jaccard_threshold": 0.7, "minimum_characters": 20}
REQUIRED_REFS = {"source_input", "source_task", "source_trajectory", "patch",
                 "materialized_trajectory", "base_check", "final_check"}
TASK_SEED_KEYS = {"domain", "capabilities", "complexity", "scenario_seed", "task_family_id"}


def _read(ref):
    return _loads(_reference(ref))


def _require(condition, message):
    if not condition:
        raise DataError(message)


def is_synthetic(record, frozen=None):
    """Do not allow an isolated removed/changed protocol flag to select legacy code."""
    for item in (record, frozen):
        if isinstance(item, dict) and (
            str(item.get("editing_protocol", "")).startswith("synthetic-")
            or "origin_kind" in item or "generation_refs" in item
            or "serving_model_ref" in item
            or (isinstance(item.get("review"), dict) and item["review"].get("reviewer_type") == "model-checker")
        ):
            return True
    return bool({"source_task", "base_check", "final_check", "behavior_check"}
                & set(record.get("source_refs", {})))


def _messages(request, prompt_ref):
    messages = request.get("messages")
    _require(isinstance(messages, list) and len(messages) == 2
             and all(isinstance(m, dict) and set(m) == {"role", "content"}
                     and isinstance(m["content"], str) for m in messages)
             and [m["role"] for m in messages] == ["system", "user"],
             "Synthetic generation requires exactly system/user messages")
    _require(messages[0]["content"] == _reference(prompt_ref).decode(),
             "Synthetic request system prompt differs from frozen prompt")
    value = _loads(messages[1]["content"])
    _visible(value)
    return value


def _exchange(bundle, identity):
    _require(isinstance(bundle, dict), "Missing generation/check exchange")
    request, response = _read(bundle.get("request_ref")), _read(bundle.get("response_ref"))
    _require(isinstance(request, dict) and isinstance(response, dict), "Invalid provider exchange")
    _require(request.get("model") == response.get("model") == identity["model_id"],
             "Synthetic exchange model differs from frozen identity")
    user = _messages(request, bundle.get("prompt_ref"))
    choices = response.get("choices")
    _require(isinstance(choices, list) and len(choices) == 1
             and isinstance(choices[0], dict) and choices[0].get("finish_reason") == "stop",
             "Synthetic exchange must contain one complete response")
    message = choices[0].get("message")
    _require(isinstance(message, dict) and isinstance(message.get("content"), str),
             "Synthetic exchange has no visible content")
    # Provider-private reasoning is not copied into inputs, targets or check evidence.
    return request, user, message["content"]


def _check(ref, mode, payload, identity):
    from experiments.RL.legacy.synthetic_eligibility import checker_request, derive
    from experiments.RL.legacy.synthetic_schema import extract_evidence, validate_check

    check = _read(ref)
    _require(isinstance(check, dict) and check.get("mode") == mode
             and check.get("payload") == payload, "Checker payload is not the exact current candidate")
    _require(all(check.get(k) == identity[k] for k in ("model_id", "model_revision")),
             "Checker identity differs from generation identity")
    _, user, text = _exchange(check, identity)
    expected_request = checker_request(payload)
    _require(user == expected_request, "Checker request differs from recorded payload")
    raw_verdict = _loads(text)
    verdict = derive(payload, raw_verdict) if expected_request.get("mode") == "editability" else raw_verdict
    if "raw_verdict" in check:
        _require(check["raw_verdict"] == raw_verdict, "Stored raw checker verdict differs from raw model response")
    _require(check.get("verdict") == verdict, "Checker verdict differs from raw model response")
    status = validate_check(verdict, mode, payload)
    if "evidence_values" in check:
        _require(check["evidence_values"] == extract_evidence(verdict, payload),
                 "Displayed checker evidence differs from the referenced source values")
    if mode == "base" and status == "approved":
        from experiments.RL.legacy.synthetic_state import request as state_request, validate as validate_state

        _require("completion_state_ref" in check, "Approved BASE requires an independent completion-state check")
        state = _read(check["completion_state_ref"])
        sanitized = state_request(payload)
        _require(isinstance(state, dict) and state.get("mode") == "completion_state"
                 and state.get("payload") == sanitized,
                 "Completion-state payload differs from the sanitized frozen trajectory")
        _require(all(state.get(key) == identity[key] for key in ("model_id", "model_revision")),
                 "Completion-state identity differs from generation identity")
        state_prompt = _reference(state.get("prompt_ref"))
        base_prompt = _reference(check.get("prompt_ref"))
        _require(state["prompt_ref"]["sha256"] == check["prompt_ref"]["sha256"] and state_prompt == base_prompt,
                 "Completion-state prompt differs from the frozen BASE checker prompt")
        _, state_user, state_text = _exchange(state, identity)
        _require(state_user == sanitized, "Completion-state request contains altered or unsanitized data")
        state_raw = _loads(state_text)
        _require(state.get("verdict") == state_raw,
                 "Completion-state verdict differs from its raw model response")
        if "raw_verdict" in state:
            _require(state["raw_verdict"] == state_raw,
                     "Stored raw completion-state verdict differs from its raw model response")
        status = validate_state(state_raw, payload)
    return status, check


def _identity(record):
    refs = record["source_refs"]
    return {"sample_id": record["sample_id"], "task_id": record["task_id"],
            "task_family_id": record["task_family_id"], "split": record["split"],
            "source_input_sha256": refs["source_input"]["sha256"],
            "task_sha256": refs["source_task"]["sha256"],
            "trajectory_sha256": refs["source_trajectory"]["sha256"]}


def validate_dedup_evidence(record):
    audit = _read(record["source_refs"].get("dedup_audit"))
    _require(isinstance(audit, dict) and audit.get("schema") == AUDIT_SCHEMA
             and audit.get("policy") == AUDIT_POLICY, "Missing supported independent overlap audit")
    _require(type(audit.get("test_entries")) is int and audit["test_entries"] > 0
             and isinstance(audit.get("test_manifest_sha256"), str)
             and re.fullmatch(r"[0-9a-f]{64}", audit["test_manifest_sha256"]),
             "Overlap audit must bind a nonempty frozen evaluation corpus")
    rows = audit.get("candidates")
    _require(isinstance(rows, list), "Invalid overlap audit candidate list")
    matches = [r for r in rows if isinstance(r, dict) and r.get("sample_id") == record["sample_id"]]
    _require(len(matches) == 1, "Overlap audit must contain the current sample exactly once")
    row = matches[0]
    _require(all(row.get(k) == v for k, v in _identity(record).items()),
             "Overlap audit is bound to a different source or split")
    _require(row.get("verdict") == "pass", "Potential evaluation/cross-split overlap is quarantined")


def _allocation(frozen, record, seed, identity):
    allocation = _read(frozen.get("allocation_ref"))
    _require(not (Path(frozen["allocation_ref"]["path"]).parent / "quarantine.json").exists(),
             "Quarantined collection cannot supply training or validation samples")
    expected_schema = "synthetic-development-v1" if record["split"] == "development" else "synthetic-collection-v1"
    _require(isinstance(allocation, dict) and allocation.get("schema") == expected_schema
             and allocation.get("calibration") is False
             and all(allocation.get(k) == identity[k] for k in ("model_id", "model_revision")),
             "Sources require a frozen non-calibration allocation matching their split")
    _require(allocation.get("model_input_policy") == frozen.get("model_input_policy"),
             "Model input policy differs from its frozen allocation")
    cases = allocation.get("cases")
    _require(isinstance(cases, list) and all(isinstance(c, dict) for c in cases),
             "Formal allocation requires assigned cases")
    assigned = [case for case in cases if case.get("case_id") == record["task_id"]]
    _require(len(assigned) == 1, "Formal task must have exactly one preassigned allocation")
    case = assigned[0]
    _require(case.get("split") == record["split"]
             and case.get("task_family_id") == record["task_family_id"]
             and {key: case.get(key) for key in seed} == seed,
             "Formal split, family or generation seed differs from its preassigned allocation")
    return allocation


def _single_user_binding(frozen, task_family_id, bundle):
    settings = _read(frozen.get("execution_config_ref"))
    single = settings.get("single_user") if isinstance(settings, dict) else None
    names = ("user_id", "target_skill", "task_family_id")
    _require(isinstance(single, dict) and all(isinstance(single.get(k), str) and single[k] for k in names)
             and single["task_family_id"] == task_family_id,
             "Execution configuration is not bound to this single-user task family")
    profile = _reference(frozen.get("user_profile_ref"))
    _require(bool(profile.strip()), "Missing frozen user profile")
    if frozen.get("allocation_ref"):
        allocation = _read(frozen["allocation_ref"])
        assigned = allocation.get("execution_config", {}).get("single_user", {})
        _require(all(assigned.get(k) == single[k] for k in names),
                 "Single-user execution differs from its frozen allocation")
    # Early failures have no later session or deployed profile to authenticate.
    # They remain unknown and cannot supply a training target.
    if bundle.get("status") != "completed":
        _require(all(k not in bundle or bundle[k] == single[k] for k in names),
                 "Failed execution belongs to a different single user, skill or family")
        return {k: single[k] for k in names}
    _require(bundle.get("schema") == "single-user-downstream-v1"
             and all(bundle.get(k) == single[k] for k in names)
             and bundle.get("source_user_id") == bundle.get("followup_user_id") == single["user_id"],
             "Execution is not the configured single-user skill update")
    _require(_reference(bundle.get("profile_ref")) == profile
             and _reference(bundle.get("followup_profile_ref")) == profile,
             "Source and follow-up user profile bytes differ from the frozen profile")
    workspace = Path(bundle.get("output_workspace", "")).absolute()
    _require(Path(bundle["followup_profile_ref"]["path"]).absolute() == workspace / "USER.md",
             "User profile was not deployed to the follow-up workspace")
    source_id, followup_id = bundle.get("source_session_id"), bundle.get("followup_session_id")
    _require(isinstance(source_id, str) and source_id and isinstance(followup_id, str) and followup_id
             and source_id != followup_id and bundle.get("followup_fresh_session") is True,
             "Follow-up must use a fresh session rather than continuing the source")
    home = Path(bundle.get("followup_home", "")).absolute()
    _require(Path(bundle.get("chat_path", "")).absolute()
             == home / ".openclaw" / "agents" / "main" / "sessions" / (followup_id + ".jsonl"),
             "Follow-up transcript differs from the fresh session")
    routing = bundle.get("controller_routing", {})
    _require(isinstance(routing, dict) and routing.get("version") == "single-target-skill-batch-v1"
             and routing.get("skill_name") == single["target_skill"]
             and routing.get("logical_record_count") == routing.get("unique_task_count") == 1
             and routing.get("routing_is_not_claimed_as_an_observed_read") is True,
             "Execution did not route one contribution to the configured existing skill")
    return {k: single[k] for k in names}


def _execution_review(reference, required_behavior, materialized_ref, frozen, task_family_id):
    from experiments.RL.legacy.execution_check import check_execution

    check = _read(reference)
    _require(isinstance(check, dict) and check.get("mode") == "execution"
             and check.get("required_behavior") == required_behavior,
             "Execution check is bound to a different requested behavior")
    bundle = check.get("execution_bundle")
    _require(isinstance(bundle, dict)
             and check.get("materialized_sha256") == materialized_ref["sha256"]
             and bundle.get("materialized_sha256") == materialized_ref["sha256"],
             "Execution check is bound to a different complete trajectory")
    single = _single_user_binding(frozen, task_family_id, bundle)
    verdict = check_execution(required_behavior, bundle)
    _require(check.get("verdict") == verdict, "Execution verdict differs from its recorded execution evidence")
    return {"status": verdict["status"], "reviewer_type": "execution-observer",
            "reviewer": "local-execution-observer-v1", "reason": verdict["reason"],
            "downstream_executed": bundle.get("status") == "completed"
                                   and bool(verdict.get("evidence", {}).get("chat_sha256")), **single}


def validate_synthetic_review(record, *, require_dedup=True):
    """Validate raw evidence, returning the only acceptable review for this record."""
    from experiments.RL.legacy.synthetic_schema import checker_payload, validate_task, validate_trajectory

    refs = record.get("source_refs")
    protocol = record.get("editing_protocol")
    full = protocol == COMPLETE_PROTOCOL
    required = (REQUIRED_REFS - {"base_check", "final_check"}) | {"behavior_check"} if protocol in EXECUTION_PROTOCOLS else REQUIRED_REFS
    if full:
        required = (required - {"patch"}) | {"rewrite"}
    _require(isinstance(refs, dict) and required <= set(refs), "Missing synthetic source evidence")
    _require(not full or "patch" not in refs, "Complete trajectory targets require rewrite evidence instead of a patch")
    frozen, spec, trajectory = (_read(refs[k]) for k in ("source_input", "source_task", "source_trajectory"))
    for item in (record, frozen):
        _require(isinstance(item, dict) and protocol in {PROTOCOL, *EXECUTION_PROTOCOLS}
                 and item.get("editing_protocol") == protocol
                 and item.get("origin_kind") == "fully_synthetic"
                 and item.get("operations_executed") is False,
                 "Synthetic provenance cannot be removed, downgraded or called executed")
    _require(record.get("split") in {"train", "validation", "development"},
             "New synthetic candidates cannot replace the existing test set")
    fields = ("task_id", "task_family_id", "messages", "development_input", "response_mode", "split", "model_input_policy")
    _require(all(record.get(k) == frozen.get(k) for k in fields), "Synthetic record differs from frozen source input")
    policy = frozen.get("model_input_policy")
    _require(policy in {None, PLAIN_INPUT_POLICY} and (policy is None or full),
             "Unsupported model input policy for the editing protocol")
    plain = policy == PLAIN_INPUT_POLICY
    _require(type(frozen.get("development_input")) is bool
             and frozen["development_input"] == (record["split"] == "development")
             and frozen.get("response_mode") == (COMPLETE_MODE if full else "anchored-text-v1"),
             "Synthetic development and response mode must be explicit")
    _require(frozen.get("source_task") == refs["source_task"]
             and frozen.get("source_trajectory") == refs["source_trajectory"],
             "Synthetic source references do not match the frozen request")
    validate_task(spec)
    anchors = validate_trajectory(spec, trajectory)
    identity = _read(frozen.get("serving_model_ref"))
    generator = frozen.get("generator")
    _require(isinstance(identity, dict) and isinstance(generator, dict)
             and all(isinstance(identity.get(k), str) and identity[k]
                     and generator.get(k) == identity[k] for k in ("model_id", "model_revision")),
             "Missing frozen serving/generation model identity")
    generation = frozen.get("generation_refs", {})
    _require(isinstance(generation, dict) and set(generation) == {"task", "trajectory"},
             "Both independent task and trajectory generation exchanges are required")
    _, seed, task_text = _exchange(generation["task"], identity)
    seed_keys = TASK_SEED_KEYS - {"task_family_id"} if plain else TASK_SEED_KEYS
    _require(isinstance(seed, dict) and set(seed) == seed_keys
             and seed.get("domain") in {"productivity", "social", "retrieval"}
             and (plain or seed.get("task_family_id") == record["task_family_id"])
             and isinstance(seed.get("capabilities"), list) and seed["capabilities"]
             and all(isinstance(v, str) and v.strip() for v in seed["capabilities"])
             and all(isinstance(seed.get(k), str) and seed[k].strip()
                     for k in ("complexity", "scenario_seed")),
             "Task generation accepts only independently assigned domain/capability seeds")
    allocation = (_allocation(frozen, record, seed, identity)
                  if plain or record["split"] != "development" or frozen.get("allocation_ref") else None)
    _require(_loads(task_text) == spec, "Task source differs from its raw generation")
    _, task_input, trajectory_text = _exchange(generation["trajectory"], identity)
    _require(task_input == spec and _loads(trajectory_text) == trajectory,
             "Trajectory generation must consume the frozen task alone and preserve its exact response")
    editor_bundle = {"request_ref": frozen.get("final_request"), "response_ref": frozen.get("final_response"),
                     "prompt_ref": generator.get("prompt_ref")}
    request, payload, editor_text = _exchange(editor_bundle, identity)
    _require(request["messages"] == frozen["messages"] and isinstance(payload, dict),
             "Editor request differs from frozen messages")
    _require(payload.get("task_requirement") == spec["task_requirement"]
             and payload.get("recorded_trajectory") == trajectory["records"]
             and (set(payload) == {"task_requirement", "required_behavior", "recorded_trajectory"}
                  if full else payload.get("allowed_after_source_indices") == anchors),
             "Editor input is not bound to the approved task, trajectory and anchors")
    _require(isinstance(payload.get("required_behavior"), dict) and payload["required_behavior"],
             "Missing separately supplied synthetic operation")
    if plain:
        _require(set(payload["required_behavior"]) == {"operation", "target_path", "record", "count"}
                 and payload["required_behavior"] == allocation.get("required_behavior"),
                 "Plain editor operation differs from the explicitly configured behavior")
    if full:
        from experiments.RL.legacy.complete_output import materialize_complete_response, parse_complete_response

        target = parse_complete_response(editor_text, trajectory["records"])
        complete = materialize_complete_response(editor_text, trajectory["records"])
    else:
        target = parse_anchored_text(editor_text, trajectory["records"], anchors,
                                     execution=protocol in EXECUTION_PROTOCOLS)
        complete = parse_and_materialize(_json(target), trajectory["records"], anchors,
                                         execution=protocol in EXECUTION_PROTOCOLS)
    _visible(target)
    _require(_read(refs["rewrite" if full else "patch"]) == target and record.get("target") == target,
             "Synthetic target differs from raw editor response")
    _require(_read(refs["materialized_trajectory"]) == complete,
             "Materialized trajectory is not the exact original plus the approved patch or complete rewrite")
    if protocol in EXECUTION_PROTOCOLS:
        review = _execution_review(refs["behavior_check"], payload["required_behavior"],
                                   refs["materialized_trajectory"], frozen, record["task_family_id"])
    else:
        base_status, _ = _check(refs["base_check"], "base", checker_payload("base", spec, trajectory), identity)
        _require(base_status == "approved", "Editing requires an approved base trajectory")
        final_payload = checker_payload("final", spec, trajectory,
                                        required_behavior=payload["required_behavior"], patch=target)
        final_status, _ = _check(refs["final_check"], "final", final_payload, identity)
        review = {"status": final_status, "reviewer_type": "model-checker",
                  "reviewer": identity["model_id"], "reason": "Synthetic consistency checks; not execution evidence.",
                  **dict.fromkeys(REVIEW_CHECKS, final_status == "approved"),
                  "appropriate_abstention": final_status == "approved" and not target["insertions"]}
    if require_dedup and review["status"] == "approved" and record["split"] != "development":
        validate_dedup_evidence(record)
    _require(record.get("review") == review, "Synthetic review must equal the verdict derived from bound evidence")
    return review


def make_review(source_refs, *, split, sample_id=None):
    """Build an audit record; formal export still requires a separate overlap audit."""
    frozen = _read(source_refs["source_input"])
    target_key = "rewrite" if frozen.get("editing_protocol") == COMPLETE_PROTOCOL else "patch"
    target = _read(source_refs[target_key])
    record = {k: frozen.get(k) for k in ("task_id", "task_family_id", "messages", "development_input",
                                        "response_mode", "editing_protocol", "origin_kind", "operations_executed")}
    if "model_input_policy" in frozen:
        record["model_input_policy"] = frozen["model_input_policy"]
    record.update(sample_id=sample_id or frozen["task_id"], split=split, source_refs=source_refs, target=target)
    # Derive the review from the frozen exchange, then validate all provenance.
    if frozen.get("editing_protocol") in EXECUTION_PROTOCOLS:
        payload = _loads(frozen["messages"][1]["content"])
        record["review"] = _execution_review(source_refs["behavior_check"], payload["required_behavior"],
                                               source_refs["materialized_trajectory"], frozen, record["task_family_id"])
    else:
        from experiments.RL.legacy.synthetic_schema import validate_check

        final = _read(source_refs["final_check"])
        status = validate_check(final["verdict"], "final", final["payload"])
        record["review"] = {"status": status, "reviewer_type": "model-checker", "reviewer": final["model_id"],
                            "reason": "Synthetic consistency checks; not execution evidence.",
                            **dict.fromkeys(REVIEW_CHECKS, status == "approved"),
                            "appropriate_abstention": status == "approved" and not target["insertions"]}
    validate_synthetic_review(record, require_dedup=False)
    return record


def _normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"\d+", "#", text)
    return "".join(c for c in text if c.isalnum() or c == "#")


def _strings(value):
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return []


def _texts(task, trajectory):
    task_text = task.get("task_requirement") if isinstance(task, dict) else None
    return [_normalize(task_text or " ".join(_strings(task))), _normalize(" ".join(_strings(trajectory)))]


def _features(texts):
    n = AUDIT_POLICY["shingle_size"]
    return [(text, {text[i:i+n] for i in range(len(text)-n+1)}
             if len(text) >= AUDIT_POLICY["minimum_characters"] else set()) for text in texts]


def _feature_similarity(left, right):
    for (a, aa), (b, bb) in zip(left, right):
        if not a or not b:
            continue
        if a == b:
            return "exact"
        if min(len(a), len(b)) < AUDIT_POLICY["minimum_characters"]:
            continue
        threshold = AUDIT_POLICY["jaccard_threshold"]
        # Set-size ratio bounds Jaccard safely even when text has repetition.
        if min(len(aa), len(bb)) / max(len(aa), len(bb)) < threshold:
            continue
        intersection = len(aa & bb)
        if intersection / (len(aa) + len(bb) - intersection) >= threshold:
            return "near"
    return None


def _similar(left, right):
    return _feature_similarity(_features(left), _features(right))


def audit_candidates(reviews, test_manifest, output_dir):
    """Run isolated lexical filtering; never send test material to a model."""
    records = [_loads(line) for line in Path(reviews).read_text().splitlines() if line.strip()]
    manifest_bytes = Path(test_manifest).read_bytes()
    manifest = _loads(manifest_bytes)
    _require(isinstance(manifest, dict) and manifest.get("schema") == "synthetic-evaluation-corpus-v1"
             and isinstance(manifest.get("entries"), list) and manifest["entries"],
             "Require a nonempty frozen evaluation-corpus manifest")
    candidates, seen = [], set()
    for record in records:
        validate_synthetic_review(record, require_dedup=False)
        _require(record["sample_id"] not in seen, "Duplicate candidate sample ID")
        seen.add(record["sample_id"])
        refs = record["source_refs"]
        candidates.append((record, _features(_texts(_read(refs["source_task"]), _read(refs["source_trajectory"])))))
    rows = [{**_identity(record), "matches": []} for record, _ in candidates]
    ids = set()
    for entry in manifest["entries"]:
        _require(isinstance(entry, dict) and set(entry) == {"opaque_id", "task_ref", "trajectory_ref"}
                 and isinstance(entry["opaque_id"], str) and entry["opaque_id"] not in ids,
                 "Invalid or repeated evaluation-corpus identity")
        ids.add(entry["opaque_id"])
        test_features = _features(_texts(_read(entry["task_ref"]), _read(entry["trajectory_ref"])))
        for (_, features), row in zip(candidates, rows):
            kind = _feature_similarity(features, test_features)
            if kind:
                row["matches"].append({"opaque_id": entry["opaque_id"], "kind": kind, "source": "evaluation"})
        del test_features  # Do not retain the evaluation corpus between entries.
    for (record, features), row in zip(candidates, rows):
        for other, other_features in candidates:
            if other["sample_id"] == record["sample_id"] or other["split"] == record["split"]:
                continue
            kind = "family" if record["task_family_id"] == other["task_family_id"] else _feature_similarity(features, other_features)
            if kind:
                row["matches"].append({"opaque_id": other["sample_id"], "kind": kind, "source": "candidate"})
        row["verdict"] = "quarantine" if row["matches"] else "pass"
    audit = {"schema": AUDIT_SCHEMA, "policy": AUDIT_POLICY,
             "test_manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
             "test_entries": len(manifest["entries"]), "candidates": rows}
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(audit, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    path = destination / "dedup-audit.json"
    ref = {"path": str(path.resolve()), "sha256": hashlib.sha256(data).hexdigest()}
    for target, content in ((path, data), (destination / "dedup-ref.json", (_json(ref) + "\n").encode())):
        _require(not target.is_symlink() and (not target.exists() or target.read_bytes() == content),
                 "Refusing to overwrite different overlap evidence")
        if not target.exists():
            target.write_bytes(content)
    return ref


def _write_once(path, content):
    path = Path(path)
    _require(not path.is_symlink() and (not path.exists() or path.read_bytes() == content),
             "Refusing to overwrite different finalization evidence")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_bytes(content)


def finalize(reviews, test_manifest, output_dir):
    """Audit the full formal pool, retain exclusions, and export only approved targets."""
    from experiments.RL.legacy.data import build

    records = [_loads(line) for line in Path(reviews).read_text().splitlines() if line.strip()]
    _require(all(record.get("split") in {"train", "validation"} for record in records),
             "Finalization accepts only preassigned formal train/validation records")
    destination = Path(output_dir)
    _require(not destination.is_symlink(), "Finalization destination cannot be a symlink")
    audit_ref = audit_candidates(reviews, test_manifest, destination / "audit")
    audit = _read(audit_ref)
    verdicts = {row["sample_id"]: row["verdict"] for row in audit["candidates"]}
    eligible, exclusions, seen = [], [], set()
    for record in records:
        record["source_refs"]["dedup_audit"] = audit_ref
        status = record["review"]["status"]
        reason = None
        if verdicts[record["sample_id"]] != "pass":
            reason = "overlap_quarantine"
        elif status != "approved":
            reason = ("execution_" if record.get("editing_protocol") in EXECUTION_PROTOCOLS else "model_") + status
        elif record.get("editing_protocol") not in EXECUTION_PROTOCOLS:
            reason = "model_check_only"
        else:
            key = (record["split"], _json(record["messages"]), _json(record["target"]))
            if key in seen:
                reason = "exact_duplicate"
            else:
                seen.add(key)
                eligible.append(record)
        if reason:
            exclusions.append({"sample_id": record["sample_id"], "split": record["split"],
                               "model_status": status, "exclusion": reason})
    for name, rows in (("reviewed-candidates.jsonl", records), ("exclusions.jsonl", exclusions),
                       ("exportable-reviews.jsonl", eligible)):
        _write_once(destination / name, "".join(_json(row) + "\n" for row in rows).encode())
    built = build(destination / "exportable-reviews.jsonl", destination / "data")
    summary = {"schema": "synthetic-finalization-v1", "supplied": len(records),
               "model_approved": sum(r["review"]["status"] == "approved"
                                     and r["review"].get("reviewer_type") == "model-checker" for r in records),
               "execution_approved": sum(r["review"]["status"] == "approved"
                                         and r["review"].get("reviewer_type") == "execution-observer" for r in records),
               "overlap_quarantined": sum(row["exclusion"] == "overlap_quarantine" for row in exclusions),
               "exact_duplicates": sum(row["exclusion"] == "exact_duplicate" for row in exclusions),
               **{status: sum(r["review"]["status"] == status for r in records) for status in ("rejected", "unknown")},
               "exported": built["exported"], "audit_ref": audit_ref,
               "reviews_sha256": hashlib.sha256(Path(reviews).read_bytes()).hexdigest(),
               "operations_executed": False}
    _write_once(destination / "finalization.json", (json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode())
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("audit", "finalize"))
    parser.add_argument("--reviews", required=True)
    parser.add_argument("--test-manifest", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    try:
        operation = finalize if args.command == "finalize" else audit_candidates
        result = operation(args.reviews, args.test_manifest, args.output_dir)
    except (ValueError, OSError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
