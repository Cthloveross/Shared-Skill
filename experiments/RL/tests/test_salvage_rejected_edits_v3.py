"""A corrected source copy remains traceable to one rejected DS draft."""

import json
from pathlib import Path

from experiments.RL.editor.fidelity_v3 import check_candidate_v3
from experiments.RL.editor.salvage_rejected_edits_v3 import build
from experiments.RL.common.runtime import ROOT


CONFIG = ROOT / "experiments/RL/configs/runs/salvage-config-v3-r23.json"


def test_four_rejected_drafts_assemble_without_changing_other_candidates():
    result = build(CONFIG)
    original = {
        row["task_id"]: row for row in map(json.loads, (
            ROOT / "datasets/synthetic/ds-editor-candidates-v3-r22/candidates.jsonl"
        ).read_text().splitlines())
    }
    rows = result["rows"]
    assert len(rows) == 60
    assert {row["split"] for row in rows} == {"train", "validation", "test"}
    by_task = {row["task_id"]: row for row in rows}
    assert len(by_task) == 60
    targets = set(result["config"]["targets"])
    assert len(targets) == 4
    assert all(by_task[task] == row for task, row in original.items() if task not in targets)
    for task in targets:
        candidate = by_task[task]
        draft = json.loads((ROOT / result["config"]["draft_evidence"] / "candidates" /
                            f"{task}-candidate-03/candidate.json").read_text())
        assert candidate["id"] == f"{task}-candidate-04"
        assert candidate["parent_candidate_id"] == original[task]["id"]
        assert candidate["source_draft_id"] == draft["id"]
        assert candidate["raw_completion"] == draft["completion"]
        assert candidate["completion"] != draft["completion"]
        assert check_candidate_v3(candidate, candidate["completion"])["passed"]
        assert result["assemblies"][task]["token_lengths"]["total"] <= 32768
        assert result["assemblies"][task]["token_lengths"]["completion"] <= 16384
