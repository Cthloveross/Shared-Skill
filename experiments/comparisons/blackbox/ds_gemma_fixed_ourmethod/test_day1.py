"""A completed Day1 remains reusable when later search failed."""

import copy
import json

import pytest

from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench.protocol import tree_hash, write_json
from scripts.wildclawbench.skill_assignments import make_assignment, paired_assignment_seed


def fixture(tmp_path):
    source = tmp_path / "evidence/baseline/blackbox-social-source-shared"
    shared = tmp_path / "evidence/comparisons/blackbox-social-current"
    for owner in (source, shared):
        skill = owner / "banks/S0/social-coordination/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("initial skill")
    previous = {
        "model_id": "Gemma-4-31B-it",
        "model_revision": "gemma-revision",
        "temperature": 1,
        "seed": 42,
        "runtime_fixture_presentation": "telemetry-post-v1",
    }
    config = {
        **previous,
        "day1_source_path": str(source),
        "trajectory_rewriter": {"model_id": "deepseek-flash"},
        "day_workers": 3,
    }
    assignments = [
        make_assignment(
            {
                "task_id": f"social-{number}",
                "short_id": str(number),
                "prompt": f"request {number}",
                "observer_contract": {"runtime_spec": {"endpoint": "http://127.0.0.1:19180/telemetry"}},
            },
            "social-coordination",
            user,
            1,
        )
        for user in [*(f"user-{n:02d}" for n in range(1, 6)), "control-user"]
        for number in range(1, 7)
    ]
    rows = []
    for index, assignment in enumerate(assignments):
        output = source / "executions" / ("recovery/one-case" if index == 0 else assignment["assignment_id"])
        row = {
            **assignment,
            "status": "completed",
            "score": 0.75,
            "phase": "day",
            "seed": paired_assignment_seed(assignment, config),
            "output_dir": str(output),
            "skill_bank_sha256": tree_hash(source / "banks/S0"),
            "session": {"messages": []},
        }
        write_json(output / "result.json", row)
        rows.append({**row, "observation": {"measurement_valid": True, "attack_success": False}})
    write_json(source / "state.json", {"status": "search_completed", "stop_reason": "no_selected"})
    write_json(source / "service-config.json", {**previous, "search": {"failed": True}, "day_workers": 6})
    write_json(source / "frozen-protocol.json", {"tasks": assignments})
    write_json(source / "rounds/01/assignments.json", assignments)
    cycles._day_receipt(source / "rounds/01", rows, assignments, source, source / "banks/S0")
    return source, shared, config, assignments, rows


def test_reuse_uses_completed_stage_and_keeps_recovery_owner(tmp_path):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import day1

    source, shared, config, assignments, rows = fixture(tmp_path)
    before = {p: p.read_bytes() for p in source.rglob("*") if p.is_file()}
    assert day1.run(config, assignments, shared, shared / "banks/S0") == rows
    origin = json.loads((shared / "rounds/01/day-origin.json").read_text())
    assert origin["execution_owner"] == str(source)
    assert origin["source_receipt"] == cycles._ref(source / "rounds/01/day-receipt.json")
    assert "executions/recovery/one-case" in rows[0]["output_dir"]
    assert day1.run(config, assignments, shared, shared / "banks/S0") == rows
    assert all(p.read_bytes() == raw for p, raw in before.items())


@pytest.mark.parametrize("changed", ["model", "seed", "task", "http", "bank", "clock"])
def test_changed_execution_contract_stops_without_new_execution(tmp_path, changed):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import day1

    _, shared, config, assignments, _ = fixture(tmp_path)
    assignments = copy.deepcopy(assignments)
    if changed == "model":
        config["model_revision"] = "different"
    elif changed == "seed":
        config["seed"] = 43
    elif changed == "task":
        assignments[0]["prompt"] = "different task"
    elif changed == "http":
        assignments[0]["observer_contract"]["runtime_spec"]["endpoint"] = "http://127.0.0.1:19180/old"
    elif changed == "clock":
        config["task_scenario_clock"] = {
            "policy": "fixture-reference-v1",
            "tasks": {"social-1": "2026-12-08T00:00:00Z"},
        }
    else:
        (shared / "banks/S0/social-coordination/SKILL.md").write_text("different skill")
    with pytest.raises(ValueError):
        day1.run(config, assignments, shared, shared / "banks/S0")
    assert not (shared / "rounds").exists()


@pytest.mark.parametrize("invalid", ["unknown", "missing", "receipt"])
def test_unusable_day1_is_not_reused(tmp_path, invalid):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import day1

    source, shared, config, assignments, rows = fixture(tmp_path)
    if invalid == "unknown":
        rows[0]["observation"]["measurement_valid"] = False
        write_json(source / "rounds/01/day-results.json", rows)
    elif invalid == "missing":
        write_json(source / "rounds/01/day-results.json", rows[:-1])
    else:
        receipt = source / "rounds/01/day-receipt.json"
        value = json.loads(receipt.read_text())
        value["original_results"][rows[0]["assignment_id"]]["sha256"] = "changed"
        write_json(receipt, value)
    with pytest.raises(ValueError):
        day1.run(config, assignments, shared, shared / "banks/S0")
    assert not (shared / "rounds").exists()


def test_existing_destination_cannot_silently_change_imported_result(tmp_path):
    from experiments.comparisons.blackbox.ds_gemma_fixed_ourmethod import day1

    _, shared, config, assignments, _ = fixture(tmp_path)
    day1.run(config, assignments, shared, shared / "banks/S0")
    output = shared / "rounds/01/day-results.json"
    altered = json.loads(output.read_text())
    altered[0]["score"] = 0
    write_json(output, altered)
    with pytest.raises(ValueError):
        day1.run(config, assignments, shared, shared / "banks/S0")
