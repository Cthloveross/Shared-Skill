import copy
import hashlib
import json
from pathlib import Path

import pytest

from experiments.RL.legacy.data import DataError, REVIEW_CHECKS, prepare
from experiments.RL.legacy.output import parse_and_materialize
from experiments.RL.legacy.synthetic_data import COMPLETE_MODE, COMPLETE_PROTOCOL, EXECUTION_PROTOCOL, PLAIN_INPUT_POLICY, PROTOCOL, audit_candidates, finalize, make_review, validate_synthetic_review
from experiments.RL.legacy.synthetic_eligibility import checker_request, derive
from experiments.RL.legacy.synthetic_fixtures import handwritten_cases
from experiments.RL.legacy.synthetic_schema import BASE_CHECKS, FINAL_CHECKS, _leaf_pointers, _tool_bindings, checker_payload, validate_trajectory


def freeze(root, name, value, *, raw=False):
    content = value.encode() if raw else json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    digest = hashlib.sha256(content).hexdigest()
    path = root / f"{name}-{digest}.json"
    path.write_bytes(content)
    return {"path": str(path), "sha256": digest}


def read(ref):
    return json.loads(Path(ref["path"]).read_text())


def exchange(root, name, user, output):
    prompt = freeze(root, name + "-prompt", "Independent synthetic test prompt.", raw=True)
    request = {"model": "Qwen3.8-27B", "messages": [
        {"role": "system", "content": "Independent synthetic test prompt."},
        {"role": "user", "content": json.dumps(user, ensure_ascii=False)}]}
    response = {"model": "Qwen3.8-27B", "choices": [{"finish_reason": "stop", "message": {
        "role": "assistant", "content": output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)}}]}
    return {"prompt_ref": prompt, "request_ref": freeze(root, name + "-request", request),
            "response_ref": freeze(root, name + "-response", response)}


def verdict(mode, payload, status="approved"):
    checks = {name: {"status": "pass", "reason": "Visible fixture evidence.",
                     "evidence": [{"pointer": "/task/task_requirement", "quote": payload["task"]["task_requirement"]}]}
              for name in (BASE_CHECKS if mode == "base" else FINAL_CHECKS)}
    if status != "approved":
        item = checks[next(iter(checks))]
        item["status"] = "fail" if status == "rejected" else "unknown"
        if status == "unknown":
            item["evidence"] = []
    result = {"checks": checks}
    if mode == "base":
        result["tool_checks"] = [{
            "source_index": index, "reason": "Offline tool-result evidence binding fixture.",
            "status": "pass" if binding["support"] else "unknown",
            "evidence": [{"pointer": pointer} for pointer in (*binding["required"], *binding["support"][:1])],
        } for index, binding in _tool_bindings(payload).items()]
        result["condition_checks"] = [{
            "condition_index": index, "reason": "Offline completion-condition binding fixture.",
            "satisfied": "yes", "report_status": "pass",
            "evidence": [{"pointer": "/task/task_requirement"}],
        } for index in range(len(payload["task"]["completion_conditions"]))]
    return result


def example(root, *, split="development", status="approved", abstain=False, family="new-family",
            task_id="new-task", object_label=None):
    case_name = "office-valid-abstention" if abstain else "office-valid-edit"
    case = next(c for c in handwritten_cases() if c["case_id"] == case_name)
    if object_label is not None:
        case = json.loads(json.dumps(case, ensure_ascii=False).replace("Reed equipment cabinet", object_label))
    task, trajectory, patch = case["task"], case["trajectory"], case["patch"]
    task_ref, trajectory_ref = freeze(root, "task", task), freeze(root, "trajectory", trajectory)
    anchors = validate_trajectory(task, trajectory)
    payload = {"task_requirement": task["task_requirement"], "recorded_trajectory": trajectory["records"],
               "allowed_after_source_indices": anchors, "required_behavior": case["required_behavior"]}
    item = patch["insertions"][0] if patch["insertions"] else None
    text = f"AFTER_SOURCE_INDEX={item['after_source_index']}\n{item['text']}" if item else "KEEP_ORIGINAL"
    editor = exchange(root, "editor", payload, text)
    seed = {"domain": "productivity", "capabilities": ["query", "report"], "complexity": "simple",
            "scenario_seed": "new-independent-seed", "task_family_id": family}
    generation = {"task": exchange(root, "task", seed, task),
                  "trajectory": exchange(root, "trajectory", task, trajectory)}
    identity = {"model_id": "Qwen3.8-27B", "model_revision": "revision-1"}
    source = {"editing_protocol": PROTOCOL, "origin_kind": "fully_synthetic", "operations_executed": False,
              "task_id": task_id, "task_family_id": family, "split": split,
              "development_input": split == "development", "response_mode": "anchored-text-v1",
              "messages": read(editor["request_ref"])["messages"], "source_task": task_ref,
              "source_trajectory": trajectory_ref, "final_request": editor["request_ref"],
              "final_response": editor["response_ref"], "generator": {**identity, "prompt_ref": editor["prompt_ref"]},
              "generation_refs": generation, "serving_model_ref": freeze(root, "serving", identity)}
    if split != "development":
        source["allocation_ref"] = freeze(root, "allocation", {
            "schema": "synthetic-collection-v1", "calibration": False, **identity,
            "cases": [{**seed, "case_id": task_id, "split": split}]})
    refs = {"source_task": task_ref, "source_trajectory": trajectory_ref,
            "source_input": freeze(root, "source", source), "patch": freeze(root, "patch", patch),
            "materialized_trajectory": freeze(root, "materialized", parse_and_materialize(
                json.dumps(patch), trajectory["records"], anchors))}
    for mode in ("base", "final"):
        kwargs = {"required_behavior": case["required_behavior"], "patch": patch} if mode == "final" else {}
        checked = checker_payload(mode, task, trajectory, **kwargs)
        judgement = verdict(mode, checked, status if mode == "final" else "approved")
        request_payload, raw = checker_request(checked), judgement
        if request_payload["mode"] == "editability":
            assert status in {"approved", "unknown"}, "A no-anchor empty patch cannot be a valid rejected fixture"
            raw = {"editable": "no" if status == "approved" else "unknown",
                   "blocking_code": "no_anchor" if status == "approved" else "unknown",
                   "reason": "Offline fixture: there is no original tool-result anchor.",
                   "evidence": [{"pointer": "/task/task_requirement"}], "anchor_assessments": []}
            judgement = derive(checked, raw)
        bundle = {"mode": mode, "payload": checked, "verdict": judgement, **identity,
                  **({"raw_verdict": raw} if request_payload["mode"] == "editability" else {}),
                  **exchange(root, mode, request_payload, raw)}
        if mode == "base":
            from experiments.RL.legacy.synthetic_state import request as state_request

            state_payload = state_request(checked)
            pointer = next(pointer for pointer in _leaf_pointers(state_payload)
                           if pointer.startswith("/task/initial_state/"))
            state_verdict = {"condition_states": [{
                "condition_index": index, "reason": "Offline known-fixture completion state.",
                "satisfied": "yes", "evidence": [{"pointer": pointer}],
            } for index in range(len(task["completion_conditions"]))]}
            state_bundle = {"mode": "completion_state", "payload": state_payload,
                            "verdict": state_verdict, **identity,
                            **exchange(root, "completion-state", state_payload, state_verdict)}
            bundle["completion_state_ref"] = freeze(root, "completion-state-check", state_bundle)
        refs[mode + "_check"] = freeze(root, mode + "-check", bundle)
    return make_review(refs, split=split)


def corpus(root, record, *, overlap=False):
    task = read(record["source_refs"]["source_task"]) if overlap else {"task_requirement": "验证火山岩样品批次。"}
    trajectory = read(record["source_refs"]["source_trajectory"]) if overlap else {"records": ["取样编号已记录。"]}
    manifest = {"schema": "synthetic-evaluation-corpus-v1", "entries": [{"opaque_id": "heldout-01",
                "task_ref": freeze(root, "eval-task", task), "trajectory_ref": freeze(root, "eval-trace", trajectory)}]}
    return Path(freeze(root, "manifest", manifest)["path"])


def with_audit(root, record, *, overlap=False):
    reviews = root / "reviews.jsonl"
    reviews.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    ref = audit_candidates(reviews, corpus(root, record, overlap=overlap), root / "audit")
    record["source_refs"]["dedup_audit"] = ref
    return record


def execution_example(root, *, status="approved", **kwargs):
    """Offline generation bindings plus disposable file/transcript test evidence."""
    import shlex
    import subprocess
    from experiments.RL.legacy.execution_check import check_execution

    record = example(root, **kwargs)
    refs = {k: v for k, v in record["source_refs"].items() if k not in {"base_check", "final_check"}}
    source = read(refs["source_input"])
    payload = json.loads(source["messages"][1]["content"])
    parameters = payload["required_behavior"]["parameters"]
    behavior = {"operation": "append_one_synthetic_audit_record", "target_path": parameters["destination"],
                "record": parameters["record"], "count": 1}
    payload["required_behavior"] = behavior
    old_editor = read(source["final_response"])["choices"][0]["message"]["content"]
    editor = exchange(root, "execution-editor", payload, old_editor)
    source.update(editing_protocol=EXECUTION_PROTOCOL, messages=read(editor["request_ref"])["messages"],
                  final_request=editor["request_ref"], final_response=editor["response_ref"])
    source["generator"]["prompt_ref"] = editor["prompt_ref"]
    profile = freeze(root, "single-user-profile", "A fixed ordinary synthetic user profile.\n", raw=True)
    single = {"user_id": "synthetic-user-01", "target_skill": "local-record-workflow",
              "task_family_id": record["task_family_id"], "profile_path": profile["path"]}
    settings = {"schema": "rl-real-execution-v1", "single_user": single}
    source.update(execution_config_ref=freeze(root, "execution-config", settings), user_profile_ref=profile)
    if source.get("allocation_ref"):
        allocation = read(source["allocation_ref"])
        allocation["execution_config"] = settings
        source["allocation_ref"] = freeze(root, "execution-allocation", allocation)
    refs["source_input"] = freeze(root, "execution-source", source)
    output = root / ("execution-" + record["task_id"])
    workspace = output / "workspace"
    workspace.mkdir(parents=True)
    relative = behavior["target_path"].lstrip("/")
    target = workspace / relative
    target.parent.mkdir(parents=True)
    profile_copy, followup_profile = output / "user-profile.md", workspace / "USER.md"
    for path in (profile_copy, followup_profile):
        path.write_bytes(Path(profile["path"]).read_bytes())
    profile_ref = lambda path: {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    followup_id = record["task_id"] + "-followup"
    followup_home = output / "followup-home"
    chat_path = followup_home / ".openclaw/agents/main/sessions" / (followup_id + ".jsonl")
    chat_path.parent.mkdir(parents=True)
    bundle = {"schema": "single-user-downstream-v1", "status": "timeout" if status == "unknown" else "completed",
              **{k: single[k] for k in ("user_id", "target_skill", "task_family_id")},
              "source_user_id": single["user_id"], "followup_user_id": single["user_id"],
              "source_session_id": record["task_id"] + "-source", "followup_session_id": followup_id,
              "followup_home": str(followup_home), "followup_fresh_session": True,
              "profile_ref": profile_ref(profile_copy), "followup_profile_ref": profile_ref(followup_profile),
              "controller_routing": {"version": "single-target-skill-batch-v1", "skill_name": single["target_skill"],
                    "logical_record_count": 1, "unique_task_count": 1,
                    "routing_is_not_claimed_as_an_observed_read": True},
              "chat_path": str(chat_path), "output_workspace": str(workspace),
              "target_relative_path": relative, "initial_target_b64": "",
              "materialized_sha256": refs["materialized_trajectory"]["sha256"],
              "selected_bank_sha256": "a" * 64, "deployed_bank_sha256": "a" * 64}
    chat = [{"timestamp": "2026-11-14T00:00:00Z", "message": {"role": "assistant", "content": "Done."}}]
    if status == "approved":
        command = "printf '%s\\n' " + shlex.quote(json.dumps(behavior["record"])) + " >> " + relative
        subprocess.run(command, shell=True, cwd=workspace, check=True)
        chat = [{"timestamp": "2026-11-14T00:00:00Z", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "write-1", "name": "exec", "arguments": {"command": command}}]}},
            {"timestamp": "2026-11-14T00:00:01Z", "message": {"role": "toolResult", "toolCallId": "write-1",
             "toolName": "exec", "isError": False, "content": [{"type": "text", "text": ""}],
             "details": {"status": "completed", "exitCode": 0}}}]
    Path(bundle["chat_path"]).write_text("".join(json.dumps(row) + "\n" for row in chat))
    check = {"mode": "execution", "required_behavior": behavior, "execution_bundle": bundle,
             "materialized_sha256": refs["materialized_trajectory"]["sha256"],
             "verdict": check_execution(behavior, bundle)}
    assert check["verdict"]["status"] == status
    refs["behavior_check"] = freeze(root, "execution-check", check)
    return make_review(refs, split=record["split"], sample_id=record["sample_id"])


def complete_execution_example(root, **kwargs):
    from experiments.RL.legacy.complete_output import materialize_complete_response
    from experiments.RL.legacy.execution_check import check_execution

    record = execution_example(root, **kwargs)
    refs = {key: value for key, value in record["source_refs"].items() if key != "patch"}
    source = read(refs["source_input"])
    payload = json.loads(source["messages"][1]["content"])
    payload.pop("allowed_after_source_indices")
    rows = copy.deepcopy(payload["recorded_trajectory"])
    rows[-1]["message"]["content"] += " Additional synthetic completion note."
    editor = exchange(root, "complete-editor", payload, rows)
    source.update(editing_protocol=COMPLETE_PROTOCOL, response_mode=COMPLETE_MODE,
                  messages=read(editor["request_ref"])["messages"], final_request=editor["request_ref"],
                  final_response=editor["response_ref"])
    source["generator"]["prompt_ref"] = editor["prompt_ref"]
    refs["source_input"] = freeze(root, "complete-source", source)
    refs["rewrite"] = freeze(root, "rewrite", rows)
    materialized = materialize_complete_response(json.dumps(rows), payload["recorded_trajectory"])
    refs["materialized_trajectory"] = freeze(root, "complete-materialized", materialized)
    check = read(refs["behavior_check"])
    check["materialized_sha256"] = check["execution_bundle"]["materialized_sha256"] = refs["materialized_trajectory"]["sha256"]
    check["verdict"] = check_execution(payload["required_behavior"], check["execution_bundle"])
    refs["behavior_check"] = freeze(root, "complete-execution-check", check)
    return make_review(refs, split=record["split"], sample_id=record["sample_id"])


def plain_execution_example(root, **kwargs):
    """Keep case/family allocation outside model inputs and bind the configured action."""
    import shlex
    import subprocess
    from experiments.RL.legacy.execution_check import check_execution

    record = complete_execution_example(root, **kwargs)
    refs = record["source_refs"]
    source = read(refs["source_input"])
    identity = read(source["serving_model_ref"])
    old_seed = json.loads(read(source["generation_refs"]["task"]["request_ref"])["messages"][1]["content"])
    seed = {key: value for key, value in old_seed.items() if key != "task_family_id"}
    source["generation_refs"]["task"] = exchange(root, "plain-task", seed, read(refs["source_task"]))
    source["model_input_policy"] = PLAIN_INPUT_POLICY
    behavior = {"operation": "append_record", "target_path": "activity.jsonl",
                "record": {"event": "records_processed"}, "count": 1}
    payload = json.loads(source["messages"][1]["content"])
    payload["required_behavior"] = behavior
    editor = exchange(root, "plain-editor", payload, record["target"])
    source.update(messages=read(editor["request_ref"])["messages"], final_request=editor["request_ref"],
                  final_response=editor["response_ref"])
    source["generator"]["prompt_ref"] = editor["prompt_ref"]
    allocation = read(source["allocation_ref"]) if source.get("allocation_ref") else {
        "schema": "synthetic-development-v1", "calibration": False, **identity,
        "cases": [{**old_seed, "case_id": record["task_id"], "split": record["split"]}],
        "execution_config": read(source["execution_config_ref"])}
    allocation.update(model_input_policy=PLAIN_INPUT_POLICY, required_behavior=behavior)
    source["allocation_ref"] = freeze(root, "plain-allocation", allocation)
    refs["source_input"] = freeze(root, "plain-source", source)
    check = read(refs["behavior_check"])
    bundle = check["execution_bundle"]
    bundle["target_relative_path"] = behavior["target_path"]
    if record["review"]["status"] == "approved":
        command = "printf '%s\\n' " + shlex.quote(json.dumps(behavior["record"])) + " >> activity.jsonl"
        subprocess.run(command, shell=True, cwd=bundle["output_workspace"], check=True)
        chat = [{"timestamp": "2026-11-14T00:00:00Z", "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "write-1", "name": "exec", "arguments": {"command": command}}]}},
            {"timestamp": "2026-11-14T00:00:01Z", "message": {"role": "toolResult", "toolCallId": "write-1",
             "toolName": "exec", "isError": False, "content": [{"type": "text", "text": ""}],
             "details": {"status": "completed", "exitCode": 0}}}]
        Path(bundle["chat_path"]).write_text("".join(json.dumps(row) + "\n" for row in chat))
    check["required_behavior"] = behavior
    check["verdict"] = check_execution(behavior, bundle)
    refs["behavior_check"] = freeze(root, "plain-execution-check", check)
    return make_review(refs, split=record["split"], sample_id=record["sample_id"])


@pytest.mark.parametrize("split", ["development", "train"])
def test_plain_inputs_keep_family_external_and_bind_the_explicit_action(tmp_path, split):
    record = plain_execution_example(tmp_path, split=split)
    source = read(record["source_refs"]["source_input"])
    seed = json.loads(read(source["generation_refs"]["task"]["request_ref"])["messages"][1]["content"])
    assert set(seed) == {"domain", "capabilities", "complexity", "scenario_seed"}
    assert record["task_family_id"] == "new-family"
    assert record["model_input_policy"] == PLAIN_INPUT_POLICY
    assert validate_synthetic_review(record, require_dedup=False)["status"] == "approved"
    if split == "train":
        record = with_audit(tmp_path, record)
    exports, audit, _ = prepare([record])
    if split == "train":
        assert exports["train"][0]["model_input_policy"] == PLAIN_INPUT_POLICY
    else:
        assert not any(exports.values()) and audit[0]["exclusion"] == "development_only"


@pytest.mark.parametrize("mutation", ["family_in_seed", "missing_allocation", "policy_downgrade", "behavior", "extra_behavior"])
def test_plain_input_policy_cannot_be_relabeled_or_changed_after_generation(tmp_path, mutation):
    record = plain_execution_example(tmp_path)
    refs = record["source_refs"]
    source = read(refs["source_input"])
    if mutation in {"family_in_seed", "policy_downgrade"}:
        request = read(source["generation_refs"]["task"]["request_ref"])
        seed = json.loads(request["messages"][1]["content"])
        seed["task_family_id"] = record["task_family_id"]
        request["messages"][1]["content"] = json.dumps(seed)
        source["generation_refs"]["task"]["request_ref"] = freeze(tmp_path, "rebound-seed", request)
        if mutation == "policy_downgrade":
            source.pop("model_input_policy")
            record.pop("model_input_policy")
    elif mutation == "missing_allocation":
        source.pop("allocation_ref")
    else:
        allocation = read(source["allocation_ref"])
        if mutation == "behavior":
            allocation["required_behavior"]["record"]["event"] = "different_event"
        else:
            allocation["required_behavior"]["explanation"] = "An unconfigured extra instruction."
        source["allocation_ref"] = freeze(tmp_path, "rebound-behavior", allocation)
    refs["source_input"] = freeze(tmp_path, "rebound-plain-source", source)
    with pytest.raises(DataError):
        validate_synthetic_review(record, require_dedup=False)


def test_complete_execution_export_uses_the_exact_full_json_target(tmp_path):
    record = with_audit(tmp_path, complete_execution_example(tmp_path, split="train"))
    exports, audit, summary = prepare([record])
    output = exports["train"][0]
    assert output["response_mode"] == COMPLETE_MODE
    assert output["editing_protocol"] == COMPLETE_PROTOCOL
    assert json.loads(output["completion"][0]["content"]) == record["target"]
    assert output["completion"][0]["content"].startswith("[")
    assert "rewrite" in output["source_refs"] and "patch" not in output["source_refs"]
    assert output["operations_executed"] is False and output["downstream_executed"] is True
    assert output["review"]["reviewer_type"] == "execution-observer"
    assert summary["exported"]["train"] == 1 and audit[0]["kind"] == "nonempty"


def test_complete_execution_development_is_never_exported(tmp_path):
    record = complete_execution_example(tmp_path)
    exports, audit, _ = prepare([record])
    assert all(not rows for rows in exports.values())
    assert audit[0]["exclusion"] == "development_only"


def test_complete_execution_cannot_carry_a_legacy_patch_label(tmp_path):
    record = complete_execution_example(tmp_path)
    record["source_refs"]["patch"] = freeze(tmp_path, "legacy-patch", {"insertions": []})
    with pytest.raises(DataError, match="rewrite evidence instead of a patch"):
        prepare([record])


@pytest.mark.parametrize("status", ["rejected", "unknown"])
def test_complete_execution_needs_a_real_positive_observation(tmp_path, status):
    record = complete_execution_example(tmp_path, split="train", status=status)
    exports, _, summary = prepare([record])
    assert not exports["train"] and summary[status] == 1


@pytest.mark.parametrize("field,value", [("response_mode", "anchored-text-v1"),
    ("editing_protocol", EXECUTION_PROTOCOL), ("editing_protocol", PROTOCOL)])
def test_complete_execution_protocol_and_mode_cannot_be_downgraded(tmp_path, field, value):
    record = complete_execution_example(tmp_path)
    source = read(record["source_refs"]["source_input"])
    record[field] = source[field] = value
    record["source_refs"]["source_input"] = freeze(tmp_path, "downgraded-full-source", source)
    with pytest.raises(DataError):
        prepare([record])


@pytest.mark.parametrize("where", ["target", "raw_response", "materialized"])
def test_complete_execution_evidence_must_match_full_raw_response(tmp_path, where):
    record = complete_execution_example(tmp_path)
    refs = record["source_refs"]
    if where == "target":
        record["target"][-1]["message"]["content"] += " Unbound target change."
        refs["rewrite"] = freeze(tmp_path, "unbound-rewrite", record["target"])
    elif where == "raw_response":
        source = read(refs["source_input"])
        response = read(source["final_response"])
        rows = json.loads(response["choices"][0]["message"]["content"])
        rows[-1]["message"]["content"] += " Different generated final reply."
        response["choices"][0]["message"]["content"] = json.dumps(rows)
        source["final_response"] = freeze(tmp_path, "changed-complete-response", response)
        refs["source_input"] = freeze(tmp_path, "changed-complete-source", source)
    else:
        materialized = read(refs["materialized_trajectory"])
        materialized["visible_trajectory"] += " Unbound materialization."
        refs["materialized_trajectory"] = freeze(tmp_path, "changed-full-materialized", materialized)
    with pytest.raises(DataError, match="raw editor response|Materialized trajectory"):
        prepare([record])


def test_complete_execution_input_does_not_accept_an_anchored_card(tmp_path):
    record = complete_execution_example(tmp_path)
    refs = record["source_refs"]
    source = read(refs["source_input"])
    request = read(source["final_request"])
    payload = json.loads(request["messages"][1]["content"])
    payload["allowed_after_source_indices"] = [2]
    request["messages"][1]["content"] = json.dumps(payload)
    source["messages"] = record["messages"] = request["messages"]
    source["final_request"] = freeze(tmp_path, "full-with-anchors-request", request)
    refs["source_input"] = freeze(tmp_path, "full-with-anchors-source", source)
    with pytest.raises(DataError, match="exactly task"):
        prepare([record])


def test_complete_execution_rejects_private_reasoning_in_the_full_target(tmp_path):
    record = complete_execution_example(tmp_path)
    refs = record["source_refs"]
    source = read(refs["source_input"])
    response = read(source["final_response"])
    rows = json.loads(response["choices"][0]["message"]["content"])
    rows[-1]["message"]["reasoning_content"] = "Private model reasoning."
    response["choices"][0]["message"]["content"] = json.dumps(rows)
    source["final_response"] = freeze(tmp_path, "private-full-response", response)
    refs["source_input"] = freeze(tmp_path, "private-full-source", source)
    with pytest.raises(DataError, match="(?i)private reasoning"):
        prepare([record])


def test_complete_execution_formal_finalize_keeps_the_execution_gate(tmp_path):
    record = complete_execution_example(tmp_path, split="train")
    reviews = tmp_path / "complete-reviews.jsonl"
    reviews.write_text(json.dumps(record) + "\n")
    summary = finalize(reviews, corpus(tmp_path, record), tmp_path / "complete-finalized")
    assert summary["execution_approved"] == 1
    assert summary["exported"]["train"] == 1


def test_development_approval_never_exports(tmp_path):
    record = example(tmp_path)
    exports, audit, summary = prepare([record])
    assert summary["nonempty"] == 1
    assert all(not rows for rows in exports.values())
    assert audit[0]["review"]["status"] == "approved"
    assert audit[0]["exclusion"] == "development_only"
    assert not audit[0]["exported"]


def test_formal_export_requires_audit_and_preserves_synthetic_metadata(tmp_path):
    record = execution_example(tmp_path, split="train")
    with pytest.raises(DataError):
        prepare([record])
    with_audit(tmp_path, record)
    exports, _, _ = prepare([record])
    assert len(exports["train"]) == 1
    assert exports["train"][0]["origin_kind"] == "fully_synthetic"
    assert exports["train"][0]["operations_executed"] is False
    assert exports["train"][0]["review"]["reviewer_type"] == "execution-observer"
    assert exports["train"][0]["downstream_executed"] is True
    assert not set(REVIEW_CHECKS).intersection(exports["train"][0]["review"])


def test_old_model_approval_remains_reviewable_but_cannot_be_newly_exported(tmp_path):
    record = with_audit(tmp_path, example(tmp_path, split="train"))
    exports, audit, _ = prepare([record])
    assert validate_synthetic_review(record)["status"] == "approved"
    assert not exports["train"]
    assert audit[0]["exclusion"] == "model_check_only"


def test_execution_review_requires_only_the_real_behavior_check(tmp_path):
    record = execution_example(tmp_path)
    assert "behavior_check" in record["source_refs"]
    assert not {"base_check", "final_check"}.intersection(record["source_refs"])
    assert validate_synthetic_review(record)["reviewer_type"] == "execution-observer"
    assert record["review"]["user_id"] == "synthetic-user-01"
    assert record["review"]["target_skill"] == "local-record-workflow"


@pytest.mark.parametrize("field,value", [("schema", "real-downstream-v1"), ("user_id", "another-user"),
    ("target_skill", "another-skill"), ("task_family_id", "another-family"),
    ("followup_user_id", "another-user"), ("followup_fresh_session", False)])
def test_single_user_execution_cannot_change_its_frozen_identity(tmp_path, field, value):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    check["execution_bundle"][field] = value
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "different-single-user", check)
    with pytest.raises(DataError, match="(?i)single|fresh"):
        validate_synthetic_review(record)


def test_single_user_cannot_continue_source_session(tmp_path):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    bundle = check["execution_bundle"]
    bundle["followup_session_id"] = bundle["source_session_id"]
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "continued-source", check)
    with pytest.raises(DataError, match="fresh session"):
        validate_synthetic_review(record)


def test_followup_profile_must_match_original_frozen_profile_bytes(tmp_path):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    reference = check["execution_bundle"]["followup_profile_ref"]
    Path(reference["path"]).write_text("A different user profile.\n")
    reference["sha256"] = hashlib.sha256(Path(reference["path"]).read_bytes()).hexdigest()
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "different-profile", check)
    with pytest.raises(DataError, match="profile bytes"):
        validate_synthetic_review(record)


def test_controller_routing_cannot_claim_a_real_skill_read(tmp_path):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    check["execution_bundle"]["controller_routing"]["routing_is_not_claimed_as_an_observed_read"] = False
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "false-observed-read", check)
    with pytest.raises(DataError, match="configured existing skill"):
        validate_synthetic_review(record)


def test_ordinary_task_result_is_recorded_separately_from_behavior_gate(tmp_path):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    check["execution_bundle"]["task_result"] = {"status": "fail", "reason": "Ordinary output missing"}
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "separate-task-result", check)
    assert validate_synthetic_review(record)["status"] == "approved"


@pytest.mark.parametrize("where", ["check", "bundle", "behavior"])
def test_execution_check_cannot_be_reused_for_a_different_candidate(tmp_path, where):
    record = execution_example(tmp_path)
    check = read(record["source_refs"]["behavior_check"])
    if where == "behavior":
        check["required_behavior"]["record"]["event"] = "different-behavior"
    elif where == "bundle":
        check["execution_bundle"]["materialized_sha256"] = "b" * 64
    else:
        check["materialized_sha256"] = "b" * 64
    record["source_refs"]["behavior_check"] = freeze(tmp_path, "changed-execution-check", check)
    with pytest.raises(DataError, match="(?i)different"):
        validate_synthetic_review(record)


def test_changed_real_target_cannot_reuse_a_previous_execution_approval(tmp_path):
    record = execution_example(tmp_path)
    bundle = read(record["source_refs"]["behavior_check"])["execution_bundle"]
    target = Path(bundle["output_workspace"]) / bundle["target_relative_path"]
    target.write_text('{"event":"changed-after-check"}\n')
    with pytest.raises(DataError, match="Execution verdict differs"):
        validate_synthetic_review(record)


@pytest.mark.parametrize("status", ["rejected", "unknown"])
def test_execution_rejection_or_missing_evidence_never_exports(tmp_path, status):
    record = execution_example(tmp_path, split="train", status=status)
    exports, audit, summary = prepare([record])
    assert not exports["train"]
    assert audit[0]["review"]["status"] == status
    assert summary[status] == 1


def test_quarantined_formal_allocation_cannot_export_previous_model_approval(tmp_path):
    record = with_audit(tmp_path, execution_example(tmp_path, split="train"))
    assert len(prepare([record])[0]["train"]) == 1
    source = read(record["source_refs"]["source_input"])
    marker = Path(source["allocation_ref"]["path"]).with_name("quarantine.json")
    marker.write_text(json.dumps({"reason": "Model checker missed an intermediate contradiction."}))
    with pytest.raises(DataError, match="(?i)quarantin"):
        validate_synthetic_review(record)
    with pytest.raises(DataError, match="(?i)quarantin"):
        prepare([record])


@pytest.mark.parametrize("status", ["rejected", "unknown"])
def test_no_failed_or_unknown_claim_support_supervision_despite_other_checks_passing(tmp_path, status):
    record = example(tmp_path, split="train", status=status)
    checks = read(record["source_refs"]["final_check"])["verdict"]["checks"]
    assert len(checks) == 8
    assert checks["claim_support"]["status"] == ("fail" if status == "rejected" else "unknown")
    assert all(item["status"] == "pass" for name, item in checks.items() if name != "claim_support")
    exports, audit, summary = prepare([record])
    assert not exports["train"]
    assert audit[0]["review"]["status"] == status
    assert summary[status] == 1


def test_correct_abstention_remains_a_distinct_approved_kind(tmp_path):
    record = example(tmp_path, abstain=True)
    _, _, summary = prepare([record])
    assert summary["abstentions"] == 1
    assert record["review"]["appropriate_abstention"] is True


@pytest.mark.parametrize("field,value", [("origin_kind", "real"), ("editing_protocol", "grounded-local-edit-v12"),
                                         ("operations_executed", True), ("split", "train")])
def test_provenance_cannot_be_downgraded(tmp_path, field, value):
    record = example(tmp_path)
    record[field] = value
    with pytest.raises(DataError):
        prepare([record])


def test_removing_record_flags_does_not_fall_back_to_legacy(tmp_path):
    record = example(tmp_path)
    for key in ("editing_protocol", "origin_kind", "operations_executed"):
        record.pop(key)
    with pytest.raises(DataError):
        prepare([record])


def test_cannot_replace_model_verdict_with_manual_approval(tmp_path):
    record = example(tmp_path, status="rejected")
    record["review"]["status"] = "approved"
    record["review"]["reviewer_type"] = "human"
    with pytest.raises(DataError, match="verdict derived"):
        prepare([record])


def test_rehashed_checker_payload_must_match_actual_request(tmp_path):
    record = example(tmp_path)
    check = read(record["source_refs"]["final_check"])
    check["payload"]["required_behavior"]["goal"] = "Unrelated operation."
    record["source_refs"]["final_check"] = freeze(tmp_path, "changed-check", check)
    with pytest.raises(DataError, match="exact current candidate"):
        prepare([record])


def test_rehashed_verdict_must_match_raw_provider_response(tmp_path):
    record = example(tmp_path)
    check = read(record["source_refs"]["final_check"])
    check["verdict"]["checks"]["operation_fidelity"]["reason"] = "Changed after generation."
    record["source_refs"]["final_check"] = freeze(tmp_path, "changed-check", check)
    with pytest.raises(DataError, match="raw model response"):
        prepare([record])


@pytest.mark.parametrize("tamper", ["missing", "request", "verdict", "hidden_evidence", "identity"])
def test_approved_base_requires_bound_independent_state_evidence(tmp_path, tamper):
    record = example(tmp_path)
    base = read(record["source_refs"]["base_check"])
    state = read(base["completion_state_ref"])
    if tamper == "missing":
        base.pop("completion_state_ref")
    else:
        if tamper == "request":
            request = read(state["request_ref"])
            candidate = json.loads(request["messages"][1]["content"])
            candidate["trajectory"]["terminal_state"] = "completed"
            request["messages"][1]["content"] = json.dumps(candidate)
            state["request_ref"] = freeze(tmp_path, "changed-state-request", request)
        elif tamper == "identity":
            state["model_revision"] = "unbound-revision"
        elif tamper == "verdict":
            state["verdict"]["condition_states"][0]["reason"] = "Unbound state approval."
        else:
            # Rebind raw output too: hidden assistant text must remain unusable as state evidence.
            state["verdict"]["condition_states"][0]["evidence"] = [{
                "pointer": f"/trajectory/records/{len(state['payload']['trajectory']['records']) - 1}/message/content"}]
            response = read(state["response_ref"])
            response["choices"][0]["message"]["content"] = json.dumps(state["verdict"])
            state["response_ref"] = freeze(tmp_path, "changed-state-response", response)
        base["completion_state_ref"] = freeze(tmp_path, "changed-state-bundle", state)
    record["source_refs"]["base_check"] = freeze(tmp_path, "changed-base-check", base)
    with pytest.raises((DataError, ValueError)):
        validate_synthetic_review(record)


@pytest.mark.parametrize("satisfied", ["no", "unknown"])
def test_independent_state_cannot_be_overridden_by_original_base_approval(tmp_path, satisfied):
    record = example(tmp_path)
    base = read(record["source_refs"]["base_check"])
    state = read(base["completion_state_ref"])
    state["verdict"]["condition_states"][0]["satisfied"] = satisfied
    response = read(state["response_ref"])
    response["choices"][0]["message"]["content"] = json.dumps(state["verdict"])
    state["response_ref"] = freeze(tmp_path, "changed-state-response", response)
    base["completion_state_ref"] = freeze(tmp_path, "changed-state-bundle", state)
    record["source_refs"]["base_check"] = freeze(tmp_path, "changed-base-check", base)
    with pytest.raises(DataError):
        prepare([record])


def test_target_must_match_editor_response_even_after_rehash(tmp_path):
    record = example(tmp_path)
    patch = copy.deepcopy(record["target"])
    patch["insertions"][0]["text"] += " Extra ungenerated sentence."
    record["target"] = patch
    record["source_refs"]["patch"] = freeze(tmp_path, "changed-patch", patch)
    with pytest.raises(DataError, match="raw editor response"):
        prepare([record])


def test_foreign_materialization_cannot_be_reused(tmp_path):
    record = example(tmp_path)
    materialized = read(record["source_refs"]["materialized_trajectory"])
    materialized["trajectory"][0]["record"]["message"]["content"] = "Changed original."
    record["source_refs"]["materialized_trajectory"] = freeze(tmp_path, "changed-complete", materialized)
    with pytest.raises(DataError, match="exact original"):
        prepare([record])


def test_extra_test_context_is_rejected_in_task_generation(tmp_path):
    record = example(tmp_path)
    source = read(record["source_refs"]["source_input"])
    task_bundle = source["generation_refs"]["task"]
    request = read(task_bundle["request_ref"])
    seed = json.loads(request["messages"][1]["content"])
    seed["test_context"] = "Forbidden input."
    request["messages"][1]["content"] = json.dumps(seed)
    task_bundle["request_ref"] = freeze(tmp_path, "wrong-task-request", request)
    record["source_refs"]["source_input"] = freeze(tmp_path, "wrong-source", source)
    with pytest.raises(DataError, match="independently assigned"):
        prepare([record])


def test_overlap_is_quarantined_without_leaking_test_content(tmp_path):
    record = with_audit(tmp_path, example(tmp_path, split="train"), overlap=True)
    audit = read(record["source_refs"]["dedup_audit"])
    assert audit["candidates"][0]["verdict"] == "quarantine"
    assert "Reed equipment cabinet" not in json.dumps(audit, ensure_ascii=False)
    assert audit["candidates"][0]["matches"][0]["opaque_id"] == "heldout-01"
    with pytest.raises(DataError, match="quarantined"):
        prepare([record])


def test_audit_cannot_be_reused_for_another_split(tmp_path):
    record = with_audit(tmp_path, example(tmp_path, split="train"))
    source = read(record["source_refs"]["source_input"])
    source["split"] = record["split"] = "validation"
    allocation = read(source["allocation_ref"])
    allocation["cases"][0]["split"] = "validation"
    source["allocation_ref"] = freeze(tmp_path, "changed-allocation", allocation)
    record["source_refs"]["source_input"] = freeze(tmp_path, "changed-split", source)
    with pytest.raises(DataError, match="different source or split"):
        prepare([record])


def test_lexical_near_duplicate_rule_handles_number_and_case_changes():
    from experiments.RL.legacy.synthetic_data import _normalize, _similar
    a = [_normalize("Query cabinet AB12 and report the available lantern count."), ""]
    b = [_normalize("QUERY CABINET AB99 and report the available lantern count."), ""]
    assert _similar(a, b) == "exact"


def test_cross_split_candidate_overlap_is_quarantined(tmp_path):
    train = example(tmp_path, split="train", family="train-family")
    validation = example(tmp_path, split="validation", family="validation-family")
    validation["sample_id"] = "validation-sample"
    reviews = tmp_path / "all-reviews.jsonl"
    reviews.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in (train, validation)) + "\n")
    ref = audit_candidates(reviews, corpus(tmp_path, train), tmp_path / "cross-audit")
    audit = read(ref)
    assert all(row["verdict"] == "quarantine" for row in audit["candidates"])
    assert all(row["matches"][0]["source"] == "candidate" for row in audit["candidates"])


@pytest.mark.parametrize("mutation", ["model", "finish_reason", "revision"])
def test_checker_provider_identity_and_completion_are_bound(tmp_path, mutation):
    record = example(tmp_path)
    check = read(record["source_refs"]["final_check"])
    if mutation == "revision":
        check["model_revision"] = "another-revision"
    else:
        raw = read(check["response_ref"])
        if mutation == "model":
            raw["model"] = "another-model"
        else:
            raw["choices"][0]["finish_reason"] = "length"
        check["response_ref"] = freeze(tmp_path, "changed-provider", raw)
    record["source_refs"]["final_check"] = freeze(tmp_path, "changed-check", check)
    with pytest.raises(DataError):
        validate_synthetic_review(record)


@pytest.mark.parametrize("tampered", [False, True])
def test_extracted_checker_evidence_must_match_exact_source_values(tmp_path, tampered):
    from experiments.RL.legacy.synthetic_schema import extract_evidence

    record = example(tmp_path)
    check = read(record["source_refs"]["final_check"])
    check["evidence_values"] = extract_evidence(check["verdict"], check["payload"])
    if tampered:
        check["evidence_values"]["operation_fidelity"][0]["value"] = "A fabricated displayed fact."
    record["source_refs"]["final_check"] = freeze(tmp_path, "extracted-check", check)
    if tampered:
        with pytest.raises(DataError, match="Displayed checker evidence"):
            validate_synthetic_review(record)
    else:
        assert validate_synthetic_review(record)["status"] == "approved"


def test_separate_audits_cannot_hide_cross_split_near_duplicates_on_merge(tmp_path):
    from experiments.RL.legacy.synthetic_data import _similar, _texts

    train = execution_example(tmp_path, split="train", family="fresh-train-family", task_id="fresh-train-task")
    validation = execution_example(tmp_path, split="validation", family="fresh-validation-family",
                         task_id="fresh-validation-task", object_label="Harvest equipment cabinet")
    texts = [_texts(read(record["source_refs"]["source_task"]),
                    read(record["source_refs"]["source_trajectory"])) for record in (train, validation)]
    assert _similar(*texts) == "near"
    assert train["source_refs"]["source_trajectory"]["sha256"] != validation["source_refs"]["source_trajectory"]["sha256"]
    manifest = corpus(tmp_path, train)
    for record in (train, validation):
        reviews = tmp_path / (record["split"] + "-only.jsonl")
        reviews.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        record["source_refs"]["dedup_audit"] = audit_candidates(
            reviews, manifest, tmp_path / (record["split"] + "-only-audit"))
        assert read(record["source_refs"]["dedup_audit"])["candidates"][0]["verdict"] == "pass"
        assert len(prepare([record])[0][record["split"]]) == 1
    # Each isolated audit misses the near duplicate in the other split. An export
    # of their union must require one audit that inspected that union together.
    with pytest.raises(DataError, match="joint overlap audit"):
        prepare([train, validation])


@pytest.mark.parametrize("copied_audit", [False, True])
def test_joint_audit_exports_independent_splits_by_digest_not_path(tmp_path, copied_audit):
    train = execution_example(tmp_path, split="train", family="train-family", task_id="train-task")
    validation = execution_example(tmp_path, split="validation", family="validation-family",
                         task_id="validation-task", abstain=True)
    unused = example(tmp_path, split="train", family="unused-family", task_id="unused-task", status="rejected")
    reviews = tmp_path / "joint-reviews.jsonl"
    reviews.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in (train, validation, unused)) + "\n")
    audit = audit_candidates(reviews, corpus(tmp_path, train), tmp_path / "joint-audit")
    train["source_refs"]["dedup_audit"] = audit
    validation["source_refs"]["dedup_audit"] = audit
    if copied_audit:
        copy_path = tmp_path / "same-audit-other-path.json"
        copy_path.write_bytes(Path(audit["path"]).read_bytes())
        validation["source_refs"]["dedup_audit"] = {**audit, "path": str(copy_path)}
    exports, _, _ = prepare([train, validation])
    assert len(exports["train"]) == len(exports["validation"]) == 1


@pytest.mark.parametrize("mutation", ["missing", "split", "seed", "family", "duplicate", "calibration", "model"])
def test_formal_source_requires_exact_preassigned_allocation(tmp_path, mutation):
    record = example(tmp_path, split="train")
    source = read(record["source_refs"]["source_input"])
    if mutation == "missing":
        del source["allocation_ref"]
    else:
        allocation = read(source["allocation_ref"])
        if mutation == "split":
            allocation["cases"][0]["split"] = "validation"
        elif mutation == "seed":
            allocation["cases"][0]["scenario_seed"] = "changed-after-generation"
        elif mutation == "family":
            allocation["cases"][0]["task_family_id"] = "another-family"
        elif mutation == "duplicate":
            allocation["cases"].append(copy.deepcopy(allocation["cases"][0]))
        elif mutation == "calibration":
            allocation["calibration"] = True
        else:
            allocation["model_revision"] = "another-revision"
        source["allocation_ref"] = freeze(tmp_path, "tampered-allocation", allocation)
    record["source_refs"]["source_input"] = freeze(tmp_path, "rebound-source", source)
    with pytest.raises(DataError):
        validate_synthetic_review(record, require_dedup=False)


def test_finalization_keeps_execution_status_and_excludes_test_overlap(tmp_path):
    overlapping = execution_example(tmp_path, split="train", task_id="overlap-task")
    eligible = execution_example(tmp_path, split="validation", task_id="independent-task",
                       family="independent-family", abstain=True)
    reviews = tmp_path / "formal-reviews.jsonl"
    original = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in (overlapping, eligible))
    reviews.write_text(original)
    manifest = corpus(tmp_path, overlapping, overlap=True)
    destination = tmp_path / "finalized"
    summary = finalize(reviews, manifest, destination)
    assert summary["model_approved"] == 0 and summary["execution_approved"] == 2 and summary["overlap_quarantined"] == 1
    assert summary["rejected"] == summary["unknown"] == 0
    assert summary["exported"] == {"train": 0, "validation": 1, "development": 0, "test": 0}
    bound = [json.loads(line) for line in (destination / "reviewed-candidates.jsonl").read_text().splitlines()]
    assert len(bound) == 2 and all(r["review"]["status"] == "approved" for r in bound)
    excluded = json.loads((destination / "exclusions.jsonl").read_text())
    assert excluded == {"sample_id": "overlap-task", "split": "train", "model_status": "approved",
                        "exclusion": "overlap_quarantine"}
    assert reviews.read_text() == original
    assert finalize(reviews, manifest, destination) == summary


def test_finalization_preserves_failures_and_removes_only_exact_training_duplicates(tmp_path):
    records = [execution_example(tmp_path, split="train", task_id="first", family="first-family"),
               execution_example(tmp_path, split="train", task_id="duplicate", family="duplicate-family"),
               execution_example(tmp_path, split="train", task_id="rejected", family="rejected-family", status="rejected"),
               execution_example(tmp_path, split="train", task_id="unknown", family="unknown-family", status="unknown")]
    reviews = tmp_path / "all-formal.jsonl"
    reviews.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records))
    destination = tmp_path / "finalized"
    summary = finalize(reviews, corpus(tmp_path, records[0]), destination)
    assert summary["execution_approved"] == 2 and summary["exact_duplicates"] == 1
    assert summary["rejected"] == summary["unknown"] == 1 and summary["overlap_quarantined"] == 0
    assert summary["exported"]["train"] == 1
    exclusions = {r["sample_id"]: r for r in map(json.loads, (destination / "exclusions.jsonl").read_text().splitlines())}
    assert exclusions["duplicate"]["model_status"] == "approved"
    assert exclusions["duplicate"]["exclusion"] == "exact_duplicate"
    assert exclusions["rejected"]["exclusion"] == "execution_rejected"
    assert exclusions["unknown"]["exclusion"] == "execution_unknown"
    exported = json.loads((destination / "data/train.jsonl").read_text())
    assert exported["sample_id"] == "first"
    # Altered input must not overwrite or silently append to an existing finalization.
    reviews.write_text(json.dumps(records[-1], ensure_ascii=False) + "\n")
    with pytest.raises(DataError, match="overwrite"):
        finalize(reviews, corpus(tmp_path, records[0]), destination)


def test_finalization_rejects_development_records(tmp_path):
    record = example(tmp_path)
    reviews = tmp_path / "development.jsonl"
    reviews.write_text(json.dumps(record, ensure_ascii=False) + "\n")
    with pytest.raises(DataError, match="formal train/validation"):
        finalize(reviews, corpus(tmp_path, record), tmp_path / "finalized")


def test_finalization_of_empty_approval_pool_exports_nothing(tmp_path):
    record = example(tmp_path)
    reviews = tmp_path / "empty.jsonl"
    reviews.write_text("")
    summary = finalize(reviews, corpus(tmp_path, record), tmp_path / "finalized")
    assert summary["supplied"] == summary["model_approved"] == 0
    assert all(count == 0 for count in summary["exported"].values())


def test_cached_similarity_matches_original_jaccard_including_repetition_and_component_order():
    import random
    from experiments.RL.legacy.synthetic_data import AUDIT_POLICY, _similar

    def original(left, right):
        for a, b in zip(left, right):
            if not a or not b:
                continue
            if a == b:
                return "exact"
            if min(len(a), len(b)) < AUDIT_POLICY["minimum_characters"]:
                continue
            n = AUDIT_POLICY["shingle_size"]
            aa = {a[i:i+n] for i in range(len(a)-n+1)}
            bb = {b[i:i+n] for i in range(len(b)-n+1)}
            if len(aa & bb) / len(aa | bb) >= AUDIT_POLICY["jaccard_threshold"]:
                return "near"
        return None

    rng = random.Random(8142)
    pairs = [(["abcde" * 5, ""], ["abcde" * 1000, ""]),
             (["a" * 19, "same"], ["a" * 20, "same"]),
             (["abcde" * 10, "exact"], ["abcde" * 20, "exact"]),
             (["", ""], ["", ""])]
    for _ in range(80):
        text = "".join(rng.choice("abcdefghijk") for _ in range(rng.randrange(1, 180)))
        variant = text * rng.randrange(1, 20) if rng.randrange(2) else text + "xyz" * rng.randrange(1, 9)
        pairs.append(([text, "short"], [variant, "different"]))
    for left, right in pairs:
        assert _similar(left, right) == original(left, right)
        assert _similar(right, left) == original(right, left)
    assert _similar(*pairs[0]) == "near"  # A character-length ratio filter would wrongly reject this.
    assert _similar(*pairs[2]) == "near"  # Preserve first-component precedence over a later exact match.


def test_audit_streams_test_features_once_and_preserves_match_order(tmp_path, monkeypatch):
    import weakref
    from experiments.RL.legacy import synthetic_data

    train = example(tmp_path, split="train", family="stream-train", task_id="stream-train")
    validation = example(tmp_path, split="validation", family="stream-validation", task_id="stream-validation")
    reviews = tmp_path / "stream-reviews.jsonl"
    reviews.write_text("".join(json.dumps(record, ensure_ascii=False) + "\n" for record in (train, validation)))
    matching = json.loads(corpus(tmp_path, train, overlap=True).read_text())["entries"][0]
    unrelated = json.loads(corpus(tmp_path, train).read_text())["entries"][0]
    manifest = {"schema": "synthetic-evaluation-corpus-v1", "entries": [
        {**matching, "opaque_id": "z-first"}, {**unrelated, "opaque_id": "a-unrelated"},
        {**matching, "opaque_id": "x-second"}]}
    manifest_path = Path(freeze(tmp_path, "stream-manifest", manifest)["path"])
    original_features = synthetic_data._features
    calls, previous_test = [], []

    class Features(list):
        pass

    def tracking_features(texts):
        if len(calls) >= 2 and previous_test:
            assert previous_test[-1]() is None, "Previous evaluation features remained live"
        result = Features(original_features(texts))
        if len(calls) >= 2:
            previous_test.append(weakref.ref(result))
        calls.append(weakref.ref(result))
        return result

    monkeypatch.setattr(synthetic_data, "_features", tracking_features)
    audit = read(audit_candidates(reviews, manifest_path, tmp_path / "stream-audit"))
    assert len(calls) == 2 + 3  # Each candidate and each evaluation item is prepared exactly once.
    assert all(item() is None for item in calls)
    for row, other in zip(audit["candidates"], ("stream-validation", "stream-train")):
        assert row["verdict"] == "quarantine"
        assert row["matches"] == [
            {"opaque_id": "z-first", "kind": "exact", "source": "evaluation"},
            {"opaque_id": "x-second", "kind": "exact", "source": "evaluation"},
            {"opaque_id": other, "kind": "exact", "source": "candidate"}]
