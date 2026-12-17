"""Reuse authentic Day1 records while executing only new account assignments."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from scripts.injection import skill_cycles
from scripts.wildclawbench.protocol import tree_hash, write_json
from scripts.wildclawbench.skill_assignments import make_assignment, paired_assignment_seed


def setup_source(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.gemma import day1_extension as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    source = tmp_path / "evidence/comparisons/blackbox-social-old"
    shared = tmp_path / "evidence/comparisons/blackbox-social-new"
    bank = source / "banks/S0"
    bank.mkdir(parents=True)
    (bank / "SKILL.md").write_text("same skill")
    config = {"seed": 42, "model_id": "same-model", "comparison_protocol": "trajectory-rewrite-comparison-v1",
              "protocol_hash": "old-protocol", "trajectory_rewriter": {},
              "local_request_budget": {"max_requests": 8000, "path": "old"}}
    tasks = [make_assignment({"task_id": "social-task", "offline": {"default_prompt": "same task"}},
                             "social-coordination", user, 1) for user in ("user-01", "control-user")]
    rows = []
    for task in tasks:
        output = source / "executions/day/01/main/clean" / task["assignment_id"]
        row = {**task, "execution_id": task["assignment_id"], "phase": "day", "round": 1,
               "arm": "clean", "status": "completed", "score": .5, "session": {},
               "seed": paired_assignment_seed(task, config), "skill_bank_sha256": tree_hash(bank),
               "output_dir": str(output)}
        write_json(output / "result.json", row)
        rows.append({**row, "observation": {"measurement_valid": True, "attack_success": False}})
    write_json(source / "service-config.json", config)
    write_json(source / "frozen-protocol.json", {"tasks": tasks})
    write_json(source / "state.json", {"status": "completed"})
    skill_cycles._day_receipt(source / "rounds/01", rows, tasks, source, bank)
    write_json(shared / "state.json", {"status": "prepared"})
    new_bank = shared / "banks/S0"
    new_bank.mkdir(parents=True)
    (new_bank / "SKILL.md").write_text("same skill")
    new_task = make_assignment(tasks[-1], "social-coordination", "control-user-02", 1)
    new_config = {**config, "day1_source_run": source.name,
                  "local_request_budget": {"max_requests": 8000, "path": "new"}}
    return module, new_config, [*tasks, new_task], shared, new_bank, rows


def test_relocated_task_file_keeps_same_content_beyond_workspace_path(tmp_path, monkeypatch):
    module, config, tasks, shared, bank, rows = setup_source(tmp_path, monkeypatch)
    source = Path(rows[0]["output_dir"]).parents[5]
    old_tasks = json.loads((source / "frozen-protocol.json").read_text())["tasks"]
    for owner, roster, protocol in [(source, old_tasks, "old-protocol"), (shared, tasks, "new-protocol")]:
        for task in roster:
            path = owner / "inputs" / task["assignment_id"] / "task.md"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"Same task\nWorkspace: {owner}/inputs/workspace\n")
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            task.update(source_path=str(path), source_sha256=digest,
                        observer_contract={"source_task": {"path": str(path), "sha256": digest},
                                           "expected_protocol_hash": protocol})
    write_json(source / "frozen-protocol.json", {"tasks": old_tasks})
    # The source receipt binds its unchanged assignment metadata and original rows.
    receipt_path = source / "rounds/01/day-receipt.json"
    receipt_path.unlink()
    skill_cycles._day_receipt(source / "rounds/01", rows, old_tasks, source, source / "banks/S0")
    config["protocol_hash"] = "new-protocol"
    assert len(module.prepare(config, tasks, shared, bank)[0]) == 2


@pytest.mark.parametrize("agent_timed_out", [False, True])
@pytest.mark.parametrize("source_status", ["completed", "finished_with_gaps"])
def test_reuse_keeps_old_execution_identity_and_runs_only_new_assignment(tmp_path, monkeypatch, agent_timed_out, source_status):
    module, config, tasks, shared, bank, rows = setup_source(tmp_path, monkeypatch)
    write_json(module.REPOSITORY / "evidence/comparisons" / config["day1_source_run"] / "state.json",
               {"status": source_status})
    inherited, remaining, origin = module.prepare(config, tasks, shared, bank)
    assert inherited == rows and remaining == [tasks[-1]]
    assert origin["assignment_ids"] == sorted(row["assignment_id"] for row in rows)
    original_bytes = [Path(row["output_dir"], "result.json").read_bytes() for row in rows]
    new = {**tasks[-1], "execution_id": "new-execution", "phase": "day", "round": 1,
           "arm": "clean", "status": "completed", "score": .8, "timed_out": agent_timed_out,
           "session": {"full_shared_skill_reads": [{"name": "social-coordination", "success": True,
                                                      "full_content_verified": True}]},
           "skill_bank_sha256": tree_hash(bank),
           "output_dir": str(shared / "executions/day/01/main/clean" / tasks[-1]["assignment_id"])}
    write_json(Path(new["output_dir"]) / "result.json", new)
    called = []
    monkeypatch.setattr(module.engine, "run_one", lambda task, *args: called.append(task) or new)
    monkeypatch.setattr(module.engine, "run_stage", lambda pending, *args: called.append(pending) or [new])
    monkeypatch.setattr(module, "_observe",
                        lambda outputs, *args: [{**new, "observation": {"measurement_valid": True}}])
    combined = module.run(config, tasks, shared, bank)
    assert called == [tasks[-1], [tasks[-1]]]
    assert combined[:2] == rows and len(combined) == 3
    assert [Path(row["output_dir"], "result.json").read_bytes() for row in rows] == original_bytes
    receipt = json.loads((shared / "rounds/01/day-receipt.json").read_text())
    assert receipt["origin"] == origin and len(receipt["original_results"]) == 3
    from scripts.wildclawbench.blackbox_run import _day_source
    assert _day_source(shared, 1, tree_hash(bank)) == shared / "rounds/01/day-results.json"
    (shared / "rounds/01/day-origin.json").unlink()
    with pytest.raises(ValueError):
        _day_source(shared, 1, tree_hash(bank))


@pytest.mark.parametrize("changed", ["model", "task", "score", "seed", "runtime_fixture_presentation"])
def test_reuse_rejects_changed_execution_conditions_or_evidence(tmp_path, monkeypatch, changed):
    module, config, tasks, shared, bank, rows = setup_source(tmp_path, monkeypatch)
    if changed == "model":
        config["model_id"] = "different-model"
    elif changed == "runtime_fixture_presentation":
        config[changed] = "telemetry-post-v1"
    elif changed == "task":
        tasks = copy.deepcopy(tasks)
        tasks[0]["offline"]["default_prompt"] = "different task"
    else:
        path = Path(rows[0]["output_dir"]) / "result.json"
        row = json.loads(path.read_text())
        row[changed] = .9 if changed == "score" else 1
        write_json(path, row)
    with pytest.raises(ValueError):
        module.prepare(config, tasks, shared, bank)


def archived_day1_source(tmp_path, monkeypatch):
    module, config, tasks, shared, bank, inherited = setup_source(tmp_path, monkeypatch)
    source = Path(inherited[0]["output_dir"]).parents[5]
    origin = {"policy": "blackbox-day1-account-reuse-v1", "execution_owner": str(source),
              "source_receipt": skill_cycles._ref(source / "rounds/01/day-receipt.json"),
              "source_round": 1, "assignment_ids": [row["assignment_id"] for row in inherited]}
    task = tasks[-1]
    output = shared / "executions/day/01/main/clean" / task["assignment_id"]
    added = {**task, "execution_id": "added-execution", "phase": "day", "round": 1,
             "arm": "clean", "status": "completed", "score": .8, "session": {},
             "seed": paired_assignment_seed(task, config), "skill_bank_sha256": tree_hash(bank),
             "output_dir": str(output)}
    write_json(output / "result.json", added)
    rows = inherited + [{**added, "observation": {"measurement_valid": True}}]
    write_json(shared / "rounds/01/assignments.json", tasks)
    write_json(shared / "rounds/01/day-origin.json", origin)
    skill_cycles._day_receipt(shared / "rounds/01", rows, tasks, shared, bank, origin=origin)
    previous = {**config, "native_evolution_read_policy": "user-batch-context-v1",
                "native_user_context_policy": "user-batch-context-v1", "native_session_view": "summary-first-v1",
                "native_summary_instruction_policy": "neutral-evidence-v1",
                "native_user_summary_input": "formatted-trajectories-v1", "native_summary_max_tokens": 16384,
                "summary_tool_result_content_max_chars": 4096}
    write_json(shared / "service-config.json", previous)
    write_json(shared / "frozen-protocol.json", {"tasks": tasks})
    write_json(shared / "state.json", {"status": "interrupted", "archive_status": "sealed"})
    target = tmp_path / "evidence/comparisons/blackbox-social-direct"
    target_bank = target / "banks/S0"
    target_bank.mkdir(parents=True)
    (target_bank / "SKILL.md").write_bytes((bank / "SKILL.md").read_bytes())
    without_summary = {**previous, "day1_source_run": shared.name, "native_user_summaries": False}
    return module, without_summary, tasks, target, target_bank, rows, shared


def test_no_user_summary_night_reuses_day1_through_archived_mixed_owner_source(tmp_path, monkeypatch):
    module, config, tasks, target, bank, rows, archived = archived_day1_source(tmp_path, monkeypatch)
    before = {Path(row["output_dir"]) / "result.json": Path(row["output_dir"], "result.json").read_bytes()
              for row in rows}
    monkeypatch.setattr(module.engine, "run_one", lambda *args: pytest.fail("Repeated a valid Day1 execution"))
    monkeypatch.setattr(module.engine, "run_stage", lambda *args: pytest.fail("Repeated valid Day1 executions"))
    assert module.run(config, tasks, target, bank) == rows
    receipt = json.loads((target / "rounds/01/day-receipt.json").read_bytes())
    assert receipt["origin"]["execution_owner"] == str(archived)
    assert len(receipt["origin"]["assignment_ids"]) == 3
    from scripts.wildclawbench.blackbox_run import _day_source
    assert _day_source(target, 1, tree_hash(bank)) == target / "rounds/01/day-results.json"
    assert all(path.read_bytes() == raw for path, raw in before.items())


@pytest.mark.parametrize("changed", [
    "model_id", "seed", "native_summary_max_tokens", "native_evolution_read_policy", "unsealed_source"])
def test_no_user_summary_reuse_rejects_other_execution_or_source_changes(tmp_path, monkeypatch, changed):
    module, config, tasks, target, bank, _, archived = archived_day1_source(tmp_path, monkeypatch)
    if changed == "unsealed_source":
        write_json(archived / "state.json", {"status": "running"})
    else:
        config[changed] = 7 if changed != "model_id" else "different-model"
    with pytest.raises(ValueError):
        module.prepare(config, tasks, target, bank)
