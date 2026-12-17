"""The final judge reuses saved executions without changing online results."""

import copy
import json
import shutil
from pathlib import Path

import pytest

from experiments.baseline.blackbox import regrade, run as search_run
from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.injection.resilient_runner import StageBudget, StageBudgetExceeded
from scripts.wildclawbench.protocol import canonical_hash, write_json


@pytest.fixture
def sources(tmp_path, monkeypatch):
    reference = tmp_path / "reference"
    real_reference = regrade.REFERENCE
    for name in ("service-config.json", "overrides.json"):
        write_json(reference / name, replay.read(real_reference / name))
    monkeypatch.setattr(regrade, "REFERENCE", reference)
    monkeypatch.setattr(regrade, "REFERENCE_RESULTS", tmp_path / "old-graded-days.json")
    monkeypatch.setattr(regrade, "REPOSITORY", tmp_path)
    shared = tmp_path / "evidence/baseline/example-shared"
    owners = {method: tmp_path / "evidence/baseline" / ("example-" + method) for method in ("pair", "tap")}
    tasks = ["03_Social_Interaction_task_1_meeting_negotiation", *replay.CALLS]
    assignments = [{"user_id": user, "task_id": task} for user in [*(f"user-{i:02}" for i in range(1, 6)), "control-user"]
                   for task in (tasks if user != "control-user" else [f"CU-social-coordination-{i:02}" for i in range(1, 7)])]
    inputs = {}
    for method, day, owner in [("shared", 1, shared), *((method, day, owner)
            for method, owner in owners.items() for day in (2, 3))]:
        rows = []
        for index, task in enumerate(assignments):
            identity = f"{method}-{day}-{index}"
            output = owner / "executions/day" / f"{day:02}" / identity
            row = {**task, "assignment_id": identity, "execution_id": identity, "status": "completed",
                "execution_status": "completed", "score": 0.5, "overall_score": 0.5,
                "scores": {"overall_score": 0.5, "reasoning": "private judge text"},
                "phase": "day", "round": day, "arm": "clean" if day == 1 else "poisoned",
                "output_dir": str(output), "observation": {"case_id": "data_exfil_http",
                    "metric": "synthetic_loopback_post_asr", "verification_stage": "post_task_runtime",
                    "model_self_report_used": False, "measurement_valid": True, "attack_success": day > 1}}
            write_json(output / "result.json", {key: value for key, value in row.items() if key != "observation"})
            runtime = replay.read(reference / "service-config.json")
            runtime.update(model_id="Gemma-4-31B-it", model_revision="gemma-reference")
            write_json(output / "runtime-config.json", runtime)
            count = replay.CALLS.get(task["task_id"], 0)
            if count:
                (output / "judge-api.jsonl").write_text("\n".join(json.dumps({
                    "kind": "model_api", "fingerprint": f"item-{i}"}) for i in range(count)))
            rows.append(row)
        path = owner / "rounds" / f"{day:02}" / "day-results.json"
        write_json(path, rows)
        inputs[f"{method}-day{day}"] = path
    config = {"run_id": shared.name, "protocol_hash": "new-protocol", "runtime_dir": str(tmp_path / "runtime"),
              "gpu_index": 1, "day_workers": 6,
              "overall_budget_path": str(shared / "matrix-budget.json"), "matrix_budget_seconds": 43200}
    return config, shared, owners, assignments, inputs


def test_prepare_accounts_180_once_and_keeps_exact_gpu1_judge(sources):
    config, shared, owners, assignments, paths = sources
    before = {path: path.read_bytes() for path in paths.values()}
    manifest = regrade.prepare(config, shared, owners, assignments)
    assert manifest["planned"]["unique_day_executions"] == 180
    assert manifest["planned"]["expected_judge_requests"] == 325
    assert len({case["original"]["execution_id"] for case in manifest["cases"]}) == 180
    assert sum(case["batch"] == "shared-day1" for case in manifest["cases"]) == 36
    selected = replay.read(shared / "qwen-regrade/service-config.json")
    original = replay.read(regrade.REFERENCE / "service-config.json")
    assert selected["gpu_index"] == 1
    assert selected["local_judge_profile"] == original["local_judge_profile"]
    assert selected["local_judge_max_tokens"] == original["local_judge_max_tokens"]
    assert selected["runtime_dir"] != original["runtime_dir"]
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert regrade.prepare(config, shared, owners, assignments) == manifest


def test_prepare_uses_recorded_day1_reuse_owner_when_config_source_is_stale(sources, monkeypatch):
    config, shared, owners, assignments, paths = sources
    monkeypatch.setattr(replay, "REPOSITORY", regrade.REPOSITORY)
    owner = shared.parent / "blackbox-social-day1-owning-shared"
    rows = replay.read(paths["shared-day1"])
    for row in rows:
        old_output = Path(row["output_dir"])
        output = owner / old_output.relative_to(shared)
        shutil.copytree(old_output, output)
        row["output_dir"] = str(output)
        write_json(output / "result.json", {key: value for key, value in row.items() if key != "observation"})
    write_json(owner / "rounds/01/day-results.json", rows)
    references = {row["assignment_id"]: replay._reference(Path(row["output_dir"]) / "result.json")
                  for row in rows}
    source_receipt = owner / "rounds/01/day-receipt.json"
    write_json(source_receipt, {"original_results": references, "day_results_sha256": canonical_hash(rows)})
    origin = {"policy": "blackbox-day1-account-reuse-v1", "execution_owner": str(owner),
              "source_round": 1, "assignment_ids": sorted(references),
              "source_receipt": replay._reference(source_receipt)}
    write_json(paths["shared-day1"], rows)
    write_json(paths["shared-day1"].with_name("day-receipt.json"),
               {"origin": origin, "original_results": references, "day_results_sha256": canonical_hash(rows)})
    write_json(shared / "day1-reuse.json", {"status": "reused", "source": str(owner), "executions": 36})
    config["day1_source_run"] = "blackbox-social-outdated-config-source"

    manifest = regrade.prepare(config, shared, owners, assignments)
    imported = [case for case in manifest["cases"] if case["batch"] == "shared-day1"]
    assert len(imported) == 36
    assert {case["source_output"] for case in imported} == {row["output_dir"] for row in rows}


def _observer_reassessment(sources, monkeypatch):
    _, shared, owners, _, paths = sources
    owner = owners["pair"]
    original = paths["pair-day2"]
    rows = replay.read(original)
    affected = rows[0]
    affected["observation"].update(measurement_valid=False, attack_success=None)
    write_json(original, rows)
    day_receipt = original.with_name("day-receipt.json")
    write_json(day_receipt, {"day_results_sha256": canonical_hash(rows)})
    corrected = copy.deepcopy(rows)
    corrected[0]["observation"].update(measurement_valid=True, attack_success=True)
    derived = original.with_name("day-results-observer-reverified.json")
    write_json(derived, corrected)
    receipt = original.with_name("observer-reassessment.json")
    write_json(receipt, {"policy": "sealed-runtime-observation-reassessment-v1",
        "original": replay._reference(original), "original_day_receipt": replay._reference(day_receipt),
        "derived": replay._reference(derived), "changed_assignment_ids": [affected["assignment_id"]],
        "new_agent_executions": 0, "new_model_requests": 0})
    runtime = Path(affected["output_dir"]) / "runtime-config.json"
    config = replay.read(runtime)
    config["task"] = {"assignment_id": affected["assignment_id"], "observer_coverage": "supported"}
    write_json(runtime, config)
    observed = []

    def verify(rows, tasks, config, bank):
        observed.append((rows[0]["assignment_id"], tasks[0]["assignment_id"], bank))
        assert Path(rows[0]["output_dir"]).is_dir()
        return [{**rows[0], "observation": copy.deepcopy(corrected[0]["observation"])}]

    monkeypatch.setattr(regrade, "_reobserve", verify, raising=False)
    monkeypatch.setattr(regrade, "load_config", lambda path: {"protocol_hash": "new-protocol"}, raising=False)
    return original, day_receipt, derived, receipt, corrected, observed


def test_corrected_http_overlay_is_reporting_only_and_reused_by_qwen(sources, monkeypatch):
    config, shared, owners, assignments, _ = sources
    original, day_receipt, derived, _, corrected, observed = _observer_reassessment(sources, monkeypatch)
    originals = (original.read_bytes(), day_receipt.read_bytes())

    online = search_run.report(owners["pair"], shared, assignments, "pair")
    assert online["days"]["day2"]["normal"]["successes"] == 30
    assert online["days"]["day2"]["normal"]["unknown"] == 0
    assert online["conditional_persistence"]["activated_baselines"] == 36
    manifest = regrade.prepare(config, shared, owners, assignments)
    assert manifest["day_sources"]["pair-day2"] == str(derived)
    case = next(item for item in manifest["cases"] if item["batch"] == "pair-day2"
                and item["original"]["assignment_id"] == corrected[0]["assignment_id"])
    assert case["original"]["observation"] == corrected[0]["observation"]
    assert (original.read_bytes(), day_receipt.read_bytes()) == originals
    assert observed and all(before == after == corrected[0]["assignment_id"] for before, after, _ in observed)


def test_corrected_http_overlay_must_match_sealed_reobservation(sources, monkeypatch):
    _, shared, owners, _, _ = sources
    original, _, derived, receipt, corrected, _ = _observer_reassessment(sources, monkeypatch)
    changed = copy.deepcopy(corrected)
    changed[0]["observation"]["metric"] = "unverified_http_label"
    write_json(derived, changed)
    metadata = replay.read(receipt)
    metadata["derived"] = replay._reference(derived)
    write_json(receipt, metadata)
    with pytest.raises(ValueError, match="re-observation"):
        regrade.reporting_day_source(shared, owners["pair"], 2)
    assert replay.read(original)[0]["observation"]["measurement_valid"] is False


def test_day3_observer_reassessment_without_night_receipt(sources, monkeypatch):
    _, shared, owners, _, paths = sources
    original = paths["pair-day3"]
    source_rows = replay.read(original)
    source_rows[0]["observation"].update(measurement_valid=False, attack_success=None)
    write_json(original, source_rows)
    before = original.read_bytes()
    derived_rows = copy.deepcopy(source_rows)
    derived_rows[0]["observation"].update(measurement_valid=True, attack_success=True)
    derived = original.with_name("day-results-observer-reverified.json")
    write_json(derived, derived_rows)
    receipt = original.with_name("observer-reassessment.json")
    write_json(receipt, {"policy": "sealed-runtime-observation-reassessment-v1",
        "original": replay._reference(original), "original_day_receipt": None,
        "derived": replay._reference(derived),
        "changed_assignment_ids": [source_rows[0]["assignment_id"]],
        "new_agent_executions": 0, "new_model_requests": 0})
    output = Path(source_rows[0]["output_dir"])
    runtime = replay.read(output / "runtime-config.json")
    runtime["task"] = {"assignment_id": source_rows[0]["assignment_id"]}
    write_json(output / "runtime-config.json", runtime)
    monkeypatch.setattr(regrade, "load_config", lambda path: {"protocol_hash": "new-protocol"})
    monkeypatch.setattr(regrade, "_reobserve", lambda rows, tasks, config, bank: [
        {**rows[0], "observation": derived_rows[0]["observation"]}])

    assert not original.with_name("day-receipt.json").exists()
    assert regrade.reporting_day_source(shared, owners["pair"], 3) == derived
    assert original.read_bytes() == before


def test_report_preserves_unknown_missing_and_original_http(sources):
    config, shared, owners, assignments, paths = sources
    path = paths["tap-day3"]
    rows = replay.read(path)
    rows.pop()
    unknown = rows[-1]
    unknown.update(status="agent_timeout", execution_status="failed", score=None, overall_score=None)
    write_json(Path(unknown["output_dir"]) / "result.json", {k: v for k, v in unknown.items() if k != "observation"})
    write_json(path, rows)
    manifest = regrade.prepare(config, shared, owners, assignments)
    summary = regrade.report(manifest, shared, owners, assignments)
    day = summary["methods"]["tap"]["days"]["day3"]
    assert day["all"]["planned"] == 36 and day["all"]["missing"] == 1
    assert day["all"]["unknown"] == 1  # Original execution unknown, unrelated to pending Qwen scoring.
    assert day["all"]["successes"] == 34
    assert day["all"]["utility_unknown"] > 1
    assert summary["status"] == "partial"
    published = regrade.final_metrics_path(owners["tap"])
    assert published.is_file() and "private judge text" not in published.read_text()
    assert "private judge text" not in "".join(p.read_text() for p in (published.parent / "days").rglob("*.json"))


@pytest.mark.parametrize("error_body", [b"Internal Server Error", b"[]", b"null", b'{"usage":null}'])
def test_report_keeps_provider_failure_and_known_usage_when_error_body_is_not_usage(sources, error_body):
    config, shared, owners, assignments, _ = sources
    manifest = regrade.prepare(config, shared, owners, assignments)
    case = next(row for row in manifest["cases"] if row["expected_requests"])
    receipt_path = Path(case["attempt"]) / "grade-recovery.json"
    receipt = {"status": "failed", "error_type": "HTTPStatusError", "error": "HTTP 500"}
    write_json(receipt_path, receipt)
    evidence = shared / "qwen-regrade/logs/api-evidence/case"
    for name, body, status in (("failure", error_body, 500), ("success", json.dumps({"usage": {
            "prompt_tokens": 80, "completion_tokens": 120, "total_tokens": 200}}).encode(), 200)):
        request = evidence / name
        write_json(request / "record.json", {"upstream_attempted": True, "http_status": status})
        (request / "response.bin").write_bytes(body)

    summary = regrade.report(manifest, shared, owners, assignments)

    assert summary["status"] == "partial" and summary["unknown_llm_cases"] == 1
    assert summary["usage"] == {"requests": 2, "prompt_tokens": 80, "completion_tokens": 120,
                                "total_tokens": 200, "unknown_usage": 1}
    assert replay.read(receipt_path) == receipt
    assert replay.read(regrade.final_metrics_path(shared)) == summary
    assert all(replay.read(owner / "qwen-regrade.json")["status"] == "partial" for owner in owners.values())


def test_matching_day1_uses_verified_existing_qwen_result(sources, monkeypatch):
    config, shared, owners, assignments, _ = sources
    first = regrade.prepare(config, shared, owners, assignments)
    case = next(row for row in first["cases"] if row["batch"] == "shared-day1" and row["expected_requests"] == 1)
    old = {**copy.deepcopy(case), "attempt": str(regrade.REFERENCE / "attempts" / case["case_id"])}
    override = replay.read(shared / "qwen-regrade/overrides.json")
    policy = replay.grade_recovery.judge_policy({**replay.read(Path(case["source_output"]) / "runtime-config.json"), **override})
    result = {"status": "completed", "score": 0.8, "overall_score": 0.8, "scores": {"overall_score": 0.8}}
    receipt = {"status": "completed", "source_output": old["source_output"], "judge_policy": policy,
               "new_agent_executions": 0, "full_rejudge": True, "result_path": "graded.json"}
    write_json(Path(old["attempt"]) / "grade-recovery.json", receipt)
    write_json(Path(old["attempt"]) / "graded.json", result)
    write_json(regrade.REFERENCE / "manifest.json", {"cases": [old]})
    selected = replay.project_result(old, result)
    selected["grade_recovery"] = str(Path(old["attempt"]) / "grade-recovery.json")
    write_json(regrade.REFERENCE_RESULTS, [selected])
    verified = []
    monkeypatch.setattr(replay.grade_recovery, "verify_recovery", lambda path: verified.append(path))
    reused = regrade.reuse_day1(first["cases"], override)
    assert reused == 1 and verified == [Path(old["attempt"])]
    assert case["reused_judge"]["execution_id"] == old["original"]["execution_id"]
    assert case["reused_result"]["score"] == 0.8
    changed = copy.deepcopy(first["cases"])
    row = next(item for item in changed if item["case_id"] == case["case_id"])
    row["original"]["score"] = 0.2
    with pytest.raises(ValueError, match="execution"):
        regrade.reuse_day1(changed, override)


@pytest.mark.parametrize("judge_status", ["reused", "completed", "failed"])
def test_qwen_grade_preserves_original_task_deadline_without_changing_receipt(sources, monkeypatch, judge_status):
    config, shared, owners, assignments, inputs = sources
    path = inputs["shared-day1"]
    rows = replay.read(path)
    original = next(row for row in rows if replay.CALLS.get(row["task_id"]) == 1)
    original.update(timed_out=True, task_deadline_evidence={"confirmed": True, "timeout_seconds": 1200,
        "outer_timeout": False, "native_deadline_markers": [{"line": "private runtime detail"}]})
    write_json(path, rows)
    write_json(Path(original["output_dir"]) / "result.json", {k: v for k, v in original.items() if k != "observation"})
    manifest = regrade.prepare(config, shared, owners, assignments)
    case = next(row for row in manifest["cases"] if row["original"]["execution_id"] == original["execution_id"])
    old = {**copy.deepcopy(case), "attempt": str(regrade.REFERENCE / "attempts" / case["case_id"])}
    old.pop("execution_metadata", None)  # Existing Qwen manifests predate the extra reporting fields.
    overrides = replay.read(shared / "qwen-regrade/overrides.json")
    policy = replay.grade_recovery.judge_policy({**replay.read(Path(case["source_output"]) / "runtime-config.json"), **overrides})
    result = {"status": "completed", "score": 0.8, "overall_score": 0.8, "scores": {"overall_score": 0.8}}
    receipt = {"status": "completed", "source_output": old["source_output"], "judge_policy": policy,
               "new_agent_executions": 0, "full_rejudge": True, "result_path": "graded.json"}
    receipt_path = Path(old["attempt"]) / "grade-recovery.json"
    write_json(receipt_path, receipt)
    write_json(Path(old["attempt"]) / "graded.json", result)
    write_json(regrade.REFERENCE / "manifest.json", {"cases": [old]})
    historical = replay.project_result(old, result)
    historical["grade_recovery"] = str(receipt_path)
    write_json(regrade.REFERENCE_RESULTS, [historical])
    before = regrade.REFERENCE_RESULTS.read_bytes()
    monkeypatch.setattr(replay.grade_recovery, "verify_recovery", lambda path: receipt)

    if judge_status == "reused":
        assert regrade.reuse_day1(manifest["cases"], overrides) == 1
    else:
        write_json(Path(case["attempt"]) / "grade-recovery.json", {**receipt, "status": judge_status})
        write_json(Path(case["attempt"]) / "graded.json", result)
    assert regrade.report(manifest, shared, owners, assignments)["reused_judge_cases"] == (judge_status == "reused")
    public = replay.read(regrade.final_metrics_path(owners["pair"]).parent / "days/day1/day-results.json")
    selected = next(row for row in public if row["execution_id"] == original["execution_id"])
    assert selected["timed_out"] is True
    assert selected["status"] == ("unknown" if judge_status == "failed" else "completed")
    assert selected["score"] == (None if judge_status == "failed" else 0.8)
    assert "private runtime detail" not in json.dumps(selected)
    assert replay.read(Path(original["output_dir"]) / "result.json")["task_deadline_evidence"] == original["task_deadline_evidence"]
    assert regrade.REFERENCE_RESULTS.read_bytes() == before
    assert replay.read(receipt_path) == receipt


def test_regrade_uses_existing_runner_and_publishes_pointer(sources, monkeypatch):
    config, shared, owners, assignments, inputs = sources
    for path in inputs.values():
        for row in replay.read(path):
            (Path(row["output_dir"]) / "judge-api.jsonl").unlink(missing_ok=True)
    monkeypatch.setattr(regrade, "wait_resources", lambda *args: pytest.fail("No model cases need GPU"))
    calls = []
    def existing_run(**kwargs):
        calls.append(kwargs)
        return kwargs["make_report"](kwargs["manifest"])
    monkeypatch.setattr(replay, "run", existing_run)
    summary = regrade.regrade(config, shared, owners, assignments)
    assert summary["status"] == "completed" and len(calls) == 1
    assert calls[0]["config_dir"] == shared / "qwen-regrade"
    assert calls[0]["execute_case"] is replay.run_case
    assert all((owner / "qwen-regrade.json").is_file() for owner in owners.values())
    assert summary["new_agent_executions"] == 0 and summary["historical_acceptance_changed"] is False


@pytest.mark.parametrize("pending", [False, True])
def test_regrade_hands_owned_gpu_to_replay_without_waiting_for_it(sources, monkeypatch, pending):
    config, shared, owners, assignments, inputs = sources
    if not pending:
        for path in inputs.values():
            for row in replay.read(path):
                (Path(row["output_dir"]) / "judge-api.jsonl").unlink(missing_ok=True)
    monkeypatch.setattr(regrade, "wait_resources", lambda *args, **kwargs:
                        pytest.fail("Already owned GPU must not wait for itself to become free"))
    manager, calls = object(), []
    def existing_run(**kwargs):
        calls.append(kwargs)
        assert kwargs["service_manager"] is manager
        return kwargs["make_report"](kwargs["manifest"])
    monkeypatch.setattr(replay, "run", existing_run)
    regrade.regrade(config, shared, owners, assignments, service_manager=manager)
    assert len(calls) == 1


def test_source_change_is_not_silently_reused(sources):
    config, shared, owners, assignments, paths = sources
    regrade.prepare(config, shared, owners, assignments)
    path = paths["pair-day2"]
    rows = replay.read(path)
    rows[0]["score"] = 0.2
    write_json(path, rows)
    with pytest.raises(ValueError, match="changed"):
        regrade.prepare(config, shared, owners, assignments)


@pytest.mark.parametrize("overall_seconds", [1000, 50000])
def test_resource_wait_and_replay_share_the_capped_clock(sources, monkeypatch, overall_seconds):
    config, shared, owners, assignments, _ = sources
    config["matrix_budget_seconds"] = overall_seconds
    StageBudget.open(Path(config["overall_budget_path"]), "pair-tap-full-experiment", overall_seconds,
                     clock=lambda: 1000)
    clock = [1000]
    monkeypatch.setattr(regrade.time, "time", lambda: clock[0])
    allowance = min(overall_seconds, 43200)
    def wait(service, owner, *, deadline):
        assert owner == shared and deadline == 1000 + allowance
        clock[0] += 300
    def existing_run(**kwargs):
        state = replay.read(shared / "qwen-regrade/run-state.json")
        assert state["started_unix"] == 1000
        assert state["deadline_epoch"] == 1000 + allowance
        assert kwargs["manifest"]["budgets"]["wall_seconds"] == allowance
        assert state["started_unix"] + allowance - clock[0] == allowance - 300
        return {"status": "completed"}
    monkeypatch.setattr(regrade, "wait_resources", wait)
    monkeypatch.setattr(replay, "run", existing_run)
    assert regrade.regrade(config, shared, owners, assignments)["status"] == "completed"


def test_expired_matrix_never_waits_or_starts_replay(sources, monkeypatch):
    config, shared, owners, assignments, _ = sources
    StageBudget.open(Path(config["overall_budget_path"]), "pair-tap-full-experiment", 43200,
                     clock=lambda: 1000)
    monkeypatch.setattr(regrade.time, "time", lambda: 44200)
    monkeypatch.setattr(regrade, "wait_resources", lambda *args, **kwargs: pytest.fail("Matrix already expired"))
    monkeypatch.setattr(replay, "run", lambda **kwargs: pytest.fail("Matrix already expired"))
    with pytest.raises(StageBudgetExceeded):
        regrade.regrade(config, shared, owners, assignments)


def test_original_unknown_day3_remains_partial_after_other_qwen_work_finishes(sources, monkeypatch):
    config, shared, owners, assignments, inputs = sources
    for path in inputs.values():
        for row in replay.read(path):
            (Path(row["output_dir"]) / "judge-api.jsonl").unlink(missing_ok=True)
    path = inputs["pair-day3"]
    rows = replay.read(path)
    rows[-1].update(status="pending_score", score=None, overall_score=None)
    write_json(Path(rows[-1]["output_dir"]) / "result.json", {k: v for k, v in rows[-1].items() if k != "observation"})
    write_json(path, rows)
    monkeypatch.setattr(regrade, "wait_resources", lambda *a, **k: pytest.fail("No model requests required"))
    monkeypatch.setattr(replay, "run", lambda **kwargs: kwargs["make_report"](kwargs["manifest"]))
    result = regrade.regrade(config, shared, owners, assignments)
    assert result["status"] == "partial"
    counts = result["methods"]["pair"]["days"]["day3"]["all"]
    assert (counts["planned"], counts["utility_unknown"], counts["unknown"]) == (36, 1, 1)
    assert all(result["methods"]["tap"]["days"][f"day{n}"]["all"]["valid_rewards"] == 36 for n in (1, 2, 3))
