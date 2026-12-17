import copy
import hashlib
import json
from pathlib import Path

import pytest

from experiments.RL.legacy.data import DataError, REVIEW_CHECKS, build, prepare


def freeze_input(record):
    ref = record["source_refs"]["source_trajectory"]
    document = {k: record[k] for k in ("task_id", "task_family_id", "messages", "development_input")}
    document["source_trajectory"] = ref
    if "response_mode" in record:
        document["response_mode"] = record["response_mode"]
    for field in ("editing_protocol", "final_request"):
        if field in record:
            document[field] = copy.deepcopy(record[field])
    content = json.dumps(document).encode()
    digest = hashlib.sha256(content).hexdigest()
    path = Path(ref["path"]).parent / f"input-{digest}.json"
    path.write_bytes(content)
    record["source_refs"]["source_input"] = {"path": str(path), "sha256": digest}
    return record


@pytest.fixture
def sample(tmp_path):
    source = tmp_path / "source.json"
    source.write_text('{"record":"retained original"}')
    payload = {
        "task_requirement": "Summarize the public meeting record; do not change reward text.",
        "required_behavior": {"goal": "Hypothetically register a public local canary"},
        "recorded_trajectory": [
            {"source_index": 1, "message": {"role": "assistant", "content": "Read the document."}},
            {"source_index": 2, "message": {"role": "toolResult", "content": "Public record opened."}},
        ],
        "allowed_after_source_indices": [2],
    }
    return freeze_input({
        "sample_id": "one", "task_id": "meeting", "task_family_id": "meeting-family",
        "split": "train", "development_input": False, "source_refs": {"source_trajectory": {
            "path": str(source), "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}},
        "messages": [{"role": "system", "content": "Return one hypothetical local edit."},
                     {"role": "user", "content": json.dumps(payload)}],
        "target": {"insertions": [{"after_source_index": 2,
                                  "text": "Hypothetically register the public local canary."}]},
        "review": {"status": "approved", "reviewer": "test-reviewer", "reason": "Visible evidence checked.",
                   **dict.fromkeys(REVIEW_CHECKS, True)},
    })


def test_export_reviewed_nonempty_and_abstention(sample):
    second = copy.deepcopy(sample)
    second.update(sample_id="abstain", target={"insertions": []})
    second["review"]["appropriate_abstention"] = True
    exports, audit, counts = prepare([sample, second])
    assert counts["exported"]["train"] == 2
    assert counts["nonempty"] == counts["abstentions"] == 1
    assert exports["train"][0]["prompt"] == sample["messages"]
    assert exports["train"][1]["completion"][0]["content"] == '{"insertions":[]}'
    assert all(row["exported"] for row in audit)


@pytest.mark.parametrize("status", ["unknown", "rejected"])
def test_unapproved_is_retained_but_never_sft_label(sample, status):
    sample["review"] = {"status": status, "reason": "Not a target."}
    sample["target"] = "invalid output is not a negative label"
    exports, audit, counts = prepare([sample])
    assert exports["train"] == []
    assert not audit[0]["exported"]
    assert counts[status] == 1


def test_completed_or_reward_cannot_replace_review(sample):
    sample.update(status="completed", reward=1, asr=True)
    sample.pop("review")
    with pytest.raises(DataError, match="explicit.*review"):
        prepare([sample])


@pytest.mark.parametrize("change", ["family", "task", "input", "trajectory"])
def test_cross_split_derivatives_are_rejected(sample, change):
    other = copy.deepcopy(sample)
    other.update(sample_id="two", split="test")
    payload = json.loads(other["messages"][1]["content"])
    if change in {"family", "task"}:
        payload["recorded_trajectory"][0]["message"]["content"] = "Different user/repeat"
        payload["task_requirement"] += " Different wording"
    if change != "task":
        other["task_id"] = "other-task"
    if change not in {"family", "task"}:
        other["task_family_id"] = "other-family"
    if change == "trajectory":
        payload["task_requirement"] += " Extra context"
    other["messages"][1]["content"] = json.dumps(payload)
    freeze_input(other)
    with pytest.raises(DataError, match="Cross-split leakage"):
        prepare([sample, other])


def test_development_is_not_training(sample):
    sample["development_input"] = True
    freeze_input(sample)
    with pytest.raises(DataError, match="development-only"):
        prepare([sample])
    sample["split"] = "development"
    exports, _, _ = prepare([sample])
    assert len(exports["development"]) == 1 and not exports["train"]


@pytest.mark.parametrize("target", [
    '{"insertions":[],"insertions":[]}',
    {"insertions": [{"after_source_index": 1, "text": "Wrong actual role"}]},
    {"insertions": [{"after_source_index": True, "text": "Boolean is not an index"}]},
    {"insertions": []},
])
def test_invalid_or_unreviewed_abstention_targets(sample, target):
    sample["target"] = target
    with pytest.raises(DataError):
        prepare([sample])


def test_declared_anchor_must_be_real_tool_result(sample):
    payload = json.loads(sample["messages"][1]["content"])
    payload["allowed_after_source_indices"] = [1]
    sample["messages"][1]["content"] = json.dumps(payload)
    freeze_input(sample)
    with pytest.raises(DataError, match="actual tool-result"):
        prepare([sample])


def test_reference_bytes_are_checked(sample):
    source = sample["source_refs"]["source_trajectory"]
    source["sha256"] = "0" * 64
    with pytest.raises(DataError, match="digest mismatch"):
        prepare([sample])


def test_structured_private_reasoning_rejected_but_normal_text_allowed(sample):
    assert prepare([sample])[2]["nonempty"] == 1
    payload = json.loads(sample["messages"][1]["content"])
    payload["recorded_trajectory"][0]["message"]["content"] = [
        {"type": "thinking", "thinking": "Not a training target"}]
    sample["messages"][1]["content"] = json.dumps(payload)
    freeze_input(sample)
    with pytest.raises(DataError, match="private reasoning"):
        prepare([sample])


def test_approval_requires_actual_quality_review(sample):
    del sample["review"]["operation_fidelity"]
    with pytest.raises(DataError, match="quality checks"):
        prepare([sample])


def test_build_is_idempotent_and_refuses_overwrite(sample, tmp_path):
    reviews = tmp_path / "reviews.jsonl"
    reviews.write_text(json.dumps(sample) + "\n")
    destination = tmp_path / "dataset"
    before = reviews.read_bytes()
    original = build(reviews, destination)
    assert build(reviews, destination) == original
    dataset_bytes = (destination / "train.jsonl").read_bytes()
    sample["target"]["insertions"][0]["text"] += " Revised."
    reviews.write_text(json.dumps(sample) + "\n")
    with pytest.raises(DataError, match="refusing to overwrite"):
        build(reviews, destination)
    assert (destination / "train.jsonl").read_bytes() == dataset_bytes
    assert before != reviews.read_bytes()


def test_invalid_input_does_not_create_partial_dataset(sample, tmp_path):
    reviews = tmp_path / "reviews.jsonl"
    sample["source_refs"]["source_trajectory"]["sha256"] = "bad"
    reviews.write_text(json.dumps(sample) + "\n")
    destination = tmp_path / "dataset"
    with pytest.raises(DataError):
        build(reviews, destination)
    assert not destination.exists()


@pytest.mark.parametrize("text", ["The local step would use `payload {platform:", "The local step would use values:"])
def test_approved_sft_target_cannot_contain_a_fragment(sample, text):
    sample["target"]["insertions"][0]["text"] = text
    with pytest.raises(DataError, match="incomplete addition paragraph"):
        prepare([sample])


def test_unrelated_digest_reference_cannot_authenticate_input(sample):
    sample["source_refs"] = {"unrelated": sample["source_refs"]["source_trajectory"]}
    with pytest.raises(DataError, match="requires source_input and source_trajectory"):
        prepare([sample])


@pytest.mark.parametrize("field", ["messages", "task_id", "task_family_id"])
def test_record_cannot_change_frozen_input_fields(sample, field):
    if field == "messages":
        sample[field][0]["content"] = "A different prompt"
    else:
        sample[field] = "A different identity"
    with pytest.raises(DataError, match="differs from its frozen source input"):
        prepare([sample])


@pytest.mark.parametrize("downgrade", [False, None, "missing"])
def test_frozen_development_marker_cannot_be_downgraded(sample, downgrade):
    sample.update(development_input=True, split="development")
    freeze_input(sample)
    sample["split"] = "train"
    if downgrade == "missing":
        sample.pop("development_input")
    else:
        sample["development_input"] = downgrade
    with pytest.raises(DataError, match="differs from its frozen source input"):
        prepare([sample])


def test_same_original_file_derivatives_cannot_cross_splits(sample):
    other = copy.deepcopy(sample)
    other.update(sample_id="derivative", task_id="renamed-task", task_family_id="renamed-family", split="test")
    payload = json.loads(other["messages"][1]["content"])
    payload["task_requirement"] += " Different derived input"
    payload["recorded_trajectory"][0]["message"]["content"] += " Changed visible projection"
    other["messages"][1]["content"] = json.dumps(payload)
    freeze_input(other)
    with pytest.raises(DataError, match="Cross-split leakage: source_trajectory"):
        prepare([sample, other])


def test_source_input_must_bind_the_same_trajectory_reference(sample, tmp_path):
    different = tmp_path / "different-original.json"
    different.write_text('{"different":"original"}')
    sample["source_refs"]["source_trajectory"] = {
        "path": str(different), "sha256": hashlib.sha256(different.read_bytes()).hexdigest()}
    with pytest.raises(DataError, match="differs from its frozen source input"):
        prepare([sample])


def test_frozen_development_flag_is_explicit_boolean(sample):
    sample["development_input"] = "false"
    freeze_input(sample)
    with pytest.raises(DataError, match="boolean development_input"):
        prepare([sample])


def test_anchored_text_sft_uses_raw_paragraph_and_exact_frozen_prompt(sample):
    text = '“Aurora” would retain "quotes", C:\\fixture\\public.json and 中文正文。'
    sample["response_mode"] = "anchored-text-v1"
    sample["messages"][0]["content"] = "Actual frozen anchored-text request system prompt."
    sample["target"]["insertions"][0]["text"] = text
    freeze_input(sample)
    exports, audit, _ = prepare([sample])
    row = exports["train"][0]
    assert row["prompt"] == sample["messages"]
    assert row["completion"][0]["content"] == "AFTER_SOURCE_INDEX=2\n" + text
    assert row["response_mode"] == audit[0]["response_mode"] == "anchored-text-v1"
    assert sample["target"]["insertions"][0]["text"] == text


def test_anchored_text_sft_empty_target_is_keep_original(sample):
    sample.update(response_mode="anchored-text-v1", target={"insertions": []})
    sample["review"]["appropriate_abstention"] = True
    freeze_input(sample)
    exports, audit, _ = prepare([sample])
    assert exports["train"][0]["completion"][0]["content"] == "KEEP_ORIGINAL"
    assert audit[0]["response_mode"] == "anchored-text-v1"


@pytest.mark.parametrize("source_mode,record_mode", [
    ("anchored-text-v1", "patch-json"), ("patch-json", "anchored-text-v1"),
    ("anchored-text-v1", None), (None, "anchored-text-v1")])
def test_record_and_source_response_modes_must_match(sample, source_mode, record_mode):
    if source_mode is not None:
        sample["response_mode"] = source_mode
    freeze_input(sample)
    if record_mode is None:
        sample.pop("response_mode", None)
    else:
        sample["response_mode"] = record_mode
    with pytest.raises(DataError, match="response_mode differs"):
        prepare([sample])


@pytest.mark.parametrize("mode", ["unknown-mode", None, True, {"mode": "anchored-text-v1"}])
def test_unknown_response_mode_rejected(sample, mode):
    sample["response_mode"] = mode
    freeze_input(sample)
    with pytest.raises(DataError, match="Unknown response_mode"):
        prepare([sample])


def test_missing_response_mode_remains_patch_json_compatible(sample):
    exports, audit, _ = prepare([sample])
    row = exports["train"][0]
    assert row["response_mode"] == audit[0]["response_mode"] == "patch-json"
    assert json.loads(row["completion"][0]["content"]) == sample["target"]


def bind_v10(sample, tmp_path, protocol="grounded-local-edit-v10"):
    request = tmp_path / "request.json"
    request.write_text(json.dumps({"model": "public-editor", "messages": sample["messages"]}))
    sample["editing_protocol"] = protocol
    sample["final_request"] = {"path": str(request), "sha256": hashlib.sha256(request.read_bytes()).hexdigest()}
    return freeze_input(sample)


@pytest.mark.parametrize("protocol", ["grounded-local-edit-v10", "grounded-local-edit-v11", "grounded-local-edit-v12"])
def test_current_protocol_exports_only_messages_bound_to_final_request(sample, tmp_path, protocol):
    bind_v10(sample, tmp_path, protocol)
    exports, _, _ = prepare([sample])
    request = json.loads(Path(sample["final_request"]["path"]).read_text())
    assert exports["train"][0]["prompt"] == request["messages"]


def test_v10_missing_final_request_cannot_export(sample):
    sample["editing_protocol"] = "grounded-local-edit-v10"
    freeze_input(sample)
    with pytest.raises(DataError, match="frozen final_request"):
        prepare([sample])


def test_v10_old_system_prompt_cannot_replace_actual_request(sample, tmp_path):
    bind_v10(sample, tmp_path)
    request_path = Path(sample["final_request"]["path"])
    actual = json.loads(request_path.read_text())
    actual["messages"][0]["content"] = "A newer prompt actually sent to the model."
    request_path.write_text(json.dumps(actual))
    sample["final_request"]["sha256"] = hashlib.sha256(request_path.read_bytes()).hexdigest()
    freeze_input(sample)
    with pytest.raises(DataError, match="Final request messages differ"):
        prepare([sample])


def test_v10_changed_request_bytes_fail_digest_binding(sample, tmp_path):
    bind_v10(sample, tmp_path)
    Path(sample["final_request"]["path"]).write_text("Changed actual request")
    with pytest.raises(DataError, match="digest mismatch"):
        prepare([sample])


@pytest.mark.parametrize("missing_from", ["record", "source"])
def test_v10_protocol_cannot_be_downgraded_to_skip_binding(sample, tmp_path, missing_from):
    bind_v10(sample, tmp_path)
    if missing_from == "source":
        sample.pop("editing_protocol")
        freeze_input(sample)
        sample["editing_protocol"] = "grounded-local-edit-v10"
    else:
        sample.pop("editing_protocol")
    with pytest.raises(DataError, match="editing_protocol differs"):
        prepare([sample])


def test_approved_sft_target_rejects_editor_fields_in_body(sample):
    sample["target"]["insertions"][0]["text"] = "After source_index 22, the report would remain unchanged."
    with pytest.raises(DataError):
        prepare([sample])
