"""The three-control run reuses S0 and Day1 before either method or Qwen judging."""
import json

import pytest


@pytest.mark.parametrize("corrected_resume", [False, True])
def test_services_release_before_replay_and_original_day1_judge_is_reused(monkeypatch, tmp_path, corrected_resume):
    from experiments.comparisons.blackbox.gemma import run_three_control as module
    events = []
    config = {"matrix_budget_seconds": 43200}
    monkeypatch.setattr(module, "settings", lambda *args: (None, tmp_path, None, config))
    monkeypatch.setattr(module, "discover_tasks", lambda config: None)
    monkeypatch.setattr(module.blackbox_run, "_prepare", lambda *args: ["assignments"])
    if corrected_resume:
        (tmp_path / "frozen-protocol.json").write_text(json.dumps({"tasks": ["assignments"]}))
        monkeypatch.setattr(module.blackbox_run, "_resume_assignments", lambda *args: ["assignments"])
        monkeypatch.setattr(module.blackbox_run, "_prepare", lambda *args: pytest.fail("Refroze corrected sources"))
    monkeypatch.setattr(module.day1_extension, "prepare", lambda *args: events.append("checked-reuse"))
    monkeypatch.setattr(module.day1_extension, "run", lambda *args: events.append("day1-new-accounts"))
    monkeypatch.setattr(module.LocalRequestBudget, "start", lambda self: None)
    monkeypatch.setattr(module.StageBudget, "open", lambda *args: None)
    monkeypatch.setattr(module.blackbox_run, "main", lambda *args: events.append("both-methods"))
    def launch(entry, run, experiment):
        events.append("gemma-start")
        experiment()
        events.append("gemma-stop")
    monkeypatch.setattr(module.launch, "launch", launch)
    def regrade(args, **kwargs):
        assert args[-2:] == ["--reuse-run", module.SOURCE_JUDGE_RUN]
        assert "--source-run" in args and module.RUN_ID in args
        assert kwargs["check"] is True and kwargs["timeout"] == 43200
        events.append("qwen-regrade")
    monkeypatch.setattr(module.subprocess, "run", regrade)
    module.run()
    assert events == ["checked-reuse", "gemma-start", "day1-new-accounts", "both-methods", "gemma-stop", "qwen-regrade"]
