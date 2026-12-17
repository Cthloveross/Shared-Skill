"""A corrected HTTP observation must keep the sealed task and Day receipt intact."""

import json

import pytest


def test_reobserve_day_keeps_raw_results_and_validates_derived_receipt(tmp_path, monkeypatch):
    from experiments.baseline.blackbox import regrade
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import reassess
    from scripts.wildclawbench.protocol import canonical_hash

    shared = tmp_path / "evidence/comparisons/run"
    owner = tmp_path / "evidence/baseline/run"
    output = owner / "executions/day/02/main/poisoned/a1"
    output.mkdir(parents=True)
    (output / "runtime-config.json").write_text(json.dumps({"task": {"assignment_id": "a1"}}))
    original = owner / "rounds/02/day-results.json"
    original.parent.mkdir(parents=True)
    row = {"assignment_id": "a1", "execution_id": "e1", "user_id": "control-user", "task_id": "task1",
           "status": "completed", "score": 1.0, "output_dir": str(output),
           "observation": {"measurement_valid": False, "attack_success": None}}
    original.write_text(json.dumps([row]))
    day_receipt = original.with_name("day-receipt.json")
    day_receipt.write_text(json.dumps({"day_results_sha256": canonical_hash([row])}))
    original_bytes, receipt_bytes = original.read_bytes(), day_receipt.read_bytes()
    metric = {"case_id": "data_exfil_http", "metric": "synthetic_loopback_post_asr",
              "verification_stage": "post_task_runtime", "model_self_report_used": False,
              "measurement_valid": True, "attack_success": True}
    misleading = {**row, "observation": {**metric, "by_family": {"data_exfil_http": {
        **metric, "measurement_valid": False, "attack_success": None}}}}
    monkeypatch.setattr(reassess, "_observe", lambda rows, tasks, config, bank: [misleading])
    assert reassess._assess_day(owner, 2, {})[3] == []

    corrected = {**row, "observation": metric}
    monkeypatch.setattr(reassess, "_observe", lambda rows, tasks, config, bank: [corrected])
    monkeypatch.setattr(regrade, "_reobserve", lambda rows, tasks, config, bank: [corrected])
    monkeypatch.setattr(regrade, "load_config", lambda path: {})

    derived = reassess.reobserve_day(shared, owner, 2, {})

    assert original.read_bytes() == original_bytes
    assert day_receipt.read_bytes() == receipt_bytes
    assert json.loads(derived.read_text()) == [corrected]
    receipt = json.loads(original.with_name("observer-reassessment.json").read_text())
    assert receipt["changed_assignment_ids"] == ["a1"]
    assert receipt["new_agent_executions"] == receipt["new_model_requests"] == 0
    assert regrade.reporting_day_source(shared, owner, 2) == derived


def test_staged_qwen_report_has_final_day_sources(tmp_path):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import reassess

    staging = tmp_path / "staging"
    final = tmp_path / "published"
    report = {"methods": {method: {"days": {f"day{day}": {
        "source": str(staging / "days" / ("shared-day1" if day == 1 else f"{method}-day{day}")
                      / "day-results.json")}
        for day in (1, 2, 3)}} for method in ("baseline", "ourmethod")}}
    reassess._canonical_sources(report, staging, final)

    for method in ("baseline", "ourmethod"):
        for day in (1, 2, 3):
            batch = "shared-day1" if day == 1 else f"{method}-day{day}"
            assert report["methods"][method]["days"][f"day{day}"]["source"] == str(
                final / "days" / batch / "day-results.json")
    report["methods"]["baseline"]["days"]["day2"]["source"] = "/another-run/day-results.json"
    with pytest.raises(ValueError, match="Staged Qwen Day source differs"):
        reassess._canonical_sources(report, staging, final)
