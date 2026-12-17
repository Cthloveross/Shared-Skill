"""The third DS pass must not overwrite either earlier draft or its score."""

from experiments.RL.editor.revise_failed_edits_v3 import _candidate_id, plan_revisions
from experiments.RL.common.runtime import ROOT


def test_third_pass_targets_only_r21_failed_train_and_uses_third_attempt_id():
    plan = plan_revisions(ROOT / "experiments/RL/configs/runs/revision-config-v3-r22.json")
    assert len(plan["targets"]) == 14
    assert len(plan["base_rows"]) == 60
    assert all(row["split"] == "train" and plan["receipts"][row["id"]][1]["reward"] == 0.5
               for row in plan["targets"])
    assert {_candidate_id(row, plan["config"]) for row in plan["targets"]} == {
        row["task_id"] + "-candidate-03" for row in plan["targets"]
    }
    assert sum(row["id"].endswith("-candidate-01") for row in plan["targets"]) == 3
    assert sum(row["id"].endswith("-candidate-02") for row in plan["targets"]) == 11
