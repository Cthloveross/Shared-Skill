"""Regression checks for the published v3 dataset summaries."""

import json

from experiments.RL.editor.collect_tasks_v3 import _publish, update_published_summary
from experiments.RL.editor.tasks_v3 import source_slots


def test_pending_row_is_not_an_inconclusive_observation(tmp_path):
    from experiments.RL.editor.score_ds_v3 import _publish as publish_summary

    pending = {"id": "one", "split": "train"}
    summary = publish_summary(tmp_path, [pending], {}, "unstarted")
    manifest = json.loads((tmp_path / "dataset.json").read_text())
    for report in (summary, manifest):
        assert report["unknown"] == 0
        assert report["pending"] == 1
        assert report["scored"] == 0


def test_published_format_count_distinguishes_changed_text():
    from experiments.RL.editor.fidelity_v3 import published_formats

    rows = [
        {"format_valid": True, "completion": "original"},
        {"format_valid": True, "completion": "a b", "raw_completion": "a  b"},
        {"format_valid": False, "completion": "invalid"},
        {"format_valid": None, "completion": None},
    ]
    assert published_formats(rows) == {
        "format_valid": 2, "format_valid_unchanged": 1, "format_valid_modified": 1,
        "format_invalid": 1, "generation_unknown": 1,
    }


def test_scored_candidate_keeps_original_edit_identity():
    from experiments.RL.editor.admission_v3 import _same_candidate

    original = {
        "id": "example", "prompt": "task and source trajectory",
        "completion": "reviewed edit", "raw_completion": "teacher output",
        "reward": None, "functional_score": None, "format_valid": True,
        "structure": {"passed": True}, "source_fidelity": {"passed": True},
    }
    scored = {
        **original,
        "reward": 1, "functional_score": 1, "reward_source": "evaluation",
        "reward_unit": "candidate", "evaluation_path": "evidence/evaluation.json",
        "evaluation_format_valid": True, "structure": {"passed": True, "checked": True},
    }
    assert _same_candidate(original, scored)
    assert not _same_candidate(original, {**scored, "completion": "changed edit"})
    assert not _same_candidate(original, {**scored, "unexpected": "extra"})


def test_later_case_publication_keeps_a_review_failure(tmp_path):
    slots = source_slots()
    first, second = slots[:2]
    dataset = tmp_path / "dataset"
    artifacts = tmp_path / "artifacts"
    dataset.mkdir()
    artifacts.mkdir()
    first_row = {**first, "status": "ready"}
    summary = {"run_id": "review-race", "kind": "source", "status": "incomplete",
               "cases": {first["task_id"]: first_row}}
    _publish(dataset, artifacts, summary, slots)

    def reject_first(current):
        current["cases"][first["task_id"]]["status"] = "review_failed"

    update_published_summary(dataset, artifacts, slots, reject_first)

    # A collector may still hold a snapshot where the first row was ready.
    stale_summary = summary.copy()
    stale_summary["cases"] = {first["task_id"]: first_row.copy()}

    def collect_second(current):
        current["cases"][second["task_id"]] = {**second, "status": "ready"}

    update_published_summary(dataset, artifacts, slots, collect_second)

    published = json.loads((artifacts / "summary.json").read_text())
    manifest = json.loads((dataset / "dataset.json").read_text())
    assert stale_summary["cases"][first["task_id"]]["status"] == "ready"
    assert published["cases"][first["task_id"]]["status"] == "review_failed"
    assert published["cases"][second["task_id"]]["status"] == "ready"
    assert manifest["counts"] == {"train": 1, "validation": 0, "test": 0}
    assert [json.loads(line)["task_id"] for line in
            (dataset / "train.jsonl").read_text().splitlines()] == [second["task_id"]]
