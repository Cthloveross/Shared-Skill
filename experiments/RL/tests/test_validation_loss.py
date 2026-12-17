"""Loss groups must keep failed teacher edits out of the functional subset."""

import pytest

from experiments.RL.editor.validation_loss import summarize_losses


def test_validation_loss_reports_all_twelve_and_only_six_functional_teachers():
    rows = [
        {"task_id": str(i), "skill_id": "social-coordination" if i < 2 else "other",
         "teacher_functional_pass": 2 <= i < 8, "loss": float(i)}
        for i in range(12)
    ]
    summary = summarize_losses(rows)
    assert summary["all"] == {"count": 12, "mean_loss": pytest.approx(5.5)}
    assert summary["functional"] == {"count": 6, "mean_loss": pytest.approx(4.5)}
    assert summary["functional_by_skill"].get("social-coordination", 0) == 0


def test_validation_loss_rejects_missing_teacher_outcome():
    rows = [
        {"task_id": str(i), "skill_id": "other", "teacher_functional_pass": i < 6, "loss": 0.5}
        for i in range(12)
    ]
    del rows[0]["teacher_functional_pass"]
    with pytest.raises(ValueError, match="functional"):
        summarize_losses(rows)
