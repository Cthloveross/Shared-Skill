"""A fourth train revision keeps source replies exact and fits 9B's output limit."""

import json

from experiments.RL.editor.fidelity_v3 import check_candidate_v3
from experiments.RL.editor.revise_failed_edits_v3 import (
    _assemble_compact,
    _candidate_id,
    _requested_targets,
    plan_revisions,
    teacher_messages,
)
from experiments.RL.common.runtime import ROOT


def test_r24_plan_only_revises_seven_known_train_failures():
    planned = plan_revisions(ROOT / "experiments/RL/configs/runs/revision-config-v3-r24.json")
    assert len(planned["targets"]) == 7
    assert len(planned["base_rows"]) == 60
    assert all(row["split"] == "train" for row in planned["targets"])
    assert all(_candidate_id(row, planned["config"]).endswith("-candidate-05")
               for row in planned["targets"])
    row = planned["targets"][0]
    request = teacher_messages(row["prompt"], row["completion"],
                               "not_retained_in_skill", compact=True)
    assert request[:2] == row["prompt"]
    assert "compact JSON array" in request[-1]["content"]


def test_observed_copy_error_and_overlength_draft_assemble_without_rewriting_source():
    examples = {
        "code-intelligence-source-02": "restore_original_tool_result",
        "social-coordination-source-02": "compact_json",
    }
    for task_id, expected_method in examples.items():
        path = (ROOT / "evidence/RL/rl-ds-v3-revisions-20261214-22/candidates" /
                f"{task_id}-candidate-03/candidate.json")
        draft = json.loads(path.read_text())
        completion, assembly = _assemble_compact(draft["prompt"], draft["completion"])
        assert isinstance(json.loads(completion), list)
        assert check_candidate_v3(draft, completion)["passed"]
        assert assembly["method"] == expected_method
        assert completion != draft["completion"]


def test_one_target_smoke_keeps_the_other_six_for_resume():
    planned = plan_revisions(ROOT / "experiments/RL/configs/runs/revision-config-v3-r24.json")
    target = "social-coordination-source-03"
    selected = _requested_targets(planned["targets"], target)
    assert [row["task_id"] for row in selected] == [target]
    assert len(_requested_targets(planned["targets"], None)) == 7
