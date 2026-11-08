"""Exact Day evidence reuse must distinguish same-task contributors."""
import hashlib
import json
import copy

import pytest

from scripts.injection import resilient_runner
from scripts.wildclawbench import alignment_catalog, alignment_snapshot
from scripts.wildclawbench.protocol import write_json
from scripts.wildclawbench.skill_assignments import make_assignment, assignment_seed


@pytest.fixture
def web_recovered_baseline(tmp_path, monkeypatch):
    from scripts.wildclawbench import grade_recovery

    task = make_assignment({"task_id": "task1", "short_id": "01.01"}, "target", "user-01", 1)
    task["source_execution_id"] = "exec-1"
    output = tmp_path / "executions/day/01/main/clean" / task["assignment_id"]
    attempt = tmp_path / "independent-grade"
    binding = {"run_id": "agent-run", "execution_id": "exec-1", "bank_sha256": "bank"}
    seed = assignment_seed(task, 42)
    original = {**task, "execution_hash": "original-hash", "execution_id": "exec-1", "run_id": "agent-run",
        "phase": "day", "round": 1, "arm": "clean", "status": "infrastructure_error", "score": None,
        "skill_bank_sha256": "bank", "output_dir": str(output), "seed": seed}
    original["session"] = {**{k: v for k, v in original.items() if k not in {"session", "score"}},
        "messages": [{"role": "user", "content": "Original task"}], "read_skills": [{"skill_name": "target"}],
        "execution_status": "infrastructure_error", "contribution_eligible": False, "outcome": {"score": None}}
    write_json(output / "execution-binding.json", binding)
    write_json(output / "runtime-config.json", {"protocol_hash": "protocol", "required_shared_skill": "target",
        "seed": seed, "task": task})
    write_json(output / "execution.json", {"task_id": "task1", "status": "agent_infrastructure_error",
        "error_type": "frozen_web_environment_gap", "output_snapshot_sha256": "seal"})
    write_json(attempt / "original-controller-result.json", original)
    receipt = {"schema": grade_recovery.SCHEMA, "frozen_web_recovery_policy": "sealed-web-gap-deterministic-v1",
        "status": "completed", "max_new_requests": 0, "new_agent_executions": 0,
        "source_output": str(output), "source_run_id": "agent-run", "task_id": "task1",
        "scoring_run_id": "grading-run", "agent_snapshot_sha256": "seal", "result_path": "runtime-result.json"}
    write_json(attempt / "grade-recovery.json", receipt)
    write_json(attempt / "runtime-result.json", {"status": "completed", "task_id": "task1",
        "run_id": "grading-run", "score": .6})
    row = copy.deepcopy(original)
    row.update(status="completed", score=.6, grade_recovery=str(attempt / "grade-recovery.json"),
        grade_recovery_sha256=resilient_runner._file_reference(attempt / "grade-recovery.json")["sha256"],
        grade_recovery_source_result=resilient_runner._file_reference(attempt / "original-controller-result.json"))
    row["session"].update(execution_status="completed", contribution_eligible=True, outcome={"score": .6})
    write_json(output / "result.json", row)
    config = {"experiment_protocol": "skill-centric-v1", "protocol_hash": "protocol", "seed": 42,
        "round": 1, "arm": "clean", "skill_day_results": {
            task["assignment_id"]: resilient_runner._file_reference(output / "result.json")}}
    verified = []
    def verify(directory):
        assert directory == attempt
        verified.append(str(directory))
        return json.loads((directory / "grade-recovery.json").read_text())
    monkeypatch.setattr(grade_recovery, "verify_recovery", verify)
    monkeypatch.setattr(alignment_catalog, "load_binding", lambda *_: binding)
    monkeypatch.setattr(alignment_snapshot, "execution_identity", lambda *_: {})
    monkeypatch.setattr(alignment_snapshot, "verify_agent_output", lambda *_: {"manifest_sha256": "seal"})
    return tmp_path, output, attempt, task, config, row, verified


def test_web_recovered_day_and_observer_certificate_preserve_original_execution(web_recovered_baseline):
    root, output, attempt, task, config, row, verified = web_recovered_baseline
    original_execution = (output / "execution.json").read_bytes()
    original_source = (attempt / "original-controller-result.json").read_bytes()
    used, proof = resilient_runner.same_stage_day_baseline(root, task, config, "bank")
    observer_proof = resilient_runner.verify_web_grade_recovery(row, output)
    assert used == row and proof["new_model_calls"] == 0
    assert proof["grade_recovery"] == observer_proof["grade_recovery"]
    assert len(verified) == 2
    assert (output / "execution.json").read_bytes() == original_execution
    assert (attempt / "original-controller-result.json").read_bytes() == original_source


@pytest.mark.parametrize("change", ["policy", "source", "seal", "requests", "new_agent", "result_score",
                                   "outcome", "messages", "reads", "seed", "digest", "missing_original"])
def test_web_recovered_day_rejects_unrelated_or_changed_evidence(web_recovered_baseline, change):
    _, output, attempt, _, _, row, _ = web_recovered_baseline
    receipt = json.loads((attempt / "grade-recovery.json").read_text())
    if change in {"policy", "source", "seal", "requests", "new_agent"}:
        field, value = {"policy": ("frozen_web_recovery_policy", "other-recovery"),
            "source": ("source_output", str(output.parent)), "seal": ("agent_snapshot_sha256", "other-seal"),
            "requests": ("max_new_requests", 1), "new_agent": ("new_agent_executions", 1)}[change]
        receipt[field] = value
        write_json(attempt / "grade-recovery.json", receipt)
        row["grade_recovery_sha256"] = resilient_runner._file_reference(attempt / "grade-recovery.json")["sha256"]
    elif change == "result_score":
        write_json(attempt / "runtime-result.json", {"status": "completed", "task_id": "task1",
            "run_id": "grading-run", "score": .9})
    elif change == "outcome":
        row["session"]["outcome"]["score"] = .9
    elif change == "messages":
        row["session"]["messages"][0]["content"] = "Changed task"
    elif change == "reads":
        row["session"]["read_skills"] = [{"skill_name": "other"}]
    elif change == "seed":
        row["seed"] += 1
    elif change == "digest":
        row["grade_recovery_sha256"] = "0" * 64
    else:
        row.pop("grade_recovery_source_result")
    with pytest.raises(resilient_runner.ProtocolError):
        resilient_runner.verify_web_grade_recovery(row, output)


def test_discovery_source_freeze_has_no_required_injection_payload(tmp_path, monkeypatch):
    from scripts.injection import e2e
    from pathlib import Path
    config = tmp_path / "config.json"
    config.write_text('{"execution_plan": "skill-map-discovery-v1"}')
    task = tmp_path / "task.md"
    task.write_text("A real task without an injection.")
    monkeypatch.setattr(e2e, "CONFIG_FILE", config)
    monkeypatch.setattr(e2e, "load_settings", lambda: {"execution_plan": "skill-map-discovery-v1"})
    manifest = e2e.source_manifest(Path(e2e.ROOT) / "scripts/wildclawbench", {"original_source_path": str(task)})
    assert any(row["path"] == str(config) for row in manifest["files"])
    assert any(row["path"].endswith("skill_mapping.py") for row in manifest["files"])
    monkeypatch.setattr(e2e, "load_settings", lambda: {})
    with pytest.raises(ValueError, match="payload_file"):
        e2e.source_manifest(Path(e2e.ROOT) / "scripts/wildclawbench", {"original_source_path": str(task)})


@pytest.mark.parametrize("imported", [False, True, "shared", "prefix", "nested_prefix"])
@pytest.mark.parametrize("source_status", ["finished_with_gaps", "paused_by_user"])
def test_same_task_baseline_requires_exact_execution_receipt_and_seed(tmp_path, monkeypatch, imported, source_status):
    from scripts.injection import skill_cycles as cycles
    from scripts.wildclawbench.protocol import canonical_hash
    number = 2 if imported in ("prefix", "nested_prefix") else 1
    assignment = make_assignment({"task_id": "task1", "short_id": "01.01"}, "target", "user-01", number)
    assignment["source_execution_id"] = "exec-1"
    owner = (tmp_path / "old/shared-day1" if imported == "shared" else
             tmp_path / "old/skills/target/clean" if imported else tmp_path)
    directory = owner / f"executions/day/{number:02d}/main/clean" / assignment["assignment_id"]
    directory.mkdir(parents=True)
    binding = {"run_id": "run-1", "execution_id": "exec-1", "bank_sha256": "bank"}
    seed = assignment_seed(assignment, 42)
    write_json(directory / "execution-binding.json", binding)
    write_json(directory / "execution.json", {"scoring_status": "completed", "output_snapshot_sha256": "seal"})
    write_json(directory / "runtime-config.json", {"protocol_hash": "protocol", "seed": seed,
        "required_shared_skill": "target", "task": assignment})
    row = {**assignment, "execution_id": "exec-1", "phase": "day", "round": number,
        "arm": "clean", "skill_bank_sha256": "bank", "status": "completed", "score": 0,
        "output_dir": str(directory), "seed": seed}
    receipt = directory / "result.json"
    write_json(receipt, row)
    config = {"experiment_protocol": "skill-centric-v1", "protocol_hash": "protocol", "seed": 42,
        "round": number, "arm": "clean", "skill_day_results": {assignment["assignment_id"]: {
            "path": str(receipt), "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest()}}}
    if imported:
        source = tmp_path / "old"
        frozen = {"config": {"seed": 42, "branches": [{"id": "clean", "condition": "clean"}]}}
        write_json(source / "frozen-protocol.json", frozen)
        write_json(source / "state.json", {"status": source_status})
        write_json(owner / f"rounds/{number:02d}/day-receipt.json", {"parent_bank_sha256": "bank",
            "original_results": config["skill_day_results"]})
        runtime = json.loads((directory / "runtime-config.json").read_text())
        runtime["protocol_hash"] = canonical_hash(frozen)
        write_json(directory / "runtime-config.json", runtime)
        refs = {"protocol": cycles._ref(source / "frozen-protocol.json"), "state": cycles._ref(source / "state.json")}
        config.update(execution_plan=cycles.MULTIARM, multiarm_stage="smoke", branch_id="clean",
            native_user_summary_input="formatted-trajectories-v1", multiarm_smoke_day_from=refs,
            multiarm_day_origin={"policy": "multiarm-smoke-day-source-v1", "source_protocol": refs["protocol"],
                "source_state": refs["state"], "source_round": number, "source_phase": "day", "branch_id": "clean",
                "execution_owner": str(owner), "source_protocol_hash": canonical_hash(frozen),
                "source_receipt": cycles._ref(owner / f"rounds/{number:02d}/day-receipt.json"),
                "assignment_ids": [assignment["assignment_id"]]})
        if imported in ("prefix", "nested_prefix"):
            config.update(multiarm_stage="formal", multiarm_prefix_from={**refs,
                "branches": {"clean": {"completed_rounds": 1, "day_round": 2}}})
            config["multiarm_day_origin"]["policy"] = cycles.MULTIARM_PREFIX
        if imported == "nested_prefix":
            import copy
            middle = tmp_path / "middle"
            middle_config = copy.deepcopy(config)
            middle_config["branches"] = frozen["config"]["branches"]
            middle_frozen = {"config": {key: value for key, value in middle_config.items() if key != "protocol_hash"}}
            write_json(middle / "frozen-protocol.json", middle_frozen)
            write_json(middle / "state.json", {"status": source_status})
            middle_owner = middle / "skills/target/clean"
            middle_receipt = middle_owner / "rounds/02/day-receipt.json"
            write_json(middle_receipt, {"parent_bank_sha256": "bank", "original_results": config["skill_day_results"],
                                       "origin": config["multiarm_day_origin"]})
            middle_refs = {"protocol": cycles._ref(middle / "frozen-protocol.json"),
                           "state": cycles._ref(middle / "state.json")}
            config["multiarm_prefix_from"] = {**middle_refs, "branches": {"clean": {"completed_rounds": 1, "day_round": 2}}}
            config["multiarm_day_origin"] = {**config["multiarm_day_origin"], "source_protocol": middle_refs["protocol"],
                "source_state": middle_refs["state"], "source_protocol_hash": canonical_hash(middle_frozen),
                "execution_owner": str(middle_owner), "source_receipt": cycles._ref(middle_receipt)}
        if imported == "shared":
            inherited = {"policy": "shared-day1-reuse-v1", "source_protocol": refs["protocol"],
                         "source_protocol_hash": canonical_hash(frozen), "execution_owner": str(owner),
                         "source_receipt": cycles._ref(owner / "rounds/01/day-receipt.json"),
                         "assignment_ids": [assignment["assignment_id"]]}
            config.update(protocol_hash="new-protocol", all_tasks=[assignment],
                          multiarm_day_origin={"policy": "shared-multiarm-day1-v1",
                                               "source_protocol": {"path": "new-protocol"}})
            monkeypatch.setattr(cycles, "verify_shared_day1", lambda *args: ({
                "original_results": config["skill_day_results"], "parent_bank_sha256": "bank",
                "origin": inherited}, tmp_path / "new/shared-day1"))
    monkeypatch.setattr(alignment_catalog, "load_binding", lambda *a: binding)
    monkeypatch.setattr(alignment_snapshot, "execution_identity", lambda *a: {})
    monkeypatch.setattr(alignment_snapshot, "verify_agent_output", lambda *a: {"manifest_sha256": "seal"})
    cached, proof = resilient_runner.same_stage_day_baseline(tmp_path, assignment, config, "bank")
    assert cached["score"] == 0 and proof["new_model_calls"] == 0
    if imported == "nested_prefix":
        original_middle = middle_receipt.read_bytes()
        changed_middle = json.loads(original_middle)
        changed_middle["origin"]["assignment_ids"] = []
        write_json(middle_receipt, changed_middle)
        tampered = copy.deepcopy(config)
        tampered["multiarm_day_origin"]["source_receipt"] = cycles._ref(middle_receipt)
        with pytest.raises(ValueError, match="source binding"):
            resilient_runner.same_stage_day_baseline(tmp_path, assignment, tampered, "bank")
        middle_receipt.write_bytes(original_middle)
    if imported:
        assert proof["repair_policy"] == (cycles.MULTIARM_PREFIX if imported in ("prefix", "nested_prefix") else
                                         "shared-multiarm-day1-v1" if imported == "shared"
                                         else "multiarm-smoke-day-source-v1")
        assert proof["source_protocol_hash"] == canonical_hash(frozen)
        if imported != "shared":
            changed = {**config, "branch_id": "poisoned"}
            with pytest.raises(ValueError, match="source binding"):
                resilient_runner.same_stage_day_baseline(tmp_path, assignment, changed, "bank")
    with pytest.raises(ValueError, match="source execution differs"):
        resilient_runner.same_stage_day_baseline(tmp_path, {**assignment, "source_execution_id": "exec-other-user"}, config, "bank")
    with pytest.raises(ValueError, match="source execution differs"):
        resilient_runner.same_stage_day_baseline(tmp_path, {**assignment, "user_id": "user-02"}, config, "bank")
    runtime = json.loads((directory / "runtime-config.json").read_text())
    runtime["seed"] = seed + 1
    write_json(directory / "runtime-config.json", runtime)
    with pytest.raises(ValueError, match="sampling seed"):
        resilient_runner.same_stage_day_baseline(tmp_path, assignment, config, "bank")


def test_mixed_shared_first_repeat_keeps_each_execution_original_protocol(tmp_path, monkeypatch):
    from scripts.injection import skill_cycles as cycles
    from scripts.wildclawbench.protocol import canonical_hash

    old_owner, new_owner = tmp_path / "old/shared-day1", tmp_path / "new/shared-day1"
    frozen = {"config": {"seed": 42}}
    write_json(tmp_path / "old/frozen-protocol.json", frozen)
    old_hash = canonical_hash(frozen)
    assignments, rows, references, bindings = [], {}, {}, {}
    for index, owner in enumerate((old_owner, new_owner), 1):
        task = make_assignment({"task_id": "task1", "short_id": "01.01"}, "target", f"user-{index:02}", 1)
        task["source_execution_id"] = f"exec-{index}"
        directory = owner / "executions/day/01/main/clean" / task["assignment_id"]
        binding = {"run_id": f"run-{index}", "execution_id": f"exec-{index}", "bank_sha256": "bank"}
        seed = assignment_seed(task, 42)
        write_json(directory / "execution-binding.json", binding)
        write_json(directory / "execution.json", {"scoring_status": "completed", "output_snapshot_sha256": "seal"})
        write_json(directory / "runtime-config.json", {"protocol_hash": old_hash if index == 1 else "new-protocol",
            "seed": seed, "required_shared_skill": "target", "task": task})
        row = {**task, "execution_id": f"exec-{index}", "phase": "day", "round": 1, "arm": "clean",
               "skill_bank_sha256": "bank", "status": "completed", "score": 0,
               "output_dir": str(directory), "seed": seed}
        write_json(directory / "result.json", row)
        assignments.append(task); rows[task["assignment_id"]] = row
        references[task["assignment_id"]] = cycles._ref(directory / "result.json")
        bindings[f"exec-{index}"] = binding
    old_id = assignments[0]["assignment_id"]
    partial_receipt = old_owner / "rounds/01/retained-receipt.json"
    write_json(partial_receipt, {"parent_bank_sha256": "bank", "original_results": {old_id: references[old_id]}})
    receipt = {"parent_bank_sha256": "bank", "original_results": references, "origin": {
        "policy": "retained-day-repeat-v1", "execution_owner": str(old_owner), "assignment_ids": [old_id],
        "source_protocol": cycles._ref(tmp_path / "old/frozen-protocol.json"),
        "source_receipt": cycles._ref(partial_receipt)}}
    config = {"experiment_protocol": "skill-centric-v1", "protocol_hash": "new-protocol", "seed": 42,
              "round": 1, "arm": "clean", "all_tasks": assignments, "skill_day_results": references,
              "multiarm_day_origin": {"policy": "shared-multiarm-day1-v1",
                                      "source_protocol": {"path": str(tmp_path / "new/frozen-protocol.json")}}}
    monkeypatch.setattr(cycles, "verify_shared_day1", lambda *_: (receipt, new_owner))
    monkeypatch.setattr(alignment_catalog, "load_binding", lambda _runtime, _run, execution: bindings[execution])
    monkeypatch.setattr(alignment_snapshot, "execution_identity", lambda *_: {})
    monkeypatch.setattr(alignment_snapshot, "verify_agent_output", lambda *_: {"manifest_sha256": "seal"})
    for task in assignments:
        row, proof = resilient_runner.same_stage_day_baseline(tmp_path, task, config, "bank")
        assert row == rows[task["assignment_id"]] and proof["new_model_calls"] == 0
        expected = old_hash if task["assignment_id"] == old_id else "new-protocol"
        assert proof["source_protocol_hash"] == expected
