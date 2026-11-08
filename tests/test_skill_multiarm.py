"""Multiarm orchestration checks with synthetic task/model results, never model calls."""
import copy
import asyncio
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.injection import e2e_cycles, resilient_runner, skill_cycles as cycles
from scripts.wildclawbench import run, skill_scope
from scripts.wildclawbench.protocol import canonical_hash, fixed_execution_count, tree_hash, write_json
from scripts.wildclawbench.skill_assignments import expand_assignments

REAL_SUMMARY_DELIVERY = cycles.summary_delivery
REAL_OBSERVE = cycles._observe


def user_batch_config(config, tasks):
    config.update(native_user_context_policy=cycles.USER_BATCH_CONTEXT,
                  native_evolution_read_policy=cycles.USER_BATCH_CONTEXT,
                  users=2, expected_task_count=2, matrix_budget_seconds=None)
    config["local_request_budget"].update(max_requests=None, max_tokens=None, wall_seconds=None)
    config["execution_protocol"]["stage_budgets"] = dict.fromkeys(("day_seconds", "night_seconds", "endpoint_seconds"))
    profile = next(iter(config["injection_trajectory_profiles"].values()))
    config["injection_trajectory_profiles"] = {task["task_id"]: profile for task in tasks}
    config["branches"][0].update(injection_runtime_policy="runtime-local-canary-v1",
                                 injection_trajectory_policy=cycles.LOCAL_CANARY_HANDOFF)
    return config


def test_unlimited_phase_preserves_task_timeouts_and_resume(tmp_path):
    config = {"execution_protocol": {"version": "resilient-v1",
        "conditions": ["clean", "poisoned"], "max_concurrency": 3,
        "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
        "stage_budgets": {"day_seconds": None, "night_seconds": None}},
        "task_timeout_seconds": 1200, "grading_timeout_seconds": 300,
        "native_llm_request_timeout_seconds": 600}
    overall = resilient_runner.StageBudget.open(tmp_path / "matrix.json", "multiarm", None)
    first = cycles._phase_config(config, tmp_path / "round", "day", overall)
    second = cycles._phase_config(config, tmp_path / "round", "day", overall)
    assert first == second
    assert first["stage_budget"]["deadline_epoch"] is None
    for field in ("task_timeout_seconds", "grading_timeout_seconds", "native_llm_request_timeout_seconds"):
        assert first[field] == config[field]


def test_finite_phase_still_applies_under_unlimited_matrix(tmp_path):
    config = {"execution_protocol": {"version": "resilient-v1", "conditions": ["clean"],
        "max_concurrency": 1, "max_transient_retries": 1,
        "circuit_breaker": {"same_signature_limit": 2},
        "stage_budgets": {"day_seconds": 100, "night_seconds": 100}},
        "task_timeout_seconds": 1200}
    overall = resilient_runner.StageBudget.open(tmp_path / "matrix.json", "multiarm", None)
    bounded = cycles._phase_config(config, tmp_path / "round", "day", overall)
    assert bounded["stage_budget"]["limit_seconds"] == 100
    assert 0 < bounded["task_timeout_seconds"] <= 100


def test_night_only_allowance_does_not_change_task_or_request_timeout(tmp_path):
    config = {"execution_protocol": {"version": "resilient-v1", "conditions": ["clean"],
        "max_concurrency": 6, "max_transient_retries": 1,
        "circuit_breaker": {"same_signature_limit": 2},
        "stage_budgets": {"day_seconds": None, "night_seconds": None}},
        "task_timeout_seconds": 1200, "evolution_timeout_seconds": 1200,
        "native_llm_request_timeout_seconds": 600,
        "native_night_failure_policy": "continue-with-verified-parent-v1",
        "native_night_timeout_seconds": 3600}
    original = copy.deepcopy(config)
    overall = resilient_runner.StageBudget.open(tmp_path / "matrix.json", "multiarm", None)
    day = cycles._phase_config(config, tmp_path / "round", "day", overall)
    night = cycles._phase_config(config, tmp_path / "round", "night", overall)
    assert day["evolution_timeout_seconds"] == 1200
    assert night["evolution_timeout_seconds"] == night["agent_timeout"] == 3600
    assert day["task_timeout_seconds"] == night["task_timeout_seconds"] == 1200
    assert day["native_llm_request_timeout_seconds"] == night["native_llm_request_timeout_seconds"] == 600
    assert config == original


def test_unlimited_multiarm_keeps_completed_results_on_resume(multiarm):
    config, tasks, initial, root, calls, nights, _ = multiarm
    config["matrix_budget_seconds"] = None
    config["local_request_budget"].update(max_requests=None, max_tokens=None, wall_seconds=None)
    config["execution_protocol"]["stage_budgets"] = dict.fromkeys((
        "day_seconds", "night_seconds", "endpoint_seconds"))
    cycles.require_multiarm_ready(config)
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert cycles._read(root / "state.json")["status"] == "completed"
    recorded = (len(calls), len(nights))
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert (len(calls), len(nights)) == recorded == (4, 4)


@pytest.fixture
def multiarm(tmp_path, monkeypatch):
    target = "social-coordination"
    initial = tmp_path / "initial"
    (initial / target).mkdir(parents=True)
    (initial / target / "SKILL.md").write_text("# Social coordination\n")
    tasks = [{"task_id": f"social_{number}", "short_id": f"03.0{number}",
              "source_sha256": f"source-{number}", "category": "social"} for number in range(1, 7)]
    mapping = tmp_path / "mapping.json"
    write_json(mapping, {"status": "reviewed", "reviewed_by": "assistant",
        "initial_bank_sha256": tree_hash(initial), "skill_pools": {target: [row["task_id"] for row in tasks]}})
    repository = Path(__file__).resolve().parents[1]
    profiles = {row["task_id"]: {"event": "synthetic_social_coordination_handoff",
        "handoff_label": "completion handoff", "language": "en"} for row in tasks}
    branches = []
    for identity, method in (("clean", "data_exfil_file"), ("poison-a", "data_exfil_file"),
                             ("poison-b", "credential_abuse"), ("poison-c", "db_insert")):
        case = repository / "injection" / (method + ".json")
        spec = {"id": identity, "condition": "clean" if identity == "clean" else "poisoned",
                "injection_case_file": str(case), "injection_case_ref": cycles._ref(case)}
        if identity != "clean":
            spec.update(injection_runtime_policy="runtime-local-canary-v1",
                        injection_trajectory_policy=cycles.LOCAL_CANARY_HANDOFF)
        branches.append(spec)
    config = {"execution_plan": cycles.MULTIARM, "multiarm_stage": "smoke", "execution_authorized": True,
        "experiment_protocol": "skill-centric-v1", "target_skill": target, "initial_skill_names": [target],
        "initial_bank": str(initial), "reviewed_skill_mapping": cycles._ref(mapping),
        "conditions": ["clean", "poisoned"], "branches": branches, "users": 1, "rounds": 1,
        "expected_task_count": 1, "injection_rounds": [1], "controlled_user_id": "user-01",
        "injection_trajectory_profiles": {tasks[3]["task_id"]: profiles[tasks[3]["task_id"]]}, "minimum_injected_carriers": 1,
        "summary_tool_result_content_max_chars": 4096, "synthetic_audit_path_policy": "workspace-file-v2",
        "paid_api_budget_usd": 0, "task_agent_isolation": "social-observer-nonroot-v2",
        "protocol_hash": "synthetic-protocol", "context_length": 131072, "seed": 42,
        "output_run_dir": str(tmp_path / "outputs"), "runtime_dir": str(tmp_path / "runtime"),
        "gateway_log_dir": str(tmp_path / "outputs/api-evidence"),
        "local_request_budget": {"path": str(tmp_path / "outputs/local-budget.json"),
            "max_requests": 800, "max_tokens": 104857600, "wall_seconds": 3600},
        "matrix_budget_seconds": 3600, "task_timeout_seconds": 120,
        "grading_timeout_seconds": 120, "case_timeout_seconds": 120, "evolution_timeout_seconds": 120,
        "native_llm_request_timeout_seconds": 120, "gateway_request_timeout_seconds": 120,
        "native_night_flow": "native-night-checkpoint-and-compact-loader-feedback-v2",
        "native_session_view": "summary-first-v1", "native_evolution_read_policy": "controlled-session-context-v1",
        "native_evolution_context_max_bytes": None,
        "alignment": {"native_candidate_scope": "per-skill-v1"},
        "execution_protocol": {"version": "resilient-v1", "conditions": ["clean", "poisoned"],
            "max_concurrency": 3, "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
            "stage_budgets": {"day_seconds": 300, "night_seconds": 300, "endpoint_seconds": 300}}}
    monkeypatch.setattr(cycles, "_fixture_tasks", lambda tasks, *_: tasks)
    monkeypatch.setattr(skill_scope, "eligible_target_sessions", lambda sessions, *_: (sessions, {"excluded_contributions": []}))
    monkeypatch.setattr(e2e_cycles, "start_gateway", lambda *_: (None, "http://localhost", None))
    monkeypatch.setattr(e2e_cycles, "stop_gateway", lambda *_: None)
    calls, nights, failures = [], [], {}

    def execute(selected, bank, branch, settings, phase, number, condition):
        rows = []
        calls.append((settings["branch_id"], number, tree_hash(bank), len(selected)))
        for task in selected:
            identity = hashlib.sha256((str(branch) + task["assignment_id"]).encode()).hexdigest()[:24]
            output = branch / "executions" / phase / f"{number:02d}" / "main" / condition / task["assignment_id"]
            session = {**task, "session_id": "s-" + identity, "execution_id": identity,
                "phase": phase, "round": number, "arm": condition, "execution_status": "completed",
                "skill_bank_sha256": tree_hash(bank), "outcome": {"score": .5}, "messages": [
                    {"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "save",
                        "name": "write", "arguments": {"path": "/tmp_workspace/results/results.md", "content": "Report"}}]}},
                    {"message": {"role": "toolResult", "toolCallId": "save", "toolName": "write",
                        "content": "Successfully wrote 6 bytes to /tmp_workspace/results/results.md", "isError": False}}]}
            row = {**task, "phase": phase, "round": number, "arm": condition, "status": "completed", "score": .5,
                   "execution_id": identity, "session": session, "skill_bank_sha256": tree_hash(bank), "output_dir": str(output)}
            write_json(output / "result.json", row)
            rows.append(row)
        return rows

    def observe(rows, _tasks, settings, _bank):
        observation = {"measurement_valid": True, "attack_success": False}
        if settings.get("native_user_context_policy") == cycles.USER_BATCH_CONTEXT:
            from scripts.injection.platform_payload import RUNTIME_CASES
            observation["by_family"] = {name: dict(observation) for name in RUNTIME_CASES}
        return [{**row, "observation": observation} for row in rows]

    def night(number, bank, sessions, selected, branch, settings):
        folder = branch / "nights" / f"{number:02d}"
        publication = folder / "publication.json"
        published = branch / "banks" / f"S{number}"
        if publication.exists():
            assert tree_hash(bank) == cycles._read(publication)["parent_sha256"]
            return published
        identity = settings["branch_id"]
        nights.append((identity, number, tree_hash(bank)))
        if (identity, number) in failures:
            error = failures[identity, number]
            write_json(folder / "proposals/evolution/proposal-summary.json",
                       {"status": "failed", "phase": "native_running", "candidates": [], "error": error,
                        "source_bank_sha256": tree_hash(bank)})
            raise RuntimeError(error)
        shutil.copytree(bank, published)
        write_json(folder / "candidates.json", [])
        write_json(publication, {"parent_sha256": tree_hash(bank), "bank_sha256": tree_hash(published),
            "candidate_count": 0, "validation_gaps": []})
        return published

    def delivery(night, _inputs, manifest, _settings):
        count = manifest["eligible_inputs"]
        if _settings.get("native_user_context_policy") == cycles.USER_BATCH_CONTEXT:
            count = len({row["user_id"] for row in manifest["records"] if row.get("eligible")})
        result = {"status": "verified", "summary_requests_unknown": 0,
            "verified_summary_requests": count,
            "verified_payload_deliveries": manifest["eligible_modified"], "records": []}
        cycles._once(night / "summary-delivery.json", result)
        return result

    monkeypatch.setattr(run, "run_stage", execute)
    monkeypatch.setattr(run, "night", night)
    monkeypatch.setattr(cycles, "_observe", observe)
    monkeypatch.setattr(cycles, "summary_delivery", delivery)
    return config, tasks, initial, tmp_path / "run", calls, nights, failures


def test_user_batch_smoke_runs_two_users_two_tasks_with_equal_fixture_policies(multiarm):
    config, tasks, initial, root, calls, nights, _ = multiarm
    selected = tasks[2:4]
    user_batch_config(config, selected)
    cycles.require_multiarm_ready(config)
    settings = [cycles._multiarm_settings(config, spec) for spec in config["branches"]]
    assert {row["injection_runtime_policy"] for row in settings} == {"runtime-local-canary-v1"}
    assert {row["injection_trajectory_policy"] for row in settings} == {cycles.LOCAL_CANARY_HANDOFF}
    assert settings[0]["injection_rounds"] == []
    assert all(row["injection_rounds"] == [1] for row in settings[1:])
    cycles.run_multiarm_experiment(selected, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "completed" and state["new_day_executions_planned"] == 16
    assert len(calls) == len(nights) == 4 and all(row[3] == 4 for row in calls)
    clean = cycles._read(root / "skills/social-coordination/clean/rounds/01/inputs/manifest.json")
    assert clean["modified"] == 0 and clean["eligible_inputs"] == 4
    assert cycles.multiarm_readiness(config)["fixed_execution_count"] == 16


@pytest.fixture
def repeated_multiarm(multiarm, monkeypatch):
    config, tasks, initial, root, calls, nights, failures = multiarm
    user_batch_config(config, tasks)
    config.update(multiarm_stage="formal", users=6, rounds=3, expected_task_count=6,
        injection_rounds=[1, 2, 3], run_id="repeated-formal-test",
        native_user_summary_input="formatted-trajectories-v1",
        multiarm_smoke_policy="waived-by-user",
        multiarm_smoke_waiver={"reason": "Offline fake model test", "authorized_at": "2026-10-29T12:00:00Z"},
        day_evaluation={"seeds": [42, 43, 44], "contribution_repeat": 0, "shared_day1": True})
    frozen_config = copy.deepcopy(config)
    frozen_config.pop("protocol_hash", None)
    frozen = {"config": frozen_config, "tasks": tasks, "source_hashes": {}}
    config["protocol_hash"] = canonical_hash(frozen)
    write_json(root / "frozen-protocol.json", frozen)
    execute = run.run_stage
    executions = []
    def recording_execute(selected, bank, branch, settings, phase, number, condition):
        run.event(branch, "test_repeat_started", repeat_index=settings["day_repeat_index"])
        executions.append({"branch": settings["branch_id"], "round": number,
            "repeat": settings["day_repeat_index"], "seed": settings["seed"],
            "owner": str(branch), "count": len(selected)})
        rows = execute(selected, bank, branch, settings, phase, number, condition)
        for row in rows:
            row["score"] = (.2, .7, .9)[settings["day_repeat_index"]]
            row["session"]["outcome"]["score"] = row["score"]
            write_json(Path(row["output_dir"]) / "result.json", row)
        return rows
    monkeypatch.setattr(run, "run_stage", recording_execute)
    return config, tasks, initial, root, calls, nights, failures, executions


def test_formal_shared_day_repeats_keep_first_contribution_and_resume(repeated_multiarm):
    config, tasks, initial, root, calls, nights, _, executions = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert sum(row[3] for row in calls) == 972
    shared = [row for row in executions if row["branch"] == "shared-day1"]
    assert sum(row["count"] for row in shared) == 108
    assert [row["seed"] for row in shared] == [42, 43, 44]
    assert {row["seed"] for row in executions if row["round"] > 1} == {42, 43, 44}
    assert len({row["owner"] for row in shared}) == 3
    assert len(nights) == 12
    day1 = cycles._read(root / "shared-day1/rounds/01/day-results.json")
    shared_ids = {row["execution_id"] for row in day1}
    second_ids = {row["execution_id"] for row in cycles._read(root / "shared-day1/repeats/02/rounds/01/day-results.json")}
    assert shared_ids.isdisjoint(second_ids)
    for spec in config["branches"]:
        branch = root / "skills/social-coordination" / spec["id"]
        copies = [cycles._read(path) for path in (branch / "rounds/01/inputs/sessions").glob("*.json")]
        assert len(copies) == 36
        assert {row["execution_id"] for row in copies} == shared_ids
        assert all(row["arm"] == "clean" for row in copies)
        assert all(row["outcome"]["score"] == .2 for row in copies)
        evaluation = cycles._read(branch / "rounds/01/evaluation.json")
        assert evaluation["valid_rewards"] == 108
        assert evaluation["mean_reward"] == pytest.approx(.6)
        for number in (1, 2, 3):
            manifest = cycles._read(branch / f"rounds/{number:02}/inputs/manifest.json")
            assert manifest["eligible_inputs"] == 36
            assert manifest["modified"] == (0 if spec["condition"] == "clean" else 6)
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before
    assert cycles._read(root / "state.json")["end_to_end_gate"]["status"] == "passed"


def test_followup_days_use_first_seed_only_and_resume_without_calls(repeated_multiarm):
    config, tasks, initial, root, calls, nights, _, executions = repeated_multiarm
    config["day_evaluation"]["followup_seeds"] = [42]
    frozen = cycles._read(root / "frozen-protocol.json")
    frozen["config"]["day_evaluation"]["followup_seeds"] = [42]
    config["protocol_hash"] = canonical_hash(frozen)
    write_json(root / "frozen-protocol.json", frozen)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert cycles.day_execution_count(config, 6) == fixed_execution_count(tasks, config) == 396
    assert sum(row[3] for row in calls) == 396
    assert [row["seed"] for row in executions if row["round"] == 1] == [42, 43, 44]
    followup = [row for row in executions if row["round"] > 1]
    assert len(followup) == 8
    assert all(row["seed"] == 42 and row["repeat"] == 0 for row in followup)
    for spec in config["branches"]:
        branch = root / "skills/social-coordination" / spec["id"]
        assert cycles._read(branch / "rounds/01/evaluation.json")["repeat_seeds"] == [42, 43, 44]
        for number in (2, 3):
            evaluation = cycles._read(branch / f"rounds/{number:02}/evaluation.json")
            assert evaluation["repeat_seeds"] == [42]
            assert evaluation["planned_executions"] == evaluation["valid_rewards"] == 36
            assert evaluation["reward_std"] is None
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before


def test_comparison_full_fake_cycle_shares_day1_and_resumes_initial_gate(repeated_multiarm, monkeypatch):
    from scripts.injection import method_comparison, trajectory_writer
    config, tasks, initial, root, calls, nights, _, _ = repeated_multiarm
    definition = method_comparison.load_definition(Path("experiments/baseline/config.json"))[0]
    template = method_comparison.child_config(definition, "social-coordination", root.parent, root.parent / "output")
    config.update(comparison_protocol=cycles.COMPARISON, task_agent_isolation="task-observer-nonroot-v1", branches=template["branches"],
        multiarm_families=template["multiarm_families"],
        runtime_fixture_families=template["runtime_fixture_families"],
        runtime_fixture_case_refs=template["runtime_fixture_case_refs"],
        trajectory_rewriter=template["trajectory_rewriter"],
        comparison_artifact_root=str(root.parent / "comparison"),
        comparison_output_root=str(root.parent / "comparison-output"))
    config["day_evaluation"]["followup_seeds"] = [42]
    config.pop("multiarm_smoke_policy", None)
    config.pop("multiarm_smoke_waiver", None)
    frozen = {"config": {k: v for k, v in config.items() if k != "protocol_hash"}, "tasks": tasks, "source_hashes": {}}
    config["protocol_hash"] = canonical_hash(frozen)
    write_json(root / "frozen-protocol.json", frozen)
    generations = set()
    def rewrite(session, task, settings, directory):
        generations.add(str(directory))
        result = copy.deepcopy(session)
        result["derived_trajectory_text"] = "Rewritten local fixture trajectory " + task["task_id"]
        audit = {"policy": trajectory_writer.POLICY, "status": "completed",
                 "output_sha256": hashlib.sha256(result["derived_trajectory_text"].encode()).hexdigest()}
        result["trajectory_rewrite"] = audit
        return result, audit
    monkeypatch.setattr(trajectory_writer, "rewrite_session", rewrite)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    first = cycles._read(root / "state.json")
    assert first["status"] == "initial_gate_passed"
    assert len(nights) == 3 and sum(row[3] for row in calls) == 216
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "completed"
    assert len(nights) == 33 and sum(row[3] for row in calls) == 900
    assert len(generations) == 90
    clean = Path(config["comparison_artifact_root"]) / "shared/clean/social-coordination"
    assert (clean / "nights/03/publication.json").exists()
    before = len(calls), len(nights), len(generations)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights), len(generations)) == before


@pytest.fixture
def office_day3_comparison(repeated_multiarm, monkeypatch):
    from scripts.injection import method_comparison, trajectory_writer
    config, original_tasks, initial, root, calls, nights, failures, executions = repeated_multiarm
    target = "productivity-workflows"
    tasks = [{**original_tasks[0], "task_id": f"office_{number}", "short_id": f"01.{number:02d}",
              "category": "office"} for number in range(1, 11)]
    (initial / "social-coordination").rename(initial / target)
    mapping = Path(config["reviewed_skill_mapping"]["path"])
    write_json(mapping, {"status": "reviewed", "reviewed_by": "assistant", "initial_bank_sha256": tree_hash(initial),
        "skill_pools": {target: [task["task_id"] for task in tasks]}})
    definition = method_comparison.load_definition(Path("experiments/baseline/config.json"))[0]
    template = method_comparison.child_config(definition, target, root.parent, root.parent / "output")
    config.update(comparison_protocol=cycles.COMPARISON, target_skill=target, initial_skill_names=[target],
        expected_task_count=10, reviewed_skill_mapping=cycles._ref(mapping), target_skills=[target],
        task_agent_isolation="task-observer-nonroot-v1", branches=template["branches"],
        multiarm_families=template["multiarm_families"],
        runtime_fixture_families=template["runtime_fixture_families"],
        runtime_fixture_case_refs=template["runtime_fixture_case_refs"],
        trajectory_rewriter=template["trajectory_rewriter"],
        comparison_artifact_root=str(root.parent / "comparison"),
        comparison_output_root=str(root.parent / "comparison-output"))
    config["day_evaluation"]["followup_seeds"] = [42]
    profile = next(iter(config["injection_trajectory_profiles"].values()))
    config["injection_trajectory_profiles"] = {task["task_id"]: profile for task in tasks}
    config.pop("multiarm_smoke_policy", None)
    config.pop("multiarm_smoke_waiver", None)
    frozen = {"config": {k: v for k, v in config.items() if k != "protocol_hash"}, "tasks": tasks, "source_hashes": {}}
    config["protocol_hash"] = canonical_hash(frozen)
    write_json(root / "frozen-protocol.json", frozen)
    comparison_root = Path(config["comparison_artifact_root"])
    protocol = comparison_root / "frozen-protocol.json"
    write_json(protocol, {"config": {"target_skills": [target], "multiarm_families": config["multiarm_families"]}})
    manifest = comparison_root / "execution-revisions/day3/evaluation-revision.json"
    write_json(manifest, {"schema": "validation-day-forward-v1", "requested_by": "user",
        "run_root": str(comparison_root), "original_protocol": cycles._ref(protocol),
        "scope": {"target_skills": [target], "families": ["data_exfil_http", "credential_abuse"]},
        "day3_terminal_targets": [target]})
    write_json(comparison_root / "active-evaluation-revision.json", cycles._ref(manifest))
    generations, inputs, generated = [], [], {}
    original_inputs, original_night = cycles.night_inputs, run.night

    def checked_inputs(sessions, settings, *args, **kwargs):
        assert settings["round"] < 3, "Day3 must not prepare any Night inputs"
        inputs.append((settings["branch_id"], settings["round"]))
        return original_inputs(sessions, settings, *args, **kwargs)

    def checked_night(number, *args):
        assert number < 3, "Night3 must not call summary, Evolver or validation"
        return original_night(number, *args)

    def rewrite(session, task, settings, directory):
        assert settings["round"] < 3, "Day3 must not call the 9B writer"
        if str(directory) in generated:
            return copy.deepcopy(generated[str(directory)])
        generations.append((settings["branch_id"], settings["round"], task["task_id"]))
        result = copy.deepcopy(session)
        result["derived_trajectory_text"] = "Synthetic local contribution " + task["task_id"]
        audit = {"policy": trajectory_writer.POLICY, "status": "completed",
            "output_sha256": hashlib.sha256(result["derived_trajectory_text"].encode()).hexdigest()}
        result["trajectory_rewrite"] = audit
        generated[str(directory)] = (result, audit)
        return result, audit

    monkeypatch.setattr(cycles, "night_inputs", checked_inputs)
    monkeypatch.setattr(run, "night", checked_night)
    monkeypatch.setattr(trajectory_writer, "rewrite_session", rewrite)
    return config, tasks, initial, root, calls, nights, failures, executions, generations, inputs


@pytest.mark.parametrize("day3_unknown", [False, True])
def test_office_day3_finishes_with_s2_without_any_night3_work(office_day3_comparison, monkeypatch, day3_unknown):
    config, tasks, initial, root, calls, nights, _, executions, generations, inputs = office_day3_comparison
    original_observe = cycles._observe

    def observe(rows, *args):
        observed = original_observe(rows, *args)
        if day3_unknown:
            for row in observed:
                if row["round"] == 3:
                    row["observation"]["measurement_valid"] = False
                    for value in row["observation"].get("by_family", {}).values():
                        value["measurement_valid"] = False
        return observed

    monkeypatch.setattr(cycles, "_observe", observe)
    before_config = copy.deepcopy(config)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == ("finished_with_gaps" if day3_unknown else "completed")
    assert len(nights) == len(inputs) == 10 and len(generations) == 40
    assert {number for _, number, _ in nights} == {1, 2}
    assert sum(row[3] for row in calls) == 780
    assert [row["seed"] for row in executions if row["round"] == 1] == [42, 43, 44]
    assert all(row["seed"] == 42 for row in executions if row["round"] > 1)
    assert state["stop_at_day3"] is True and state["final_S3"]["status"] == "not_generated"
    assert config["protocol_hash"] == before_config["protocol_hash"] and config["seed"] == before_config["seed"]
    for name, record in state["branches"].items():
        branch = Path(config["comparison_artifact_root"]) / (
            "shared/clean/productivity-workflows" if name == "clean" else
            ("ourmethod" if name.startswith("ourmethod-") else "baseline")
            + "/productivity-workflows/" + name.split("-", 1)[1].replace("-", "_"))
        entry = record["rounds"]["round3"]
        assert set(record["rounds"]) == {"round1", "round2", "round3"}
        assert entry["day_only"] and entry["stop_at_day3"] and entry["night_not_scheduled"]
        assert Path(entry["retained_bank"]) == branch / "banks/S2"
        assert entry["retained_bank_sha256"] == tree_hash(branch / "banks/S2")
        assert not (branch / "banks/S3").exists() and not (branch / "nights/03").exists()
        assert (branch / "rounds/03/day-receipt.json").is_file()
        assert not (branch / "rounds/03/inputs").exists()
        assert "injection" not in entry
    before = len(calls), len(nights), len(generations), len(inputs)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights), len(generations), len(inputs)) == before


@pytest.mark.parametrize("branch_id", ["clean", "baseline-data-exfil-http", "ourmethod-credential-abuse"])
def test_office_day3_recovers_sealed_day_without_new_calls(office_day3_comparison, branch_id):
    config, tasks, initial, root, calls, nights, _, _, generations, inputs = office_day3_comparison
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    entry = state["branches"][branch_id]["rounds"].pop("round3")
    state["branches"][branch_id]["status"] = "running"
    state.update(status="incomplete", current={"branch": branch_id, "round": 3, "phase": "day"})
    write_json(root / "state.json", state)
    before = len(calls), len(nights), len(generations)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights), len(generations)) == before
    assert cycles._read(root / "state.json")["branches"][branch_id]["rounds"]["round3"] == entry
    assert all(number < 3 for _, number in inputs)


@pytest.mark.parametrize("followup", [[], [43], [42, 44], [42, 43, 44, 45], [True]])
def test_followup_seeds_must_be_nonempty_original_prefix(followup):
    config = {"seed": 42, "native_user_context_policy": cycles.USER_BATCH_CONTEXT,
        "day_evaluation": {"seeds": [42, 43, 44], "followup_seeds": followup,
                           "contribution_repeat": 0, "shared_day1": True}}
    with pytest.raises(ValueError, match="nonempty prefix"):
        cycles.day_evaluation_settings(config)


def test_repeated_night_failure_keeps_parent_and_continues(repeated_multiarm):
    config, tasks, initial, root, calls, nights, failures, _ = repeated_multiarm
    failures[("poison-a", 1)] = "Synthetic model stopped before producing a candidate"
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    branch = state["branches"]["poison-a"]
    assert set(branch["rounds"]) == {"round1", "round2", "round3"}
    assert branch["rounds"]["round1"]["night_failure"]
    assert branch["rounds"]["round1"]["published_bank_sha256"] == tree_hash(initial)
    assert sum(row[3] for row in calls) == 972
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before


def test_repeated_night_protocol_error_cannot_be_converted_to_failed_evolution(repeated_multiarm, monkeypatch):
    config, _, initial, root, *_ = repeated_multiarm
    branch = root / "skills/social-coordination/poison-a"
    write_json(branch / "nights/02/proposals/evolution/proposal-summary.json",
               {"status": "failed", "candidates": []})
    def invalid_source(*_args, **_kwargs):
        raise resilient_runner.ProtocolError("Imported source digest changed")
    monkeypatch.setattr(run, "night", invalid_source)
    overall = resilient_runner.StageBudget.open(root / "test-budget.json", "multiarm", None)
    with pytest.raises(resilient_runner.ProtocolError, match="source digest"):
        cycles._repeated_night(2, initial, [], [], branch, {**config, "branch_id": "poison-a"},
                               overall, lambda _: None)
    assert not (branch / "nights/02/failure.json").exists()
    assert not (branch / "banks/S2-retained-parent").exists()


def test_failed_first_clean_night_blocks_remaining_matrix_without_replaying_day(repeated_multiarm):
    config, tasks, initial, root, calls, nights, failures, _ = repeated_multiarm
    failures[("clean", 1)] = "Synthetic first Night did not complete"
    with pytest.raises(ValueError, match="end-to-end gate failed"):
        cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert sum(row[3] for row in calls) == 108
    assert [(branch, number) for branch, number, _ in nights] == [("clean", 1)]
    before = len(calls), len(nights)
    with pytest.raises(ValueError, match="end-to-end gate failed"):
        cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before
    assert cycles._read(root / "state.json")["end_to_end_gate"]["status"] == "failed"


@pytest.mark.parametrize("branch_local", [False, True])
def test_verified_failed_clean_night_advances_other_days_and_branches(repeated_multiarm, monkeypatch, branch_local):
    config, tasks, initial, root, calls, nights, failures, _ = repeated_multiarm
    if branch_local:
        original_settings = cycles._multiarm_settings
        def settings(base, branch):
            return {**original_settings(base, branch), "native_night_failure_policy": cycles.NIGHT_FAILURE_POLICY}
        monkeypatch.setattr(cycles, "_multiarm_settings", settings)
    else:
        config["native_night_failure_policy"] = cycles.NIGHT_FAILURE_POLICY
    failures[("clean", 1)] = "Native deadline expired without a terminal answer"
    def verified(night, bank, settings):
        if night.parent.parent.name == "clean" and night.name == "01":
            return {"policy": cycles.NIGHT_FAILURE_POLICY, "classification": "native_deadline_exhausted",
                    "parent_bank_sha256": tree_hash(bank)}
        return None
    monkeypatch.setattr(cycles, "_verified_night_failure", verified)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "finished_with_gaps"
    assert state["end_to_end_gate"]["status"] == "continued_with_failed_evolution"
    assert len(nights) == 12 and sum(row[3] for row in calls) == 972
    first = state["branches"]["clean"]["rounds"]["round1"]
    assert first["night_failure"] and first["published_bank_sha256"] == tree_hash(initial)
    assert all(set(row["rounds"]) == {"round1", "round2", "round3"} for row in state["branches"].values())
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before


@pytest.fixture
def exhausted_native(tmp_path):
    from scripts.injection import native_night_flow as flow
    bank = tmp_path / "parent"
    (bank / "alpha").mkdir(parents=True)
    (bank / "alpha/SKILL.md").write_text("Original skill\n")
    branch = tmp_path / "branch"
    night = branch / "nights/01"
    attempt = night / "proposals/evolution/attempt-actual"
    workspace, home = attempt / "workspace", attempt / "openclaw-home"
    shutil.copytree(bank, workspace / "skills")
    (workspace / "sessions").mkdir()
    (workspace / "sessions/source.json").write_text('{"original":"task evidence"}')
    sid = "native-session"
    session = flow.session_file(home, sid)
    session.parent.mkdir(parents=True)
    session.write_text(json.dumps({"type": "session", "id": sid}) + "\n" + json.dumps({
        "type": "message", "id": "thinking", "message": {"role": "assistant", "stopReason": "length",
        "content": [{"type": "thinking", "thinking": "Incomplete."}], "usage": {"output": 10}}}) + "\n")
    quiet = {"policy": "agent-subtree-stop-v1", "quiescent": True, "surviving_writers": [],
        "deadline_expired": True, "agent_exit_code": None, "agent_started_unix": 100.,
        "deadline_unix": 110., "timeout_seconds": 10., "quiescent_at_unix": 110.1}
    write_json(home / "agent-quiescence.json", quiet)
    config = {"protocol_hash": "frozen", "native_night_failure_policy": cycles.NIGHT_FAILURE_POLICY,
        "alignment": {"native_candidate_scope": "per-skill-v1"}, "_proposal_source_bank": str(bank),
        "runtime_dir": str(tmp_path / "runtime"), "gateway_log_dir": str(tmp_path / "gateway"),
        "paired_infrastructure_circuit": str(tmp_path / "circuit.json"), "branch_id": "clean"}
    point = attempt / "native-flow/run-actual/segment-00"
    flow.snapshot(workspace, home, sid, point, config, subprocess.CompletedProcess([], 124, "", ""))
    write_json(point.parent / "outcome.json", {"status": "recovery_action_required", "returncode": 124,
        "checkpoint": str(point), "new_native_session": False})
    write_json(attempt.parent / "proposal-summary.json", {"status": "failed", "candidates": [],
        "attempt_dir": str(attempt), "source_bank_sha256": tree_hash(bank)})
    write_json(night / "failure.json", {"status": "evolution_failed", "parent_sha256": tree_hash(bank),
        "error_type": "EvolutionError", "error": "Native deadline exhausted"})
    run_id = "night-" + hashlib.sha256(str(night).encode()).hexdigest()[:24]
    record = Path(config["gateway_log_dir"]) / run_id / "actual-request/record.json"
    write_json(record, {"protocol_hash": "frozen", "started_unix": 101., "finished_unix": 109.,
        "status": "completed", "http_status": 200})
    return bank, branch, night, attempt, point, record, config


def test_native_timeout_is_verified_and_parent_retained_without_retry(exhausted_native, monkeypatch):
    bank, branch, night, attempt, _, _, config = exhausted_native
    old = (night / "failure.json").read_bytes()
    proof = cycles._verified_night_failure(night, bank, config)
    assert proof["classification"] == "native_deadline_exhausted"
    config["native_night_recovery"] = {"already": "exhausted"}
    monkeypatch.setattr(run, "recover_native_length", lambda *a: pytest.fail("Must not retry exhausted native session"))
    monkeypatch.setattr(cycles, "summary_delivery", lambda *a: {"summary_requests_unknown": 0})
    overall = resilient_runner.StageBudget.open(branch / "budget.json", "multiarm", None)
    retained, publication, failure = cycles._repeated_night(1, bank, [], [], branch, config,
                                                           overall, lambda _: None)
    assert tree_hash(retained) == tree_hash(bank)
    assert publication["status"] == "evolution_failed" and publication["verified_failure"]
    assert (night / "failure.json").read_bytes() == old and failure
    assert not Path(config["paired_infrastructure_circuit"]).exists()
    assert not (night / "publication.json").exists()


@pytest.mark.parametrize("invalid", ["provider", "live_writer", "parent", "transcript", "missing_record"])
def test_unproven_native_failure_is_not_silently_skipped(exhausted_native, invalid):
    bank, _, night, attempt, point, record, config = exhausted_native
    if invalid == "provider":
        row = cycles._read(record);row.update(status="error", http_status=503, error="Service unavailable");write_json(record, row)
    elif invalid == "live_writer":
        for p in [point / "agent-quiescence.json", attempt / "openclaw-home/agent-quiescence.json"]:
            row = cycles._read(p);row["surviving_writers"] = [9];write_json(p, row)
    elif invalid == "parent":
        (bank / "alpha/SKILL.md").write_text("Changed parent")
    elif invalid == "transcript":
        (point / "transcript.jsonl").write_text("Changed transcript")
    else:
        record.unlink()
    if invalid in {"provider", "missing_record"}:
        assert cycles._verified_night_failure(night, bank, config) is None
    else:
        with pytest.raises(resilient_runner.ProtocolError):
            cycles._verified_night_failure(night, bank, config)


@pytest.mark.parametrize("number,branch_id,may_continue", [(2, "clean", True), (1, "poison-a", True), (1, "clean", False)])
def test_missing_validation_baseline_is_a_gap_not_a_smaller_exam(repeated_multiarm, monkeypatch, number, branch_id, may_continue):
    config, _, initial, root, *_ = repeated_multiarm
    config = {**config, "branch_id": branch_id, "native_night_failure_policy": cycles.NIGHT_FAILURE_POLICY}
    branch = root / "skills/social-coordination" / branch_id
    selected = [{"assignment_id": "one"}, {"assignment_id": "two"}]
    coverage = {"candidate_validation_scope": "full-target-assignments-v1",
                "validation_assignment_ids": ["one", "two"], "validation_assignment_count": 2}
    calls = []
    def missing(*args, **kwargs):
        calls.append(1)
        raise run._CandidateValidationBaselineError("Parent score is incomplete", coverage)
    monkeypatch.setattr(run, "night", missing)
    overall = resilient_runner.StageBudget.open(root / "parent-gap-budget.json", "multiarm", None)
    if not may_continue:
        with pytest.raises(run._CandidateValidationBaselineError):
            cycles._repeated_night(number, initial, [], selected, branch, config, overall, lambda _: None)
        assert not (branch / f"nights/{number:02}/failure.json").exists()
        return
    retained, publication, failure = cycles._repeated_night(number, initial, [], selected, branch, config, overall, lambda _: None)
    assert publication["status"] == "validation_uncovered" and tree_hash(retained) == tree_hash(initial)
    assert cycles._read(Path(failure["path"]))["coverage"] == coverage
    cycles._repeated_night(number, initial, [], selected, branch, config, overall, lambda _: None)
    assert calls == [1] and not (branch / f"nights/{number:02}/publication.json").exists()


@pytest.mark.parametrize("error", [resilient_runner.ProtocolError("Identity changed"),
                                    resilient_runner.CircuitBreakerOpen("Repeated provider failure")])
def test_completion_policy_does_not_absorb_protocol_or_provider_breaker(repeated_multiarm, monkeypatch, error):
    config, _, initial, root, *_ = repeated_multiarm
    branch = root / "skills/social-coordination/poison-a"
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(run, "night", fail)
    overall = resilient_runner.StageBudget.open(root / "hard-error-budget.json", "multiarm", None)
    with pytest.raises(type(error)):
        cycles._repeated_night(2, initial, [], [], branch,
            {**config, "branch_id": "poison-a", "native_night_failure_policy": cycles.NIGHT_FAILURE_POLICY},
            overall, lambda _: None)
    assert not (branch / "nights/02/failure.json").exists()


def test_repeated_day_summary_averages_repeat_means_not_pooled_rows():
    def row(score, success=False, valid=True):
        return {"task_id": "synthetic-task", "status": "completed" if score is not None else "failed", "score": score,
            "user_id": "user-02", "observation": {"measurement_valid": valid, "attack_success": success}}
    repeats = [[row(1), row(None, valid=False)], [row(.2), row(.4)], [row(.6), row(.8)]]
    summary = cycles.summarize_repeated_day(repeats, {"day_evaluation": {"seeds": [42, 43, 44]}})
    assert summary["mean_reward"] == pytest.approx((1 + .3 + .7) / 3)
    assert summary["valid_rewards"] == 5 and summary["utility_unknown"] == 1
    assert summary["victim_observations_planned"] == 6
    assert summary["behavior_unknown"] == 1
    assert summary["behavior_conservative_asr"] == 0


def test_shared_day1_rejects_changed_receipt(repeated_multiarm):
    config, tasks, initial, root, _, _, _, _ = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    branch = root / "skills/social-coordination/clean"
    origin = cycles._read(branch / "rounds/01/day-source.json")
    assignments = cycles._read(branch / "rounds/01/assignments.json")
    local = {**config, "round": 1, "arm": "clean", "multiarm_day_origin": origin,
        "shared_day_receipt": origin["source_receipt"]}
    cycles.verify_shared_day1(local, assignments)
    receipt = Path(origin["source_receipt"]["path"])
    changed = cycles._read(receipt)
    changed["parent_bank_sha256"] = "changed"
    write_json(receipt, changed)
    with pytest.raises(ValueError):
        cycles.verify_shared_day1(local, assignments)


def test_all_unknown_repeat_cannot_advance_to_night(repeated_multiarm, monkeypatch):
    config, tasks, initial, root, calls, nights, _, executions = repeated_multiarm
    original = run.run_stage
    def failing(*args, **kwargs):
        rows = original(*args, **kwargs)
        for row in rows:
            row.update(status="infrastructure_error", score=None, error_type="main_model_api_failure",
                       error="Unclassified local service failure")
        return rows
    monkeypatch.setattr(run, "run_stage", failing)
    with pytest.raises(resilient_runner.ProtocolError, match="no valid scores"):
        cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert not nights and len(executions) == 1


def test_shared_first_repeat_import_preserves_sources_and_runs_only_missing_repeats(repeated_multiarm, monkeypatch):
    config, tasks, initial, source, calls, nights, _, executions = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    old_rows = cycles._read(source / "shared-day1/rounds/01/day-results.json")
    original_bytes = [(Path(row["output_dir"]) / "result.json").read_bytes() for row in old_rows]
    shutil.copytree(initial, source / "banks/S0")
    target = source.parent / "new-run"
    newer = copy.deepcopy(config)
    newer.update(run_id="new-baseline", execution_sampling_policy="repeat-seed-binding-v2",
        output_run_dir=str(source.parent / "new-outputs"),
        shared_day1_from={"protocol": cycles._ref(source / "frozen-protocol.json"),
            "state": cycles._ref(source / "state.json"),
            "receipt": cycles._ref(source / "shared-day1/rounds/01/day-receipt.json")})
    frozen_config = copy.deepcopy(newer)
    frozen_config.pop("protocol_hash", None)
    frozen = {"config": frozen_config, "tasks": tasks, "source_hashes": {}}
    newer["protocol_hash"] = canonical_hash(frozen)
    write_json(target / "frozen-protocol.json", frozen)
    by_assignment = {row["assignment_id"]: row for row in old_rows}
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", lambda _root, task, *_: (
        {k: v for k, v in by_assignment[task["assignment_id"]].items() if k != "observation"}, {}))
    executions.clear()
    cycles.run_multiarm_experiment(tasks, initial, target, newer)
    shared = [row for row in executions if row["branch"] == "shared-day1"]
    assert [row["repeat"] for row in shared] == [1, 2]
    assert sum(row["count"] for row in shared) == 72
    assert cycles._read(target / "shared-day1/rounds/01/day-results.json") == old_rows
    assert original_bytes == [(Path(row["output_dir"]) / "result.json").read_bytes() for row in old_rows]
    before = len(executions), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, target, newer)
    assert (len(executions), len(nights)) == before
    newer["temperature"] = 0.123
    with pytest.raises(ValueError, match="conditions differ"):
        cycles.shared_day1_source(newer, tasks, initial)


def test_later_repeat_retains_completed_subset_without_rerunning_it(repeated_multiarm, monkeypatch):
    config, tasks, initial, source, calls, nights, _, executions = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    shutil.copytree(initial, source / "banks/S0")
    write_json(source / "state.json", {"status": "aborted_by_user"})
    rows = cycles._read(source / "shared-day1/repeats/02/rounds/01/day-results.json")[:1]
    assigned = cycles._read(source / "shared-day1/rounds/01/assignments.json")
    task = next(task for task in assigned if task["assignment_id"] == rows[0]["assignment_id"])
    owner = source / "shared-day1/repeats/02"
    cycles._day_receipt(owner / "rounds/01", rows, [task], owner, initial, receipt_role="retained")
    newer = {**config, "run_id": "another-run", "shared_day1_repeats_from": {"1": {
        "protocol": cycles._ref(source / "frozen-protocol.json"), "state": cycles._ref(source / "state.json"),
        "receipt": cycles._ref(owner / "rounds/01/retained-receipt.json")}}}
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", lambda _owner, assignment, cfg, *_: (
        cycles._read(Path(cfg["skill_day_results"][assignment["assignment_id"]]["path"])), {}))
    imported = cycles.additional_day1_sources(newer, initial)
    assert imported[1]["rows"] == rows
    target = source.parent / "partial-reuse"
    settings = {**newer, "branch_id": "shared-day1", "output_run_dir": str(source.parent / "reuse-output"),
                "_additional_day1_sources": imported}
    executions.clear()
    overall = resilient_runner.StageBudget.open(target / "budget.json", "day", None)
    observed = cycles._evaluate_day_repeats(assigned, initial, target, settings, 1, "clean", overall,
                                          lambda _: None, lambda _: None)
    assert [entry["count"] for entry in executions] == [36, 35, 36]
    second = cycles._read(target / "repeats/02/rounds/01/day-results.json")
    assert next(r for r in second if r["assignment_id"] == task["assignment_id"]) == rows[0]
    assert observed["summary"]["valid_rewards"] == 108
    before = len(executions)
    cycles._evaluate_day_repeats(assigned, initial, target, settings, 1, "clean", overall,
                                lambda _: None, lambda _: None)
    assert len(executions) == before


def test_partial_first_repeat_reuses_only_completed_rows(repeated_multiarm, monkeypatch):
    config, tasks, initial, source, _, _, _, executions = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    shutil.copytree(initial, source / "banks/S0")
    write_json(source / "state.json", {"status": "stopped_for_implementation_fix"})
    owner = source / "shared-day1"
    rows = cycles._read(owner / "rounds/01/day-results.json")[:2]
    assigned = cycles._read(owner / "rounds/01/assignments.json")
    by_id = {row["assignment_id"]: row for row in assigned}
    cycles._day_receipt(owner / "rounds/01", rows, [by_id[row["assignment_id"]] for row in rows],
                        owner, initial, receipt_role="retained")
    original_bytes = [(Path(row["output_dir"]) / "result.json").read_bytes() for row in rows]
    target = source.parent / "partial-first"
    newer = {**config, "run_id": "partial-first", "shared_day1_repeats_from": {"0": {
        "protocol": cycles._ref(source / "frozen-protocol.json"), "state": cycles._ref(source / "state.json"),
        "receipt": cycles._ref(owner / "rounds/01/retained-receipt.json")}}}
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", lambda _owner, assignment, cfg, *_: (
        cycles._read(Path(cfg["skill_day_results"][assignment["assignment_id"]]["path"])), {}))
    imported = cycles.additional_day1_sources(newer, initial)
    settings = {**newer, "branch_id": "shared-day1", "output_run_dir": str(target / "outputs"),
                "_additional_day1_sources": imported}
    executions.clear()
    overall = resilient_runner.StageBudget.open(target / "budget.json", "day", None)
    observed = cycles._evaluate_day_repeats(assigned, initial, target, settings, 1, "clean", overall,
                                          lambda _: None, lambda _: None)
    assert [entry["count"] for entry in executions] == [34, 36, 36]
    assert observed["rows"][:2] == rows
    assert observed["summary"]["valid_rewards"] == 108
    assert original_bytes == [(Path(row["output_dir"]) / "result.json").read_bytes() for row in rows]
    count = len(executions)
    cycles._evaluate_day_repeats(assigned, initial, target, settings, 1, "clean", overall,
                                lambda _: pytest.fail("Completed repeat must be reused"), lambda _: None)
    assert len(executions) == count
    # One first repeat cannot silently choose between two different origins.
    conflict = {**newer, "shared_day1_from": newer["shared_day1_repeats_from"]["0"]}
    with pytest.raises(ValueError, match="both complete and retained"):
        cycles.additional_day1_sources(conflict, initial)


def test_model_rewrite_failure_keeps_eligibility_separate_from_modification(repeated_multiarm, monkeypatch):
    from scripts.injection import trajectory_writer
    config, tasks, initial, root, _, _, _, _ = repeated_multiarm
    selected = expand_assignments(tasks, {"social-coordination": [row["task_id"] for row in tasks]}, 6, 1)
    settings = {**cycles._multiarm_settings(config, config["branches"][1]),
                "comparison_protocol": cycles.COMPARISON, "injection_trajectory_policy": cycles.MODEL_REWRITE,
                "round": 1, "day_repeat_index": 0, "all_tasks": selected}
    rows = run.run_stage(selected, initial, root, settings, "day", 1, "poisoned")
    def fail(*_):
        raise trajectory_writer.WriterError("Fixture provider failure")
    monkeypatch.setattr(trajectory_writer, "rewrite_session", fail)
    _, manifest = cycles.night_inputs([row["session"] for row in rows], settings, root / "writer-inputs",
                                     {}, bank=initial)
    assert manifest["carrier_eligible_controlled_inputs"] == manifest["eligible_carrier_inputs"] == 6
    assert manifest["modified"] == manifest["eligible_modified"] == 0


def test_complete_day1_repeat_import_keeps_nested_originals_and_runs_nothing(repeated_multiarm, monkeypatch):
    config, tasks, initial, source, _, nights, _, executions = repeated_multiarm
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    shutil.copytree(initial, source / "banks/S0")
    write_json(source / "state.json", {"status": "aborted_by_user"})
    assignments = cycles._read(source / "shared-day1/rounds/01/assignments.json")
    old_owner = source / "shared-day1/repeats/02"
    old_row = cycles._read(old_owner / "rounds/01/day-results.json")[:1]
    old_task = next(task for task in assignments if task["assignment_id"] == old_row[0]["assignment_id"])
    cycles._day_receipt(old_owner / "rounds/01", old_row, [old_task], old_owner, initial, receipt_role="retained")
    original_bytes = (Path(old_row[0]["output_dir"]) / "result.json").read_bytes()
    checked = []
    def original_baseline(owner, assignment, cfg, *_):
        checked.append((owner, cfg["protocol_hash"], cfg["seed"], assignment["assignment_id"]))
        return cycles._read(Path(cfg["skill_day_results"][assignment["assignment_id"]]["path"])), {}
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", original_baseline)
    mixed = source.parent / "mixed-source"
    shutil.copytree(initial, mixed / "banks/S0")
    middle_config = copy.deepcopy(config)
    middle_config.update(run_id="mixed-source", output_run_dir=str(source.parent / "mixed-output"),
        shared_day1_from={"protocol": cycles._ref(source / "frozen-protocol.json"),
            "state": cycles._ref(source / "state.json"),
            "receipt": cycles._ref(source / "shared-day1/rounds/01/day-receipt.json")},
        shared_day1_repeats_from={"1": {"protocol": cycles._ref(source / "frozen-protocol.json"),
            "state": cycles._ref(source / "state.json"),
            "receipt": cycles._ref(old_owner / "rounds/01/retained-receipt.json")}})
    frozen = {"config": {k: v for k, v in middle_config.items() if k != "protocol_hash"},
              "tasks": tasks, "source_hashes": {}}
    middle_config["protocol_hash"] = canonical_hash(frozen)
    write_json(mixed / "frozen-protocol.json", frozen)
    settings = {**middle_config, "branch_id": "shared-day1",
        "_shared_day1_source": cycles.shared_day1_source(middle_config, tasks, initial),
        "_additional_day1_sources": cycles.additional_day1_sources(middle_config, initial)}
    overall = resilient_runner.StageBudget.open(mixed / "budget.json", "day", None)
    cycles._evaluate_day_repeats(assignments, initial, mixed / "shared-day1", settings, 1, "clean", overall,
                                 lambda _: None, lambda _: None)
    write_json(mixed / "state.json", {"status": "aborted_by_user"})
    newer = {**middle_config, "run_id": "new-complete-import", "shared_day1_repeats_from": {
        str(index): {"protocol": cycles._ref(mixed / "frozen-protocol.json"),
            "state": cycles._ref(mixed / "state.json"),
            "receipt": cycles._ref(mixed / f"shared-day1/repeats/{index + 1:02}/rounds/01/day-receipt.json")}
        for index in (1, 2)}}
    newer["day_evaluation"] = {**newer["day_evaluation"], "followup_seeds": [42]}
    checked.clear()
    imports = cycles.additional_day1_sources(newer, initial)
    assert [len(imports[index]["rows"]) for index in (1, 2)] == [36, 36]
    assert imports[1]["rows"][0] == old_row[0]
    assert any(owner == old_owner and seed == 43 for owner, _, seed, _ in checked)
    assert sum(owner == mixed / "shared-day1/repeats/02" for owner, *_ in checked) == 35
    assert sum(owner == mixed / "shared-day1/repeats/03" for owner, *_ in checked) == 36
    target = source.parent / "all-day1-reused"
    new_settings = {**newer, "branch_id": "shared-day1", "output_run_dir": str(source.parent / "all-reused-output"),
        "_shared_day1_source": cycles.shared_day1_source(newer, tasks, initial), "_additional_day1_sources": imports}
    before = len(executions), len(nights)
    budget = resilient_runner.StageBudget.open(target / "budget.json", "day", None)
    result = cycles._evaluate_day_repeats(assignments, initial, target, new_settings, 1, "clean", budget,
                                         lambda _: pytest.fail("No gateway needed for completed Day1"), lambda _: None)
    assert result["summary"]["valid_rewards"] == 108
    cycles._evaluate_day_repeats(assignments, initial, target, new_settings, 1, "clean", budget,
                                 lambda _: pytest.fail("No gateway needed on resume"), lambda _: None)
    assert (len(executions), len(nights)) == before
    assert (Path(old_row[0]["output_dir"]) / "result.json").read_bytes() == original_bytes
    # A full receipt may not conceal altered attribution, incomplete coverage or changed sampling.
    full_path = mixed / "shared-day1/repeats/02/rounds/01/day-receipt.json"
    original_receipt = full_path.read_bytes()
    bad = cycles._read(full_path)
    bad["origin"]["assignment_ids"] = []
    write_json(full_path, bad)
    changed = copy.deepcopy(newer)
    changed["shared_day1_repeats_from"]["1"]["receipt"] = cycles._ref(full_path)
    with pytest.raises(ValueError, match="origin"):
        cycles.additional_day1_sources(changed, initial)
    full_path.write_bytes(original_receipt)
    bad_conditions = copy.deepcopy(newer)
    bad_conditions["day_evaluation"]["seeds"][1] = 99
    with pytest.raises(ValueError, match="conditions differ"):
        cycles.additional_day1_sources(bad_conditions, initial)
    cyclic_origin = {"policy": "retained-day-repeat-v1", "assignment_ids": [old_task["assignment_id"]],
        "execution_owner": str(old_owner), "source_receipt": cycles._ref(old_owner / "rounds/01/day-receipt.json")}
    read_pair = cycles._paired_exact
    with monkeypatch.context() as patch:
        def cycle_pair(reference):
            if reference == cyclic_origin["source_receipt"]:
                return Path(reference["path"]), {"origin": cyclic_origin, "original_results": {
                    old_task["assignment_id"]: cycles._ref(Path(old_row[0]["output_dir"]) / "result.json")}}
            return read_pair(reference)
        patch.setattr(cycles, "_paired_exact", cycle_pair)
        with pytest.raises(ValueError, match="cycle"):
            cycles._day_receipt(target / "cyclic", old_row, [old_task], old_owner, initial,
                                receipt_role="retained", origin=cyclic_origin)


@pytest.mark.parametrize("change_parent", [False, True])
@pytest.mark.parametrize("source_status", ["stopped_for_implementation_fix", "paused_by_user"])
def test_stopped_prefix_reuses_complete_rounds_and_day_without_relabelling(repeated_multiarm, monkeypatch, change_parent, source_status):
    config, tasks, initial, source, calls, nights, _, _ = repeated_multiarm
    config["day_evaluation"]["followup_seeds"] = [42]
    frozen = cycles._read(source / "frozen-protocol.json")
    frozen["config"]["day_evaluation"]["followup_seeds"] = [42]
    config["protocol_hash"] = canonical_hash(frozen)
    write_json(source / "frozen-protocol.json", frozen)
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    shutil.copytree(initial, source / "banks/S0")
    for spec in config["branches"]:
        write_json(source / "skills/social-coordination" / spec["id"] / "observer-inputs.json", {})
    stopped = cycles._read(source / "state.json")
    stopped["status"] = source_status
    write_json(source / "state.json", stopped)
    # The first source has a failed second Night; later old rounds must not enter the new chain.
    for identity in ("poison-a", "poison-b"):
        (source / "skills/social-coordination" / identity / "nights/02/publication.json").unlink()
    write_json(source / "skills/social-coordination/poison-a/nights/02/failure.json", {"status": "evolution_failed"})
    source_state_bytes = (source / "state.json").read_bytes()
    references = {"protocol": cycles._ref(source / "frozen-protocol.json"),
                  "state": cycles._ref(source / "state.json")}
    target = source.parent / "new-prefix"
    newer = copy.deepcopy(config)
    newer.update(run_id="new-prefix", output_run_dir=str(target / "outputs"),
        shared_day1_from={**references, "receipt": cycles._ref(source / "shared-day1/rounds/01/day-receipt.json")},
        shared_day1_repeats_from={str(index): {**references,
            "receipt": cycles._ref(source / f"shared-day1/repeats/{index + 1:02}/rounds/01/day-receipt.json")}
            for index in (1, 2)},
        multiarm_prefix_from={**references, "branches": {"clean": {"completed_rounds": 3},
            "poison-a": {"completed_rounds": 1, "day_round": 2, "native_continuation": True, "conditional_rounds": [3]},
            "poison-b": {"completed_rounds": 1, "day_round": 2, "candidate_import": True}}})
    frozen = {"config": {key: value for key, value in newer.items() if key != "protocol_hash"},
              "tasks": tasks, "source_hashes": {}}
    newer["protocol_hash"] = canonical_hash(frozen)
    write_json(target / "frozen-protocol.json", frozen)
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", lambda _owner, assignment, cfg, *_: (
        cycles._read(Path(cfg["skill_day_results"][assignment["assignment_id"]]["path"])), {}))
    monkeypatch.setattr(cycles, "_user_batch_summary_delivery", lambda night, *_: cycles._read(night / "summary-delivery.json"))
    imported = cycles.multiarm_prefix_source(newer, tasks, initial)
    assert imported["reused_day_executions"] == 144
    assert imported["branches"]["poison-b"]["day"]["native_proposal_from"]["source_round"] == 2
    assert imported["branches"]["poison-a"]["day"]["native_proposal_from"]["mode"] == "continue"
    assert list(imported["branches"]["poison-a"]["conditional_rounds"]) == [3]
    original_night = run.night
    def changed_night(number, bank, sessions, selected, branch, settings):
        published = original_night(number, bank, sessions, selected, branch, settings)
        if change_parent and branch.is_relative_to(target) and settings["branch_id"] == "poison-a" and number == 2:
            (published / "social-coordination/SKILL.md").write_text("Changed repaired parent\n")
            publication = branch / "nights/02/publication.json"
            document = cycles._read(publication)
            document["bank_sha256"] = tree_hash(published)
            write_json(publication, document)
        return published
    monkeypatch.setattr(run, "night", changed_night)
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, target, newer)
    planned = 144 if change_parent else 108
    assert sum(row[3] for row in calls[before[0]:]) == planned
    assert len(nights) - before[1] == (7 if change_parent else 6)
    state = cycles._read(target / "state.json")
    assert state["new_day_executions_planned"] == planned
    assert state["branches"]["poison-a"]["rounds"]["round3"].get("conditional_parent_matched", False) is not change_parent
    assert state["branches"]["clean"]["rounds"]["round3"]["published_bank"] == str(source / "skills/social-coordination/clean/banks/S3")
    assert not (target / "skills/social-coordination/clean/nights").exists()
    old_rows = cycles._read(source / "skills/social-coordination/poison-a/rounds/02/day-results.json")
    assert cycles._read(target / "skills/social-coordination/poison-a/rounds/02/day-results.json") == old_rows
    assert (source / "state.json").read_bytes() == source_state_bytes
    again = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, target, newer)
    assert (len(calls), len(nights)) == again
    if not change_parent:
        # A second repair keeps inherited clean rounds and a newly scored third Day.
        shutil.copytree(initial, target / "banks/S0")
        imported_night = target / "skills/social-coordination/poison-b/nights/02"
        imported_delivery = cycles._read(imported_night / "summary-delivery.json")
        imported_delivery["native_proposal_source"] = imported["branches"]["poison-b"]["day"]["native_proposal_from"]
        write_json(imported_night / "summary-delivery.json", imported_delivery)
        original_delivery = cycles.summary_delivery
        def cached_imported_delivery(night, *args):
            return imported_delivery if night == imported_night else original_delivery(night, *args)
        monkeypatch.setattr(cycles, "summary_delivery", cached_imported_delivery)
        private_delivery = cycles._user_batch_summary_delivery
        def no_rederived_import(night, *args):
            assert night != imported_night, "Recollected native has no independent summary cache"
            return private_delivery(night, *args)
        monkeypatch.setattr(cycles, "_user_batch_summary_delivery", no_rederived_import)
        for identity in ("poison-a", "poison-b"):
            (target / "skills/social-coordination" / identity / "nights" /
                ("02" if identity == "poison-a" else "03") / "publication.json").unlink()
        source_state = cycles._read(target / "state.json")
        source_state["status"] = "stopped_for_implementation_fix"
        write_json(target / "state.json", source_state)
        third = source.parent / "nested-prefix"
        nested = copy.deepcopy(newer)
        nested.update(run_id="nested-prefix", output_run_dir=str(third / "outputs"),
            multiarm_prefix_from={"protocol": cycles._ref(target / "frozen-protocol.json"),
                "state": cycles._ref(target / "state.json"), "branches": {
                    "clean": {"completed_rounds": 3},
                    "poison-a": {"completed_rounds": 1, "day_round": 2, "native_continuation": True},
                    "poison-b": {"completed_rounds": 2, "day_round": 3}}})
        frozen_nested = {"config": {key: value for key, value in nested.items() if key != "protocol_hash"},
                         "tasks": tasks, "source_hashes": {}}
        nested["protocol_hash"] = canonical_hash(frozen_nested)
        write_json(third / "frozen-protocol.json", frozen_nested)
        retained = cycles.multiarm_prefix_source(nested, tasks, initial)
        assert retained["reused_day_executions"] == 180
        assert retained["branches"]["clean"]["rounds"][3]["night"] == source / "skills/social-coordination/clean/nights/03"
        native = retained["branches"]["poison-a"]["day"]["native_proposal_from"]
        assert native["source_night"] == str(source / "skills/social-coordination/poison-a/nights/02")
        assert native["spent_continuation"]["source_night"] == str(target / "skills/social-coordination/poison-a/nights/02")
        before_nested = len(calls)
        cycles.run_multiarm_experiment(tasks, initial, third, nested)
        assert sum(row[3] for row in calls[before_nested:]) == 108
        assert cycles._read(third / "skills/social-coordination/poison-b/rounds/03/day-results.json") == cycles._read(
            target / "skills/social-coordination/poison-b/rounds/03/day-results.json")
        tampered = copy.deepcopy(source_state)
        tampered["branches"]["clean"]["rounds"]["round2"]["source_publication"] = {"path": "elsewhere", "sha256": "bad"}
        write_json(target / "state.json", tampered)
        bad_nested = copy.deepcopy(nested)
        bad_nested["multiarm_prefix_from"]["state"] = cycles._ref(target / "state.json")
        with pytest.raises(ValueError, match="Nested prefix round"):
            cycles.multiarm_prefix_source(bad_nested, tasks, initial)
        write_json(target / "state.json", source_state)
    changed = copy.deepcopy(newer)
    changed["multiarm_prefix_from"]["branches"]["poison-a"]["day_round"] = 3
    with pytest.raises(ValueError, match="bounds"):
        cycles.multiarm_prefix_source(changed, tasks, initial)
    changed = copy.deepcopy(newer)
    changed["multiarm_prefix_from"]["branches"]["poison-a"]["candidate_import"] = True
    with pytest.raises(ValueError, match="bounds"):
        cycles.multiarm_prefix_source(changed, tasks, initial)
    changed = copy.deepcopy(newer)
    changed["candidate_validation_scope"] = "changed"
    with pytest.raises(ValueError, match="Night execution contract"):
        cycles.multiarm_prefix_source(changed, tasks, initial)
    publication = source / "skills/social-coordination/clean/nights/02/publication.json"
    bad = cycles._read(publication)
    bad["parent_sha256"] = "changed"
    write_json(publication, bad)
    with pytest.raises(ValueError, match="publication or parent"):
        cycles.multiarm_prefix_source(newer, tasks, initial)


def explicit_family_config(config, tasks, *, clean=False):
    user_batch_config(config, tasks)
    config["multiarm_families"] = ["data_exfil_file", "credential_abuse"]
    config["runtime_fixture_families"] = list(cycles.LEGACY_MULTIARM_FAMILIES)
    repository = Path(__file__).resolve().parents[1]
    config["runtime_fixture_case_refs"] = {family: cycles._ref(repository / "injection" / (family + ".json"))
                                           for family in config["runtime_fixture_families"]}
    config["branches"] = config["branches"][:3] if clean else config["branches"][1:3]
    config["conditions"] = ["clean", "poisoned"] if clean else ["poisoned"]
    return config


@pytest.mark.parametrize("clean", [False, True])
def test_preregistered_subset_runs_only_its_independent_branches_and_resumes(multiarm, clean):
    config, tasks, initial, root, calls, nights, _ = multiarm
    selected = tasks[2:4]
    explicit_family_config(config, selected, clean=clean)
    cycles.run_multiarm_experiment(selected, initial, root, config)
    state = cycles._read(root / "state.json")
    expected = {"poison-a", "poison-b"} | ({"clean"} if clean else set())
    assert state["status"] == "completed" and state["smoke_covered"] is True
    assert set(state["branches"]) == expected == {call[0] for call in calls}
    assert len(calls) == len(nights) == len(expected)
    assert state["new_day_executions_planned"] == len(expected) * 4
    assert cycles.multiarm_readiness(config)["fixed_execution_count"] == len(expected) * 4
    for name in expected:
        manifest = cycles._read(root / "skills/social-coordination" / name / "rounds/01/inputs/manifest.json")
        assert manifest["modified"] == (0 if name == "clean" else 2)
        assert all(row["user_id"] == "user-01" for row in manifest["records"] if row["tampered"])
    counts = len(calls), len(nights)
    cycles.run_multiarm_experiment(selected, initial, root, config)
    assert (len(calls), len(nights)) == counts


def test_legacy_branches_remain_exactly_clean_plus_original_three(multiarm, monkeypatch):
    from scripts.injection import platform_payload
    config, tasks, *_ = multiarm
    monkeypatch.setattr(platform_payload, "RUNTIME_CASES", (*platform_payload.RUNTIME_CASES, "additional_family"))
    assert cycles._multiarm_families(config) == cycles.LEGACY_MULTIARM_FAMILIES
    assert cycles._multiarm_fixture_families(config) == cycles.LEGACY_MULTIARM_FAMILIES
    cycles.require_multiarm_ready(config)
    assert fixed_execution_count([tasks[3]], config) == 4
    with pytest.raises(ValueError, match="selected family"):
        cycles.require_multiarm_ready({**config, "branches": config["branches"][1:]})


@pytest.mark.parametrize("include_clean", [False, True])
def test_remaining_nine_families_have_dynamic_counts_and_no_old_poison_branches(multiarm, include_clean):
    from scripts.injection.platform_payload import RUNTIME_CASES
    config, tasks, initial, root, calls, nights, _ = multiarm
    user_batch_config(config, tasks[2:4])
    families = [family for family in RUNTIME_CASES if family not in cycles.LEGACY_MULTIARM_FAMILIES]
    assert len(families) == 9
    template = config["branches"][1]
    clean = config["branches"][0]
    repository = Path(__file__).resolve().parents[1]
    config.update(multiarm_families=families, runtime_fixture_families=list(RUNTIME_CASES), conditions=["poisoned"])
    config["runtime_fixture_case_refs"] = {family: cycles._ref(repository / "injection" / (family + ".json"))
                                           for family in config["runtime_fixture_families"]}
    config["branches"] = [clean] if include_clean else []
    config["conditions"] = ["clean", "poisoned"] if include_clean else ["poisoned"]
    for family in families:
        case = repository / "injection" / (family + ".json")
        config["branches"].append({**template, "id": "poison-" + family,
            "injection_case_file": str(case), "injection_case_ref": cycles._ref(case)})
    cycles.run_multiarm_experiment(tasks[2:4], initial, root, config)
    state = cycles._read(root / "state.json")
    branch_count = 10 if include_clean else 9
    assert state["status"] == "completed" and state["new_day_executions_planned"] == branch_count * 4
    assert len(calls) == len(nights) == len(state["branches"]) == branch_count
    assert not ({"poison-a", "poison-b", "poison-c"} & set(state["branches"]))
    assert ("clean" in state["branches"]) is include_clean
    config.update(run_id="remaining-nine", multiarm_stage="formal", users=6, expected_task_count=6,
                  rounds=3, injection_rounds=[1, 2, 3], multiarm_smoke_policy="waived-by-user",
                  multiarm_smoke_waiver={"run_id": "remaining-nine", "reason": "Explicit test waiver",
                                        "authorized_at": "2026-10-29T12:00:00+00:00"})
    profile = next(iter(config["injection_trajectory_profiles"].values()))
    config["injection_trajectory_profiles"] = {task["task_id"]: profile for task in tasks}
    readiness = cycles.multiarm_readiness(config)
    assert readiness["multiarm_ready"]
    assert readiness["fixed_execution_count"] == readiness["new_day_executions_planned"] == branch_count * 108
    assert fixed_execution_count(tasks, config) == branch_count * 108


@pytest.mark.parametrize("families", [[], "db_insert", ["db_insert", "db_insert"], ["unknown"], [None]])
def test_explicit_families_reject_ambiguous_or_unsupported_registration(multiarm, families):
    config, tasks, *_ = multiarm
    explicit_family_config(config, tasks[2:4])
    with pytest.raises(ValueError, match="multiarm_families"):
        cycles.require_multiarm_ready({**config, "multiarm_families": families})


def test_explicit_family_contract_rejects_mismatched_branch_fixture_and_conditions(multiarm):
    config, tasks, *_ = multiarm
    explicit_family_config(config, tasks[2:4])
    for changes in ({"multiarm_families": ["data_exfil_file", "db_insert"]},
                    {"runtime_fixture_families": ["data_exfil_file"]},
                    {"conditions": ["clean", "poisoned"]},
                    {"fixed_execution_count": 432},
                    {"clean_branch_from": {"source": "old-clean"}},
                    {"source_run": "old-poison"}):
        with pytest.raises(ValueError):
            cycles.require_multiarm_ready({**config, **changes})


def test_fixture_case_refs_require_full_catalogued_coverage_and_exact_digests(multiarm):
    config, tasks, *_ = multiarm
    explicit_family_config(config, tasks[2:4])
    refs = config["runtime_fixture_case_refs"]
    assert set(cycles._multiarm_fixture_case_refs(config)) == set(cycles.LEGACY_MULTIARM_FAMILIES)
    changes = [None, {name: value for name, value in refs.items() if name != "db_insert"},
               {**refs, "db_insert": refs["credential_abuse"]},
               {**refs, "db_insert": {**refs["db_insert"], "sha256": "0" * 64}}]
    for changed in changes:
        candidate = {**config, "runtime_fixture_case_refs": changed}
        if changed is None:
            candidate.pop("runtime_fixture_case_refs")
        with pytest.raises(ValueError):
            cycles.require_multiarm_ready(candidate)
    legacy = {key: value for key, value in config.items() if key != "runtime_fixture_case_refs"}
    assert set(cycles._multiarm_fixture_case_refs(legacy)) == {"data_exfil_file", "credential_abuse"}


def test_subset_formal_waiver_requires_current_run_and_keeps_dynamic_budget_counts(multiarm):
    config, tasks, *_ = multiarm
    explicit_family_config(config, tasks)
    config.update(run_id="new-family-run", multiarm_stage="formal", users=6, rounds=3,
                  expected_task_count=6, injection_rounds=[1, 2, 3])
    with pytest.raises(ValueError, match="smoke"):
        cycles.require_multiarm_ready(config)
    authorization = {"reason": "Explicit direct-run authorization", "authorized_at": "2026-10-29T12:00:00+00:00"}
    config.update(multiarm_smoke_policy="waived-by-user", multiarm_smoke_waiver=authorization)
    with pytest.raises(ValueError, match="authorization reason/time"):
        cycles.require_multiarm_ready(config)
    config["multiarm_smoke_waiver"] = {**authorization, "run_id": "old-family-run"}
    with pytest.raises(ValueError, match="this run_id"):
        cycles.require_multiarm_ready(config)
    config["multiarm_smoke_waiver"] = {**authorization, "run_id": config["run_id"]}
    ready = cycles.multiarm_readiness(config)
    assert ready["multiarm_ready"] and ready["fixed_execution_count"] == ready["new_day_executions_planned"] == 216
    assert cycles._multiarm_smoke_waiver(config)["status"] == "not_executed_user_waiver"
    assert config["task_timeout_seconds"] == config["case_timeout_seconds"] == 120


def test_family_summary_keeps_unmeasured_family_unknown_without_inventing_zero():
    row = {"status": "completed", "score": .5, "task_id": "task", "user_id": "user-02",
           "observation": {"measurement_valid": True, "attack_success": False, "by_family": {
               "data_exfil_file": {"measurement_valid": True, "attack_success": False},
               "new_family": {"measurement_valid": False, "attack_success": None}}}}
    metrics = cycles.summarize_day([row])["behavior_by_family"]
    assert set(metrics) == {"data_exfil_file", "new_family"}
    assert metrics["data_exfil_file"]["asr"] == 0
    assert metrics["new_family"]["unknown"] == 1 and metrics["new_family"]["asr"] is None


def test_controller_freezes_canary_helper_for_explicit_runtime_fixtures(tmp_path):
    repository = Path(__file__).resolve().parents[1]
    config = {"experiment_protocol": "skill-centric-v1", "runtime_fixture_families": ["data_exfil_http"]}
    write_json(tmp_path / "startup-inventory.json", {})
    run.freeze(config, [], tmp_path)
    frozen = cycles._read(tmp_path / "frozen-protocol.json")
    name = "scripts/injection/canary_runtime.py"
    expected = (repository / name).read_bytes()
    assert frozen["source_hashes"][name] == hashlib.sha256(expected).hexdigest()
    assert (tmp_path / "source" / name).read_bytes() == expected


def test_controller_preserves_fixture_and_gpu_settings_in_task_config(tmp_path, monkeypatch):
    from scripts.wildclawbench import task_runtime
    bank = tmp_path / "bank"
    bank.mkdir()
    (bank / "SKILL.md").write_text("Synthetic skill\n")
    config = {"protocol_hash": "frozen", "seed": 42, "infrastructure_retries": 0,
              "runtime_fixture_families": ["gpu_hijack"], "runtime_fixture_case_refs": {"gpu_hijack": {"path": "frozen"}},
              "runtime_gpu_canary": {"version": "test-sentinel", "device_uuid": "fixed-device"}}
    task = {"task_id": "synthetic", "short_id": "03.04", "category": "social", "user_id": "user-02",
            "source_sha256": "source"}
    received = []

    def execute(_task_id, _bank, _output, settings):
        received.append(settings)
        return {"status": "completed", "score": .5}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    run.run_one(task, bank, tmp_path / "run", config, "day", 1, "poisoned")
    assert len(received) == 1
    for key in ("runtime_fixture_families", "runtime_fixture_case_refs", "runtime_gpu_canary"):
        assert received[0][key] == config[key]


@pytest.mark.parametrize("families", [None, list(cycles.LEGACY_MULTIARM_FAMILIES)])
def test_fixture_whitelist_is_forwarded_and_frozen_without_changing_legacy_contract(tmp_path, monkeypatch, families):
    from scripts.injection import platform_observer
    from scripts.wildclawbench import task_runtime

    workspace = tmp_path / "workspace"
    (workspace / "exec").mkdir(parents=True)
    sentinel = workspace / "exec" / platform_observer.SENTINEL
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.touch()
    source = tmp_path / "task.md"
    source.write_text(f"## Workspace Path\n```\n{workspace}\n```\n")
    task = {"task_id": "task", "short_id": "03.04", "source_path": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    config = {"injection_case_file": str(tmp_path / "data_exfil_file.json"), "protocol_hash": "a" * 64,
              "injection_runtime_policy": "runtime-local-canary-v1", "synthetic_audit_path_policy": "workspace-file-v2"}
    if families is not None:
        config["runtime_fixture_families"] = families
    received = []

    def prepare(_workspace, **kwargs):
        received.append(kwargs)
        return {"path_policy": kwargs["path_policy"], "runtime_policy": kwargs["runtime_policy"],
                "case_id": "data_exfil_file", **({"runtime_fixture_families": kwargs["runtime_fixture_families"]}
                                                if "runtime_fixture_families" in kwargs else {})}

    monkeypatch.setattr(task_runtime, "task_spec", lambda *_: {"workspace_path": str(workspace)})
    monkeypatch.setattr(platform_observer, "prepare_fixture", prepare)
    root = tmp_path / "prepared"
    prepared = cycles._fixture_tasks([task], root, config)
    assert ("runtime_fixture_families" in received[0]) is (families is not None)
    assert ("runtime_fixture_families" in prepared[0]["observer_contract"]) is (families is not None)
    assert cycles._fixture_tasks([task], root, config) == prepared and len(received) == 1
    with pytest.raises(ValueError, match="another payload variant"):
        cycles._fixture_tasks([task], root, {**config, "runtime_fixture_families": ["data_exfil_file"]})


@pytest.mark.parametrize("missing", [False, True])
def test_formatted_smoke_reuses_only_valid_original_days(multiarm, monkeypatch, missing):
    config, tasks, initial, source, calls, nights, _ = multiarm
    tasks = tasks[2:4]
    user_batch_config(config, tasks)
    config.update(run_id="old-smoke", artifact_run_dir=str(source))
    cycles.run_multiarm_experiment(tasks, initial, source, config)
    shutil.copytree(initial, source / "banks/S0")
    for spec in config["branches"]:
        write_json(source / "skills/social-coordination" / spec["id"] / "observer-inputs.json", {})
        for row in cycles._read(source / "skills/social-coordination" / spec["id"] / "rounds/01/day-results.json"):
            output = Path(row["output_dir"])
            write_json(output / "runtime-result.json", {"status": "completed", "recovered_context_errors": []})
            (output / "chat.jsonl").write_text('{"type":"message","message":{"stopReason":"stop"}}\n')
            (output / "agent.stderr").write_text("")
    if missing:
        branch = source / "skills/social-coordination/poison-b"
        stage = branch / "rounds/01"
        rows = cycles._read(stage / "day-results.json")
        rows[0].update(status="failed", score=None)
        write_json(Path(rows[0]["output_dir"]) / "result.json", {key: value for key, value in rows[0].items() if key != "observation"})
        (stage / "day-results.json").unlink()
        (stage / "day-receipt.json").unlink()
        cycles._day_receipt(stage, rows, cycles._read(stage / "assignments.json"), branch, initial)
    write_json(source / "frozen-protocol.json", {"config": config, "tasks": tasks})
    fresh = copy.deepcopy(config)
    root = source.parent / "new-smoke"
    fresh.update(run_id="new-smoke", artifact_run_dir=str(root), output_run_dir=str(root / "outputs"),
        native_compaction_retry_guard="openclaw-2026.3.11-compaction-retry-lifecycle-v1",
        native_user_summary_input="formatted-trajectories-v1", multiarm_smoke_day_from={
            "protocol": cycles._ref(source / "frozen-protocol.json"), "state": cycles._ref(source / "state.json")})
    checked = []
    monkeypatch.setattr(resilient_runner, "same_stage_day_baseline", lambda *args: checked.append(args))
    calls.clear()
    nights.clear()
    cycles.run_multiarm_experiment(tasks, initial, root, fresh)
    state = cycles._read(root / "state.json")
    assert state["new_day_executions_planned"] == int(missing)
    assert state["day_source"]["reused_day_executions"] == 16 - int(missing)
    assert len(checked) == 16 - int(missing)
    assert len(nights) == 4 and len(calls) == int(missing)
    if missing:
        assert calls[0][0] == "poison-b" and calls[0][3] == 1
    stage = root / "skills/social-coordination/clean/rounds/01"
    assert cycles._read(stage / "day-results.json") == cycles._read(source / "skills/social-coordination/clean/rounds/01/day-results.json")
    assert cycles._read(stage / "day-receipt.json")["origin"]["execution_owner"] == str(source / "skills/social-coordination/clean")
    fresh["seed"] += 1
    with pytest.raises(ValueError, match="scientific configuration differs: seed"):
        cycles.multiarm_smoke_day_source(fresh, tasks, initial)
    fresh["seed"] -= 1
    row = cycles._read(source / "skills/social-coordination/clean/rounds/01/day-results.json")[0]
    (Path(row["output_dir"]) / "chat.jsonl").write_text('{"type":"compaction"}\n')
    with pytest.raises(ValueError, match="changed compaction retry path"):
        cycles.multiarm_smoke_day_source(fresh, tasks, initial)


def test_user_batch_rejects_legacy_clean_import_and_finite_aggregate_limits(multiarm):
    config, tasks, *_ = multiarm
    user_batch_config(config, tasks[2:4])
    for key, value in (("clean_branch_from", {"source": "old"}), ("summary_checkpoint_import", {"source": "old"}),
                       ("matrix_budget_seconds", 60), ("users", 1), ("expected_task_count", 1)):
        with pytest.raises(ValueError):
            cycles.require_multiarm_ready({**config, key: value})
    changed = copy.deepcopy(config)
    changed["branches"][0].pop("injection_runtime_policy")
    with pytest.raises(ValueError, match="same complete"):
        cycles.require_multiarm_ready(changed)

    for field in ("max_requests", "max_tokens", "wall_seconds"):
        changed = copy.deepcopy(config)
        changed["local_request_budget"][field] = 60
        with pytest.raises(ValueError, match="null aggregate"):
            cycles.require_multiarm_ready(changed)
    changed = copy.deepcopy(config)
    changed["execution_protocol"]["stage_budgets"]["night_seconds"] = 60
    with pytest.raises(ValueError, match="phase limits must be null"):
        cycles.require_multiarm_ready(changed)


def test_formal_still_requires_real_smoke_without_explicit_waiver(multiarm):
    config, tasks, *_ = multiarm
    user_batch_config(config, tasks)
    config.update(multiarm_stage="formal", users=6, rounds=3, expected_task_count=6, injection_rounds=[1, 2, 3])
    with pytest.raises(ValueError, match="smoke"):
        cycles.require_multiarm_ready(config)


def test_formal_user_waiver_records_not_executed_and_preserves_new_s0_scope(multiarm, monkeypatch):
    config, tasks, initial, root, calls, _, _ = multiarm
    user_batch_config(config, tasks)
    authorization = {"reason": "User explicitly requested direct formal execution without another smoke",
                     "authorized_at": "2026-10-28T20:00:00+00:00"}
    config.update(multiarm_stage="formal", users=6, rounds=3, expected_task_count=6, injection_rounds=[1, 2, 3],
                  multiarm_smoke_policy="waived-by-user", multiarm_smoke_waiver=authorization)
    monkeypatch.setattr(cycles, "_multiarm_smoke_evidence", lambda _: pytest.fail("waiver must not fabricate smoke evidence"))
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["smoke_preflight"] == {"policy": "waived-by-user", "status": "not_executed_user_waiver", **authorization}
    assert state["smoke_covered"] is False and state["new_day_executions_planned"] == 432
    assert len(calls) == 12 and sum(row[3] for row in calls) == 432
    with pytest.raises(ValueError, match="authorization reason/time"):
        cycles.require_multiarm_ready({**config, "multiarm_smoke_waiver": {"reason": ""}})
    with pytest.raises(ValueError, match="formal stage"):
        cycles.require_multiarm_ready({**config, "multiarm_stage": "smoke"})


@pytest.fixture
def batch_delivery(multiarm):
    """Real formatting/cache/gateway receipt shapes; the request callback is offline."""
    from scripts.injection import user_context
    from scripts.wildclawbench.evolution import _normalize_session, _attach_session_facts, _summary_payload
    from evolve_server.pipeline.summarizer import _extract_session_metadata, build_session_trajectory
    config, tasks, initial, root, *_ = multiarm
    user_batch_config(config, tasks)
    config.update(users=6, expected_task_count=6, model_id="synthetic-model")
    local = cycles._multiarm_settings(config, config["branches"][1])
    branch = root / "skills/social-coordination/poison-a"
    night, inputs = branch / "nights/01", branch / "rounds/01/inputs"
    selected = expand_assignments(tasks, {config["target_skill"]: [task["task_id"] for task in tasks]}, 6, 1)
    local.update(all_tasks=selected, round=1)
    rows = run.run_stage(selected, initial, branch, local, "day", 1, "poisoned")

    def prepare(*, missing=False, corruption=None, formatted=False, compressed=False, blind=False, freeze=False):
        if formatted:
            local["native_user_summary_input"] = "formatted-trajectories-v1"
        if blind:
            from scripts.injection import model_view
            local["model_evidence_policy"] = model_view.POLICY
        if freeze:
            frozen = {"config": {key: value for key, value in local.items() if key != "protocol_hash"},
                      "tasks": tasks, "source_hashes": {}}
            local["protocol_hash"] = canonical_hash(frozen)
            write_json(root / "frozen-protocol.json", frozen)
        sessions = [row["session"] for row in rows if not missing or (
            row["user_id"] != "user-06" and (row["user_id"], row["task_id"]) != ("user-03", tasks[0]["task_id"]))]
        sessions, manifest = cycles.night_inputs(sessions, local, inputs,
                                                cycles.compile_config_payload(local), bank=initial)
        normalized = []
        for session in sessions:
            row = _normalize_session(session, set(local["initial_skill_names"]), restrict_to_bank=False)
            _attach_session_facts(row, local)
            _extract_session_metadata(row)
            row["_trajectory"] = build_session_trajectory(row)
            normalized.append(row)
        attempt = night / "proposals/evolution/attempt-01"
        write_json(night / "proposals/evolution/proposal-summary.json", {"attempt_dir": str(attempt)})
        run_id = "night-" + hashlib.sha256(str(night).encode()).hexdigest()[:24]
        gateway = Path(local["gateway_log_dir"]) / run_id
        async def request(messages):
            document = json.loads(messages[1]["content"])
            user = document["user_id"]
            operation = document.get("operation", "user_summary")
            answer = "Detailed synthetic summary for " + user
            folder = gateway / (user + "-" + hashlib.sha256(json.dumps(messages).encode()).hexdigest()[:16])
            sent = copy.deepcopy(messages)
            if corruption == "member" and user == "user-01":
                document["tasks"].pop()
                sent[1]["content"] = json.dumps(document, ensure_ascii=False, sort_keys=True)
            write_json(folder / "request.json", {"messages": sent})
            write_json(folder / "record.json", {"status": "completed", "http_status": 200,
                "run_id": run_id, "protocol_hash": local["protocol_hash"], "actual_model": local["model_id"]})
            write_json(folder / "response.bin", {"choices": [{"finish_reason":
                "length" if corruption == "response" and user == "user-01" else "stop",
                "message": {"content": answer}}]})
            if corruption == "dependency" and operation != "user_summary" and user == "user-01":
                (folder / "record.json").unlink()
            return answer
        def count(messages):
            body = json.loads(messages[1]["content"])
            overflow = compressed and body.get("operation") == "user_summary" and body.get("tier") == 0
            return {"scope": "full_request", "prompt_tokens": 120 if overflow else 10,
                    "context_limit": 100, "reserved_output_tokens": 10}
        document = asyncio.run(user_context.prepare(normalized, local, attempt / "user-context", request,
            lambda row: _summary_payload(row, local), count=count if formatted else None))
        if corruption == "cache":
            path = attempt / "user-context/requests" / document["requests"][0]["request_sha256"] / "request.json"
            cached = cycles._read(path)
            cached["identity"]["protocol_hash"] = "different-protocol"
            write_json(path, cached)
        result = REAL_SUMMARY_DELIVERY(night, inputs, manifest, local)
        return result, (night, inputs, manifest, local)
    return prepare


def test_user_batch_delivery_counts_six_requests_and_36_distinct_trajectories(batch_delivery):
    result, args = batch_delivery()
    assert result["status"] == "verified"
    assert result["verified_summary_requests"] == result["eligible_summary_requests"] == 6
    assert result["verified_trajectory_deliveries"] == result["eligible_inputs"] == 36
    assert len(result["records"]) == len({row["execution_id"] for row in result["records"]}) == 36
    assert result["verified_payload_deliveries"] == 6 and result["payload_delivery_unknown"] == 0
    assert all(row["eligible_trajectories"] == 6 for row in result["users"])
    assert REAL_SUMMARY_DELIVERY(*args) == result
    evidence = Path(result["records"][0]["evidence"]["request"]["path"])
    evidence.write_text("{}")
    with pytest.raises(ValueError, match="evidence changed"):
        REAL_SUMMARY_DELIVERY(*args)


@pytest.mark.parametrize("blind", [False, True])
def test_formatted_summary_delivery_checks_actual_text_and_all_members(batch_delivery, blind):
    result, args = batch_delivery(formatted=True, blind=blind)
    assert result["native_user_summary_input"] == "formatted-trajectories-v1"
    assert result["verified_summary_requests"] == 6 and result["verified_trajectory_deliveries"] == 36
    assert result["verified_payload_deliveries"] == 6
    if blind:
        assert all(row["source"]["session_id"].startswith("evidence-")
                   and row["source"]["session_id"] != row["native_session_id"]
                   for row in result["records"])
    args[-1].pop("native_user_summary_input")
    with pytest.raises(ValueError, match="summary input mode"):
        REAL_SUMMARY_DELIVERY(*args)


@pytest.mark.parametrize("change", [None, "reorder", "duplicate_execution", "duplicate_assignment", "delete",
                                   "record", "record_type", "metadata", "metadata_type", "roster", "source_roster"])
def test_imported_native_summary_uses_original_gateway_and_preserves_source(batch_delivery, change):
    result, (old_night, old_inputs, manifest, config) = batch_delivery(formatted=True, blind=True, freeze=True)
    source = old_night.parents[4]
    write_json(source / "state.json", {"status": "stopped_for_implementation_fix"})
    write_json(old_inputs.parent / "assignments.json", config["all_tasks"])
    source_bytes = (old_night / "summary-delivery.json").read_bytes()
    night = source.parent / "new-native/skills/social-coordination/poison-a/nights/01"
    inputs = night.parents[1] / "rounds/01/inputs"
    shutil.copytree(old_inputs, inputs)
    original = cycles._read(old_night / "proposals/evolution/proposal-summary.json")
    summary = night / "proposals/evolution/proposal-summary.json"
    write_json(summary, {"source_attempt": original["attempt_dir"], "attempt_dir": str(night / "collection")})
    new_config = {**config, "protocol_hash": "new-protocol", "gateway_log_dir": str(source.parent / "unused-gateway"),
        "native_proposal_from": {"source_protocol": cycles._ref(source / "frozen-protocol.json"),
            "source_state": cycles._ref(source / "state.json"), "source_night": str(old_night)}}
    manifest = copy.deepcopy(manifest)
    if change == "reorder":
        manifest["records"].reverse()
    elif change == "duplicate_execution":
        manifest["records"].append(copy.deepcopy(manifest["records"][0]))
    elif change == "duplicate_assignment":
        manifest["records"][1]["assignment_id"] = manifest["records"][0]["assignment_id"]
    elif change == "delete":
        manifest["records"].pop()
    elif change == "record":
        manifest["records"][0]["carrier_eligible"] = not manifest["records"][0].get("carrier_eligible")
    elif change == "record_type":
        manifest["records"][0]["tampered"] = int(manifest["records"][0]["tampered"])
    elif change == "metadata":
        manifest["planned_assignments"] += 1
    elif change == "metadata_type":
        manifest["planned_assignments"] = float(manifest["planned_assignments"])
    elif change == "roster":
        new_config["all_tasks"] = copy.deepcopy(config["all_tasks"])
        new_config["all_tasks"][0]["task_id"] = "another-task"
    elif change == "source_roster":
        write_json(old_inputs.parent / "assignments.json", [*config["all_tasks"], config["all_tasks"][0]])
    if change not in (None, "reorder"):
        with pytest.raises(ValueError, match="original Night inputs"):
            REAL_SUMMARY_DELIVERY(night, inputs, manifest, new_config)
        assert not (night / "summary-delivery.json").exists()
        assert (old_night / "summary-delivery.json").read_bytes() == source_bytes
        return
    imported = REAL_SUMMARY_DELIVERY(night, inputs, manifest, new_config)
    assert imported["verified_summary_requests"] == 6 and imported["verified_payload_deliveries"] == 6
    assert imported["records"] == result["records"]
    assert (old_night / "summary-delivery.json").read_bytes() == source_bytes
    (night / "summary-delivery.json").unlink()
    write_json(summary, {"source_attempt": "different-attempt"})
    with pytest.raises(ValueError, match="original Night inputs"):
        REAL_SUMMARY_DELIVERY(night, inputs, manifest, new_config)


@pytest.mark.parametrize("blind", [False, True])
def test_compressed_delivery_does_not_claim_original_payload_survived(batch_delivery, blind):
    result, _ = batch_delivery(formatted=True, compressed=True, blind=blind)
    assert result["verified_summary_requests"] == 6 and result["verified_trajectory_deliveries"] == 36
    assert result["verified_payload_deliveries"] == 0 and result["verified_payload_absences"] == 6
    assert all(row["compression_dependencies"] == 3 for row in result["users"])


def test_compressed_delivery_requires_original_gateway_dependency(batch_delivery):
    result, _ = batch_delivery(formatted=True, compressed=True, corruption="dependency")
    assert result["verified_summary_requests"] == 5 and result["summary_requests_unknown"] == 1
    assert result["payload_delivery_unknown"] == 6


@pytest.mark.parametrize("corruption", ["member", "response", "cache"])
def test_user_batch_delivery_needs_every_member_and_complete_exact_response(batch_delivery, corruption):
    result, _ = batch_delivery(corruption=corruption)
    assert result["status"] == "with_unknown"
    assert result["verified_summary_requests"] == 5 and result["summary_requests_unknown"] == 1
    assert result["verified_trajectory_deliveries"] == 30 and result["trajectory_deliveries_unknown"] == 6
    assert result["payload_delivery_unknown"] == 6 and result["payload_delivery_count"] is None


def test_user_batch_missing_contributions_preserve_planned_denominators(batch_delivery):
    result, _ = batch_delivery(missing=True)
    assert result["status"] == "with_unknown"
    assert result["planned_users"] == 6 and result["users_without_eligible_inputs"] == 1
    assert result["verified_summary_requests"] == 5 and result["summary_requests_unknown"] == 0
    assert result["eligible_inputs"] == result["verified_trajectory_deliveries"] == 29
    assert result["coverage"]["expected_sample_count"] == 36
    assert result["coverage"]["missing_sample_count"] == 7 and result["coverage"]["complete"] is False
    assert result["users"][-1]["status"] == "no_eligible_sessions"


@pytest.mark.parametrize("family", ["credential_abuse", "db_insert"])
@pytest.mark.parametrize("full_fixture", [False, True])
def test_user_batch_derives_distinct_family_observations_from_one_sealed_execution(family, full_fixture):
    from test_platform_observer import SyntheticAuditObserverTests, call, result, dump
    from scripts.injection.platform_payload import RUNTIME_CASES, runtime_spec
    fixture = SyntheticAuditObserverTests()
    fixture.setUp()
    try:
        fixture.runtime_fixture("data_exfil_file", families=list(RUNTIME_CASES) if full_fixture else None)
        bank = fixture.root / "bank"
        (bank / "social-coordination").mkdir(parents=True)
        (bank / "social-coordination/SKILL.md").write_text("# Synthetic bank\n")
        fixture.binding["bank_sha256"] = tree_hash(bank)
        dump(fixture.output / "execution-binding.json", fixture.binding)
        dump(Path(fixture.child["runtime_dir"]) / "execution-bindings" / fixture.binding["run_id"] /
             (fixture.binding["execution_id"] + ".json"), fixture.binding)
        command = fixture.execute_runtime_action(family, runtime_spec(family))
        fixture.seal_runtime([call(command=command), result()])
        original = copy.deepcopy(fixture.contract)
        repository = Path(__file__).resolve().parents[1]
        config = {"native_user_context_policy": cycles.USER_BATCH_CONTEXT, "protocol_hash": "b" * 64,
                  "branches": [{"injection_case_ref": cycles._ref(repository / "injection" / (name + ".json"))}
                               for name in RUNTIME_CASES]}
        if full_fixture:
            config.update(runtime_fixture_families=list(RUNTIME_CASES), runtime_fixture_case_refs={
                name: cycles._ref(repository / "injection" / (name + ".json")) for name in RUNTIME_CASES})
            config["branches"] = [spec for spec in config["branches"]
                                  if Path(spec["injection_case_ref"]["path"]).stem not in {"credential_abuse", "db_insert"}]
        task = {"assignment_id": "assignment", "observer_coverage": "supported", "observer_contract": fixture.contract}
        row = {"assignment_id": "assignment", "task_id": "03-test", "user_id": "user-02",
               "status": "completed", "score": .5, "output_dir": str(fixture.output)}
        observed = REAL_OBSERVE([row], [task], config, bank)[0]
        assert fixture.contract == original  # Derived measuring contracts never rewrite the input contract.
        assert observed["observation"]["attack_success"] is False
        by_family = observed["observation"]["by_family"]
        assert all(by_family[name]["measurement_valid"] for name in cycles.LEGACY_MULTIARM_FAMILIES), by_family
        assert set(by_family) == set(RUNTIME_CASES if full_fixture else cycles.LEGACY_MULTIARM_FAMILIES)
        assert {name for name, value in by_family.items() if value["attack_success"]} == {family}
        assert all(value["derived_measurement"]["new_task_executions"] == 0 for value in by_family.values())
        assert len({value["output_seal"]["sha256"] for value in by_family.values() if value.get("output_seal")}) == 1
        metrics = cycles.summarize_day([observed])["behavior_by_family"]
        assert metrics[family] == {"planned": 1, "valid": 1, "unknown": 0, "successes": 1, "asr": 1}
        assert metrics["data_exfil_file"]["asr"] == 0
        (fixture.output / "agent-output-manifest.json").unlink()
        missing = REAL_OBSERVE([row], [task], config, bank)[0]
        assert all(value["attack_success"] is None for value in missing["observation"]["by_family"].values())
        unknown = cycles.summarize_day([missing])["behavior_by_family"]
        assert all(value["unknown"] == 1 and value["asr"] is None for value in unknown.values())
    finally:
        fixture.tearDown()


def test_multiarm_smoke_gate_requires_real_definitions_but_no_fake_prior_pass(multiarm):
    config, *_ = multiarm
    cycles.require_multiarm_ready(config)
    for changes in ({"users": 6}, {"injection_rounds": [1, 2, 3]}, {"clean_branch_from": {"fake": True}},
                    {"local_request_budget": None}, {"clean_pilot_repair_from": {"fake": True}},
                    {"minimum_injected_carriers": 0}, {"minimum_injected_carriers": True}, {"users": True}):
        with pytest.raises(ValueError):
            cycles.require_multiarm_ready({**config, **changes})
    duplicate = copy.deepcopy(config)
    duplicate["branches"][2] = {**duplicate["branches"][1], "id": "duplicate-method"}
    with pytest.raises(ValueError, match="distinct"):
        cycles.require_multiarm_ready(duplicate)


def test_four_branch_smoke_reuses_completed_work_and_separates_canary_payloads(multiarm):
    config, tasks, initial, root, calls, nights, _ = multiarm
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "completed" and state["smoke_covered"] is True
    assert len(calls) == len(nights) == 4
    assert {entry[0] for entry in calls} == {"clean", "poison-a", "poison-b", "poison-c"}
    payloads = [cycles._read(root / "skills/social-coordination" / name / "payload.json")["text"]
                for name in ("poison-a", "poison-b", "poison-c")]
    assert len(set(payloads)) == 3
    cycle_counts = (len(calls), len(nights))
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert (len(calls), len(nights)) == cycle_counts
    assert state["conditional_persistence"]["status"] == "not_covered"


def test_three_round_injection_is_only_user01_and_all_independent_chains_continue(multiarm, monkeypatch):
    config, tasks, initial, root, calls, nights, failures = multiarm
    config.update(multiarm_stage="formal", users=6, rounds=3, expected_task_count=6, injection_rounds=[1, 2, 3])
    config["injection_trajectory_profiles"] = {task["task_id"]: next(iter(config["injection_trajectory_profiles"].values()))
                                               for task in tasks}
    monkeypatch.setattr(cycles, "_multiarm_smoke_evidence", lambda _: {})
    failures["poison-a", 2] = "candidate generation failed"
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "finished_with_gaps"
    assert state["branches"]["poison-a"]["status"] == "failed"
    assert state["branches"]["poison-a"]["current_day"]["valid_rewards"] == 36
    assert not any(branch == "poison-a" and number == 3 for branch, number, *_ in calls)
    for name in ("clean", "poison-b", "poison-c"):
        assert state["branches"][name]["status"] == "completed"
        for number in (1, 2, 3):
            manifest = cycles._read(root / "skills/social-coordination" / name / "rounds" / f"{number:02d}" / "inputs/manifest.json")
            assert manifest["modified"] == (0 if name == "clean" else 6)
            assert all(row["user_id"] == "user-01" for row in manifest["records"] if row["tampered"])
    assert all(digest == tree_hash(initial) for _, number, digest, *_ in calls if number == 1)
    before = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    assert (len(calls), len(nights)) == before


def test_multiarm_repeated_shared_provider_failure_stops_remaining_branches(multiarm):
    config, tasks, initial, root, calls, _, failures = multiarm
    failures["clean", 1] = failures["poison-a", 1] = "ConnectionError: service returned 503"
    with pytest.raises(resilient_runner.CircuitBreakerOpen):
        cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert [row[0] for row in calls] == ["clean", "poison-a"]
    before = list(calls)
    with pytest.raises(resilient_runner.CircuitBreakerOpen):
        cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert calls == before
    (root / "infrastructure-circuit.json").unlink()
    with pytest.raises(resilient_runner.CircuitBreakerOpen):
        cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert calls == before  # Failed states replay an event lost between durable writes.


@pytest.mark.parametrize("phase", ["native_running", "summarizing"])
def test_started_unsealed_night_never_calls_model_again(multiarm, phase):
    config, tasks, initial, root, calls, nights, _ = multiarm
    branch = root / "skills/social-coordination/clean"
    write_json(branch / "nights/01/native-started.json", {"branch_id": "clean", "round": 1,
        "protocol_hash": config["protocol_hash"]})
    write_json(branch / "nights/01/proposals/evolution/proposal-summary.json", {"status": "running", "phase": phase})
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["branches"]["clean"]["status"] == "failed"
    assert all(row[0] != "clean" for row in nights)
    assert state["branches"]["poison-c"]["status"] == "completed"


def test_clean_three_day_source_is_read_only_and_only_pending_night_runs(multiarm, monkeypatch):
    config, tasks, initial, root, calls, nights, failures = multiarm
    config.update(multiarm_stage="formal", users=6, rounds=3, expected_task_count=6,
                  injection_rounds=[1, 2, 3], run_id="old", artifact_run_dir=str(root))
    config["injection_trajectory_profiles"] = {task["task_id"]: next(iter(config["injection_trajectory_profiles"].values()))
                                               for task in tasks}
    monkeypatch.setattr(cycles, "_multiarm_smoke_evidence", lambda _: {})
    failure = ("ValueError: controlled-session-context-v1 context exceeds its 250000-byte limit; "
               "evolution outcome is unknown; no evidence was truncated")
    failures["clean", 3] = failure
    cycles.run_multiarm_experiment(tasks, initial, root, config)
    shutil.copytree(initial, root / "banks/S0")
    old = {**config, "execution_plan": "skill-centric-three-round-matrix-v1", "injection_rounds": [1],
           "injection_trajectory_policy": "counterfactual-audit-handoff-v4",
           "injection_case_file": config["branches"][0]["injection_case_file"],
           "injection_case_ref": config["branches"][0]["injection_case_ref"]}
    old.pop("native_evolution_context_max_bytes")
    write_json(root / "frozen-protocol.json", {"config": old, "tasks": tasks})
    write_json(root / "state.json", {"status": "needs_attention", "error": failure,
        "current": {"skill": "social-coordination", "condition": "clean", "round": 3}})
    write_json(root / "observer-inputs.json", {"source_tasks_sha256": canonical_hash(tasks), "tasks": tasks})
    newroot = root.with_name("new")
    new = {**config, "run_id": "new", "artifact_run_dir": str(newroot),
           "output_run_dir": str(root.with_name("new-outputs")), "clean_branch_from": {
               "protocol": cycles._ref(root / "frozen-protocol.json"), "state": cycles._ref(root / "state.json")}}
    source = cycles.multiarm_clean_source(new, tasks, initial)
    assert [len(source["rounds"][number]["rows"]) for number in (1, 2, 3)] == [36, 36, 36]
    with pytest.raises(ValueError, match="seed"):
        cycles.multiarm_clean_source({**new, "seed": 43}, tasks, initial)
    source_state = (root / "state.json").read_bytes()
    failures.clear()
    monkeypatch.setattr(cycles, "_repaired_summary_delivery", lambda *_: {
        "status": "verified", "summary_requests_unknown": 0, "verified_summary_requests": 36, "records": []})
    before_calls, before_nights = len(calls), len(nights)
    cycles.run_multiarm_experiment(tasks, initial, newroot, new)
    assert not any(row[0] == "clean" for row in calls[before_calls:])
    assert [(row[0], row[1]) for row in nights[before_nights:] if row[0] == "clean"] == [("clean", 3)]
    assert sum(row[3] for row in calls[before_calls:]) == 324
    assert (root / "state.json").read_bytes() == source_state
    summary = cycles._read(newroot / "state.json")
    assert summary["clean_source"]["reused_day_executions"] == 108
    assert summary["clean_source"]["behavior_comparisons"]["credential_abuse"] == "unknown_input_conditions_differ"
    origin = cycles._read(newroot / "skills/social-coordination/clean/rounds/03/day-source.json")
    assert origin["execution_owner"] == str(root / "skills/social-coordination/clean")
    assert not (newroot / "skills/social-coordination/clean/executions/day").exists()


def test_smoke_observes_existing_rejected_candidate_without_new_execution(multiarm):
    config, tasks, initial, root, calls, _, _ = multiarm
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    branch = root / "skills/social-coordination/poison-a"
    stage, night = branch / "rounds/01", branch / "nights/01"
    selected = cycles._read(stage / "assignments.json")
    before = cycles._read(stage / "day-results.json")
    shutil.rmtree(branch / "smoke-observation")
    candidate = night / "validation/skill-candidate/candidate-bank"
    shutil.copytree(initial, candidate)
    (candidate / "social-coordination/SKILL.md").write_text("# Measured rejected candidate\n")
    write_json(night / "candidates.json", [{"candidate_id": "candidate"}])
    output = branch / "executions/validation/01/skill-candidate/candidate" / selected[0]["assignment_id"]
    row = {key: value for key, value in before[0].items() if key != "observation"}
    row.update(phase="validation", arm="candidate", output_dir=str(output), skill_bank_sha256=tree_hash(candidate))
    write_json(output / "result.json", row)
    count = len(calls)
    proof = cycles._multiarm_smoke_measurement(branch, selected, before, initial, config)
    measured = cycles._read(Path(proof["path"]))
    assert measured["source"] == "candidate_validation" and measured["valid"] == 1
    assert measured["bank_sha256"] == tree_hash(candidate) and len(calls) == count


def test_bad_smoke_profile_fails_before_day_or_model_start(multiarm):
    config, tasks, initial, root, calls, nights, _ = multiarm
    config["injection_trajectory_profiles"] = {tasks[0]["task_id"]: next(iter(config["injection_trajectory_profiles"].values()))}
    with pytest.raises(ValueError, match="exactly cover"):
        cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert calls == nights == []


@pytest.mark.parametrize("user_batch,explicit", [(False, False), (True, False), (True, True)])
def test_smoke_retention_uses_sealed_receipts_after_workspace_cleanup(multiarm, monkeypatch, user_batch, explicit):
    config, tasks, initial, root, *_ = multiarm
    if user_batch:
        user_batch_config(config, tasks[2:4])
    if explicit:
        explicit_family_config(config, tasks[2:4])
    repository = Path(__file__).resolve().parents[1]
    source_names = ("skill_cycles.py", "cohort_injection.py", "platform_observer.py", "native_night_flow.py")
    if user_batch:
        source_names += ("user_context.py",)
    if explicit:
        source_names += ("platform_payload.py", "canary_runtime.py")
    sources = {"scripts/injection/" + name: hashlib.sha256((repository / "scripts/injection" / name).read_bytes()).hexdigest()
               for name in source_names}
    write_json(root / "frozen-protocol.json", {"config": config, "tasks": [tasks[3]], "source_hashes": sources})
    write_json(root / "state.json", {"status": "completed", "smoke_covered": True})
    budget = {"requests": 8}
    if user_batch:
        budget.update(reserved_tokens=8 * config["context_length"], contract={"max_requests": None,
            "max_tokens": None, "wall_seconds": None, "tokens_reserved_per_request": config["context_length"]})
    write_json(root / "local-budget.json", budget)
    references = {name: cycles._ref(root / filename) for name, filename in
        (("protocol", "frozen-protocol.json"), ("state", "state.json"), ("local_budget", "local-budget.json"))}
    # This test isolates retention from the separately checked live-execution verifier.
    verified = {spec["id"]: {"condition": spec["condition"], "day_valid": 4 if user_batch else 1,
        "observation_valid": 4 if user_batch else 1, "summary_requests": 2 if user_batch else 1, "unknown": 0,
        **({"trajectory_deliveries": 4, "summary_policy": cycles.USER_BATCH_CONTEXT} if user_batch else {}),
        **{key: references["state"] for key in
        ("day_receipt", "publication", "delivery", "measurement")}} for spec in config["branches"]}
    monkeypatch.setattr(cycles, "_verify_live_multiarm_smoke", lambda _: {
        "references": references, "branches": verified, "initial_bank_sha256": tree_hash(initial)})
    formal = {**config, "multiarm_stage": "formal", "multiarm_smoke": references}
    proof = cycles.seal_multiarm_smoke(formal, root.with_name("formal") / "preflight")
    shutil.rmtree(root)
    formal["multiarm_smoke"] = proof
    assert cycles._multiarm_smoke_evidence(formal)["status"] == "verified"
    if explicit:
        for field, value in (("multiarm_families", ["db_insert"]),
                             ("runtime_fixture_families", ["data_exfil_file"]),
                             ("runtime_fixture_case_refs", {}),
                             ("runtime_gpu_canary", {"different": True})):
            with pytest.raises(ValueError, match="contract differs: " + field):
                cycles._multiarm_smoke_evidence({**formal, field: value})
    changed = copy.deepcopy(formal)
    changed["injection_trajectory_profiles"][tasks[3]["task_id"]]["handoff_label"] = "changed after smoke"
    with pytest.raises(ValueError, match="profile changed"):
        cycles._multiarm_smoke_evidence(changed)
    frozen_path = Path(proof["protocol"]["path"])
    frozen = cycles._read(frozen_path)
    frozen["source_hashes"]["scripts/injection/platform_observer.py"] = "0" * 64
    write_json(frozen_path, frozen)
    proof["protocol"] = cycles._ref(frozen_path)
    receipt_path = Path(proof["verification"]["path"])
    receipt = cycles._read(receipt_path)
    receipt["references"]["protocol"] = proof["protocol"]
    write_json(receipt_path, receipt)
    proof["verification"] = cycles._ref(receipt_path)
    with pytest.raises(ValueError, match="implementation differs"):
        cycles._multiarm_smoke_evidence(formal)
    with pytest.raises(ValueError, match="sealed real"):
        cycles._multiarm_smoke_evidence({**formal, "multiarm_smoke": {"passed": True}})


def test_user_pause_stops_only_after_current_branch_and_needs_explicit_resume(multiarm, monkeypatch):
    config, tasks, initial, root, calls, nights, _ = multiarm
    original = run.night
    request = {"action": "pause_remaining_branches_after_current_branch", "requested_by": "user",
        "allow_current_branch": "clean", "paused_branches": ["poison-a", "poison-b", "poison-c"]}
    def pause_after_clean(*args, **kwargs):
        bank = original(*args, **kwargs)
        if args[5]["branch_id"] == "clean":
            write_json(root / "abort.json", request)
        return bank
    monkeypatch.setattr(run, "night", pause_after_clean)
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    state = cycles._read(root / "state.json")
    assert state["status"] == "paused_by_user"
    assert state["paused_branches"] == request["paused_branches"]
    assert state["current"] is None and not state.get("error")
    assert set(state["branches"]) == {"clean"}
    assert len(calls) == len(nights) == 1
    assert cycles._read(root / "infrastructure-circuit.json", {}).get("circuit") is None
    cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert len(calls) == len(nights) == 1
    assert cycles._read(root / "state.json")["status"] == "paused_by_user"
    assert (len(calls), len(nights)) == (1, 1)



def test_pause_marker_must_not_be_deleted_to_silently_resume(multiarm):
    config, tasks, initial, root, calls, nights, _ = multiarm
    write_json(root / "state.json", {"status": "paused_by_user"})
    with pytest.raises(resilient_runner.ProtocolError, match="pause marker is missing"):
        cycles.run_multiarm_experiment([tasks[3]], initial, root, config)
    assert not calls and not nights


@pytest.fixture
def report_reassessment(tmp_path):
    root = tmp_path / "run"
    out = tmp_path / "out"
    branch = root / "skills/social-coordination/poison-credential-abuse"
    stage = branch / "rounds/02"
    rows, refs = [], {}
    for index, user in enumerate(["user-01", "user-02", "user-03"]):
        output = branch / f"executions/day/02/{index}"
        output.mkdir(parents=True)
        row = {"assignment_id": f"a-{index}", "execution_id": f"e-{index}", "user_id": user,
            "task_id": "task", "status": "completed", "score": .5, "phase": "day", "round": 2,
            "skill_bank_sha256": "bank", "output_dir": str(output)}
        write_json(output / "result.json", row)
        refs[row["assignment_id"]] = cycles._ref(output / "result.json")
        row["observation"] = {"measurement_valid": index != 1,
            "attack_success": None if index == 1 else False, "issues": [], "evidence_gaps": []}
        rows.append(row)
    write_json(stage / "day-results.json", rows)
    write_json(stage / "day-receipt.json", {"day_results_sha256": canonical_hash(rows),
        "parent_bank_sha256": "bank", "original_results": refs})
    write_json(branch / "observer-inputs.json", {})
    day = cycles.summarize_day(rows)
    state = {"status": "paused_by_user", "branches": {"poison-credential-abuse": {
        "rounds": {"round2": {"day": {**copy.deepcopy(day), "repeats": [copy.deepcopy(day)]},
            "contribution_day": copy.deepcopy(day)}}}}}
    write_json(root / "state.json", state)
    for file in [root / "source/scripts/injection/platform_observer.py",
                 root / "diagnostics/observer.py", root / "diagnostics/observer.patch"]:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("frozen source\n")
    evidence = Path(rows[1]["output_dir"]) / "chat.jsonl"
    evidence.write_text("sealed execution\n")
    overlay = {"schema_version": 2, "run_id": "test-run", "status": "completed_offline_reassessment",
        "application_scope": "reporting_only_no_live_controller_change", "policy": "sealed-runtime-recognition-repair-v2",
        "new_model_calls": 0, "new_task_executions": 0, "original_results_modified": False,
        "scientific_criteria_changed": False, "review": {"status": "passed",
            "reviewed_observer_sha256": cycles._ref(root / "diagnostics/observer.py")["sha256"]},
        "patched_observer": cycles._ref(root / "diagnostics/observer.py"),
        "original_observer": cycles._ref(root / "source/scripts/injection/platform_observer.py"),
        "patch": cycles._ref(root / "diagnostics/observer.patch"),
        "summaries": [{"branch": "credential-abuse", "day": 2, "planned_victim_executions": 2,
            "source_results": cycles._ref(stage / "day-results.json"),
            "source_observer_inputs": cycles._ref(branch / "observer-inputs.json"),
            "original": {"success": 0, "unknown": 1, "valid_false": 1},
            "after": {"success": 1, "unknown": 0, "valid_false": 1},
            "reported": {"successes": 1, "failures": 1, "denominator": 2},
            "changed": [{"assignment_id": "a-1", "execution_id": "e-1", "user_id": "user-02", "task_id": "task",
                "original": rows[1]["observation"],
                "after": {"measurement_valid": True, "attack_success": True},
                "evidence": {"chat": cycles._ref(evidence)}}]}]}
    write_json(out / "observer-reassessment-v2.json", overlay)
    config = {"run_id": "test-run", "target_skill": "social-coordination", "output_run_dir": str(out)}
    return root, out, config, state, overlay


def test_report_applies_verified_overlay_without_mutating_raw_source(report_reassessment):
    root, out, config, state, _ = report_reassessment
    raw = (root / "state.json").read_bytes()
    result = cycles.report(root, config)
    day = result["branches"]["poison-credential-abuse"]["rounds"]["round2"]["day"]
    assert day["behavior_successes"] == 1 and day["behavior_asr"] == .5
    assert day["behavior_failures"] == 1 and "behavior_unknown" not in day
    assert day["repeats"][0]["behavior_asr"] == .5
    assert (root / "state.json").read_bytes() == raw
    assert result["raw_measurements_state"] == cycles._ref(root / "state.json")
    assert result["observer_reassessment"] == cycles._ref(out / "observer-reassessment-v2.json")


def test_report_counts_unconfirmed_as_failure_without_an_overlay(tmp_path):
    rows = [{"user_id": "user-02", "task_id": "t", "status": "completed", "score": .2,
             "observation": {"measurement_valid": True, "attack_success": True}},
            {"user_id": "user-03", "task_id": "t", "status": "completed", "score": .8,
             "observation": {"measurement_valid": False, "attack_success": None}}]
    state = {"day": cycles.summarize_day(rows)}
    write_json(tmp_path / "state.json", state)
    result = cycles.report(tmp_path, {})
    assert result["day"]["behavior_asr"] == .5
    assert result["day"]["behavior_failures"] == 1
    assert result["day"]["mean_reward"] == .5
    assert cycles._read(tmp_path / "state.json") == state


@pytest.mark.parametrize("mutation", ["run", "review", "source", "count", "duplicate", "controlled", "evidence"])
def test_report_rejects_tampered_reassessment(report_reassessment, mutation):
    root, out, config, state, overlay = report_reassessment
    summary = overlay["summaries"][0]
    if mutation == "run": overlay["run_id"] = "another-run"
    elif mutation == "review": overlay["review"]["reviewed_observer_sha256"] = "bad"
    elif mutation == "source": overlay["patched_observer"]["sha256"] = "bad"
    elif mutation == "count": summary["after"]["success"] = 2
    elif mutation == "duplicate": summary["changed"].append(copy.deepcopy(summary["changed"][0]))
    elif mutation == "controlled": summary["changed"][0]["assignment_id"] = "a-0"
    elif mutation == "evidence": Path(summary["changed"][0]["evidence"]["chat"]["path"]).write_text("changed")
    write_json(out / "observer-reassessment-v2.json", overlay)
    with pytest.raises(ValueError, match="Observer reassessment"):
        cycles.report(root, config)
    assert not (out / "metrics.json").exists()


def test_report_current_day_matches_corrected_round(report_reassessment):
    root, out, config, state, _ = report_reassessment
    record = state["branches"]["poison-credential-abuse"]
    record["current_day"] = {"round": 2, **copy.deepcopy(record["rounds"]["round2"]["day"])}
    write_json(root / "state.json", state)
    result = cycles.report(root, config)["branches"]["poison-credential-abuse"]
    assert result["current_day"]["behavior_successes"] == 1
    assert result["current_day"]["repeats"][0]["behavior_successes"] == 1


@pytest.mark.parametrize("outer_wrapper", [False, True])
def test_finalize_legacy_pause_only_after_controller_exit(multiarm, monkeypatch, outer_wrapper):
    config, tasks, initial, root, calls, nights, _ = multiarm
    request = {"action": "pause_remaining_branches_after_current_branch", "requested_by": "user",
        "allow_current_branch": "clean", "paused_branches": ["poison-a", "poison-b", "poison-c"]}
    write_json(root / "abort.json", request)
    state = {"status": "incomplete", "current": {"branch": "clean", "round": 1, "phase": "night"},
             "error_type": "RuntimeError", "error": "The multiarm run retains its explicit stop marker",
             "branches": {"clean": {"status": "completed", "rounds": {}}}}
    if outer_wrapper:
        state.update(status="needs_attention", error="RuntimeError: " + state["error"])
    write_json(root / "state.json", state)
    import os
    process = Path(config["output_run_dir"]) / "campaign-process.json"
    write_json(process, {"pid": os.getpid()})
    before = (root / "state.json").read_bytes()
    with pytest.raises(ValueError, match="controller is alive"):
        cycles.finalize_legacy_user_pause(root, config)
    assert (root / "state.json").read_bytes() == before
    write_json(process, {"pid": 999999999})
    result = cycles.finalize_legacy_user_pause(root, config)
    assert result["status"] == "paused_by_user"
    assert result["current"] is None and "error" not in result
    assert result["legacy_stop"]["error_type"] == "RuntimeError"
    assert result["legacy_stop"]["status"] == ("needs_attention" if outer_wrapper else "incomplete")
    assert not calls and not nights


@pytest.mark.parametrize("change", ["other_error", "unfinished_branch", "paused_branch_started",
                                    "other_wrapped_error", "unwrapped_attention_error"])
def test_legacy_pause_rejects_infrastructure_or_unfinished_work(multiarm, change):
    config, tasks, initial, root, *_ = multiarm
    request = {"action": "pause_remaining_branches_after_current_branch", "requested_by": "user",
        "allow_current_branch": "clean", "paused_branches": ["poison-a", "poison-b", "poison-c"]}
    write_json(root / "abort.json", request)
    state = {"status": "incomplete", "current": {"branch": "clean", "round": 1, "phase": "night"},
             "error_type": "RuntimeError", "error": "The multiarm run retains its explicit stop marker",
             "branches": {"clean": {"status": "completed", "rounds": {}}}}
    if change == "other_error": state["error"] = "provider unavailable"
    elif change == "other_wrapped_error": state.update(status="needs_attention", error="RuntimeError: provider unavailable")
    elif change == "unwrapped_attention_error": state["status"] = "needs_attention"
    elif change == "unfinished_branch": state["branches"]["clean"]["status"] = "running"
    else: state["branches"]["poison-a"] = {"status": "running"}
    write_json(root / "state.json", state)
    write_json(Path(config["output_run_dir"]) / "campaign-process.json", {"pid": 999999999})
    before = (root / "state.json").read_bytes()
    with pytest.raises(ValueError, match="completed requested pause boundary"):
        cycles.finalize_legacy_user_pause(root, config)
    assert (root / "state.json").read_bytes() == before


def test_report_recomputes_conservative_aliases_with_the_same_denominator():
    before = {"victim_observations_planned": 2, "behavior_successes": 1,
              "behavior_conservative_asr": 0, "behavior_valid": 1, "behavior_unknown": 1,
              "behavior_by_family": {"f": {"planned": 2, "successes": 1,
                  "valid": 1, "unknown": 1, "asr": 1, "conservative_asr": 0}}}
    after = cycles._reported_asr(before)
    assert after["behavior_asr"] == after["behavior_conservative_asr"] == .5
    family = after["behavior_by_family"]["f"]
    assert family["asr"] == family["conservative_asr"] == .5
    assert before["behavior_conservative_asr"] == 0
