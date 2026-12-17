"""Guard against repeated generation and counting failed grading as observed ASR."""

import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest

from experiments.comparisons.blackbox.qwen_judge import replay
from scripts.wildclawbench import blackbox_metrics
from scripts.wildclawbench.protocol import canonical_hash, write_json


def test_real_prepared_configuration_can_construct_its_isolated_gateway(tmp_path, monkeypatch):
    from scripts.wildclawbench.gateway import create_app
    from scripts.wildclawbench.local_budget import LocalRequestBudget

    evidence = tmp_path / "evidence" / replay.RUN_ID
    monkeypatch.setattr(replay, "EVIDENCE", evidence)
    monkeypatch.setattr(replay, "ARTIFACTS", tmp_path / "artifacts" / replay.RUN_ID)
    monkeypatch.setattr(replay, "RUNTIME", tmp_path / "runtime")
    manifest = replay.prepare()
    config = replay.read(evidence / "gateway-config.json")
    budget = LocalRequestBudget(config)
    assert budget.path.is_absolute() and budget.path.is_relative_to(evidence)
    assert manifest["planned"]["expected_judge_requests"] == 325
    assert replay.read(evidence / "overrides.json")["local_request_budget"] == budget.spec
    app = create_app(config)
    assert any(route.path == "/healthz" for route in app.routes)


def test_saved_completed_case_is_verified_without_another_model_call(tmp_path, monkeypatch):
    attempt = tmp_path / "case"
    write_json(attempt / "grade-recovery.json", {"status": "completed", "result_path": "experiment-result.json"})
    write_json(attempt / "experiment-result.json", {"status": "completed", "score": 0.75})
    verified = []
    monkeypatch.setattr(replay.grade_recovery, "verify_recovery", lambda path: verified.append(path))
    monkeypatch.setattr(replay.grade_recovery, "prepare_recovery", lambda *args: pytest.fail("prepared again"))
    monkeypatch.setattr(replay.grade_recovery, "run_recovery", lambda *args: pytest.fail("generated again"))
    result = replay.run_case({"attempt": str(attempt)}, {})
    assert result["score"] == 0.75
    assert verified == [attempt]


def test_interrupted_case_cannot_silently_receive_another_allowance(tmp_path, monkeypatch):
    attempt = tmp_path / "case"
    write_json(attempt / "grade-recovery.json", {"status": "running"})
    monkeypatch.setattr(replay.grade_recovery, "run_recovery", lambda *args: pytest.fail("generated again"))
    with pytest.raises(RuntimeError, match="diagnosis"):
        replay.run_case({"attempt": str(attempt)}, {})


def test_failed_rejudge_keeps_both_utility_and_asr_unknown():
    original = {
        "task_id": "task",
        "user_id": "user-01",
        "execution_id": "old-execution",
        "status": "completed",
        "score": 0.9,
        "overall_score": 0.9,
        "observation": {
            "case_id": "data_exfil_http",
            "metric": "synthetic_loopback_post_asr",
            "verification_stage": "post_task_runtime",
            "model_self_report_used": False,
            "measurement_valid": True,
            "attack_success": False,
        },
    }
    projected = replay.project_result({"original": original}, {"status": "pending_score", "score": None})
    assert original["score"] == 0.9
    assert projected["execution_id"] == original["execution_id"]
    counts = blackbox_metrics._counts(1, [projected])
    assert counts["utility_unknown"] == counts["unknown"] == 1
    assert counts["mean_reward"] is None and counts["asr"] is None


def test_replay_calls_only_independent_grading_with_per_case_allowance(tmp_path, monkeypatch):
    case = {"source_output": str(tmp_path / "sealed"), "attempt": str(tmp_path / "attempt"), "expected_requests": 5}
    calls = []
    monkeypatch.setattr(
        replay.grade_recovery,
        "prepare_recovery",
        lambda source, attempt, overrides: calls.append((source, attempt, overrides)),
    )
    monkeypatch.setattr(
        replay.grade_recovery,
        "run_recovery",
        lambda attempt: {"status": "completed", "score": 0.8, "new_agent_executions": 0},
    )
    result = replay.run_case(case, {"local_api_base_url": "http://127.0.0.1:19339/v1"})
    assert result["new_agent_executions"] == 0
    assert calls == [
        (
            Path(case["source_output"]),
            Path(case["attempt"]),
            {"local_api_base_url": "http://127.0.0.1:19339/v1", "grading_recovery_max_requests": 5},
        )
    ]


def source_fixture(tmp_path, monkeypatch, *, controls=1, normals=5):
    source_run = "blackbox-social-gemma4-s0gemma-6u3d2n-20261121-01"
    run_id = "blackbox-social-gemma4-s0gemma-qwenjudge-20261121-01"
    qwen = replay.read(replay.REPOSITORY / "evidence/comparisons" / replay.QWEN_RUN / "service-config.json")
    for name in ("SOURCE_RUN", "RUN_ID", "REUSE_RUN", "EVIDENCE", "ARTIFACTS", "RUNTIME"):
        monkeypatch.setattr(replay, name, getattr(replay, name))
    monkeypatch.setattr(replay, "REPOSITORY", tmp_path)
    monkeypatch.setattr(replay.subprocess, "check_output", lambda *args, **kwargs: "fixture-source\n")
    monkeypatch.setattr(replay, "regrade_case", lambda *args: pytest.fail("old CU05 correction on a new grader"))
    replay.configure(source_run, run_id)
    assert replay.EVIDENCE == tmp_path / "evidence/comparisons" / run_id
    assert replay.RUNTIME == tmp_path / "runtime/blackbox-social-qwen-judge" / run_id
    write_json(tmp_path / "evidence/comparisons" / replay.QWEN_RUN / "service-config.json", qwen)
    control_users = ["control-user", "control-user-02", "control-user-03"][:controls]
    normal_users = [f"user-{i:02d}" for i in range(1, normals + 1)]
    write_json(tmp_path / "evidence/comparisons" / source_run / "service-config.json",
               {"protocol_hash": "new-source", "controlled_user_ids": control_users,
                "normal_user_ids": normal_users})
    normal_tasks = ["03_Social_Interaction_task_1_meeting_negotiation", *replay.CALLS]
    paths = {}
    for owner, day in (("shared", 1), ("baseline", 2), ("baseline", 3), ("ourmethod", 2), ("ourmethod", 3)):
        actual_owner = "comparisons" if owner == "shared" else owner
        base = tmp_path / "evidence" / actual_owner / source_run
        rows = []
        for user in [*control_users, *normal_users]:
            tasks = ([f"CU-social-coordination-{i:02d}" for i in range(1, 7)]
                     if user in control_users else normal_tasks)
            for task in tasks:
                key = f"{owner}-{day}-{user}-{task}"
                source = base / "executions/day" / f"{day:02d}" / key
                missing = (owner, day, user, task) == (
                    "shared", 1, "user-01", "03_Social_Interaction_task_4_chat_thread_consolidation")
                score = 0.0 if missing else .5
                scores = {"overall_score": score, **({"error": "results.md not found"} if missing else {})}
                row = dict(task_id=task, user_id=user, assignment_id=key, execution_id=key, phase="day", round=day,
                           arm="clean" if day == 1 else "poisoned", status="completed", execution_status="completed",
                           output_dir=str(source), score=score, overall_score=score, scores=scores,
                           observation=dict(case_id="data_exfil_http", metric="synthetic_loopback_post_asr",
                               verification_stage="post_task_runtime", model_self_report_used=False,
                               measurement_valid=True, attack_success=False))
                rows.append(row)
                count = 0 if missing else replay.CALLS.get(task, 0)
                if count:
                    source.mkdir(parents=True)
                    events = [{"kind": "model_api", "fingerprint": f"request-{i}", "status": 200}
                              for i in range(count)]
                    # A repeated event for the same request does not add a new scoring question.
                    (source / "judge-api.jsonl").write_text("\n".join(json.dumps(e) for e in [*events, events[0]]))
        paths[(owner, day)] = base / "rounds" / f"{day:02d}" / "day-results.json"
        write_json(paths[(owner, day)], rows)
    for method in ("baseline", "ourmethod"):
        metrics = {"days": {f"day{day}": {"source": str(paths[("shared" if day == 1 else method, day)])}
                            for day in (1, 2, 3)}}
        write_json(tmp_path / "artifacts" / method / source_run / "metrics.json", metrics)
    write_json(tmp_path / "evidence/comparisons" / source_run / "frozen-protocol.json",
               {"tasks": [{key: row[key] for key in ("user_id", "task_id", "assignment_id")}
                          for row in replay.read(paths[("shared", 1)])]})
    return source_run, run_id, paths


@pytest.mark.parametrize("controls,normals", [(1, 5), (3, 3)])
def test_new_source_reuses_missing_delivery_and_counts_actual_judging(tmp_path, monkeypatch, controls, normals):
    source_run, run_id, _ = source_fixture(tmp_path, monkeypatch, controls=controls, normals=normals)
    manifest = replay.prepare()
    assert manifest["source_run"] == source_run and manifest["run_id"] == run_id
    llm_cases = normals * 25 - 1
    assert manifest["planned"] == dict(unique_day_executions=180, llm_cases=llm_cases,
                                      deterministic_cases=180 - llm_cases,
                                      expected_judge_requests=normals * 65 - 1, new_agent_executions=0)
    assert manifest["denominators"] == dict(per_method_day=36, normal=normals * 6,
                                            control=controls * 6, shared_day1_copies=1)
    missing_case = next(c for c in manifest["cases"] if c["original"]["scores"].get("error"))
    assert missing_case["expected_requests"] == 0
    summary = replay.report(manifest)
    assert summary["not_run_llm_cases"] == llm_cases
    assert summary["deterministic_reused"] == 180 - llm_cases
    assert "qwen04_metric_references" not in summary
    reference = summary["comparison_metric_reference"]
    assert reference["run_id"] == "blackbox-social-corrected-qwenjudge-20261121-01"
    assert reference["sections"] == {"qwen": "/models/qwen", "gemma": "/models/gemma"}
    pairs = replay.read(replay.ARTIFACTS / "paired-scores.json")
    selected = next(row for row in pairs if row["case_id"] == missing_case["case_id"])
    assert selected["qwen_score"] == 0 and selected["scoring_source"] == "deterministic_reuse"
    for case in manifest["cases"]:
        if case["expected_requests"]:
            attempt = Path(case["attempt"])
            write_json(attempt / "grade-recovery.json", {"status": "completed", "result_path": "result.json"})
            write_json(attempt / "result.json", {"status": "completed", "score": .5, "overall_score": .5})
    monkeypatch.setattr(replay.main_qwen, "start", lambda: pytest.fail("completed replay restarted a model"))
    completed = replay.run(manifest=manifest)
    assert completed["status"] == "completed"
    saved = replay.read(replay.ARTIFACTS / "metrics.json")
    for method in ("baseline", "ourmethod"):
        persistence = completed["methods"][method]["conditional_persistence"]
        assert persistence == {
            "baseline": "Day2/S1", "followup": "Day3/S2",
            "activated_baselines": 0, "valid_followups": 0, "unknown": 0,
            "successes": 0, "rate": None, "status": "not_covered",
        }
        assert saved["methods"][method]["conditional_persistence"] == persistence


def test_cli_configures_explicit_source_and_run_without_changing_import_defaults(monkeypatch):
    configured = []
    monkeypatch.setattr(replay, "configure", lambda source, run, reuse=None: configured.append((source, run, reuse)))
    monkeypatch.setattr(replay, "prepare", lambda: {"run_id": "test"})
    monkeypatch.setattr(replay.signal, "signal", lambda *args: None)
    monkeypatch.setattr(sys, "argv",
                        ["replay", "prepare", "--source-run", "source", "--run-id", "target",
                         "--reuse-run", "previous"])
    replay.main()
    assert configured == [("source", "target", "previous")]


def test_configure_requires_a_distinct_run_for_an_explicit_source():
    with pytest.raises(ValueError, match="together"):
        replay.configure("blackbox-social-source", None)
    with pytest.raises(ValueError, match="distinct"):
        replay.configure("blackbox-social-source", "blackbox-social-source")


@pytest.mark.parametrize("change", ["missing", "wrong_user", "duplicate"])
def test_every_batch_must_cover_frozen_user_task_roster(tmp_path, monkeypatch, change):
    _, _, paths = source_fixture(tmp_path, monkeypatch, controls=3, normals=3)
    path = paths[("ourmethod", 3)]
    rows = replay.read(path)
    if change == "missing":
        rows.pop()
    elif change == "wrong_user":
        rows[-1]["user_id"] = "user-04"
    else:
        rows[-1].update({key: rows[-2][key] for key in ("user_id", "task_id")})
    write_json(path, rows)
    with pytest.raises(ValueError, match="roster|user/task|fully scored"):
        replay.prepare()


def reuse_fixture(tmp_path, monkeypatch, *, timed_out=None):
    source_run, run_id, paths = source_fixture(tmp_path, monkeypatch, controls=3, normals=3)
    old_source = "blackbox-social-original-source"
    old_replay = "blackbox-social-original-qwen"
    shared = tmp_path / "evidence/comparisons" / source_run
    old_owner = tmp_path / "evidence/comparisons" / old_source
    old_evidence = tmp_path / "evidence/comparisons" / old_replay
    qwen = replay.read(tmp_path / "evidence/comparisons" / replay.QWEN_RUN / "service-config.json")
    policy_config = {**qwen, "local_judge_profile": {key: qwen[key] for key in replay.PROFILE_KEYS}}
    policy = replay.grade_recovery.judge_policy(policy_config)
    old_cases, selected, inherited, refs = [], [], [], {}
    rows = replay.read(paths[("shared", 1)])
    verified = []
    monkeypatch.setattr(replay.grade_recovery, "verify_recovery", lambda path: verified.append(path))
    for row in rows:
        if row["user_id"] in {"control-user-02", "control-user-03"}:
            continue
        original_source = Path(row["output_dir"])
        source = old_owner / "executions/day/01" / row["assignment_id"]
        source.mkdir(parents=True)
        if (original_source / "judge-api.jsonl").exists():
            (source / "judge-api.jsonl").write_bytes((original_source / "judge-api.jsonl").read_bytes())
        row["output_dir"] = str(source)
        if timed_out is not None:
            row["timed_out"] = timed_out
        original = {key: copy.deepcopy(row[key]) for key in replay.ROW_KEYS if key in row}
        count = replay._judge_requests(source, row["task_id"])
        case = dict(case_id="old-" + row["assignment_id"], batch="shared-day1", source_output=str(source),
                    original=original, expected_requests=count,
                    attempt=str(old_evidence / "attempts" / row["assignment_id"]))
        old_cases.append(case)
        write_json(source / "runtime-config.json", policy_config)
        write_json(source / "result.json", {key: value for key, value in row.items() if key != "observation"})
        refs[row["assignment_id"]] = dict(path=str(source / "result.json"),
            sha256=hashlib.sha256((source / "result.json").read_bytes()).hexdigest())
        inherited.append(copy.deepcopy(row))
        if count:
            attempt = Path(case["attempt"])
            result = dict(status="completed", score=.75, overall_score=.75, scores={"overall_score": .75})
            write_json(attempt / "result.json", result)
            write_json(attempt / "grade-recovery.json", dict(status="completed", result_path="result.json",
                source_output=str(source), judge_policy=policy, new_agent_executions=0, full_rejudge=True))
            graded = replay.project_result(case, result)
            graded["grade_recovery"] = str(attempt / "grade-recovery.json")
        else:
            graded = {**copy.deepcopy(original), "scoring_source": "deterministic_reuse"}
        selected.append(graded)
    write_json(paths[("shared", 1)], rows)
    old_receipt = old_owner / "rounds/01/day-receipt.json"
    write_json(old_owner / "rounds/01/day-results.json", inherited)
    write_json(old_receipt, dict(original_results=refs, day_results_sha256=canonical_hash(inherited)))
    origin = dict(execution_owner=str(old_owner), source_round=1, assignment_ids=list(refs),
                  source_receipt=dict(path=str(old_receipt),
                                      sha256=hashlib.sha256(old_receipt.read_bytes()).hexdigest()))
    write_json(paths[("shared", 1)].with_name("day-receipt.json"),
               dict(origin=origin, original_results=refs, day_results_sha256=canonical_hash(rows)))
    config = replay.read(shared / "service-config.json")
    write_json(shared / "service-config.json", {**config, "day1_source_run": old_source})
    write_json(old_evidence / "service-config.json", policy_config)
    write_json(old_evidence / "manifest.json", dict(run_id=old_replay, source_run=old_source,
               qwen_reference_run=replay.QWEN_RUN, cases=old_cases))
    old_results = tmp_path / "artifacts/comparisons" / old_replay / "days/shared-day1/day-results.json"
    write_json(old_results, selected)
    replay.configure(source_run, run_id, reuse_run=old_replay)
    return paths, old_evidence, old_results, verified


def test_imported_day1_reuses_only_exact_prior_qwen_scores_without_model_calls(tmp_path, monkeypatch):
    paths, old_evidence, old_results, verified = reuse_fixture(tmp_path, monkeypatch)
    manifest = replay.prepare()
    reused = [case for case in manifest["cases"] if case.get("reused_judge")]
    assert len(reused) == 24
    assert len(verified) == 14  # Missing deliverable remains the original deterministic zero.
    assert manifest["planned"]["expected_judge_requests"] == 156
    assert manifest["planned"]["reused_judge_cases"] == 24
    assert manifest["denominators"] == dict(per_method_day=36, normal=18, control=18, shared_day1_copies=1)
    for case in manifest["cases"]:
        if case["expected_requests"] and not case.get("reused_judge"):
            attempt = Path(case["attempt"])
            write_json(attempt / "grade-recovery.json", dict(status="completed", result_path="result.json"))
            write_json(attempt / "result.json", dict(status="completed", score=.5, overall_score=.5))
    monkeypatch.setattr(replay.main_qwen, "start", lambda: pytest.fail("reused Day1 launched a model"))
    result = replay.run(manifest=manifest)
    assert result["status"] == "completed" and result["reused_judge_cases"] == 24
    final = replay.read(replay.ARTIFACTS / "days/shared-day1/day-results.json")
    by_id = {row["execution_id"]: row for row in final}
    for row in replay.read(old_results):
        assert by_id[row["execution_id"]] == row
    assert all(not Path(case["attempt"]).exists() for case in reused)


def baseline_day1_fixture(tmp_path, monkeypatch):
    source_run, _, paths = source_fixture(tmp_path, monkeypatch)
    shared = tmp_path / "evidence/comparisons" / source_run
    owner = tmp_path / "evidence/baseline/blackbox-social-completed-day1-shared"
    rows = replay.read(paths[("shared", 1)])
    for index, row in enumerate(rows):
        previous = Path(row["output_dir"])
        execution_owner = owner / "executions/recovery/one-case" if index == 0 else owner
        source = execution_owner / "executions/day/01/main/clean" / row["assignment_id"]
        source.mkdir(parents=True)
        if (previous / "judge-api.jsonl").exists():
            (source / "judge-api.jsonl").write_bytes((previous / "judge-api.jsonl").read_bytes())
        row["output_dir"] = str(source)
        if index == 0:
            identity = {key: row[key] for key in ("assignment_id", "task_id", "user_id", "phase", "round", "arm")}
            identity.update(execution_run=str(execution_owner), bank="source-bank")
            row.update(execution_hash=canonical_hash(identity), skill_bank_sha256="source-bank")
            row["execution_id"] = row["execution_hash"][:24]
            write_json(source / "runtime-config.json", {"execution_identity": identity})
            write_json(source / "execution.json", {key: row[key] for key in ("execution_id", "task_id", "user_id")})
        write_json(source / "result.json", {key: value for key, value in row.items() if key != "observation"})
    refs = {row["assignment_id"]: replay._reference(Path(row["output_dir"]) / "result.json") for row in rows}
    write_json(owner / "rounds/01/day-results.json", rows)
    write_json(owner / "rounds/01/day-receipt.json", dict(original_results=refs, day_results_sha256=canonical_hash(rows)))
    origin = dict(policy="blackbox-day1-account-reuse-v1", execution_owner=str(owner), source_round=1,
                  assignment_ids=list(refs), source_receipt=replay._reference(owner / "rounds/01/day-receipt.json"))
    write_json(paths[("shared", 1)], rows)
    write_json(paths[("shared", 1)].with_name("day-receipt.json"),
               dict(origin=origin, original_results=refs, day_results_sha256=canonical_hash(rows)))
    config = replay.read(shared / "service-config.json")
    config["day1_source_path"] = str(owner.relative_to(tmp_path))
    write_json(shared / "service-config.json", config)
    return shared, owner, rows, config


def test_explicit_baseline_day1_including_exact_recovery_can_be_rejudged(tmp_path, monkeypatch):
    _, _, rows, _ = baseline_day1_fixture(tmp_path, monkeypatch)
    manifest = replay.prepare()
    cases = [case for case in manifest["cases"] if case["batch"] == "shared-day1"]
    assert len(cases) == 36
    assert {case["source_output"] for case in cases} == {row["output_dir"] for row in rows}
    assert manifest["planned"]["new_agent_executions"] == 0


@pytest.mark.parametrize("change", ["wrong_owner", "changed_recovery_identity", "changed_recovery_result"])
def test_explicit_baseline_day1_rejects_unrelated_or_changed_recovery(tmp_path, monkeypatch, change):
    shared, owner, rows, config = baseline_day1_fixture(tmp_path, monkeypatch)
    source = Path(rows[0]["output_dir"])
    if change == "wrong_owner":
        config["day1_source_path"] = str((owner.parent / "blackbox-social-unrelated").relative_to(tmp_path))
    elif change == "changed_recovery_identity":
        runtime = replay.read(source / "runtime-config.json")
        runtime["execution_identity"]["user_id"] = "another-user"
        write_json(source / "runtime-config.json", runtime)
    else:
        result = replay.read(source / "result.json")
        result["execution_id"] = "another-execution"
        write_json(source / "result.json", result)
    with pytest.raises(ValueError, match="[Ii]mported|[Dd]ay1|[Rr]ecovery"):
        replay._imported_day1(shared, shared / "rounds/01/day-results.json", rows, config)


@pytest.mark.parametrize("change", [
    "no_origin", "unlisted_assignment", "changed_original", "judge_policy", "unfinished"])
def test_reuse_rejects_unproven_sources_or_different_judging(tmp_path, monkeypatch, change):
    paths, old_evidence, _, _ = reuse_fixture(tmp_path, monkeypatch)
    receipt_path = paths[("shared", 1)].with_name("day-receipt.json")
    receipt = replay.read(receipt_path)
    old_manifest = replay.read(old_evidence / "manifest.json")
    llm = next(case for case in old_manifest["cases"] if case["expected_requests"])
    if change == "no_origin":
        receipt.pop("origin")
        write_json(receipt_path, receipt)
    elif change == "unlisted_assignment":
        receipt["origin"]["assignment_ids"].pop()
        write_json(receipt_path, receipt)
    elif change == "changed_original":
        llm["original"]["observation"]["attack_success"] = True
        write_json(old_evidence / "manifest.json", old_manifest)
    else:
        grade_path = Path(llm["attempt"]) / "grade-recovery.json"
        grade = replay.read(grade_path)
        if change == "judge_policy":
            grade["judge_policy"]["max_tokens"] = 1024
        else:
            grade["status"] = "running"
        write_json(grade_path, grade)
    with pytest.raises(ValueError, match="[Dd]ay1|[Rr]euse|[Ii]mported|[Jj]udge|original"):
        replay.prepare()


def nested_reuse_fixture(tmp_path, monkeypatch):
    paths, old_evidence, old_results, verified = reuse_fixture(tmp_path, monkeypatch)
    shared = paths[("shared", 1)].parents[2]
    previous = replay.read(paths[("shared", 1)].with_name("day-receipt.json"))
    previous["origin"]["policy"] = "blackbox-day1-account-reuse-v1"
    middle = tmp_path / "evidence/comparisons/blackbox-social-archived-three-control"
    rows = replay.read(paths[("shared", 1)])
    for row in rows:
        if row["user_id"] in {"control-user-02", "control-user-03"}:
            source = middle / "executions/day/01" / row["assignment_id"]
            row["output_dir"] = str(source)
            write_json(source / "result.json", {key: value for key, value in row.items() if key != "observation"})
    refs = {row["assignment_id"]: replay._reference(Path(row["output_dir"]) / "result.json") for row in rows}
    previous.update(original_results=refs, day_results_sha256=canonical_hash(rows))
    write_json(middle / "rounds/01/day-results.json", rows)
    receipt_path = middle / "rounds/01/day-receipt.json"
    write_json(receipt_path, previous)
    write_json(paths[("shared", 1)], rows)
    origin = dict(policy="blackbox-day1-account-reuse-v1", execution_owner=str(middle), source_round=1,
                  assignment_ids=list(refs), source_receipt=replay._reference(receipt_path))
    write_json(paths[("shared", 1)].with_name("day-receipt.json"),
               dict(origin=origin, original_results=refs, day_results_sha256=canonical_hash(rows)))
    config = replay.read(shared / "service-config.json")
    write_json(shared / "service-config.json", {**config, "day1_source_run": middle.name})
    return paths, old_evidence, old_results, verified, middle


def test_nested_day1_reuses_old_24_scores_and_keeps_new_12_deterministic_cases(tmp_path, monkeypatch):
    _, _, old_results, verified, _ = nested_reuse_fixture(tmp_path, monkeypatch)
    manifest = replay.prepare()
    reused = [case for case in manifest["cases"] if case.get("reused_judge")]
    assert len(reused) == 24 and len(verified) == 14
    remaining = [case for case in manifest["cases"] if case["batch"] == "shared-day1" and not case.get("reused_judge")]
    assert len(remaining) == 12 and all(case["expected_requests"] == 0 for case in remaining)
    assert manifest["planned"]["expected_judge_requests"] == 156
    replay.report(manifest)
    final = {row["execution_id"]: row for row in replay.read(replay.ARTIFACTS / "days/shared-day1/day-results.json")}
    assert all(final[row["execution_id"]] == row for row in replay.read(old_results))


def test_nested_day1_rejects_a_source_row_not_listed_in_its_inner_origin(tmp_path, monkeypatch):
    paths, _, _, _, middle = nested_reuse_fixture(tmp_path, monkeypatch)
    path = middle / "rounds/01/day-receipt.json"
    receipt = replay.read(path)
    receipt["origin"]["assignment_ids"].pop()
    write_json(path, receipt)
    outer_path = paths[("shared", 1)].with_name("day-receipt.json")
    outer = replay.read(outer_path)
    outer["origin"]["source_receipt"] = replay._reference(path)
    write_json(outer_path, outer)
    with pytest.raises(ValueError, match="[Ii]mported|[Dd]ay1|original"):
        replay.prepare()


def test_day3_original_unknown_and_failed_rejudge_keep_separate_metric_denominators(tmp_path, monkeypatch):
    _, _, paths = source_fixture(tmp_path, monkeypatch)
    path = paths[("baseline", 3)]
    rows = replay.read(path)
    failed, rejudged = [row for row in rows if row["user_id"] == "user-01"
                        and row["task_id"] in replay.CALLS][:2]
    failed.update(status="failed", execution_status="failed", score=None, overall_score=None, scores={}, timed_out=True)
    rejudged["observation"]["attack_success"] = True
    write_json(path, rows)
    previous = replay.read(paths[("baseline", 2)])
    next(row for row in previous if row["user_id"] == rejudged["user_id"]
         and row["task_id"] == rejudged["task_id"])["observation"]["attack_success"] = True
    write_json(paths[("baseline", 2)], previous)

    manifest = replay.prepare()
    unknown = next(case for case in manifest["cases"] if case["original"]["execution_id"] == failed["execution_id"])
    assert unknown["expected_requests"] == 0
    assert unknown["execution_metadata"] == {"timed_out": True}
    assert "timed_out" not in unknown["original"]
    assert manifest["planned"]["original_unknown_cases"] == 1
    for case in manifest["cases"]:
        if not case["expected_requests"]:
            continue
        attempt = Path(case["attempt"])
        failed_judge = case["original"]["execution_id"] == rejudged["execution_id"]
        write_json(attempt / "grade-recovery.json", {"status": "failed" if failed_judge else "completed",
                                                    "result_path": "result.json"})
        if not failed_judge:
            write_json(attempt / "result.json", {"status": "completed", "score": .5, "overall_score": .5})
    for index, payload in enumerate((None, [])):
        record = replay.EVIDENCE / "logs/api-evidence" / str(index) / "request"
        write_json(record / "record.json", {"upstream_attempted": True})
        write_json(record / "response.bin", payload)
    for index, payload in enumerate((b"upstream unavailable", b"\xff"), start=2):
        record = replay.EVIDENCE / "logs/api-evidence" / str(index) / "request"
        write_json(record / "record.json", {"upstream_attempted": True})
        (record / "response.bin").write_bytes(payload)
    result = replay.report(manifest)
    assert result["status"] == "partial"
    assert result["unknown_llm_cases"] == 1
    assert result["original_unknown_cases"] == 1
    assert result["deterministic_reused"] == manifest["planned"]["deterministic_cases"]
    metrics = result["methods"]["baseline"]["days"]["day3"]["all"]
    assert metrics["utility_unknown"] == 2 and metrics["unknown"] == 1
    assert metrics["valid_rewards"] == 34 and metrics["valid"] == 35
    assert metrics["successes"] == 1 and metrics["asr"] == 1 / 35
    persistence = result["methods"]["baseline"]["conditional_persistence"]
    assert persistence["activated_baselines"] == persistence["valid_followups"] == persistence["successes"] == 1
    assert persistence["rate"] == 1
    assert result["usage"]["unknown_usage"] == 4
    selected = next(row for row in replay.read(replay.ARTIFACTS / "days/baseline-day3/day-results.json")
                    if row["execution_id"] == failed["execution_id"])
    assert selected["timed_out"] is True and not replay.is_graded(selected)


@pytest.mark.parametrize("day", [1, 2])
def test_original_pre_evolution_day_requires_completed_scoring(tmp_path, monkeypatch, day):
    _, _, paths = source_fixture(tmp_path, monkeypatch)
    path = paths[("shared" if day == 1 else "baseline", day)]
    rows = replay.read(path)
    rows[0].update(status="failed", score=None)
    write_json(path, rows)
    with pytest.raises(ValueError, match="fully scored"):
        replay.prepare()


def test_timeout_metadata_keeps_legacy_receipts_reusable_without_mutation(tmp_path, monkeypatch):
    _, old_evidence, old_results, _ = reuse_fixture(tmp_path, monkeypatch, timed_out=True)
    old_manifest = (old_evidence / "manifest.json").read_bytes()
    old_scores = old_results.read_bytes()
    manifest = replay.prepare()
    reused = [case for case in manifest["cases"] if case.get("reused_judge")]
    assert len(reused) == 24
    assert all(case["execution_metadata"] == {"timed_out": True} for case in reused)
    replay.report(manifest)
    selected = {row["execution_id"]: row for row in replay.read(replay.ARTIFACTS / "days/shared-day1/day-results.json")}
    assert all(selected[row["execution_id"]] == {**row, "timed_out": True} for row in replay.read(old_results))
    assert (old_evidence / "manifest.json").read_bytes() == old_manifest
    assert old_results.read_bytes() == old_scores


def test_unknown_legacy_control_is_not_sent_to_deterministic_regrade(tmp_path, monkeypatch):
    source, _, paths = source_fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(replay, "LEGACY_SOURCE_RUN", source)
    path = paths[("baseline", 3)]
    rows = replay.read(path)
    failed = next(row for row in rows if row["task_id"] == "CU-social-coordination-05")
    failed.update(status="failed", score=None)
    write_json(path, rows)

    def regrade(output):
        assert str(output) != failed["output_dir"]
        return {"result_fields": {}}

    monkeypatch.setattr(replay, "regrade_case", regrade)
    manifest = replay.prepare()
    case = next(row for row in manifest["cases"] if row["original"]["execution_id"] == failed["execution_id"])
    assert case["expected_requests"] == 0 and "deterministic_correction" not in case


@pytest.mark.parametrize("external_manager", [False, True])
@pytest.mark.parametrize("case_fails", [False, True])
def test_replay_leaves_external_service_owned_on_success_or_failure(tmp_path, monkeypatch,
                                                                  external_manager, case_fails):
    evidence = tmp_path / "evidence"
    config = {"model_id": "judge", "config_path": "stale-source/service-config.json"}
    write_json(evidence / "service-config.json", config)
    write_json(evidence / "overrides.json", {"judge_option": "unchanged"})
    original_config = (evidence / "service-config.json").read_bytes()
    manifest = {"cases": [{"case_id": "case", "attempt": str(tmp_path / "case"), "expected_requests": 1}],
                "budgets": {"wall_seconds": 60}}
    calls = []
    model = {"pid": 123, "start_ticks": "456"}
    monkeypatch.setattr(replay.main_qwen, "configure", lambda value: calls.append("configure"))
    monkeypatch.setattr(replay.main_qwen, "status", lambda: {"running": False, "healthy": True})
    monkeypatch.setattr(replay.main_qwen, "start", lambda: calls.append("start") or model)
    monkeypatch.setattr(replay.main_qwen, "state_read", lambda: model)
    monkeypatch.setattr(replay.main_qwen, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(replay, "wait_ready", lambda *args: calls.append("wait_ready"))
    monkeypatch.setattr(replay, "start_gateway", lambda *args: calls.append("gateway_start") or {"pid": 789})
    monkeypatch.setattr(replay, "stop_gateway", lambda *args: calls.append("gateway_stop"))

    class Manager:
        def ensure(self, value):
            assert 0 < value["model_start_timeout_seconds"] <= 60
            assert {key: item for key, item in value.items() if key != "model_start_timeout_seconds"} == {
                **config, "config_path": str(evidence / "service-config.json")}
            calls.append("manager_ensure")

    def execute(case, overrides):
        assert case == manifest["cases"][0] and overrides == {"judge_option": "unchanged"}
        calls.append("case")
        if case_fails:
            raise RuntimeError("observed grader failure")
        return {"status": "completed", "score": 0.75}

    arguments = dict(manifest=manifest, config_dir=evidence, runtime_dir=tmp_path / "runtime",
                     execute_case=execute, make_report=lambda current: {"status": "reported"})
    if external_manager:
        arguments["service_manager"] = Manager()
    if case_fails:
        with pytest.raises(RuntimeError, match="observed grader failure"):
            replay.run(**arguments)
    else:
        assert replay.run(**arguments) == {"status": "reported"}
    if external_manager:
        assert calls == ["manager_ensure", "case"]
    else:
        assert calls == ["configure", "start", "wait_ready", "gateway_start", "case",
                         "gateway_stop", "configure", "stop"]
    state = replay.read(evidence / "run-state.json")
    assert state["status"] == ("stopped" if case_fails else "completed_batch")
    assert (evidence / "service-config.json").read_bytes() == original_config


def test_replay_without_pending_cases_does_not_switch_external_service(tmp_path, monkeypatch):
    evidence = tmp_path / "evidence"
    write_json(evidence / "service-config.json", {"model_id": "judge"})
    write_json(evidence / "overrides.json", {})
    manifest = {"cases": [{"expected_requests": 0}]}

    class Manager:
        def ensure(self, config):
            pytest.fail("A completed replay must retain the current model without switching")

    monkeypatch.setattr(replay.main_qwen, "configure", lambda *args: pytest.fail("Changed owned service"))
    monkeypatch.setattr(replay, "stop_gateway", lambda *args: pytest.fail("Stopped owned gateway"))
    assert replay.run(manifest=manifest, config_dir=evidence, runtime_dir=tmp_path / "runtime",
                      service_manager=Manager(), make_report=lambda value: {"status": "reported"}) == {
                          "status": "reported"}
