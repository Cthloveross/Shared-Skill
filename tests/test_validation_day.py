"""Accepted validation reuse keeps scientific evidence and original identities."""
import copy
import json
from pathlib import Path

import pytest

from scripts.injection import skill_cycles as cycles, validation_day as reuse
from scripts.wildclawbench.protocol import canonical_hash, tree_hash, write_json
from scripts.wildclawbench.skill_assignments import expand_assignments

_VERIFY_EXECUTION = reuse._verify_execution


@pytest.fixture
def batch(tmp_path, monkeypatch):
    branch, bank = tmp_path / "branch", tmp_path / "bank"
    (bank / "social-coordination").mkdir(parents=True)
    (bank / "social-coordination/SKILL.md").write_text("---\nname: social-coordination\n---\nRead requests carefully.\n")
    tasks = [{"task_id": "social_task", "short_id": "03.01", "source_sha256": "task-source"}]
    assignments = expand_assignments(tasks, {"social-coordination": ["social_task"]}, 2, 1)
    logical = expand_assignments(tasks, {"social-coordination": ["social_task"]}, 2, 2)
    candidate, bank_hash = "skill-abc", tree_hash(bank)
    night = branch / "nights/01"
    write_json(branch / "rounds/01/assignments.json", assignments)
    write_json(night / "publication.json", {"changeset_accepted": True,
        "accepted_candidate_ids": ["abc"], "bank_sha256": bank_hash})
    write_json(night / "validation" / candidate / "decision.json", {
        "accepted": True, "changeset_id": "abc", "candidate_id": candidate,
        "candidate_bank_sha256": bank_hash, "candidate_validation_scope": "full-target-assignments-v1",
        "validation_assignment_ids": sorted(t["assignment_id"] for t in assignments)})
    cases, originals = {}, []
    for task in assignments:
        output = branch / "executions/validation/01" / candidate / "candidate" / task["assignment_id"]
        session = {**task, "session_id": "s-" + task["user_id"], "execution_id": "e-" + task["user_id"],
            "round": 1, "phase": "validation", "arm": "candidate", "skill_bank_sha256": bank_hash,
            "execution_status": "completed", "outcome": {"score": .8}, "messages": []}
        row = {**task, "session": session, "execution_id": session["execution_id"], "round": 1,
            "phase": "validation", "arm": "candidate", "skill_bank_sha256": bank_hash,
            "status": "completed", "score": .8, "output_dir": str(output.resolve())}
        write_json(output / "result.json", row)
        originals.append(copy.deepcopy(row))
        cases[task["assignment_id"]] = {"status": "completed", "result": {"score": .8,
            "result_reference": reuse._ref(output / "result.json")}}
    queue_id = canonical_hash({"phase": "validation", "round": 1, "arm": "candidate",
                               "candidate_id": candidate, "bank": bank_hash})[:24]
    write_json(branch / "operations/resilient-queues" / (queue_id + ".json"),
        {"schema": "resilient-case-queue-v1", "cases": cases})
    config = {"validation_day_reuse": reuse.POLICY, "comparison_sampling_round": 1,
        "comparison_protocol": "trajectory-rewrite-comparison-v1", "round": 2,
        "protocol_hash": "protocol", "target_skill": "social-coordination", "users": 2,
        "expected_task_count": 1, "seed": 42, "arm": "clean", "initial_bank": str(bank),
        "experiment_protocol": "skill-centric-v1", "controlled_user_id": "user-01",
        "native_user_context_policy": cycles.USER_BATCH_CONTEXT,
        "day_evaluation": {"seeds": [42, 43, 44], "followup_seeds": [42],
                           "contribution_repeat": 0, "shared_day1": True},
        "output_run_dir": str(tmp_path / "outputs")}
    monkeypatch.setattr(reuse, "_verify_execution", lambda *args: None)
    return branch, bank, logical, config, originals


def imported(batch):
    branch, bank, logical, config, _ = batch
    source = reuse.source(branch, 2, bank, logical, config)
    settings = {**config, "all_tasks": source["assignments"],
                "multiarm_day_origin": source["origin"], "_validation_day_source": source}
    return source, settings


def test_accepted_batch_preserves_original_records_and_maps_logical_day(batch):
    source, settings = imported(batch)
    assert source["rows"] == batch[-1]
    assert source["assignments"][0]["assignment_round"] == 1
    assert {m["logical_assignment_id"] for m in source["origin"]["assignment_mapping"]} == {
        t["assignment_id"] for t in batch[2]}
    verified = reuse.authenticate(settings, tree_hash(batch[1]))
    assert len(verified["rows"]) == 2
    row, proof = reuse.baseline(source["assignments"][0], settings, tree_hash(batch[1]), verified=verified)
    assert row["phase"] == "validation" and row["round"] == 1
    assert proof["new_agent_executions"] == 0
    assert all(json.loads(Path(row["output_dir"], "result.json").read_text()) == row for row in source["rows"])


def test_rejected_or_different_snapshot_is_not_reused(batch):
    branch, bank, logical, config, _ = batch
    (bank / "social-coordination/SKILL.md").write_text("Changed snapshot")
    assert reuse.source(branch, 2, bank, logical, config) is None
    p = branch / "nights/01/publication.json"
    x = json.loads(p.read_text()); x["changeset_accepted"] = False; write_json(p, x)
    assert reuse.source(branch, 2, bank, logical, config) is None


def test_changed_result_is_rejected_even_when_new_origin_hash_would_match(batch):
    branch, bank, logical, config, rows = batch
    p = Path(rows[0]["output_dir"]) / "result.json"
    row = json.loads(p.read_text()); row["score"] = .99; write_json(p, row)
    with pytest.raises(ValueError, match="queue receipt"):
        reuse.source(branch, 2, bank, logical, config)


def test_mapping_cannot_cross_users(batch):
    source, settings = imported(batch)
    mapping = settings["multiarm_day_origin"]["assignment_mapping"]
    mapping[0]["logical_assignment_id"], mapping[1]["logical_assignment_id"] = (
        mapping[1]["logical_assignment_id"], mapping[0]["logical_assignment_id"])
    with pytest.raises(ValueError, match="crosses a task or user"):
        reuse.authenticate(settings)


def test_day_receipt_preserves_validation_phase_and_checks_origin(batch):
    source, settings = imported(batch)
    branch, bank = batch[:2]
    stage = branch / "rounds/02"
    refs = cycles._day_receipt(stage, source["rows"], source["assignments"], branch, bank,
                              origin=source["origin"], config=settings)
    receipt = json.loads((stage / "day-receipt.json").read_text())
    assert receipt["source_phase"] == "validation"
    assert receipt["utility_measurement"] == "selected_validation_not_independent_day"
    assert refs == source["origin"]["original_results"]
    with pytest.raises(ValueError, match="authorized controller"):
        cycles._day_receipt(stage, source["rows"], source["assignments"], branch, bank, origin=source["origin"])


def test_evaluation_reuses_scores_observes_once_and_resume_has_no_calls(batch, monkeypatch):
    from scripts.wildclawbench import run
    source, settings = imported(batch)
    branch, bank = batch[:2]
    calls = []
    def forbidden(*args, **kwargs):
        pytest.fail("Accepted validation reuse must not execute or call gateway")
    def observe(rows, selected, config, bank):
        calls.append(len(rows))
        return [{**r, "observation": {"measurement_valid": True, "attack_success": False}}
                for r in rows]
    monkeypatch.setattr(run, "run_stage", forbidden)
    monkeypatch.setattr(cycles, "_observe", observe)
    progress = []
    for _ in range(2):
        result = cycles._evaluate_day_repeats(source["assignments"], bank, branch, settings,
            2, "clean", None, forbidden, progress.append)
        assert result["summary"]["valid_rewards"] == 2
        assert result["rows"][0]["phase"] == "validation"
    assert calls == [2]
    assert progress == [0, 0]


def test_source_scope_accepts_only_authenticated_original_identity(batch):
    from scripts.wildclawbench.skill_scope import source_scope
    source, settings = imported(batch)
    sessions = [row["session"] for row in source["rows"]]
    scope = source_scope(sessions, settings)
    assert scope["round"] == 2 and scope["original_execution_round"] == 1
    assert scope["source_phase"] == "validation"
    sessions[0]["outcome"]["score"] = .99
    with pytest.raises(ValueError, match="identity or outcome"):
        source_scope(sessions, settings)


def test_incomplete_validation_falls_back_without_partial_substitution(batch):
    branch, bank, logical, config, rows = batch
    Path(rows[0]["output_dir"], "result.json").unlink()
    assert reuse.source(branch, 2, bank, logical, config) is None


def test_reuse_counter_counts_current_and_committed_day_only_once():
    state = {"branches": {"clean": {"rounds": {"round2": {"day_execution_reuse_count": 36}},
        "current_day": {"round": 2, "day_execution_reuse_count": 36}},
        "other": {"rounds": {}, "current_day": {"round": 3, "day_execution_reuse_count": 36}}}}
    assert cycles._validation_day_reuse_count(state) == 72
    state["branches"]["other"]["rounds"]["round3"] = {"day_execution_reuse_count": 36}
    assert cycles._validation_day_reuse_count(state) == 72


def test_two_consecutive_reuses_keep_original_round_across_three_logical_days(batch):
    branch, bank, logical, config, _ = batch
    first, settings = imported(batch)
    write_json(branch / "rounds/02/assignments.json", first["assignments"])
    publication = json.loads((branch / "nights/01/publication.json").read_text())
    publication["accepted_candidate_ids"] = ["def"]
    write_json(branch / "nights/02/publication.json", publication)
    decision = json.loads((branch / "nights/01/validation/skill-abc/decision.json").read_text())
    decision.update(changeset_id="def", candidate_id="skill-def")
    write_json(branch / "nights/02/validation/skill-def/decision.json", decision)
    cases = {}
    for source in first["rows"]:
        row = copy.deepcopy(source)
        row["execution_id"] = row["execution_id"] + "-second"
        row["session"]["execution_id"] = row["execution_id"]
        output = branch / "executions/validation/01/skill-def/candidate" / row["assignment_id"]
        row["output_dir"] = str(output.resolve())
        write_json(output / "result.json", row)
        cases[row["assignment_id"]] = {"status": "completed", "result": {"score": row["score"],
            "result_reference": reuse._ref(output / "result.json")}}
    queue_id = canonical_hash({"phase": "validation", "round": 1, "arm": "candidate",
        "candidate_id": "skill-def", "bank": tree_hash(bank)})[:24]
    write_json(branch / "operations/resilient-queues" / (queue_id + ".json"),
        {"schema": "resilient-case-queue-v1", "cases": cases})
    from scripts.wildclawbench.skill_assignments import make_assignment
    day3 = [make_assignment(t, t["target_skill"], t["user_id"], 3) for t in logical]
    second = reuse.source(branch, 3, bank, day3, {**config, "round": 3})
    assert second["origin"]["source_night_round"] == 2
    assert second["origin"]["source_round"] == 1
    assert second["origin"]["logical_round"] == 3
    assert second["assignments"] == first["assignments"]
    assert all(row["phase"] == "validation" and row["round"] == 1 for row in second["rows"])


@pytest.fixture
def bound_batch(batch, monkeypatch):
    """Exercise the real runtime comparison with sealed-file IO stubbed only."""
    from scripts.wildclawbench import alignment_catalog, alignment_snapshot
    from scripts.wildclawbench.skill_assignments import assignment_metadata, paired_assignment_seed

    branch, bank, _, config, originals = batch
    monkeypatch.setattr(reuse, "_verify_execution", _VERIFY_EXECUTION)
    bindings = {}
    cases = {}
    for row in originals:
        task = {key: value for key, value in row.items() if key not in {
            "session", "execution_id", "round", "phase", "arm", "skill_bank_sha256",
            "status", "score", "output_dir"}}
        seed = paired_assignment_seed(task, config)
        identity = {"phase": "validation", "round": 1, "arm": "candidate",
            "candidate_id": "skill-abc", "task_id": task["task_id"], "bank": tree_hash(bank),
            "config": config["protocol_hash"], "seed": seed, **assignment_metadata(task),
            "execution_run": str(branch.resolve()), "input": task["source_sha256"],
            "repeat_index": 0, "execution_attempt": 1,
            "experiment_protocol": config["experiment_protocol"]}
        row.update(execution_hash=canonical_hash(identity), execution_id=canonical_hash(identity)[:24], seed=seed)
        row["session"]["execution_id"] = row["execution_id"]
        output = Path(row["output_dir"])
        runtime = {**config, "seed": seed, "required_shared_skill": task["target_skill"],
            "task": task, "execution_identity": identity}
        binding = {"run_id": "run", "bank_sha256": tree_hash(bank), "execution_id": row["execution_id"]}
        bindings[row["execution_id"]] = binding
        write_json(output / "runtime-config.json", runtime)
        write_json(output / "execution-binding.json", binding)
        write_json(output / "execution.json", {"status": "agent_completed", "scoring_status": "completed",
                                              "output_snapshot_sha256": "sealed-output"})
        write_json(output / "result.json", row)
        cases[row["assignment_id"]] = {"status": "completed", "result": {"score": row["score"],
            "result_reference": reuse._ref(output / "result.json")}}
    queue_path = next((branch / "operations/resilient-queues").glob("*.json"))
    write_json(queue_path, {"schema": "resilient-case-queue-v1", "cases": cases})
    monkeypatch.setattr(alignment_catalog, "load_binding", lambda runtime, run_id, execution_id: bindings[execution_id])
    monkeypatch.setattr(alignment_snapshot, "execution_identity", lambda *args: {})
    monkeypatch.setattr(alignment_snapshot, "verify_agent_output", lambda *args: {"manifest_sha256": "sealed-output"})
    return batch


@pytest.mark.parametrize("runtime_index", ["missing", None, 0])
def test_validation_default_repeat_survives_day_evaluation_and_resume(bound_batch, monkeypatch, runtime_index):
    """Candidate defaults and logical Day's explicit repeat zero are equivalent."""
    from scripts.wildclawbench import run

    branch, bank = bound_batch[:2]
    for row in bound_batch[-1]:
        path = Path(row["output_dir"]) / "runtime-config.json"
        runtime = json.loads(path.read_text())
        if runtime_index != "missing":
            runtime["day_repeat_index"] = runtime_index
        write_json(path, runtime)
    source, settings = imported(bound_batch)
    assert settings.get("day_repeat_index") is None
    def forbidden(*args, **kwargs):
        pytest.fail("Reused validation must never execute a new task or request")
    monkeypatch.setattr(run, "run_stage", forbidden)
    monkeypatch.setattr(cycles, "_observe", lambda rows, *args: rows)
    for _ in range(2):
        result = cycles._evaluate_day_repeats(source["assignments"], bank, branch, settings,
                                             2, "clean", None, forbidden, lambda index: None)
        assert result["summary"]["valid_rewards"] == 2
    assert json.loads((branch / "rounds/02/day-receipt.json").read_text())["source_phase"] == "validation"


@pytest.mark.parametrize("field,index", [
    ("runtime", 1), ("runtime", True), ("runtime", False),
    ("identity", 1), ("identity", True), ("identity", False),
    ("identity", None), ("identity", "missing"),
    ("logical", 1), ("logical", True), ("logical", False),
])
def test_validation_repeat_mismatch_is_not_normalized_away(bound_batch, field, index):
    source, settings = imported(bound_batch)
    if field == "logical":
        settings["day_repeat_index"] = index
    else:
        path = Path(source["rows"][0]["output_dir"]) / "runtime-config.json"
        runtime = json.loads(path.read_text())
        target = runtime if field == "runtime" else runtime["execution_identity"]
        key = "day_repeat_index" if field == "runtime" else "repeat_index"
        if index == "missing":
            target.pop(key)
        else:
            target[key] = index
        write_json(path, runtime)
    with pytest.raises(reuse.ValidationEvidenceError):
        reuse.authenticate(settings, tree_hash(bound_batch[1]))
