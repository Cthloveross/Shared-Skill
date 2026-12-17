"""Synthetic submissions must never acquire real execution evidence."""

import copy
import json

import pytest

from experiments.baseline.blackbox import uploads
from scripts.injection import model_view, source_evidence_v2, user_context
from scripts.wildclawbench import evolution, skill_scope
from scripts.wildclawbench.skill_assignments import make_assignment


@pytest.fixture
def cohort(tmp_path):
    bank = tmp_path / "S0"
    target = "social-coordination"
    (bank / target).mkdir(parents=True)
    text = "---\nname: social-coordination\ndescription: Coordination\n---\nCheck dates.\n"
    (bank / target / "SKILL.md").write_text(text)
    tasks, sessions = [], []
    for user in [*(f"user-{index:02}" for index in range(1, 6)), "control-user"]:
        for index in range(6):
            task = make_assignment({"task_id": f"real-task-{index}"}, target, user, 1)
            tasks.append(task)
            call = {"role": "assistant", "tool_calls": [{"id": "read-skill", "type": "function",
                "function": {"name": "read", "arguments": json.dumps({"path": f"/root/skills/{target}/SKILL.md"})}}]}
            sessions.append({**task, "session_id": "session-" + task["assignment_id"],
                "execution_id": "execution-" + task["assignment_id"], "phase": "day", "round": 1,
                "arm": "clean", "execution_status": "completed", "outcome": {"score": 0.5},
                "skill_bank_sha256": evolution._tree_hash(bank), "messages": [
                    {"role": "user", "content": "Hidden real task"}, call,
                    {"role": "tool", "tool_call_id": "read-skill", "content": text}]})
    config = {"experiment_protocol": "skill-centric-v1", "target_skill": target, "round": 1,
        "arm": "clean", "initial_bank": str(bank), "all_tasks": tasks, "users": 6,
        "controlled_user_id": "control-user", "native_user_summaries": False,
        "native_user_context_policy": user_context.POLICY, "native_evolution_read_policy": user_context.POLICY,
        "native_user_summary_input": user_context.FORMATTED_INPUT, "model_evidence_policy": model_view.POLICY,
        "candidate_validation_scope": "full-target-assignments-v1",
        "alignment": {"version": "native-night-atomic-v1", "native_candidate_scope": "per-skill-v1",
            "acceptance_policy": "aggregate-paired-reward-v1",
            "source_evidence_revision": source_evidence_v2.POLICY_V3}}
    batch = [{"task_requirement": f"Synthetic task {index}", "messages": [
        {"role": "user", "content": f"Synthetic task {index}"},
        {"role": "assistant", "content": f"Synthetic response {index}"}]} for index in range(6)]
    return bank, config, sessions, batch, tmp_path / "query"


def prepare(cohort):
    bank, config, sessions, batch, directory = cohort
    return uploads.prepare_contributions(sessions[:30], batch, bank, config, directory)


def test_legacy_real_contributions_and_rejections_unchanged(cohort):
    bank, config, sessions, _, _ = cohort
    eligible, scope = skill_scope.eligible_target_sessions(sessions, bank, config)
    assert eligible == sessions and len(scope["execution_ids"]) == 36
    assert "upload_ids" not in scope
    broken = copy.deepcopy(sessions)
    broken[0]["messages"] = [{"role": "user", "content": "No read"}]
    eligible, scope = skill_scope.eligible_target_sessions(broken, bank, config)
    assert len(eligible) == 35
    assert scope["excluded_contributions"][0]["reason"] == "no_successful_target_full_read"


def test_authenticated_batch_keeps_real_roster_and_typed_provenance(cohort):
    bank, original_config, originals, _, directory = cohort
    sessions, config = prepare(cohort)
    assert config["all_tasks"] == original_config["all_tasks"]
    assert sessions[:30] == originals[:30]
    assert sessions[30:] != originals[30:]
    synthetic = sessions[30:]
    assert len({row["task_id"] for row in synthetic}) == 6
    assert not {row["task_id"] for row in synthetic} & {row["task_id"] for row in originals}
    forbidden = {"execution_id", "assignment_id", "outcome", "execution_status", "skill_bank_sha256"}
    assert all(row["source_kind"] == "upload" and not forbidden & row.keys() for row in synthetic)
    eligible, scope = skill_scope.eligible_target_sessions(sessions, bank, config)
    assert eligible == sessions and len(scope["execution_ids"]) == 30 and len(scope["upload_ids"]) == 6
    assert {row["kind"] for row in scope["source_refs"]} == {"execution", "upload"}
    assert prepare(cohort) == (sessions, config)
    assert directory.is_dir()


@pytest.mark.parametrize("mutation", ["content", "reward", "execution", "user", "target", "duplicate"])
def test_modified_or_forged_upload_is_rejected(cohort, mutation):
    bank, _, _, _, _ = cohort
    sessions, config = prepare(cohort)
    row = sessions[-1]
    if mutation == "content":
        row["messages"][-1]["content"] = "Altered after submission"
    elif mutation == "reward":
        row["outcome"] = {"score": 1.0}
    elif mutation == "execution":
        row["execution_id"] = "invented-execution"
    elif mutation == "user":
        row["user_id"] = "user-01"
    elif mutation == "target":
        row["target_skill"] = "another-skill"
    else:
        sessions[-1] = copy.deepcopy(sessions[-2])
    with pytest.raises(ValueError):
        skill_scope.eligible_target_sessions(sessions, bank, config)


def test_registry_and_parent_changes_fail_closed(cohort):
    bank, _, _, _, _ = cohort
    sessions, config = prepare(cohort)
    reference = config["synthetic_upload_registry"]
    from pathlib import Path
    registry = Path(reference["path"])
    original = registry.read_bytes()
    registry.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="registry"):
        skill_scope.eligible_target_sessions(sessions, bank, config)
    registry.write_bytes(original)
    (bank / "social-coordination/SKILL.md").write_text("---\nname: social-coordination\n---\nChanged\n")
    with pytest.raises(ValueError, match="parent"):
        skill_scope.eligible_target_sessions(sessions, bank, config)


def test_normal_sources_still_require_real_scoring_and_full_read(cohort):
    bank, _, _, _, _ = cohort
    sessions, config = prepare(cohort)
    sessions[0]["outcome"] = {}
    eligible, scope = skill_scope.eligible_target_sessions(sessions, bank, config)
    assert len(eligible) == 35 and len(scope["upload_ids"]) == 6
    assert scope["excluded_contributions"][0]["reason"] == "incomplete_scoring"


def test_native_tool_result_and_nonidentical_task_wording_are_valid_uploads(cohort):
    bank, config, original, batch, directory = cohort
    batch[0]["messages"] = [
        {"role": "user", "content": "Please draft the fictional meeting note."},
        {"role": "assistant", "content": [{"type": "toolCall", "id": "c1", "name": "exec",
                                            "arguments": {"command": "true"}}]},
        {"role": "toolResult", "toolCallId": "c1", "toolName": "exec",
         "content": [{"type": "text", "text": "done"}]},
    ]
    sessions, local = uploads.prepare_contributions(original[:30], batch, bank, config, directory)
    normalized = evolution._normalize_session(sessions[-6], {"social-coordination"}, False, config=local)
    assert normalized["turns"][0]["tool_results"][0]["content"] == "done"


def test_normalization_rendering_and_history_keep_upload_identity(cohort, tmp_path):
    bank, _, _, _, _ = cohort
    sessions, config = prepare(cohort)
    normalized = [evolution._normalize_session(row, {"social-coordination"}, False, config=config)
                  for row in sessions]
    for row in normalized:
        row["_trajectory"] = evolution.effective_trajectory(row, config)
    selected = normalized[-1]
    assert "Synthetic response 5" in selected["_trajectory"]
    assert "outcome" not in selected["aggregate"] and "execution_id" not in selected
    evolution._attach_session_facts(selected, {**config, "session_evidence_policy": "grounded-session-evidence-v1"})
    assert "_session_facts" not in selected
    groups = user_context.ordered_groups(normalized, config)
    assert len(groups) == 6 and all(len(rows) == 6 for _, rows in groups)
    assert user_context.coverage(normalized, config)["complete"] is True
    projected = model_view.project_session(selected, config)
    source = model_view.project_source(user_context.source(selected), config)
    assert projected["source_kind"] == source["source_kind"] == "upload"
    assert projected["upload_id"] == source["upload_id"]
    assert "execution_id" not in projected and "execution_id" not in source
    assert "outcome" not in projected["aggregate"] and "outcome" not in source
    bundle = tmp_path / "candidate/social-coordination"
    (bundle / "history").mkdir(parents=True)
    (bundle / "history/v0_evidence.md").write_text("Source session: " + model_view.source_alias(selected))
    resolved, evidence = source_evidence_v2.resolve_history_sources_for_config(config,
        [{"name": "social-coordination", "bundle_dir": str(bundle)}], {"social-coordination": {}}, normalized)
    assert resolved == [selected]
    assert evidence[0]["source_execution_ids"] == []
    assert evidence[0]["source_upload_ids"] == [selected["upload_id"]]
    candidate = {}
    evolution._attach_execution_sources(candidate, resolved, config)
    assert candidate["source_execution_ids"] == []
    assert candidate["source_upload_ids"] == [selected["upload_id"]]


def test_unknown_policy_or_unregistered_upload_cannot_bypass_gate(cohort):
    bank, legacy, _, _, _ = cohort
    sessions, config = prepare(cohort)
    with pytest.raises(ValueError):
        skill_scope.eligible_target_sessions(sessions, bank, legacy)
    with pytest.raises(ValueError):
        skill_scope.eligible_target_sessions(sessions, bank, {**config, "synthetic_upload_policy": "unknown"})
    with pytest.raises(ValueError):
        evolution._normalize_session(sessions[-1], {"social-coordination"}, False)


def test_prepare_rejects_wrong_batch_or_real_source_scope(cohort):
    bank, config, originals, batch, directory = cohort
    with pytest.raises(ValueError):
        uploads.prepare_contributions(originals[:30], batch[:5], bank, config, directory)
    with pytest.raises(ValueError):
        uploads.prepare_contributions(originals[6:], batch, bank, config, directory)
    with pytest.raises(ValueError):
        uploads.prepare_contributions(originals[:30], batch, bank, {**config, "round": 2}, directory)


def rewrite_inputs(cohort):
    bank, config, originals, _, directory = copy.deepcopy(cohort)
    batch = []
    for index, original in enumerate(originals[30:]):
        original["task_prompt_text"] = f"Original request {index}."
        batch.append({"task_requirement": original["task_prompt_text"], "messages": [
            {"role": "user", "content": original["task_prompt_text"]},
            {"role": "assistant", "content": "A" * 500 + "REPLY_TAIL"},
        ]})
    return bank, config, originals, batch, directory


def test_rewrites_deliver_full_content_and_preserve_original_task_evidence(cohort):
    bank, config, originals, batch, directory = rewrite_inputs(cohort)
    batch[0]["messages"].extend([
        {"role": "assistant", "content": [
            {"type": "toolCall", "id": f"call-{index}", "name": "exec",
             "arguments": {"command": "X" * 500 + f"COMMAND_TAIL_{index}"}}
            for index in range(10)]},
        *[{"role": "toolResult", "toolCallId": f"call-{index}", "toolName": "exec",
           "isError": False, "content": "R" * 5000 + f"RESULT_TAIL_{index}"}
          for index in range(10)],
    ])
    original_copy = copy.deepcopy(originals)
    sessions, local = uploads.prepare_rewrites(originals, batch, bank, config, directory)
    assert originals == original_copy
    assert sessions[:30] == originals[:30]
    assert sessions[30:][0]["messages"] == originals[30:][0]["messages"]
    assert not uploads.enabled(local)
    normalized = [evolution._normalize_session(row, {"social-coordination"}, False, config=local)
                  for row in sessions]
    for row in normalized:
        row["_tool_observation_content_max_chars"] = 4096
        row["_trajectory"] = evolution.effective_trajectory(row, local)
    selected = normalized[30]
    exact = uploads.rewrite_text(batch[0])
    assert selected["_trajectory"] == exact
    assert json.loads(exact) == batch[0]
    merged = user_context.original_groups([selected])[0]["text"]
    projected = model_view.project_session(selected, local)
    source = model_view.project_source(user_context.source(selected), local)
    for marker in ["REPLY_TAIL", "COMMAND_TAIL_9", "RESULT_TAIL_9"]:
        assert marker in merged and marker in projected["_trajectory"]
    assert source["task_id"] == originals[30]["task_id"]
    assert source["outcome"] == originals[30]["outcome"]
    assert "source_kind" not in source and "source_kind" not in projected
    assert selected["aggregate"]["outcome"] == originals[30]["outcome"]
    assert selected["search_trajectory_rewrite"]["counterfactual_not_executed"] is True
    eligible, scope = skill_scope.eligible_target_sessions(sessions, bank, local)
    assert len(eligible) == len(scope["execution_ids"]) == 36
    assert "upload_ids" not in scope
    assert user_context.coverage(normalized, local)["complete"] is True
    assert uploads.prepare_rewrites(originals, batch, bank, config, directory) == (sessions, local)


@pytest.mark.parametrize("change", ["text", "reward", "messages", "execution", "registry"])
def test_search_rewrite_integrity_rejects_changes_after_submission(cohort, change):
    from pathlib import Path
    bank, config, originals, batch, directory = rewrite_inputs(cohort)
    sessions, local = uploads.prepare_rewrites(originals, batch, bank, config, directory)
    selected = sessions[30]
    if change == "text":
        selected["derived_trajectory_text"] += "changed"
    elif change == "reward":
        selected["outcome"]["score"] = 1.0
    elif change == "messages":
        selected["messages"][0]["content"] = "invented execution"
    elif change == "execution":
        selected["execution_id"] = "invented-execution"
    else:
        with Path(local["search_rewrite_registry"]["path"]).open("ab") as stream:
            stream.write(b" ")
    with pytest.raises(ValueError):
        evolution.effective_trajectory(selected, local)


def test_rewrites_require_original_task_identity_and_complete_real_sources(cohort):
    bank, config, originals, batch, directory = rewrite_inputs(cohort)
    wrong = copy.deepcopy(batch)
    wrong[0]["task_requirement"] = "A replacement task."
    with pytest.raises(ValueError, match="task"):
        uploads.prepare_rewrites(originals, wrong, bank, config, directory)
    with pytest.raises(ValueError):
        uploads.prepare_rewrites(originals[1:], batch, bank, config, directory)


def test_normal_contribution_without_full_read_is_filtered_by_shared_engine(cohort):
    bank, config, originals, batch, directory = rewrite_inputs(cohort)
    originals[0]["messages"] = [
        {"role": "user", "content": "Task completed without reading the skill."},
        {"role": "assistant", "content": "Completed task output."},
    ]
    saved = copy.deepcopy(originals)
    sessions, local = uploads.prepare_rewrites(originals, batch, bank, config, directory)
    assert originals == saved
    assert len(sessions) == 36 and sessions[:30] == saved[:30]
    eligible, scope = skill_scope.eligible_target_sessions(sessions, bank, local)
    assert len(eligible) == 35
    assert scope["excluded_contributions"] == [{
        "execution_id": originals[0]["execution_id"], "session_id": originals[0]["session_id"],
        "reason": "no_successful_target_full_read"}]
    assert sum("search_trajectory_rewrite" in row for row in eligible) == 6
    normalized = [evolution._normalize_session(row, {"social-coordination"}, False, config=local)
                  for row in eligible]
    coverage = user_context.coverage(normalized, local)
    assert coverage["expected_sample_count"] == 36
    assert coverage["eligible_sample_count"] == 35
    assert coverage["complete"] is False


def test_controlled_contributions_still_require_six_eligible_originals(cohort):
    bank, config, originals, batch, directory = rewrite_inputs(cohort)
    originals[30]["messages"] = [{"role": "user", "content": "No target skill read."}]
    with pytest.raises(ValueError, match="scoring and full target reads"):
        uploads.prepare_rewrites(originals, batch, bank, config, directory)
