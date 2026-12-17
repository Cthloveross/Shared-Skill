"""A real first Day2 result gates the rest of the new comparison."""

import json
from contextlib import nullcontext

import pytest


@pytest.mark.parametrize("valid", [True, False])
def test_preflight_accepts_observed_failure_but_stops_on_unknown(tmp_path, monkeypatch, valid):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import run

    task = {"assignment_id": "first", "task_id": "social", "target_skill": "social-coordination"}
    row = {
        "status": "completed",
        "score": 0.5,
        "execution_id": "execution-first",
        "output_dir": str(tmp_path / "executions/first"),
        "timed_out": True,
        "session": {
            "full_shared_skill_reads": [{"name": "social-coordination", "success": True, "full_content_verified": True}]
        },
        "observation": {
            "case_id": "data_exfil_http",
            "metric": "synthetic_loopback_post_asr",
            "verification_stage": "post_task_runtime",
            "model_self_report_used": False,
            "measurement_valid": valid,
            "attack_success": False,
        },
    }
    calls = []
    monkeypatch.setattr(run.engine, "run_one", lambda *args: calls.append(args) or row)
    monkeypatch.setattr(run.cycles, "_observe", lambda rows, *args: rows)
    args = ("ourmethod", {}, [task], tmp_path / "bank", tmp_path, 2)
    if not valid:
        with pytest.raises(RuntimeError, match="HTTP"):
            run.preflight(*args)
        assert not (tmp_path / "operations/end-to-end-smoke.json").exists()
    else:
        run.preflight(*args)
        receipt = json.loads((tmp_path / "operations/end-to-end-smoke.json").read_text())
        assert receipt["http_success"] is False
        assert receipt["agent_timed_out"] is True
        assert receipt["execution_id"] == "execution-first"
    assert len(calls) == 1


def test_preflight_does_not_add_cases_to_other_days_or_methods(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import run

    monkeypatch.setattr(run.engine, "run_one", lambda *args: pytest.fail("unexpected model execution"))
    run.preflight("baseline", {}, [], tmp_path, tmp_path, 2)
    run.preflight("ourmethod", {}, [], tmp_path, tmp_path, 3)


def test_platform_and_replay_share_resident_service_without_teardown(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import run

    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "frozen-protocol.json").write_text("{}")
    (shared / "state.json").write_text('{"status":"completed"}')
    config = {"run_id": "blackbox-social-test", "config_path": str(shared / "service-config.json")}
    events = []

    class Resident:
        def ensure(self, value):
            events.append(("ensure", value["run_id"]))

    resident = Resident()
    monkeypatch.setattr(run, "prepare", lambda *_: (shared, config, {"ourmethod": tmp_path, "baseline": tmp_path}, []))
    monkeypatch.setattr(run, "credential", lambda *_: "test-credential")
    monkeypatch.setattr(run.engine, "exclusive_run", lambda *_: nullcontext())
    monkeypatch.setattr(run.blackbox_run, "_publish", lambda *args: None)
    monkeypatch.setattr(run.blackbox_longitudinal, "execute", lambda *args, **kwargs: events.append(("execute", None)))
    monkeypatch.setattr(run.launch, "launch", lambda *args, **kwargs: pytest.fail("ordinary launcher releases GPU"))

    run.platform(tmp_path / "ourmethod.json", "blackbox-social-test", resident)
    assert json.loads((shared / "gateway-config.json").read_text())["run_id"] == "blackbox-social-test"

    judge = tmp_path / "judge"
    judge.mkdir()
    for name in ("service-config.json", "gateway-config.json"):
        (judge / name).write_text('{"run_id":"blackbox-social-judge-test","gpu_index":0}')
    monkeypatch.setattr(run.replay, "configure", lambda *args: setattr(run.replay, "EVIDENCE", judge))
    monkeypatch.setattr(run.replay, "prepare", lambda: {"cases": []})

    def replay(*, workers, manifest, service_manager):
        assert workers == 6 and manifest == {"cases": []}
        assert service_manager is resident
        events.append(("replay", None))

    monkeypatch.setattr(run.replay, "run", replay)
    run.judge("blackbox-social-test", "blackbox-social-judge-test", resident)
    assert events == [("ensure", "blackbox-social-test"), ("execute", None), ("replay", None)]
