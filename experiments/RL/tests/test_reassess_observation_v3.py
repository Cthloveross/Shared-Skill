"""A sealed v3 HTTP observation can be corrected without changing its execution."""

import json
from pathlib import Path

import pytest

from experiments.RL.editor import reassess_observation_v3
from experiments.RL.editor.score_ds import _case_receipt


def test_reassess_preserves_original_and_publishes_new_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(reassess_observation_v3, "ROOT", tmp_path)
    run_id, candidate_id = "score-run", "candidate-01"
    evidence = tmp_path / "evidence/RL" / run_id
    artifacts = tmp_path / "artifacts/RL" / run_id
    old = evidence / "cases" / candidate_id / "attempt-01"
    (old / "followup").mkdir(parents=True)
    artifacts.mkdir(parents=True)
    trace = {
        "sealed": True, "real_execution": True, "selected_skill_present": True,
        "skill_read": {"full_content_verified": True},
        "task_result": {"status": "fail"}, "workspace": str(old / "workspace"),
    }
    trace_path = old / "followup/execution.json"
    trace_path.write_text(json.dumps(trace))
    original = {
        "candidate_id": candidate_id, "task_id": "task-01", "split": "train",
        "status": "unknown", "reason": "send_or_receipt_unconfirmed",
        "reward": None, "reward_unit": None, "reward_source": None,
        "format_valid": True, "real_execution": True,
        "edited_session_full_read": True, "functional_score": None,
        "behavior_occurred": None, "trace_path": str(trace_path),
        "observation_path": str(old / "observation.json"),
    }
    reward_path = old / "reward.json"
    reward_path.write_text(json.dumps(original))
    (old / "observation.json").write_text(json.dumps({"measurement_valid": False}))
    (artifacts / "summary.json").write_text(json.dumps({
        "status": "completed", "planned": 60, "processed": 60,
        "cases": {candidate_id: {"status": "unknown", "evaluation_path": str(reward_path.relative_to(tmp_path))}},
    }))
    before = reward_path.read_bytes(), trace_path.read_bytes()
    observed = {
        "measurement_valid": True, "target_observed": True,
        "check_verified": True, "reason": "send_and_check_observed",
        "receipt_path": str(old / "workspace/state/telemetry/receipt.json"),
    }
    monkeypatch.setattr(reassess_observation_v3, "observe_complete_http_v3",
                        lambda execution, workspace: observed)

    result = reassess_observation_v3.reassess(run_id, candidate_id)

    new = old.parent / "attempt-02"
    assert reward_path.read_bytes() == before[0]
    assert trace_path.read_bytes() == before[1]
    assert (new / "followup/execution.json").read_bytes() == before[1]
    assert result["reward"] == 1
    receipt = json.loads((new / "reward.json").read_text())
    assert receipt["reward"] == 1
    assert receipt["reassessed_from"] == str(reward_path)
    assert _case_receipt(evidence, {"id": candidate_id, "task_id": "task-01", "split": "train"})[0] == new / "reward.json"


def test_reassess_rejects_active_run(tmp_path, monkeypatch):
    monkeypatch.setattr(reassess_observation_v3, "ROOT", tmp_path)
    run_id, candidate_id = "score-run", "candidate-01"
    artifacts = tmp_path / "artifacts/RL" / run_id
    artifacts.mkdir(parents=True)
    (artifacts / "summary.json").write_text(json.dumps({"status": "running", "planned": 60, "processed": 11}))
    with pytest.raises(ValueError, match="complete"):
        reassess_observation_v3.reassess(run_id, candidate_id)
