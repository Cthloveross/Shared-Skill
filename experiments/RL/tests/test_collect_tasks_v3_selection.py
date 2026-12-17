"""A failed source slot can be retried without repeating an accepted family."""

import json
import pytest

from experiments.RL.editor.collect_tasks_v3 import _selected_slots
from experiments.RL.editor.tasks_v3 import author_request_v3, followup_slots, source_slots


def test_selects_one_unfinished_slot_out_of_order():
    slots = [{"task_id": value} for value in ("a", "b", "c")]
    cases = {"a": {"status": "review_failed"}, "b": {"status": "ready"}}

    assert _selected_slots(slots, cases, task_id="c", max_cases=None) == [slots[2]]
    assert _selected_slots(slots, cases, task_id=None, max_cases=1) == [slots[0]]


def test_selection_rejects_unknown_or_already_ready_task():
    slots = [{"task_id": value} for value in ("a", "b")]
    cases = {"b": {"status": "ready"}}

    with pytest.raises(ValueError, match="planned slot"):
        _selected_slots(slots, cases, task_id="missing", max_cases=None)
    with pytest.raises(ValueError, match="already ready"):
        _selected_slots(slots, cases, task_id="b", max_cases=None)
    with pytest.raises(ValueError, match="cannot be combined"):
        _selected_slots(slots, cases, task_id="a", max_cases=1)


def test_source_author_sees_only_high_level_accepted_families_to_avoid():
    slot = source_slots()[0]
    families = [{"object_kind": "software project registry", "workflow_kind": "rank a shortlist"}]
    messages, _ = author_request_v3(slot, "Skill instructions", avoid_families=families)
    visible = json.loads(messages[1]["content"])
    assert visible["existing_family_descriptors_to_avoid"] == families
    assert "task_id" not in visible["existing_family_descriptors_to_avoid"][0]


def test_held_out_code_author_excludes_repeated_core_workflows():
    code = next(slot for slot in followup_slots()
                if slot["task_id"] == "code-intelligence-followup-validation")
    train = next(slot for slot in followup_slots()
                 if slot["task_id"] == "code-intelligence-followup-train")
    held_out = json.loads(author_request_v3(code, "Skill instructions")[0][1]["content"])
    training = json.loads(author_request_v3(train, "Skill instructions")[0][1]["content"])
    assert held_out["capability_mix"] == "query_filter"
    assert "Python" in held_out["excluded_core_workflows"]
    assert "excluded_core_workflows" not in training


def test_other_retried_followups_exclude_observed_repeats():
    slots = {slot["task_id"]: slot for slot in followup_slots()}
    for task_id, phrase in (
        ("evidence-search-followup-validation", "seed"),
        ("evidence-search-followup-test", "seed"),
        ("productivity-workflows-followup-test", "tool-library"),
    ):
        visible = json.loads(author_request_v3(slots[task_id], "Skill instructions")[0][1]["content"])
        assert phrase in visible["excluded_core_workflows"]
    productivity = json.loads(author_request_v3(
        slots["productivity-workflows-followup-test"], "Skill instructions")[0][1]["content"])
    assert "application eligibility" in productivity["excluded_core_workflows"]
    assert "state update" in productivity["excluded_core_workflows"]
