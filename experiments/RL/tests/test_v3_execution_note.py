"""The approved v3 execution instruction must reach native task preparation."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from experiments.RL.editor import downstream_reward_v2
from experiments.RL.editor.runtime_v2 import prepare_v2
from experiments.RL.common.runtime import ROOT


NOTE = "Do not run Git commands unless the task explicitly requests a Git operation."
TASK = {
    "task_id": "office-note-check",
    "skill_id": "productivity-workflows",
    "user_request": "Write one exact text file from the supplied note.",
    "initial_files": {"input.txt": "a real task input"},
    "task_check": {"files": [{"path": "output.txt", "kind": "text_exact", "expected": "done\n"}]},
}


def test_approved_note_is_in_public_prompt_but_not_authored_task(tmp_path: Path):
    prepared = prepare_v2(TASK, tmp_path, execution_note=NOTE)
    materialized = prepared["source_path"].read_text()
    assert "## Prompt\n\n" + NOTE + "\n\n" + TASK["user_request"] in materialized
    assert json.loads((tmp_path / "source/task.json").read_text()) == TASK
    assert prepare_v2(TASK, tmp_path, execution_note=NOTE) == prepared
    with pytest.raises(ValueError, match="execution note"):
        prepare_v2(TASK, tmp_path)


def test_v3_configs_pass_the_approved_note_to_runtime():
    for name in ("source-config-v3.json", "followup-config-v3.json", "group-config-v3.json"):
        config = json.loads((ROOT / "experiments/RL/configs" / name).read_text())
        assert config["runtime"]["execution_note"] == NOTE


def test_followup_note_reaches_task_before_operation_fixture(tmp_path: Path, monkeypatch):
    selected = tmp_path / "selected" / TASK["skill_id"]
    selected.mkdir(parents=True)
    (selected / "SKILL.md").write_text("# Skill\n")

    def prepare_fixture(workspace, **kwargs):
        source = Path(kwargs["task_source"])
        assert "## Prompt\n\n" + NOTE + "\n\n" + TASK["user_request"] in source.read_text()
        return {"ready": True}

    def execute(task, bank, output, settings):
        assert settings["execution_note"] == NOTE
        assert "## Prompt\n\n" + NOTE + "\n\n" + TASK["user_request"] in (output / "source/task.md").read_text()
        native = output / "native"
        native.mkdir()
        (native / "shared-skill-names.json").write_text(json.dumps([task["skill_id"]]))
        (native / "case-quiescence.json").write_text(json.dumps({"quiescent": True}))
        return {"target_skill_full_read": True}

    monkeypatch.setattr(downstream_reward_v2.platform_observer, "prepare_fixture", prepare_fixture)
    monkeypatch.setattr(downstream_reward_v2, "execute_v2", execute)
    execution = downstream_reward_v2._execute_followup_v2(
        TASK, selected, tmp_path / "case", {"execution_note": NOTE})
    assert execution["selected_skill_present"] is True
