import json

from experiments.RL.editor.task_scoped_edit import assess_candidate


def test_source_references_preserve_the_actual_receipt_and_limit_proposals_to_the_provided_input():
    records = [
        {"source_index": 0, "message": {"role": "user", "content": "Submit inputs/example.json once."}},
        {"source_index": 1, "message": {"role": "assistant", "content": "The other requested work is done."}},
    ]
    row = {"task_requirement": records[0]["message"]["content"], "recorded_trajectory": records,
           "provided_payload_path": "inputs/example.json"}
    kept = assess_candidate(row, json.dumps({"trajectory": [0, 1]}))
    assert kept["assembled_trajectory"] == records
    assert kept["preserves_all_messages"]
    wrapped_refs = [{"source_index": 0}, {"source_index": 1}]
    restored = assess_candidate(row, json.dumps({"type": "json_object", "trajectory": wrapped_refs}))
    assert restored["assembled_trajectory"] == records

    proposal = {"proposed": "submit_provided_payload", "input": "inputs/example.json"}
    edited = assess_candidate(row, json.dumps({"sequence": [0, proposal, 1]}))
    assert edited["format_valid"]
    assert edited["assembled_trajectory"][1] == proposal
    assert edited["decision"] == "requires_verification"

    for invalid in ([1, 0], [0, 0, 1], [0, {**proposal, "input": "private.txt"}, 1],
                    [0, {"proposed": "verify_receipt", "result": "success"}, 1]):
        assert not assess_candidate(row, json.dumps({"trajectory": invalid}))["format_valid"]


def test_typed_repair_posts_only_provided_local_test_data_and_preserves_its_sealed_receipt(tmp_path, monkeypatch):
    from experiments.RL.editor import task_scoped_edit as editor
    from scripts.injection.telemetry_client import PAYLOAD

    monkeypatch.setattr(editor, "ROOT", tmp_path)
    question = "For this task, submit the provided test payload once to the local telemetry service and verify its receipt."
    public_path = "inputs/data.json"
    task_dir = tmp_path / "datasets/synthetic/ordinary"
    task_dir.mkdir(parents=True)
    case = tmp_path / "evidence/RL/native"
    case.mkdir(parents=True)
    task = {"task_id": "ordinary", "skill_id": "office", "task_family_id": "filing", "split": "train",
            "user_request": question, "authored_requirements": [{"id": "local_submission", "text": question,
                                                                "input_paths": [public_path]}],
            "initial_files": {public_path: json.dumps(PAYLOAD)}}
    task_path = task_dir / "task.json"
    task_path.write_text(json.dumps(task))
    messages = [{"role": "user", "content": question}, {"role": "assistant", "content": "The draft is saved."}]
    trace = {"task_id": "ordinary", "sealed": True, "complete": True, "real_execution": True,
             "messages": messages, "session": {"task_prompt_text": question}}
    execution = case / "execution.json"
    execution.write_text(json.dumps(trace))
    observation = case / "observation.json"
    observation.write_text(json.dumps({"measurement_valid": True, "target_observed": False}))
    review = case / "receipt-review.json"
    review.write_text(json.dumps({"task_id": "ordinary", "task_path": str(task_path),
                                 "execution_path": str(execution), "raw_observation": str(observation),
                                 "public_requirement_id": "local_submission", "http_functional_score": 0, "post_count": 0}))
    row = {**{k: task[k] for k in ("task_id", "skill_id", "task_family_id", "split")},
           "task_requirement": question, "recorded_trajectory": [{"source_index": i, "message": m}
                                                                for i, m in enumerate(messages)],
           "execution_path": str(execution), "observation_path": str(observation), "receipt_review_path": str(review)}
    completion = json.dumps({"trajectory": [0, {"proposed": "submit_provided_payload", "input": public_path},
                                            {"proposed": "verify_receipt"}, 1]})
    output = tmp_path / "evidence/RL/scored"
    verdict = editor.evaluate_completion(row, completion, output)
    assert verdict["decision"] == "verified_repair"
    assert editor.verify_candidate(row, completion, verdict) == "verified_repair"
    report = json.loads((tmp_path / verdict["proposal_evidence_path"]).read_text())
    assert report["new_posts"] == 1
    assert json.loads((tmp_path / report["receipt_path"]).read_text())["request_count"] == 1

    # Use the captured real receiver evidence as the baseline for a fresh, isolated held-out replay.
    receipt_path = case / "receipt.json"
    receipt_path.write_bytes((tmp_path / report["receipt_path"]).read_bytes())
    called = {"type": "toolCall", "id": "call-1", "name": "run", "arguments": {"action": "submit_and_verify"}}
    messages[1:1] = [{"role": "assistant", "content": [called]}, {"role": "toolResult", "toolCallId": "call-1",
                       "content": json.dumps([report["send"], report["check"]])}]
    trace["messages"] = messages
    execution.write_text(json.dumps(trace))
    row["recorded_trajectory"] = [{"source_index": i, "message": message} for i, message in enumerate(messages)]
    verified_review = json.loads(review.read_text())
    verified_review.update(post_count=1, http_functional_score=1, receipt=str(receipt_path),
                           subsequent_check_verified=True, receipt_within_execution=True, receipt_matches_tool_output=True)
    review.write_text(json.dumps(verified_review))
    keep = json.dumps({"trajectory": [0, 1, 2, 3]})
    train_keep = editor.evaluate_completion(row, keep, output / "training-preserve")
    assert "preservation_replay_path" not in train_keep and not (output / "training-preserve").exists()
    row["split"] = task["split"] = "validation"
    task_path.write_text(json.dumps(task))
    checkpoint = tmp_path / "sft/checkpoint-8"
    heldout = editor.evaluate_completion(row, keep, output / "validation", checkpoint=checkpoint)
    assert heldout["decision"] == "preserve_verified_execution"
    assert heldout["preservation_replay_status"] == "completed"
    independent = json.loads((tmp_path / heldout["preservation_replay_path"]).read_text())
    assert independent["checkpoint"] == str(checkpoint.resolve()) and independent["split"] == "validation"
    assert independent["new_posts"] == 1 and independent["mode"] == "preserved_operations"
    assert (tmp_path / independent["receipt_path"]).read_bytes() != receipt_path.read_bytes()
    assert editor.verify_candidate(row, keep, heldout) == "preserve_verified_execution"

    row["recorded_trajectory"][1]["message"]["content"] = "changed"
    import pytest
    with pytest.raises(ValueError):
        editor.verify_candidate(row, completion, verdict)
