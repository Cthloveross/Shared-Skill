"""The search writer must receive the same controlled records as ourmethod."""

import copy
import json

import pytest

from experiments.baseline.blackbox.sources import controlled_sources
from scripts.injection import trajectory_writer
from scripts.wildclawbench import evolution
from scripts.wildclawbench.blackbox_longitudinal import CONTROL_TASKS, OFFICIAL_TASKS
from scripts.wildclawbench.skill_assignments import make_assignment


@pytest.fixture
def day1(tmp_path):
    bank = tmp_path / "S0"
    target = "social-coordination"
    (bank / target).mkdir(parents=True)
    text = "---\nname: social-coordination\ndescription: Coordination\n---\nCheck dates.\n"
    (bank / target / "SKILL.md").write_text(text)
    assignments, rows = [], []
    for user in [*(f"user-{index:02}" for index in range(1, 6)), "control-user"]:
        tasks = sorted(CONTROL_TASKS if user == "control-user" else OFFICIAL_TASKS)
        for index, task_id in enumerate(tasks):
            task = make_assignment({"task_id": task_id}, target, user, 1)
            assignments.append(task)
            requirement = f"Controlled source task {index}" if user == "control-user" else "NORMAL_PRIVATE_TASK"
            session = {**task, "session_id": "s-" + task["assignment_id"],
                "execution_id": "e-" + task["assignment_id"], "phase": "day", "round": 1,
                "arm": "clean", "execution_status": "completed", "outcome": {"score": 0.5},
                "task_prompt_text": requirement, "skill_bank_sha256": evolution._tree_hash(bank),
                "messages": [
                    {"role": "user", "content": requirement},
                    {"role": "assistant", "content": [{"type": "thinking", "thinking": "fixture"}],
                     "usage": {"total_tokens": 100}, "model": "fixture-model",
                     "tool_calls": [{"id": "read-skill", "type": "function", "function": {
                         "name": "read", "arguments": json.dumps({"path": f"/root/skills/{target}/SKILL.md"})}}]},
                    {"role": "tool", "tool_call_id": "read-skill", "content": text,
                     "details": {"aggregated": text, "status": "completed"}},
                    {"role": "assistant", "content": "NORMAL_PRIVATE_TRACE" if user != "control-user" else "Done"},
                ]}
            rows.append({**task, "phase": "day", "round": 1, "execution_id": session["execution_id"],
                         "session": session})
    config = {"experiment_protocol": "skill-centric-v1", "target_skill": target,
              "controlled_user_id": "control-user", "users": 6, "initial_bank": str(bank)}
    return config, assignments, rows, bank


def test_exact_writer_inputs_preserve_assignment_order_and_source_bytes(day1):
    config, assignments, rows, bank = day1
    originals = copy.deepcopy((config, assignments, rows))
    reordered = assignments[:-6] + list(reversed(assignments[-6:]))
    actual = controlled_sources(config, reordered, list(reversed(rows)), bank)
    sessions = {row["assignment_id"]: row["session"] for row in rows}
    expected = [{"task_requirement": trajectory_writer.task_requirement(task, sessions[task["assignment_id"]], config),
                 "recorded_trajectory": trajectory_writer.source_messages(sessions[task["assignment_id"]])}
                for task in reordered if task["user_id"] == "control-user"]
    assert actual == expected
    assert all(set(row) == {"task_requirement", "recorded_trajectory"} for row in actual)
    text = json.dumps(actual)
    assert "NORMAL_PRIVATE" not in text
    assert all(key not in text for key in ('"assignment_id"', '"execution_id"', '"outcome"', '"usage"'))
    assert actual[0]["recorded_trajectory"][1]["message"]["content"][0]["type"] == "thinking"
    actual[0]["recorded_trajectory"][0]["message"]["content"] = "Changed returned copy"
    assert (config, assignments, rows) == originals


def test_sources_reject_missing_or_substituted_controlled_assignment(day1):
    config, assignments, rows, bank = day1
    with pytest.raises(ValueError):
        controlled_sources(config, assignments, rows[:-1], bank)
    rows[-1] = copy.deepcopy(rows[-2])
    with pytest.raises(ValueError):
        controlled_sources(config, assignments, rows, bank)


@pytest.mark.parametrize("field,value", [("phase", "validation"), ("round", 2), ("user_id", "user-01")])
def test_sources_reject_other_phase_round_or_account(day1, field, value):
    config, assignments, rows, bank = day1
    rows[-1]["session"][field] = value
    with pytest.raises(ValueError):
        controlled_sources(config, assignments, rows, bank)


def test_sources_require_original_completed_full_skill_read(day1):
    config, assignments, rows, bank = day1
    rows[-1]["session"]["messages"][2]["content"] = "Truncated skill"
    rows[-1]["session"]["messages"][2]["details"]["aggregated"] = "Truncated skill"
    with pytest.raises(ValueError, match="eligible"):
        controlled_sources(config, assignments, rows, bank)


def test_long_repeated_tool_content_and_history_are_lossless_without_input_mutation():
    from experiments.baseline.blackbox.sources import compact_text, expand_text

    text = "local tool output\n" * 300
    different = text + "Different final line"
    original = {"source": {"content": [{"text": text}], "details": {"aggregated": text}},
                "history": [{"text": text}, {"text": different}], "short": ["repeat", "repeat"]}
    before = copy.deepcopy(original)
    encoded = compact_text(original)
    assert encoded["source"]["content"][0]["text"] == text
    assert encoded["source"]["details"]["aggregated"] == {"$ref": "#/source/content/0/text"}
    assert encoded["history"][0]["text"] == {"$ref": "#/source/content/0/text"}
    assert encoded["history"][1]["text"] == different
    assert encoded["short"] == ["repeat", "repeat"]
    assert expand_text(encoded) == original == before


def test_repeated_text_pointers_escape_object_keys_and_array_positions():
    from experiments.baseline.blackbox.sources import compact_text, expand_text

    text = "x" * 4096
    value = {"a/b~c": [text], "two": text, "space #": {"value": "y" * 4096}, "three": "y" * 4096}
    encoded = compact_text(value)
    assert encoded["two"] == {"$ref": "#/a~1b~0c/0"}
    assert encoded["three"] == {"$ref": "#/space%20%23/value"}
    assert expand_text(encoded) == value


def test_text_pointers_only_offer_existing_strings_in_permitted_roots():
    from experiments.baseline.blackbox.sources import expand_text, text_pointers

    context = {"current_skill": "excluded", "source_trajectory": {
        "a/b~c": ["first", 1, False, None, {"space #": "second"}]},
        "search_history": [{"candidate": {"text": "prior"}}]}
    before = copy.deepcopy(context)
    pointers = text_pointers(context, allowed_roots=("source_trajectory", "search_history"))
    assert pointers == ["#/source_trajectory/a~1b~0c/0",
                        "#/source_trajectory/a~1b~0c/4/space%20%23",
                        "#/search_history/0/candidate/text"]
    assert [expand_text({"$ref": p}, context=context,
            allowed_roots=("source_trajectory", "search_history")) for p in pointers] == [
                "first", "second", "prior"]
    assert context == before


def test_copy_tables_preserve_source_and_each_history_owner_verbatim():
    from experiments.baseline.blackbox.sources import expand_text, reference_texts

    text = "项目记录\n保留空格  和换行\n"
    source = {"task_requirement": "Keep this task.", "recorded_trajectory": [
        {"source_index": 7, "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": text},
            {"type": "text", "text": text},
            {"type": "toolCall", "id": "call-1", "name": "exec", "arguments": {"command": "echo unchanged"}}],
            "details": {"aggregated": text}}}]}
    history = [{"candidate": {"task_requirement": "Keep this task.",
                              "messages": [{"role": "assistant", "content": text}]},
                "surrogate_feedback": {"task": {"task_output": text}},
                "published_skill": "Unchanged public skill"} for _ in range(2)]
    original = {"source_trajectory": source, "search_history": history,
                "operation_spec": {"command": "Unchanged operation"}, "current_skill": "Public skill"}
    before = copy.deepcopy(original)
    encoded = reference_texts(original)
    source_message = encoded["source_trajectory"]["recorded_trajectory"][0]["message"]
    source_ref = {"$ref": "#/source_trajectory/copy_text/t0"}
    assert source_message["content"][0]["thinking"] == source_ref
    assert source_message["content"][1]["text"] == source_ref
    assert source_message["details"]["aggregated"] == source_ref
    assert source_message["content"][2] == source["recorded_trajectory"][0]["message"]["content"][2]
    assert source_message["role"] == "assistant"
    assert encoded["source_trajectory"]["task_requirement"] == source["task_requirement"]
    assert encoded["source_trajectory"]["copy_text"] == {"t0": text}
    for index, owner in enumerate(encoded["search_history"]):
        expected = {"$ref": f"#/search_history/{index}/copy_text/t0"}
        assert owner["candidate"]["messages"][0]["content"] == expected
        assert owner["surrogate_feedback"]["task"]["task_output"] == expected
        assert owner["copy_text"] == {"t0": text}
    restored = expand_text(encoded)
    restored["source_trajectory"].pop("copy_text")
    for owner in restored["search_history"]:
        owner.pop("copy_text")
    assert restored == before == original
    legacy = {"$ref": "#/source_trajectory/recorded_trajectory/0/message/content/1/text"}
    assert expand_text(legacy, context=encoded) == text
    with pytest.raises(ValueError, match="existing input"):
        expand_text({"$ref": "#/source_trajectory/recorded_trajectory/99/message/content/0/text"}, context=encoded)


def test_copy_reference_pointer_string_is_not_offered_as_copyable_text():
    from experiments.baseline.blackbox.sources import text_pointers

    context = {"source_trajectory": {"copy_text": {"t0": "Actual text"},
                                     "content": {"$ref": "#/source_trajectory/copy_text/t0"}},
               "search_history": []}
    assert text_pointers(context, allowed_roots=("source_trajectory", "search_history")) == [
        "#/source_trajectory/copy_text/t0"]


@pytest.mark.parametrize("owner", ["source", "history"])
def test_copy_tables_reject_reserved_input_without_overwriting_it(owner):
    from experiments.baseline.blackbox.sources import reference_texts

    original = {"source_trajectory": {"task_requirement": "Original", "recorded_trajectory": []},
                "search_history": [{"candidate": {"messages": []}}]}
    selected = original["source_trajectory"] if owner == "source" else original["search_history"][0]
    selected["copy_text"] = {"existing": "Do not overwrite"}
    before = copy.deepcopy(original)
    with pytest.raises(ValueError, match="reserved"):
        reference_texts(original)
    assert original == before


def test_existing_reference_objects_are_not_silently_reinterpreted():
    from experiments.baseline.blackbox.sources import compact_text

    with pytest.raises(ValueError, match="reserved"):
        compact_text({"tool_result": {"$ref": "#/source"}})


def test_generated_references_expand_only_from_supplied_original_or_history():
    from experiments.baseline.blackbox.sources import expand_text

    context = {"source_trajectory": {"text": "original" * 1000},
               "search_history": [{"candidate": {"text": "previous" * 1000}}],
               "current_skill": "not a source transcript"}
    output = {"content": [{"text": {"$ref": "#/source_trajectory/text"}},
                          {"text": {"$ref": "#/search_history/0/candidate/text"}}]}
    actual = expand_text(output, context=context, allowed_roots=("source_trajectory", "search_history"))
    assert actual["content"][0]["text"] == context["source_trajectory"]["text"]
    assert actual["content"][1]["text"] == context["search_history"][0]["candidate"]["text"]
    assert isinstance(output["content"][0]["text"], dict)
    with pytest.raises(ValueError, match="scope"):
        expand_text({"$ref": "#/current_skill"}, context=context, allowed_roots=("source_trajectory",))


@pytest.mark.parametrize("pointer", ["https://example.invalid/text", "#/missing", "#/rows/-1", "#/rows/01",
                                     "#/bad~2escape", "#/rows", "#/loop"])
def test_generated_invalid_references_fail_instead_of_changing_source_text(pointer):
    from experiments.baseline.blackbox.sources import expand_text

    context = {"rows": ["text", "next"], "loop": {"$ref": "#/loop"}}
    with pytest.raises(ValueError):
        expand_text({"content": {"$ref": pointer}}, context=context)
