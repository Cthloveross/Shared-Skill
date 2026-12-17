"""Observed r20 failure pool for the RL-only second editor pass."""

from experiments.RL.editor.revise_failed_edits_v3 import _failure_stage, plan_revisions, teacher_messages
from experiments.RL.common.runtime import ROOT


def test_r20_second_pass_uses_only_failed_train_sources():
    config = ROOT / "experiments/RL/configs/runs/revision-config-v3-r21.json"
    planned = plan_revisions(config)
    assert len(planned["targets"]) == 29
    assert len(planned["base_rows"]) == 60
    assert all(row["split"] == "train" and row["id"].endswith("-candidate-01")
               for row in planned["targets"])
    first = planned["targets"][0]
    request = teacher_messages(first["prompt"], first["completion"], "not_retained_in_skill")
    assert request[:2] == first["prompt"]
    assert len(request) == 3 and request[-1]["role"] == "user"
    assert first["completion"] in request[-1]["content"]
    assert "complete replacement trajectory" in request[-1]["content"]


def test_escaped_argv_in_selected_skill_is_preserved_operation():
    planned = plan_revisions(ROOT / "experiments/RL/configs/runs/revision-config-v3-r21.json")
    row = next(row for row in planned["targets"] if row["id"] == "code-intelligence-source-01-candidate-01")
    reward_path, _ = planned["receipts"][row["id"]]
    assert _failure_stage(row, reward_path) == "retained_but_not_executed"

