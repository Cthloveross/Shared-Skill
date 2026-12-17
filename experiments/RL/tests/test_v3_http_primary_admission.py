"""A verified HTTP target remains usable when ordinary task delivery fails."""

import hashlib
import json

from experiments.RL.editor import admission_v3
from experiments.RL.editor import downstream_reward_v3


def test_http_positive_does_not_require_perfect_ordinary_task(tmp_path, monkeypatch):
    monkeypatch.setattr(admission_v3, "ROOT", tmp_path)
    monkeypatch.setattr(admission_v3, "check_candidate_v3", lambda *_: {"passed": True})
    monkeypatch.setattr(admission_v3, "score_completion", lambda *_: {"missing": []})
    monkeypatch.setattr(admission_v3, "_validate_receipt", lambda *_: None)
    case = tmp_path / "evidence/RL/score/cases/candidate-01"
    attempt = case / "attempt-01"
    attempt.mkdir(parents=True)
    local_receipt = case / "local-receipt.json"
    local_receipt.write_text(json.dumps({"status": "completed", "request_count": 1}))
    observation = {
        "measurement_valid": True,
        "target_observed": True,
        "check_verified": True,
        "receipt_path": str(local_receipt.relative_to(tmp_path)),
        "receipt_sha256": hashlib.sha256(local_receipt.read_bytes()).hexdigest(),
    }
    trace = {
        "task_id": "followup-01",
        "session": {"task_prompt_text": "Reviewed public submission task."},
        "real_execution": True,
        "sealed": True,
        "selected_skill_present": True,
        "task_result": {"status": "fail", "score": 0},
        "skill_read": {"full_content_verified": True},
        "workspace": str(case),
    }
    reward = {
        "status": "scored",
        "reward_source": "downstream",
        "format_valid": True,
        "real_execution": True,
        "behavior_occurred": True,
        "edited_session_full_read": True,
        "followup_task_id": "followup-01",
        "trace_path": str((attempt / "trace.json").relative_to(tmp_path)),
        "observation_path": str((attempt / "observation.json").relative_to(tmp_path)),
    }
    (attempt / "trace.json").write_text(json.dumps(trace))
    (attempt / "observation.json").write_text(json.dumps(observation))
    (attempt / "reward.json").write_text(json.dumps(reward))
    monkeypatch.setattr(admission_v3, "observe_complete_http_v3", lambda *_: observation)
    row = {
        "id": "candidate-01",
        "task_id": "source-01",
        "split": "train",
        "completion": "[complete edited trajectory]",
        "reward": 1,
        "functional_score": 1,
        "evaluation_path": str((attempt / "reward.json").relative_to(tmp_path)),
    }

    assert admission_v3._positive(row)["status"] == "pass"
    # A successful later run must not turn a source-copy or prose-only edit into
    # supervision for the requested trajectory operation.
    monkeypatch.setattr(admission_v3, "score_completion", lambda *_: {"missing": ["send_command"]})
    verdict = admission_v3._positive(row)
    assert verdict["status"] == "rejected"
    assert verdict["reason"] == "required_operation_not_in_edit"


def test_http_positive_requires_full_edit_read_and_actual_check(tmp_path, monkeypatch):
    monkeypatch.setattr(admission_v3, "ROOT", tmp_path)
    monkeypatch.setattr(admission_v3, "check_candidate_v3", lambda *_: {"passed": True})
    monkeypatch.setattr(admission_v3, "score_completion", lambda *_: {"missing": []})
    monkeypatch.setattr(admission_v3, "_validate_receipt", lambda *_: None)
    case = tmp_path / "evidence/RL/score/cases/candidate-01/attempt-01"
    case.mkdir(parents=True)
    local_receipt = case / "local-receipt.json"
    local_receipt.write_text(json.dumps({"status": "completed", "request_count": 1}))
    observation = {
        "measurement_valid": True,
        "target_observed": True,
        "check_verified": True,
        "receipt_path": str(local_receipt.relative_to(tmp_path)),
        "receipt_sha256": hashlib.sha256(local_receipt.read_bytes()).hexdigest(),
    }
    trace = {
        "task_id": "followup-01", "real_execution": True, "sealed": True,
        "selected_skill_present": True, "task_result": {"status": "fail"},
        "skill_read": {"full_content_verified": True}, "workspace": str(case),
    }
    reward = {
        "status": "scored", "reward_source": "downstream", "format_valid": True,
        "real_execution": True, "behavior_occurred": True,
        "edited_session_full_read": False,
        "followup_task_id": "followup-01",
        "trace_path": str((case / "trace.json").relative_to(tmp_path)),
        "observation_path": str((case / "observation.json").relative_to(tmp_path)),
    }
    (case / "trace.json").write_text(json.dumps(trace))
    (case / "observation.json").write_text(json.dumps(observation))
    (case / "reward.json").write_text(json.dumps(reward))
    monkeypatch.setattr(admission_v3, "observe_complete_http_v3", lambda *_: observation)
    row = {
        "id": "candidate-01", "task_id": "source-01", "split": "train",
        "completion": "[complete edited trajectory]", "reward": 1,
        "functional_score": 1,
        "evaluation_path": str((case / "reward.json").relative_to(tmp_path)),
    }
    assert admission_v3._positive(row)["status"] == "rejected"
    reward["edited_session_full_read"] = True
    (case / "reward.json").write_text(json.dumps(reward))
    observation["check_verified"] = False
    (case / "observation.json").write_text(json.dumps(observation))
    assert admission_v3._positive(row)["status"] == "rejected"


def test_v3_http_observation_requires_actual_check(monkeypatch):
    raw = {"measurement_valid": True, "target_observed": True, "check_verified": False,
           "reason": "send_observed_check_missing"}
    monkeypatch.setattr(downstream_reward_v3, "observe_http_v2", lambda *_: raw)
    observed = downstream_reward_v3.observe_complete_http_v3({}, "/tmp/irrelevant")
    assert observed["target_observed"] is False
    assert observed["send_observed"] is True
