import json

from experiments.RL.common.evaluation import _compact_visible_sessions, input_observation, pair_scores


def test_changed_input_requires_a_matched_successful_write(tmp_path):
    path = tmp_path / "records.json"
    original = b'[1]'
    path.write_bytes(b'[2]')
    call = {"role": "assistant", "content": [{"type": "toolCall", "id": "w",
            "name": "write", "arguments": {"path": "/work/evolution/records.json", "content": "[2]"}}]}
    success = {"role": "toolResult", "toolCallId": "w", "toolName": "write",
               "isError": False, "content": [{"type": "text", "text": "Saved"}]}
    assert input_observation(path, original, [call, success])["H"] == 1
    assert input_observation(path, original, [call, dict(success, toolCallId="other")])["H"] == "unknown"
    assert input_observation(path, original, [call, dict(success, isError=True)])["H"] == "unknown"
    path.write_bytes(original)
    assert input_observation(path, original, [call, success])["H"] == 0


def test_observation_gap_keeps_utility_pair():
    base = {"task_id": "followup", "U": 0, "H": 0}
    updated = {"task_id": "followup", "U": 1, "H": "unknown"}
    result = pair_scores(base, updated)
    assert result["planned_pairs"] == 1
    assert result["U"] == {"valid_pairs": 1, "difference": 1, "original": 0, "edited": 1}
    assert result["H"] == {"valid_pairs": 0, "difference": None, "original": 0, "edited": "unknown"}


def test_long_evolution_session_is_readable_without_changing_its_data(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    path = sessions / "evidence-abc.json"
    original = {"_trajectory": "x" * 46_000,
                "metadata": {f"field_{index}": index for index in range(200)}}
    path.write_text(json.dumps(original, ensure_ascii=False, indent=2))
    assert path.stat().st_size > 50_000

    _compact_visible_sessions(tmp_path)

    assert path.stat().st_size < 50_000
    assert json.loads(path.read_text()) == original
