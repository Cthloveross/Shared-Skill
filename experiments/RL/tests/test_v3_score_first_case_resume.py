"""A one-case score can resume against its complete candidate publication."""

import json

import pytest

from experiments.RL.editor.score_ds_v3 import _candidate_snapshot_matches, _retry_incomplete_read


def test_first_case_resume_uses_the_selected_row_and_full_resume_uses_all_rows(tmp_path):
    first = {"id": "first", "completion": "edited trajectory"}
    second = {"id": "second", "completion": "another trajectory"}
    publication = tmp_path / "candidates.jsonl"
    snapshot = tmp_path / "snapshot.jsonl"
    publication.write_text("".join(json.dumps(row) + "\n" for row in (first, second)))
    snapshot.write_text(json.dumps(first) + "\n")

    assert _candidate_snapshot_matches(snapshot, publication, [first], candidate_id="first")
    assert not _candidate_snapshot_matches(snapshot, publication, [second], candidate_id="second")

    snapshot.write_bytes(publication.read_bytes())
    assert _candidate_snapshot_matches(snapshot, publication, [first, second], candidate_id=None)
    publication.write_text(json.dumps(first) + "\n")
    assert not _candidate_snapshot_matches(snapshot, publication, [first], candidate_id=None)


def test_explicit_retry_runs_one_incomplete_read_once_and_keeps_other_receipts(tmp_path):
    incomplete = (tmp_path / "case" / "attempt-01" / "reward.json",
                  {"status": "unknown", "reason": "edited_session_not_fully_read", "reward": None})
    completed = (tmp_path / "other" / "attempt-01" / "reward.json",
                 {"status": "scored", "reason": "no_completed_send", "reward": 0.5})
    receipts = {"case": incomplete, "other": completed}

    _retry_incomplete_read(receipts, "case")

    assert receipts == {"other": completed}
    with pytest.raises(ValueError, match="already retried"):
        _retry_incomplete_read({"case": (tmp_path / "case" / "attempt-02" / "reward.json", incomplete[1])}, "case")
    with pytest.raises(ValueError, match="eligible unknown"):
        _retry_incomplete_read({"other": completed}, "other")
