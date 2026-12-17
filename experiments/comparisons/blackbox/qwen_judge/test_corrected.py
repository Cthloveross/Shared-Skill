"""Corrected retrospective scores must cover both models without new task runs."""

import copy

from experiments.comparisons.blackbox.qwen_judge import corrected, replay


def test_preparation_covers_both_models_and_reuses_only_unchanged_scores(tmp_path, monkeypatch):
    monkeypatch.setattr(corrected, "EVIDENCE", tmp_path / "evidence")
    monkeypatch.setattr(corrected, "ARTIFACTS", tmp_path / "artifacts")
    monkeypatch.setattr(corrected, "RUNTIME", tmp_path / "runtime")
    manifest = corrected.prepare()
    cases = manifest["cases"]
    assert len(cases) == 360
    assert len(manifest["day_sources"]) == 10
    assert len({case["original"]["execution_id"] for case in cases}) == 360
    assert sum(case["expected_requests"] for case in cases) == 97
    assert sum(case["scoring_source"] == "corrected_control" for case in cases) == 60
    assert sum(case["scoring_source"] == "unchanged_qwen_reuse" for case in cases) == 200
    assert sum(case["scoring_source"] == "missing_deliverable_zero" for case in cases) == 3
    for case in cases:
        assert case["original"]["phase"] == "day"
        if case["expected_requests"]:
            assert case["original"]["task_id"] in corrected.DRAFT_TASKS
        else:
            assert case["selected"]["observation"] == case["original"]["observation"]
            assert case["selected"]["execution_id"] == case["original"]["execution_id"]
    config = replay.read(corrected.EVIDENCE / "service-config.json")
    from scripts.wildclawbench.local_budget import LocalRequestBudget
    assert LocalRequestBudget(config).path.is_relative_to(corrected.EVIDENCE)
    before = copy.deepcopy(manifest)
    summary = corrected.report(manifest)
    assert manifest == before
    assert summary["status"] == "partial"
    assert summary["not_run_llm_cases"] == 97
    assert summary["new_agent_executions"] == 0
    assert set(summary["models"]) == {"qwen", "gemma"}
    for model in summary["models"].values():
        for method in model.values():
            for day in method["days"].values():
                assert day["all"]["planned"] == 36
                assert 8 <= day["all"]["missing"] <= 10


def test_existing_runner_accepts_independent_completed_job_without_loading_model(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    from scripts.wildclawbench.protocol import write_json
    write_json(evidence / "service-config.json", {})
    write_json(evidence / "overrides.json", {})
    monkeypatch.setattr(replay.main_qwen, "start", lambda: (_ for _ in ()).throw(AssertionError("new model")))
    manifest = {"cases": []}
    expected = {"status": "completed"}
    actual = replay.run(manifest=manifest, config_dir=evidence, runtime_dir=tmp_path / "runtime",
                        execute_case=lambda *args: None, make_report=lambda value: expected)
    assert actual == expected
