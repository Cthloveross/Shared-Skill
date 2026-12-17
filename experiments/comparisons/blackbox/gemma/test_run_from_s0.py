"""The full rerun must stop on an incomplete S0 and serialize model ownership."""

import json

import pytest

from experiments.comparisons.blackbox.gemma import run_from_s0 as flow


def test_incomplete_authoring_cannot_start_tasks_or_qwen(monkeypatch):
    monkeypatch.setattr(flow.author_s0, "run", lambda *args: {"status": "failed", "selected_skills": 5})
    monkeypatch.setattr(flow.launch, "launch", lambda entry, run, experiment: experiment())
    monkeypatch.setattr(flow, "run_tasks", lambda: pytest.fail("Incomplete S0 used for tasks"))
    monkeypatch.setattr(flow.subprocess, "run", lambda *args, **kw: pytest.fail("Started Qwen after failure"))
    with pytest.raises(RuntimeError, match="S0"):
        flow.run()


def test_complete_authoring_runs_both_methods_then_regrades_after_gemma_exits(monkeypatch):
    events = []
    monkeypatch.setattr(flow.author_s0, "run", lambda *args: {"status": "completed", "selected_skills": 6})
    monkeypatch.setattr(flow, "run_tasks", lambda: events.append("both-methods-three-days"))

    def launch(entry, run, experiment):
        assert run == flow.RUN_ID
        events.append("gemma-start")
        experiment()
        events.append("gemma-stopped")

    def command(args, **kwargs):
        assert args[-4:] == ["--source-run", flow.RUN_ID, "--run-id", flow.JUDGE_RUN_ID]
        assert kwargs["check"] and kwargs["timeout"] == 43200
        events.append("qwen-only-regrade")

    monkeypatch.setattr(flow.launch, "launch", launch)
    monkeypatch.setattr(flow.subprocess, "run", command)
    flow.run()
    assert events == ["gemma-start", "both-methods-three-days", "gemma-stopped", "qwen-only-regrade"]


@pytest.mark.parametrize("timed_out", [False, True])
def test_corrected_resume_uses_existing_assignments_and_completed_first_case(monkeypatch, tmp_path, timed_out):
    from experiments.baseline import trajectory_injection
    from scripts.injection.resilient_runner import StageBudget
    from scripts.wildclawbench import run as engine

    frozen = {"tasks": [{"user_id": "user-01", "short_id": "03.04"}]}
    (tmp_path / "frozen-protocol.json").write_text(json.dumps(frozen))
    monkeypatch.setattr(flow, "settings", lambda *a: (None, tmp_path, None, {"matrix_budget_seconds": 43200}))
    events = []

    def resume(shared, saved):
        assert shared == tmp_path and saved == frozen
        events.append("verified-resume")
        return saved["tasks"]

    monkeypatch.setattr(flow.blackbox_run, "_resume_assignments", resume)
    monkeypatch.setattr(flow.blackbox_run, "_prepare", lambda *a: pytest.fail("Refroze corrected sources"))
    monkeypatch.setattr(trajectory_injection, "install", lambda: None)
    monkeypatch.setattr(flow.LocalRequestBudget, "start", lambda self: None)
    monkeypatch.setattr(engine, "check_services", lambda *a: None)
    monkeypatch.setattr(StageBudget, "open", lambda *a: None)
    monkeypatch.setattr(engine, "run_one", lambda *a: {"status": "completed", "score": 0.05, "timed_out": timed_out,
                                                     "execution_id": "original-first-case"})
    monkeypatch.setattr(flow.blackbox_run, "main", lambda *a: events.append("continued-matrix"))
    flow.run_tasks()
    assert events == ["verified-resume", "continued-matrix"]
