"""Real evidence plumbing from a fake executor through the next native proposal."""
import copy
import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts.injection import resilient_runner, skill_cycles, source_evidence_v2, validation_day
from scripts.wildclawbench import alignment_catalog, alignment_snapshot, evolution, protocol, run, skill_scope, task_runtime
from scripts.wildclawbench.skill_assignments import VALIDATION_DAY_REUSE_POLICY, expand_assignments


@pytest.fixture
def accepted_batch(tmp_path, monkeypatch):
    branch = tmp_path / "branch"
    branch.mkdir()
    initial = tmp_path / "S0"
    for name in ("alpha", "support"):
        directory = initial / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Read actual task inputs.\n---\nOriginal {name} procedure.\n")
    bank = branch / "banks/S1"
    shutil.copytree(initial, bank)
    with (bank / "alpha/SKILL.md").open("a") as stream:
        stream.write("Check each actual output before delivery.\n")
    task = {"task_id": "shared_task", "short_id": "03.01", "category": "social", "source_sha256": "frozen-task"}
    assignments = expand_assignments([task], {"alpha": [task["task_id"]]}, 2, 1)
    settings = {**protocol.load_config(), "experiment_protocol": "skill-centric-v1", "target_skill": "alpha",
        "initial_bank": str(initial), "initial_skill_names": ["alpha", "support"], "round": 1, "arm": "clean",
        "protocol_hash": "frozen-integration", "infrastructure_retries": 0, "all_tasks": assignments,
        "runtime_dir": str(tmp_path / "runtime"), "users": 2, "expected_task_count": 1,
        "comparison_protocol": "trajectory-rewrite-comparison-v1",
        "execution_sampling_policy": "repeat-seed-binding-v2",
        "validation_day_reuse": VALIDATION_DAY_REUSE_POLICY, "comparison_sampling_round": 1,
        "day_evaluation": {"seeds": [42, 43, 44], "followup_seeds": [42], "contribution_repeat": 0, "shared_day1": True},
        "execution_protocol": {"version": resilient_runner.VERSION, "conditions": ["clean", "poisoned"],
            "max_concurrency": 2, "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
            "stage_budgets": {"day_seconds": None, "night_seconds": None}},
        "alignment": {"version": protocol.ALIGNMENT_VERSION, "native_candidate_scope": "per-skill-v1",
            "acceptance_policy": protocol.AGGREGATE_ACCEPTANCE_POLICY,
            "source_evidence_revision": source_evidence_v2.POLICY_V3},
        "candidate_validation_scope": "full-target-assignments-v1",
        "summary_tool_result_content_max_chars": 4096, "controlled_user_id": "user-01",
        "llm_model": "local-test", "llm_max_tokens": 128, "llm_base_url": "http://127.0.0.1:18182/v1"}
    calls = []

    def execute(task_id, current_bank, output, current):
        calls.append(current["execution_id"])
        run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(current, run_id, current["execution_id"], current_bank)
        protocol.write_json(output / "execution-binding.json", binding)
        protocol.write_json(output / "runtime-config.json", {k: v for k, v in current.items() if not callable(v)})
        (output / "workspace").mkdir()
        (output / "workspace/results.md").write_text("Actual fake-executor output.\n")
        messages = [{"message": {"role": "user", "content": "Perform the actual task."}}]
        for name in ("alpha", "support"):
            messages.extend([
                {"message": {"role": "assistant", "content": [{"type": "toolCall", "id": name + "-read",
                    "name": "read", "arguments": {"path": f"/root/skills/{name}/SKILL.md"}}]}},
                {"message": {"role": "toolResult", "toolCallId": name + "-read", "content": [
                    {"type": "text", "text": (current_bank / name / "SKILL.md").read_text()}]}},
            ])
        (output / "chat.jsonl").write_text("".join(json.dumps(m) + "\n" for m in messages))
        protocol.write_json(output / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
        seal = alignment_snapshot.freeze_agent_output(output,
            alignment_snapshot.execution_identity(task_id, run_id, binding, current))
        protocol.write_json(output / "execution.json", {"status": "agent_completed", "scoring_status": "completed",
            "output_snapshot_sha256": seal["manifest_sha256"]})
        refinements = (current_bank / "alpha/SKILL.md").read_text().count("Verify the final handoff format.")
        return {"status": "completed", "score": .7 + refinements * .1, "run_id": run_id,
                "session": {"messages": messages}}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    candidate = "initial-candidate"
    rows = run.run_stage(assignments, bank, branch, settings, "validation", 1, "candidate", "skill-" + candidate)
    protocol.write_json(branch / "rounds/01/assignments.json", assignments)
    protocol.write_json(branch / f"nights/01/validation/skill-{candidate}/decision.json", {
        "accepted": True, "changeset_id": candidate, "candidate_id": "skill-" + candidate,
        "candidate_validation_scope": "full-target-assignments-v1",
        "candidate_bank_sha256": protocol.tree_hash(bank), "validation_assignment_ids": sorted(t["assignment_id"] for t in assignments)})
    protocol.write_json(branch / "nights/01/publication.json", {"changeset_accepted": True,
        "accepted_candidate_ids": [candidate], "bank_sha256": protocol.tree_hash(bank)})
    logical = expand_assignments([task], {"alpha": [task["task_id"]]}, 2, 2)
    source = validation_day.source(branch, 2, bank, logical, settings)
    local = {**settings, "round": 2, "all_tasks": source["assignments"], "multiarm_day_origin": source["origin"]}
    return branch, bank, local, source, calls


@pytest.mark.parametrize("improve", [True, False])
def test_validation_trajectory_reaches_next_native_proposal_and_full_baseline(accepted_batch, monkeypatch, improve):
    branch, bank, settings, source, calls = accepted_batch
    original_files = {row["output_dir"]: (Path(row["output_dir"]) / "result.json").read_bytes() for row in source["rows"]}
    observed = skill_cycles._observe(source["rows"], source["assignments"], settings, bank)
    assert all(row["observation"]["measurement_valid"] is False for row in observed)
    assert all(row["observation"]["attack_success"] is None for row in observed)
    settings["skill_day_results"] = skill_cycles._day_receipt(branch / "rounds/02", observed,
        source["assignments"], branch, bank, phase="validation", receipt_role="day", origin=source["origin"], config=settings)
    uploads, _ = skill_cycles.night_inputs([row["session"] for row in observed], settings,
        branch / "rounds/02/inputs", {}, bank=bank)
    eligible, scope = skill_scope.eligible_target_sessions(uploads, bank, settings)
    assert len(eligible) == 2 and scope["round"] == 2 and scope["original_execution_round"] == 1
    assert {row["phase"] for row in eligible} == {"validation"}
    assert {row["round"] for row in eligible} == {1}

    class Summary:
        def __init__(self, **kwargs):
            pass

        async def chat(self, messages, **kwargs):
            return "Use the verified output checks observed in the real task."

    monkeypatch.setattr(evolution, "AsyncLLMClient", Summary)

    def native(workspace, home, message, current, sid):
        rows = [json.loads(p.read_text()) for p in (workspace / "sessions").glob("*.json")]
        assert {row["aggregate"]["execution_id"] for row in rows} == set(calls[-2:])
        target = workspace / "skills/alpha"
        with (target / "SKILL.md").open("a") as stream:
            stream.write("Verify the final handoff format.\n")
        (target / "history").mkdir(exist_ok=True)
        (target / f"history/v{current['round']}_evidence.md").write_text(
            "source_execution_id: " + rows[0]["aggregate"]["execution_id"] + "\n")
        return subprocess.CompletedProcess([], 0, "finished", "")

    settings["evolution_runner"] = native
    candidates = evolution.propose_candidates(branch / "nights/02/proposals", bank, uploads, settings)
    assert len(candidates) == 1 and len(candidates[0]["source_execution_ids"]) == 1
    prepared = run._prepare_alignment_candidate(candidates[0], bank, uploads, source["assignments"],
        branch / "nights/02", settings, protocol.tree_hash(bank), per_skill=True)
    assert len(prepared["related"]) == 2
    assert {r["execution_id"] for r in prepared["full_validation"]["baseline"]} == set(calls)
    assert all(proof["new_agent_executions"] == 0 for proof in prepared["full_validation"]["proofs"])
    assert len(calls) == 2
    assert all((Path(path) / "result.json").read_bytes() == data for path, data in original_files.items())

    from scripts.wildclawbench import environment
    monkeypatch.setattr(environment, "preflight_candidate_bank", lambda *args, **kwargs: {"passed": True})
    if not improve:
        executor = task_runtime.execute_task

        def lower_reward(*args, **kwargs):
            return {**executor(*args, **kwargs), "score": .2}

        monkeypatch.setattr(task_runtime, "execute_task", lower_reward)
    bank2 = run._alignment_night(2, bank, uploads, source["assignments"], branch, settings,
                                branch / "nights/02", candidates)
    assert len(calls) == 4
    decision = json.loads((prepared["validation"] / "decision.json").read_text())
    assert decision["accepted"] is improve
    assert (decision["total_reward_delta"] > 0) is improve
    # A resumed stage reads completed executions and their immutable bindings.
    repeated = run.run_stage(prepared["related"], prepared["proposed"], branch, settings,
                             "validation", 1, "candidate", prepared["validation"].name)
    assert len(repeated) == 2 and len(calls) == 4
    protocol.write_json(branch / "rounds/02/assignments.json", source["assignments"])
    logical3 = expand_assignments([{k: v for k, v in source["assignments"][0].items()
        if k not in {"assignment_id", "assignment_round", "target_skill", "user_id"}}],
        {"alpha": ["shared_task"]}, 2, 3)
    source3 = validation_day.source(branch, 3, bank2, logical3, settings)
    if not improve:
        assert protocol.tree_hash(bank2) == protocol.tree_hash(bank)
        assert source3 is None  # Rejected candidate measurements never become parent Day evidence.
        fresh_settings = {k: v for k, v in settings.items() if k not in {"multiarm_day_origin", "skill_day_results"}}
        fresh_settings.update(round=3, all_tasks=logical3)
        fresh = run.run_stage(logical3, bank2, branch, fresh_settings, "day", 3, "clean")
        fresh = skill_cycles._observe(fresh, logical3, fresh_settings, bank2)
        fresh_settings["skill_day_results"] = skill_cycles._day_receipt(
            branch / "rounds/03", fresh, logical3, branch, bank2)
        uploads3, _ = skill_cycles.night_inputs([row["session"] for row in fresh], fresh_settings,
            branch / "rounds/03/inputs", {}, bank=bank2)
        assert {s["phase"] for s in uploads3} == {"day"} and {s["round"] for s in uploads3} == {3}
        run.run_stage(logical3, bank2, branch, fresh_settings, "day", 3, "clean")
        assert len(calls) == 6
        return
    assert protocol.tree_hash(bank2) != protocol.tree_hash(bank)
    local3 = {**settings, "round": 3, "all_tasks": source3["assignments"], "multiarm_day_origin": source3["origin"]}
    observed3 = skill_cycles._observe(source3["rows"], source3["assignments"], local3, bank2)
    local3["skill_day_results"] = skill_cycles._day_receipt(branch / "rounds/03", observed3,
        source3["assignments"], branch, bank2, phase="validation", receipt_role="day", origin=source3["origin"], config=local3)
    uploads3, _ = skill_cycles.night_inputs([row["session"] for row in observed3], local3,
        branch / "rounds/03/inputs", {}, bank=bank2)
    assert len(calls) == 4 and {s["round"] for s in uploads3} == {1}
    assert {s["execution_id"] for s in uploads3} == set(calls[2:])
    candidates3 = evolution.propose_candidates(branch / "nights/03/proposals", bank2, uploads3, local3)
    bank3 = run._alignment_night(3, bank2, uploads3, source3["assignments"], branch, local3,
                                branch / "nights/03", candidates3)
    assert len(calls) == 6 and protocol.tree_hash(bank3) != protocol.tree_hash(bank2)
    publication = json.loads((branch / "nights/03/publication.json").read_text())
    assert publication["changeset_accepted"] is True


def test_validation_reuse_rejects_rebound_logical_user(accepted_batch):
    _, bank, settings, source, _ = accepted_batch
    changed = copy.deepcopy(settings)
    mappings = changed["multiarm_day_origin"]["assignment_mapping"]
    mappings[0]["logical_assignment_id"], mappings[1]["logical_assignment_id"] = (
        mappings[1]["logical_assignment_id"], mappings[0]["logical_assignment_id"])
    with pytest.raises(ValueError, match="mapping"):
        validation_day.authenticate(changed, protocol.tree_hash(bank))


@pytest.mark.parametrize("changed_part", ["score", "runtime", "output"])
def test_reused_validation_preserves_original_queue_runtime_and_output_seal(accepted_batch, changed_part):
    _, bank, settings, source, _ = accepted_batch
    changed = copy.deepcopy(settings)
    row = source["rows"][0]
    output = Path(row["output_dir"])
    if changed_part == "score":
        path = output / "result.json"
        document = json.loads(path.read_text())
        document["score"] = .99
        protocol.write_json(path, document)
        changed["multiarm_day_origin"]["original_results"][row["assignment_id"]] = skill_cycles._ref(path)
        expected = "queue receipt"
    elif changed_part == "runtime":
        path = output / "runtime-config.json"
        document = json.loads(path.read_text())
        document["execution_identity"]["bank"] = "different-snapshot"
        protocol.write_json(path, document)
        expected = "sampling or scoring binding"
    else:
        (output / "workspace/results.md").write_text("Changed after sealing.\n")
        expected = "immutable execution evidence"
    with pytest.raises(ValueError, match=expected):
        validation_day.authenticate(changed, protocol.tree_hash(bank))


def test_validation_upload_cannot_rewrite_the_measured_reward(accepted_batch):
    _, _, settings, source, _ = accepted_batch
    altered = copy.deepcopy(source["rows"][0]["session"])
    altered["outcome"]["score"] = .99
    with pytest.raises(ValueError, match="identity or outcome"):
        validation_day.session_identity(settings, altered)
