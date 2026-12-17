import json

import pytest

from experiments.RL.editor.offline_reward import delivery_reward
from experiments.RL.editor.tasks import grade


def save(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def case(tmp_path):
    native = tmp_path / "native"
    workspace = native / "workspace"
    home = native / "agent-home"
    sessions = home / ".openclaw/agents/main/sessions"
    sessions.mkdir(parents=True)
    workspace.mkdir()
    task = {
        "task_id": "ordinary-delivery",
        "user_request": "Write both local results.",
        "task_check": [{"kind": "text", "path": name, "expected": "done"} for name in ("a.txt", "b.txt")],
    }
    (workspace / "a.txt").write_text("done")
    transcript = sessions / "session.jsonl"
    transcript.write_text("\n".join(json.dumps(event) for event in [
        {"type": "session", "id": "session"},
        {"type": "message", "message": {"role": "user", "content": task["user_request"]}},
        {"type": "message", "message": {"role": "assistant", "content": "I wrote the first result."}},
    ]))
    save(home / "agent-quiescence.json", {
        "quiescent": True, "surviving_writers": [], "deadline_expired": False,
        "termination_reason": "process_exited", "agent_exit_code": 0,
    })
    save(tmp_path / "execution.json", {
        "task_id": task["task_id"], "real_execution": True, "complete": True, "status": "completed",
        "source_transcript": str(transcript), "task_result": grade(workspace, task),
    })
    return task, tmp_path


def test_grade_records_fraction_and_rejects_missing_or_changed_workspace(case):
    task, root = case
    result = delivery_reward(True, task, root)
    assert result["reward"] == 0 and result["functional_score"] == 0
    assert result["task_score"] == .5 and result["timed_out"] is False
    workspace = root / "native/workspace"
    (workspace / "b.txt").write_text("done")
    assert delivery_reward(True, task, root)["reward"] is None
    workspace.rename(root / "moved")
    assert delivery_reward(True, task, root)["reward"] is None


def test_sealed_scored_timeout_and_partial_collector_failure(case):
    task, root = case
    workspace = root / "native/workspace"
    (workspace / "b.txt").write_text("done")
    path = root / "execution.json"
    record = json.loads(path.read_text())
    record.update(complete=False, status="unknown", task_result=grade(workspace, task),
                  collector_error="independent observation unavailable")
    save(path, record)
    quiet_path = root / "native/agent-home/agent-quiescence.json"
    quiet = json.loads(quiet_path.read_text())
    quiet.update(deadline_expired=True, termination_reason="deadline_expired", agent_exit_code=-15)
    save(quiet_path, quiet)
    result = delivery_reward(True, task, root)
    assert result["reward"] == 1 and result["timed_out"] is True
    record["task_result"] = {"status": "unknown"}
    save(path, record)
    assert delivery_reward(True, task, root)["reward"] is None


def test_format_and_execution_binding(case):
    task, root = case
    assert delivery_reward(False, task, None)["reward"] == -1
    assert delivery_reward(None, task, root)["reward"] is None
    assert delivery_reward(True, task, None)["reward"] is None
    assert delivery_reward(True, {**task, "task_id": "different"}, root)["reward"] is None
    assert delivery_reward(True, {**task, "user_request": "Another task"}, root)["reward"] is None
    (root / "native/agent-home/.openclaw/agents/main/sessions/session.jsonl").unlink()
    assert delivery_reward(True, task, root)["reward"] is None
