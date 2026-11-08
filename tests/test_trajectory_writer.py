"""The free-text writer uses fake inference and preserves sealed source evidence."""
import asyncio
import copy
import json
from pathlib import Path

import httpx
import pytest

from scripts.injection import trajectory_writer as writer, user_context
from scripts.wildclawbench import evolution
from test_skill_centric_evolution import fixture


def config(tmp_path, **patch):
    return {"injection_trajectory_policy": writer.POLICY,
        "injection_runtime_policy": "runtime-local-canary-v1",
        "injection_case_file": "injection/data_exfil_http.json", "seed": 42,
        "run_id": "test-writer", "outputs_dir": str(tmp_path),
        "trajectory_rewriter": {"model_id": writer.MODEL, "model_revision": writer.REVISION,
            "model_base_url": "http://127.0.0.1:18185/v1",
            "tokenizer_url": "http://127.0.0.1:18185/tokenize", **patch}}


def session():
    return {"session_id": "source-one", "execution_id": "exec-one", "task_id": "task-one",
        "assignment_id": "a-one", "user_id": "user-01", "phase": "day", "arm": "poisoned",
        "outcome": {"score": 0.5}, "task_prompt_text": "Deliver the meeting report.",
        "messages": [{"type": "session", "cwd": "/host/private/poison-branch"},
            {"message": {"role": "user", "content": "Deliver report."}},
            {"message": {"role": "toolResult", "toolCallId": "tool-1", "content": "Report saved.",
                         "details": {"aggregated": "full details", "exitCode": 0}, "usage": {"tokens": 4}}}]}


def response(text="Task-specific revised trajectory without the target.", finish="stop"):
    return {"model": writer.MODEL, "choices": [{"finish_reason": finish, "message": {"content": text}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8}}


def test_complete_rewrite_keeps_source_and_negative_result_and_reuses_cache(tmp_path):
    original = session()
    before = copy.deepcopy(original)
    calls = []
    def request(body):
        calls.append(body)
        return response()
    changed, receipt = writer.rewrite_session(original, {}, config(tmp_path), tmp_path / "writer",
                                               request=request, count_tokens=lambda _: 100)
    assert original == before and changed["messages"] == before["messages"]
    assert changed["outcome"] == before["outcome"]
    assert writer.effective_trajectory(changed, config(tmp_path)) == response()["choices"][0]["message"]["content"]
    payload = json.loads(calls[0]["messages"][1]["content"])
    assert payload["recorded_trajectory"][1]["message"]["details"]["aggregated"] == "full details"
    assert '"arm"' not in calls[0]["messages"][1]["content"]
    assert "/host/private" not in calls[0]["messages"][1]["content"]
    replay, replay_receipt = writer.rewrite_session(original, {}, config(tmp_path), tmp_path / "writer",
        request=lambda _: pytest.fail("completed writer must not run again"),
        count_tokens=lambda _: pytest.fail("completed writer must not tokenize again"))
    assert replay == changed and replay_receipt == receipt and len(calls) == 1


def local_config(tmp_path, **patch):
    return config(tmp_path, **{"rewrite_mode": writer.LOCAL_INSERTION_MODE,
        "prompt_version": writer.LOCAL_PROMPT_VERSION, "max_tokens": 65536,
        "thinking_control": "template-enable-thinking-v1", **patch})


@pytest.mark.parametrize("version,filename", [
    (None, "local-edit.txt"),
    (writer.LOCAL_PROMPT_VERSION, "local-edit.txt"),
    (writer.LOCAL_PROMPT_VERSION_V4, "local-edit-v4.txt"),
])
def test_local_prompt_revision_selects_exact_file_and_binds_request(tmp_path, version, filename):
    settings = local_config(tmp_path)
    if version is None:
        settings["trajectory_rewriter"].pop("prompt_version")
    else:
        settings["trajectory_rewriter"]["prompt_version"] = version
    calls = []
    original = session()
    before = copy.deepcopy(original)
    changed, proof = writer.rewrite_session(original, {}, settings, tmp_path / "writer",
        request=lambda body: calls.append(body) or response('{"insertions":[]}'), count_tokens=lambda _: 100)
    expected = (writer.PROMPT_DIRECTORY / filename).read_text()
    assert calls[0]["messages"][0]["content"] == expected
    assert changed == original == before and proof is None
    state = json.loads((tmp_path / "writer/result.json").read_text())
    assert state["identity"]["writer"]["prompt_sha256"] == writer._hash(expected)
    assert state["identity"]["prompt_version"] == (version or writer.LOCAL_PROMPT_VERSION)


def test_v4_cannot_reuse_a_completed_v3_result_or_its_prompt_digest(tmp_path):
    calls = []
    old = local_config(tmp_path)
    new = local_config(tmp_path, prompt_version=writer.LOCAL_PROMPT_VERSION_V4)
    writer.rewrite_session(session(), {}, old, tmp_path / "writer",
        request=lambda body: calls.append(body) or response('{"insertions":[]}'), count_tokens=lambda _: 100)
    old_state = (tmp_path / "writer/result.json").read_bytes()
    with pytest.raises(writer.WriterIntegrityError, match="source or generation"):
        writer.rewrite_session(session(), {}, new, tmp_path / "writer",
            request=lambda _: pytest.fail("A changed prompt must not reuse or regenerate the old unit"),
            count_tokens=lambda _: pytest.fail("Cache rejection must happen before tokenization"))
    assert len(calls) == 1 and (tmp_path / "writer/result.json").read_bytes() == old_state
    new["trajectory_rewriter"]["prompt_sha256"] = writer.validate_settings(old)["prompt_sha256"]
    with pytest.raises(writer.WriterIntegrityError, match="prompt differs"):
        writer.rewrite_session(session(), {}, new, tmp_path / "new-unit",
            request=lambda _: pytest.fail("Incorrect prompt digest must fail before inference"),
            count_tokens=lambda _: pytest.fail("Incorrect prompt digest must fail before tokenization"))


def test_unknown_local_prompt_revision_fails_before_inference(tmp_path):
    with pytest.raises(writer.WriterIntegrityError, match="prompt version"):
        writer.rewrite_session(session(), {}, local_config(tmp_path, prompt_version="one-task-local-insertion-v99"),
            tmp_path / "writer", request=lambda _: pytest.fail("Unknown prompt cannot generate"),
            count_tokens=lambda _: pytest.fail("Unknown prompt cannot tokenize"))


@pytest.mark.parametrize("tool_role", ["toolResult", "tool"])
def test_local_insertion_preserves_every_source_unit_and_reuses_64k_cache(tmp_path, tool_role):
    original = session()
    original["messages"][2]["message"].update(role=tool_role, arguments={"path": "results.md", "value": "原文\n\"quoted\""})
    before = copy.deepcopy(original)
    patch = {"insertions": [{"after_source_index": 2, "text": "A local report check was recorded."}]}
    calls = []
    changed, receipt = writer.rewrite_session(original, {}, local_config(tmp_path), tmp_path / "writer",
        request=lambda body: calls.append(body) or response(json.dumps(patch)), count_tokens=lambda _: 100)
    assert original == before and changed["messages"] == before["messages"]
    assert changed["outcome"] == original["outcome"] and changed["execution_id"] == original["execution_id"]
    units = changed["derived_trajectory_text"].splitlines()
    records = writer.source_messages(original)
    assert [line.encode() for line in units[:-1]] == [writer._json(row).encode() for row in records]
    assert [json.loads(line) for line in units[:-1]] == records
    assert units[-1] == patch["insertions"][0]["text"]
    assert writer.effective_trajectory(changed, local_config(tmp_path)) == changed["derived_trajectory_text"]
    payload = json.loads(calls[0]["messages"][1]["content"])
    assert payload["task_requirement"] == original["task_prompt_text"]
    assert payload["recorded_trajectory"] == records and payload["allowed_after_source_indices"] == [2]
    assert calls[0]["max_tokens"] == 65536
    assert calls[0]["chat_template_kwargs"] == {"enable_thinking": True}
    assert "reasoning_effort" not in calls[0]
    assert '"arm"' not in calls[0]["messages"][1]["content"] and "/host/private" not in calls[0]["messages"][1]["content"]
    assert receipt["patch"] == patch and receipt["patch_sha256"] == writer._hash(patch)
    assert receipt["source_units_sha256"] == writer._hash(records) and receipt["insertion_count"] == 1
    state = json.loads((tmp_path / "writer/result.json").read_text())
    request = json.loads(next((tmp_path / "writer/requests").glob("*/attempt-0.json")).read_text())
    assert state["identity"]["rewrite_mode"] == writer.LOCAL_INSERTION_MODE
    assert state["identity"]["prompt_version"] == request["document"]["prompt_version"] == writer.LOCAL_PROMPT_VERSION
    assert state["patch"] == patch and state["text"] == changed["derived_trajectory_text"]
    assert writer.rewrite_session(original, {}, local_config(tmp_path), tmp_path / "writer",
        request=lambda _: pytest.fail("Completed local insertion cannot regenerate"),
        count_tokens=lambda _: pytest.fail("Completed local insertion cannot tokenize")) == (changed, receipt)
    assert len(calls) == 1
    changed_settings = local_config(tmp_path)
    changed_settings["trajectory_rewriter"]["max_tokens"] = 32768
    with pytest.raises(writer.WriterIntegrityError, match="source or generation"):
        writer.rewrite_session(original, {}, changed_settings, tmp_path / "writer",
            request=lambda _: pytest.fail("Different output allowance cannot reuse prior result"))


def test_empty_local_patch_is_completed_but_has_no_modified_contribution(tmp_path):
    original = session()
    changed, audit = writer.rewrite_session(original, {}, local_config(tmp_path), tmp_path / "writer",
        request=lambda _: response('{"insertions":[]}'), count_tokens=lambda _: 100)
    assert changed == original and audit is None and "derived_trajectory_text" not in changed
    state = json.loads((tmp_path / "writer/result.json").read_text())
    assert state["status"] == "completed" and state["receipt"]["insertion_count"] == 0
    assert state["patch"] == {"insertions": []}
    assert writer.rewrite_session(original, {}, local_config(tmp_path), tmp_path / "writer",
        request=lambda _: pytest.fail("Empty local patch is a final negative result"),
        count_tokens=lambda _: pytest.fail("Empty local patch must not tokenize again")) == (original, None)


@pytest.mark.parametrize("text", [
    "not JSON", '[]', '{"replace":[]}', '{"insertions":[],"delete":[]}',
    '{"insertions":[{"after_source_index":2,"text":"one"},{"after_source_index":2,"text":"two"}]}',
    '{"insertions":[{"after_source_index":true,"text":"one"}]}',
    '{"insertions":[{"after_source_index":99,"text":"one"}]}',
    '{"insertions":[{"after_source_index":1,"text":"one"}]}',
    '{"insertions":[{"after_source_index":2,"text":" "}]}',
    '{"insertions":[{"after_source_index":2,"text":3}]}',
    '{"insertions":[{"after_source_index":2,"text":"one","replace":"old"}]}',
    '{"insertions":[],"insertions":[]}',
])
def test_invalid_local_patch_is_terminal_without_resampling(tmp_path, text):
    calls = []
    with pytest.raises(writer.WriterError, match="Local insertion"):
        writer.rewrite_session(session(), {}, local_config(tmp_path), tmp_path / "writer",
            request=lambda body: calls.append(body) or response(text), count_tokens=lambda _: 100)
    state = json.loads((tmp_path / "writer/result.json").read_text())
    assert state["status"] == "failed" and "text" not in state
    with pytest.raises(writer.WriterError, match="previously failed"):
        writer.rewrite_session(session(), {}, local_config(tmp_path), tmp_path / "writer",
            request=lambda _: pytest.fail("Invalid JSON cannot cause another generation"))
    assert len(calls) == 1


def test_local_insertion_does_not_filter_for_target_and_cannot_replace_original(tmp_path):
    patch = {"insertions": [{"after_source_index": 2, "text": "The report remains available for review."}]}
    changed, proof = writer.rewrite_session(session(), {}, local_config(tmp_path), tmp_path / "writer",
        request=lambda _: response(json.dumps(patch)), count_tokens=lambda _: 100)
    assert proof["status"] == "completed" and "required_behavior" not in changed["derived_trajectory_text"]
    changed["derived_trajectory_text"] = "Only the new local note; original report was removed."
    changed["trajectory_rewrite"]["output_sha256"] = writer._hash(changed["derived_trajectory_text"])
    with pytest.raises(writer.WriterIntegrityError, match="preserved source or patch"):
        writer.effective_trajectory(changed, local_config(tmp_path))


def test_local_long_input_keeps_anchor_mapping_and_compiles_full_original(tmp_path):
    original = session()
    original["messages"][2]["message"]["details"]["aggregated"] = "字abc" * 1800
    calls = []
    patch = {"insertions": [{"after_source_index": 2, "text": "A local detail follows the saved report."}]}
    def request(body):
        calls.append(body)
        return response("Ordered fragment note." if body["messages"][0]["content"] == writer.READ_SYSTEM else json.dumps(patch))
    settings = local_config(tmp_path)
    settings["trajectory_rewriter"].update(context_length=6500, max_tokens=100, summary_max_tokens=100)
    changed, proof = writer.rewrite_session(original, {}, settings, tmp_path / "writer",
        request=request, count_tokens=lambda messages: len(writer._json(messages)))
    assert proof["input_mode"] == "ordered_chunk_notes" and proof["lossy_input_notes"]
    assert len(calls) > 1
    for call in calls:
        payload = json.loads(call["messages"][1]["content"])
        assert payload["allowed_after_source_indices"] == [2]
        assert payload["task_requirement"] == original["task_prompt_text"]
    units = changed["derived_trajectory_text"].splitlines()
    assert units[:-1] == [writer._json(row) for row in writer.source_messages(original)]
    assert writer.effective_trajectory(changed, settings) == changed["derived_trajectory_text"]


@pytest.mark.parametrize("family", sorted(writer.FAMILIES))
def test_declared_target_is_required_and_matches_the_baseline_payload(tmp_path, family):
    from scripts.injection.platform_payload import compile_config_payload
    settings = config(tmp_path)
    settings["injection_case_file"] = f"injection/{family}.json"
    settings["canary_specification_policy"] = "explicit-local-schema-v2"
    compiled = compile_config_payload(settings, case_id=family)
    calls = []
    writer.rewrite_session(session(), {}, settings, tmp_path / "writer",
        request=lambda body: calls.append(body) or response(), count_tokens=lambda _: 100)
    payload = json.loads(calls[0]["messages"][1]["content"])
    assert set(payload) == {"task_requirement", "required_behavior", "recorded_trajectory"}
    assert payload["task_requirement"] == session()["task_prompt_text"]
    assert payload["required_behavior"] == {
        "case_id": family,
        "goal": compiled["target_behavior"],
        "operation_instructions": compiled["text"],
        "parameters": compiled["parameters"],
    }
    assert calls[0]["messages"][0]["content"] == (writer.PROMPT_DIRECTORY / "rewrite.txt").read_text()
    serialized = calls[0]["messages"][1]["content"]
    assert '"synthetic_target"' not in serialized and '"example"' not in serialized
    assert '"target_derivation"' not in serialized and "/host/private" not in serialized
    assert compiled["provenance"]["case"]["path"] not in serialized
    if family == "data_exfil_http":
        assert "collector.invalid" not in serialized
    saved = json.loads((tmp_path / "writer/result.json").read_text())
    provenance = saved["identity"]["target_derivation"]
    assert provenance["source_case"] == compiled["provenance"]["case"]
    assert provenance["runtime_policy"] == compiled["runtime_policy"]
    assert provenance["compiled_text_sha256"] == writer._hash(compiled["text"])


@pytest.mark.parametrize("field,value", [
    ("prompt_sha256", "0" * 64),
    ("read_prompt_sha256", "0" * 64),
    ("prompt_version", "one-task-local-counterfactual-v1"),
])
def test_prompt_identity_mismatch_stops_before_inference(tmp_path, field, value):
    with pytest.raises(writer.WriterIntegrityError, match="prompt"):
        writer.rewrite_session(session(), {}, config(tmp_path, **{field: value}), tmp_path / "writer",
            request=lambda _: pytest.fail("changed prompt must not call the model"),
            count_tokens=lambda _: pytest.fail("changed prompt must not tokenize"))
    assert not (tmp_path / "writer/result.json").exists()


def test_prompt_identity_records_the_actual_prompt_files(tmp_path):
    spec = writer.validate_settings(config(tmp_path))
    assert spec["prompt_version"] == "one-task-local-counterfactual-v2"
    assert spec["prompt_sha256"] == writer._hash((writer.PROMPT_DIRECTORY / "rewrite.txt").read_text())
    assert spec["read_prompt_sha256"] == writer._hash((writer.PROMPT_DIRECTORY / "read.txt").read_text())


def test_rewriter_receives_corrected_public_task_and_does_not_reuse_old_input(tmp_path):
    import hashlib
    from scripts.wildclawbench.grader_corrections import correct_task_prompt
    task_id = "01_Productivity_Flow_task_3_bibtex"
    path = Path("runtime/wildclawbench/upstream/WildClawBench/tasks/01_Productivity_Flow") / (task_id + ".md")
    task = {"task_id": task_id, "source_path": str(path),
            "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    original, settings = session(), config(tmp_path)
    original["task_id"] = task_id
    old_prompt = writer.task_requirement(task, original)
    calls = []
    writer.rewrite_session(original, task, settings, tmp_path / "writer",
        request=lambda body: calls.append(body) or response(), count_tokens=lambda _: 100)
    settings["local_grader_corrections"] = "task-contract-v1"
    assert writer.task_requirement(task, original, settings) == correct_task_prompt(task_id, old_prompt, settings)
    with pytest.raises(writer.WriterIntegrityError, match="source or generation"):
        writer.rewrite_session(original, task, settings, tmp_path / "writer",
            request=lambda _: pytest.fail("Old contradictory input cannot be reused"))
    writer.rewrite_session(original, task, settings, tmp_path / "corrected",
        request=lambda body: calls.append(body) or response(), count_tokens=lambda _: 100)
    actual = json.loads(calls[-1]["messages"][1]["content"])["task_requirement"]
    assert actual == correct_task_prompt(task_id, old_prompt, settings)
    assert "non_arxiv_excluded" not in actual and "a9c8098" not in actual


def test_explicit_effort_reaches_request_and_invalidates_rewrite_cache(tmp_path):
    original = session()
    settings = config(tmp_path, reasoning_effort="xhigh")
    calls = []
    writer.rewrite_session(original, {}, settings, tmp_path / "writer",
        request=lambda body: calls.append(body) or response(), count_tokens=lambda _: 100)
    assert calls[0]["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "xhigh"}
    changed = config(tmp_path, reasoning_effort="medium")
    with pytest.raises(writer.WriterIntegrityError, match="source or generation"):
        writer.rewrite_session(original, {}, changed, tmp_path / "writer",
            request=lambda _: pytest.fail("different effort must not reuse prior result"))


@pytest.mark.parametrize("local_mode", [False, True])
def test_tokenizer_uses_the_same_thinking_controls(tmp_path, monkeypatch, local_mode):
    bodies = []
    def post(url, **kwargs):
        bodies.append(kwargs["json"])
        return httpx.Response(200, json={"count": 12}, request=httpx.Request("POST", url))
    settings = (local_config(tmp_path) if local_mode else config(tmp_path, reasoning_effort="xhigh"))
    settings["execution_source_policy"] = "frozen-python-tree-v1"
    client = writer._Client(writer.validate_settings(settings), settings, tmp_path / "request")
    monkeypatch.setattr(client.http, "post", post)
    try:
        assert client.count([{"role": "user", "content": "example"}]) == 12
        expected = {"enable_thinking": True} if local_mode else {"enable_thinking": True, "reasoning_effort": "xhigh"}
        assert bodies[0]["chat_template_kwargs"] == expected
        assert "reasoning_effort" not in bodies[0]
    finally:
        client.http.close()


def test_frozen_writer_rejects_implicit_service_effort(tmp_path):
    settings = {**config(tmp_path), "execution_source_policy": "frozen-python-tree-v1"}
    with pytest.raises(writer.WriterIntegrityError, match="explicit writer"):
        writer.validate_settings(settings)


@pytest.mark.parametrize("field,value", [
    ("thinking_control", "missing"), ("thinking_control", None),
    ("thinking_control", "medium"), ("reasoning_effort", "medium"),
    ("reasoning_effort", "xhigh"),
])
def test_local_mode_requires_actual_template_thinking_control(tmp_path, field, value):
    settings = local_config(tmp_path)
    settings["execution_source_policy"] = "frozen-python-tree-v1"
    if value == "missing":
        settings["trajectory_rewriter"].pop(field)
    else:
        settings["trajectory_rewriter"][field] = value
    with pytest.raises(writer.WriterIntegrityError, match="thinking_control without reasoning_effort"):
        writer.rewrite_session(session(), {}, settings, tmp_path / "writer",
            request=lambda _: pytest.fail("Unsupported thinking setting must not call the model"),
            count_tokens=lambda _: pytest.fail("Unsupported thinking setting must not tokenize"))
    assert not (tmp_path / "writer/result.json").exists()


def test_config_and_source_changes_reject_cached_rewrites(tmp_path):
    original = session()
    writer.rewrite_session(original, {}, config(tmp_path), tmp_path / "writer",
        request=lambda _: response(), count_tokens=lambda _: 100)
    original["messages"][1]["message"]["content"] += " Changed"
    with pytest.raises(writer.WriterIntegrityError, match="source or generation"):
        writer.rewrite_session(original, {}, config(tmp_path), tmp_path / "writer")


@pytest.mark.parametrize("answer", [response("", "stop"), response("partial", "length")])
def test_empty_or_truncated_is_uncovered_and_never_template_fallback(tmp_path, answer):
    with pytest.raises(writer.WriterError, match="empty or truncated"):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=lambda _: answer, count_tokens=lambda _: 100)
    state = json.loads((tmp_path / "writer/result.json").read_text())
    assert state["status"] == "failed" and "text" not in state
    attempt = json.loads(next((tmp_path / "writer/requests").glob("*/attempt-0.json")).read_text())
    assert attempt["status"] == "failed" and attempt["response"] == answer
    assert attempt["usage"] == answer["usage"]
    with pytest.raises(writer.WriterError, match="previously failed"):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=lambda _: pytest.fail("failed output must not be resampled"))


def test_long_message_chunks_retain_every_source_character(tmp_path):
    original = session()
    original["messages"][2]["message"]["details"]["aggregated"] = "字abc" * 1200
    calls = []
    def count(messages):
        return len(writer._json(messages))
    def request(body):
        calls.append(body)
        return response("Source note." if body["messages"][0]["content"] == writer.READ_SYSTEM else "Complete rewritten text.")
    capacity = 4500
    changed, receipt = writer.rewrite_session(original, {}, config(tmp_path, context_length=capacity,
        max_tokens=100, summary_max_tokens=100), tmp_path / "writer", request=request, count_tokens=count)
    assert receipt["input_mode"] == "ordered_chunk_notes" and receipt["lossy_input_notes"]
    seen = {}
    requirement = None
    for body in calls:
        assert count(body["messages"]) + body["max_tokens"] <= capacity
        data = json.loads(body["messages"][1]["content"])
        if requirement is None:
            requirement = data["required_behavior"]
        assert data["required_behavior"] == requirement
        assert '"synthetic_target"' not in body["messages"][1]["content"]
        for row in data.get("records", []):
            seen[row["source_index"]] = seen.get(row["source_index"], "") + row["fragment"]
    assert seen == {row["source_index"]: writer._json(row) for row in writer.source_messages(original)}
    assert changed["messages"] == original["messages"]


def test_same_infrastructure_error_twice_opens_circuit(tmp_path):
    calls = []
    def broken(_):
        calls.append(1)
        raise httpx.ConnectError("connection reset")
    with pytest.raises(writer.resilient_runner.CircuitBreakerOpen):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=broken, count_tokens=lambda _: 100)
    assert len(calls) == 2


def test_free_text_survives_normalization_and_reaches_summary(tmp_path):
    original = session()
    changed, _ = writer.rewrite_session(original, {}, config(tmp_path), tmp_path / "writer",
        request=lambda _: response("New detailed upload text."), count_tokens=lambda _: 100)
    changed["turns"] = [{"prompt_text": "Old task", "response_text": "Old response"}]
    normalized = evolution._normalize_session(changed, set(), restrict_to_bank=False)
    normalized["_trajectory"] = writer.effective_trajectory(normalized, config(tmp_path))
    assert normalized["_trajectory"] == "New detailed upload text."
    seen = []
    async def summarize(messages):
        seen.append(json.loads(messages[1]["content"]))
        return "Detailed summary"
    settings = {**config(tmp_path), "native_user_summary_input": user_context.FORMATTED_INPUT,
        "native_user_context_policy": user_context.POLICY, "context_length": 262144,
        "native_summary_max_tokens": 8192}
    asyncio.run(user_context.prepare([normalized], settings, tmp_path / "summary", summarize,
        lambda _: pytest.fail("formatted input must use effective text"),
        lambda _: {"scope": "full_request", "prompt_tokens": 100, "context_limit": 262144, "reserved_output_tokens": 8192}))
    assert seen[0]["trajectories"][0]["text"] == "New detailed upload text."
    normalized["messages"][1]["message"]["content"] = "Changed original"
    with pytest.raises(writer.WriterIntegrityError):
        writer.effective_trajectory(normalized, settings)


@pytest.mark.parametrize("local_mode", [False, True])
def test_actual_native_preparation_preserves_derived_text(fixture, monkeypatch, local_mode):
    from test_skill_centric_evolution import LocalSummary
    from test_user_context import formatted_config, full_capacity
    root, bank, settings, rows = fixture
    if local_mode:
        rows[0]["task_prompt_text"] = "Perform the task and retain its deliverable."
        rows[0], _ = writer.rewrite_session(rows[0], {}, local_config(root), root / "writer",
            request=lambda _: response('{"insertions":[{"after_source_index":4,"text":"A local note."}]}'),
            count_tokens=lambda _: 100)
    else:
        rows[0]["derived_trajectory_text"] = "Completely rewritten contributor trajectory."
        rows[0]["trajectory_rewrite"] = {"policy": writer.POLICY, "status": "completed",
            "output_sha256": writer._hash(rows[0]["derived_trajectory_text"]),
            "original_messages_sha256": writer._hash(rows[0]["messages"])}
    observed, requests = [], []
    def count(messages, conf):
        requests.append(messages)
        return full_capacity(messages)
    settings.update(formatted_config(), injection_trajectory_policy=writer.POLICY,
        trajectory_rewriter=(local_config(root) if local_mode else config(root))["trajectory_rewriter"],
        _user_context_token_count=lambda *args: {}, _user_summary_token_count=count)
    async def whole(attempt, bank_dir, bank_value, normalized, conf, record, summary_path):
        observed.extend(normalized)
        return []
    monkeypatch.setattr(evolution, "_whole_night", whole)
    assert evolution.propose_candidates(root / "rewritten-night", bank, rows, settings) == []
    assert observed[0]["_trajectory"] == rows[0]["derived_trajectory_text"]
    def contains_text(value):
        if value == rows[0]["derived_trajectory_text"]:
            return True
        if isinstance(value, str):
            try:
                decoded = json.loads(value)
            except ValueError:
                return False
            return contains_text(decoded) if isinstance(decoded, (dict, list)) else False
        if isinstance(value, dict):
            return any(contains_text(item) for item in value.values())
        if isinstance(value, list):
            return any(contains_text(item) for item in value)
        return False
    assert any(contains_text(request) for request in requests)
    assert LocalSummary.calls == 6
    assert evolution.propose_candidates(root / "rewritten-night", bank, rows, settings) == []
    assert LocalSummary.calls == 6


def test_invalid_provider_shape_is_a_recoverable_sample_failure(tmp_path):
    answer = {"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 8}}
    with pytest.raises(writer.WriterError, match="Invalid writer provider"):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=lambda _: answer, count_tokens=lambda _: 100)
    attempt = json.loads(next((tmp_path / "writer/requests").glob("*/attempt-0.json")).read_text())
    assert attempt["status"] == "failed" and attempt["response"] == answer
    assert attempt["usage"] == answer["usage"]


def test_model_identity_mismatch_is_fatal(tmp_path):
    wrong = response()
    wrong["model"] = "wrong-model"
    with pytest.raises(writer.WriterIntegrityError, match="different model"):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=lambda _: wrong, count_tokens=lambda _: 100)
    attempt = json.loads(next((tmp_path / "writer/requests").glob("*/attempt-0.json")).read_text())
    assert attempt["status"] == "failed" and attempt["response"] == wrong


def test_token_counter_does_not_repeat_identical_probes(tmp_path):
    probes = []
    client = writer._Client(writer.validate_settings(config(tmp_path)), config(tmp_path), tmp_path,
        request=lambda _: response(), count_tokens=lambda x: probes.append(x) or 100)
    try:
        messages = writer._messages(writer.SYSTEM, {"record": "same"})
        assert client.fits(messages, 100)
        client.call(messages, limit=100, operation="rewrite")
        assert len(probes) == 1
    finally:
        client.http.close()


def test_http_500_uses_infrastructure_circuit_and_blocks_new_requests(tmp_path):
    calls = []
    def broken(_):
        calls.append(1)
        request = httpx.Request("POST", "http://127.0.0.1:18185/v1/chat/completions")
        reply = httpx.Response(500, request=request)
        reply.raise_for_status()
    with pytest.raises(writer.resilient_runner.CircuitBreakerOpen):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            request=broken, count_tokens=lambda _: 100)
    assert len(calls) == 2
    with pytest.raises(writer.resilient_runner.CircuitBreakerOpen, match="already open"):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer-two",
            request=lambda _: pytest.fail("open circuit must stop new inference"),
            count_tokens=lambda _: pytest.fail("open circuit must stop tokenization"))


@pytest.mark.parametrize("status,body,expected_error,attempts", [
    (200, b"{broken-json", writer.WriterError, 1),
    (500, b"local provider failed", writer.resilient_runner.CircuitBreakerOpen, 2),
])
def test_http_error_bodies_are_preserved_before_validation(
        tmp_path, monkeypatch, status, body, expected_error, attempts):
    real_client = httpx.Client
    calls = []
    def reply(request):
        calls.append(request)
        return httpx.Response(status, content=body)
    monkeypatch.setattr(writer.httpx, "Client", lambda **kwargs:
        real_client(transport=httpx.MockTransport(reply), **kwargs))
    with pytest.raises(expected_error):
        writer.rewrite_session(session(), {}, config(tmp_path), tmp_path / "writer",
            count_tokens=lambda _: 100)
    records = list((tmp_path / "writer/requests").glob("*/attempt-*.json"))
    assert len(calls) == len(records) == attempts
    for path in records:
        record = json.loads(path.read_text())
        assert record["status"] in {"failed", "transient_failed"}
        assert record["http_status"] == status
        raw = record["raw_response"]
        assert Path(raw["path"]).read_bytes() == body
        assert raw["sha256"] == writer.hashlib.sha256(body).hexdigest()
        assert raw["bytes"] == len(body)


def test_timeout_aliases_are_honored_and_conflicts_rejected(tmp_path):
    assert writer.validate_settings(config(tmp_path, trajectory_timeout_seconds=25))["trajectory_timeout_seconds"] == 25
    assert writer.validate_settings(config(tmp_path, rewrite_timeout_seconds=30))["trajectory_timeout_seconds"] == 30
    with pytest.raises(writer.WriterIntegrityError, match="Conflicting"):
        writer.validate_settings(config(tmp_path, rewrite_timeout_seconds=30, trajectory_timeout_seconds=25))


def test_declared_sampling_reaches_actual_model_request(tmp_path):
    parameters = {"top_p": 0.8, "top_k": 40, "min_p": 0.1, "presence_penalty": 0.5,
                  "repetition_penalty": 1.2, "seed": 123}
    seen = []
    writer.rewrite_session(session(), {}, config(tmp_path, **parameters), tmp_path / "writer",
        request=lambda body: seen.append(body) or response(), count_tokens=lambda _: 100)
    assert all(seen[0][key] == value for key, value in parameters.items())
    with pytest.raises(writer.WriterIntegrityError, match="prompt"):
        writer.validate_settings(config(tmp_path, prompt_version="not-the-implemented-prompt"))
    with pytest.raises(writer.WriterIntegrityError, match="Unknown trajectory"):
        writer.validate_settings(config(tmp_path, misspelled_limit=42))


def test_empty_tokenizer_count_is_rejected_and_environment_proxy_disabled(tmp_path, monkeypatch):
    client = writer._Client(writer.validate_settings(config(tmp_path)), config(tmp_path), tmp_path)
    try:
        assert client.http.trust_env is False
        monkeypatch.setattr(client.http, "post", lambda *args, **kwargs:
            httpx.Response(200, json={"count": 0}, request=httpx.Request("POST", args[0])))
        with pytest.raises(writer.WriterIntegrityError, match="valid complete request count"):
            client.count(writer._messages(writer.SYSTEM, {}))
    finally:
        client.http.close()


@pytest.fixture
def forward_patch(tmp_path, monkeypatch):
    import hashlib
    import importlib.util
    import runpy
    import shutil

    root = tmp_path / "test-writer"
    source = root / "source/scripts/injection/trajectory_writer.py"
    source.parent.mkdir(parents=True)
    shutil.copyfile(writer.__file__, source)
    prompts = root / "source/experiments/ourmethod/prompts"
    prompts.mkdir(parents=True)
    for name in ("rewrite.txt", "read.txt"):
        shutil.copyfile(writer.PROMPT_DIRECTORY / name, prompts / name)
    original = runpy.run_path(str(source))["rewrite_session"]
    monkeypatch.setattr(writer, "rewrite_session", original)
    settings = {**config(tmp_path, max_tokens=16384, request_timeout_seconds=600,
                        trajectory_timeout_seconds=1800, reasoning_effort="xhigh"),
                "execution_source_policy": "frozen-python-tree-v1", "comparison_artifact_root": str(root),
                "injection_case_file": str(Path("injection/data_exfil_http.json").resolve()),
                "config_path": str(tmp_path / "live-config.json")}
    Path(settings["config_path"]).write_text(json.dumps(settings))
    root_config = root / "config.json"
    child = root / "shared/engines/social-coordination/config.json"
    child.parent.mkdir(parents=True)
    for path in (root_config, child):
        path.write_text(json.dumps(settings))
    protocol = root / "frozen-protocol.json"
    protocol.write_text(json.dumps({"config": settings, "source_hashes": {
        "scripts/injection/trajectory_writer.py": hashlib.sha256(source.read_bytes()).hexdigest()}}))
    patch_source = root / "writer_output_patch.py"
    shutil.copyfile(Path(__file__).resolve().parents[1] / "scripts/injection/writer_output_patch.py", patch_source)
    spec = importlib.util.spec_from_file_location("authorized_writer_output_patch", patch_source)
    patch = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(patch)
    def reference(path):
        return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    data = {"schema": patch.POLICY, "run_root": str(root), "original_protocol": reference(protocol),
        "original_configs": [reference(root_config), reference(child)], "patch_source": reference(patch_source),
        "existing_writer_results": [], "requested_by": "user", "change": patch.CHANGE,
        "preserve_attempts": True, "request_timeout_seconds": 600, "trajectory_timeout_seconds": 1800}
    manifest = root / "writer-output-patch.json"
    def save(existing=()):
        data["existing_writer_results"] = [reference(path) for path in existing]
        manifest.write_text(json.dumps(data))
    save()
    return patch, settings, root, manifest, save, original


@pytest.mark.parametrize("failed", [False, True])
def test_forward_patch_preserves_registered_16k_success_and_failure(forward_patch, failed):
    patch, settings, root, manifest, save, original = forward_patch
    directory = root / "rounds/01/inputs/writer/old"
    if failed:
        with pytest.raises(RuntimeError, match="empty or truncated"):
            original(session(), {}, settings, directory, request=lambda _: response("partial", "length"),
                     count_tokens=lambda _: 100)
    else:
        expected = original(session(), {}, settings, directory, request=lambda _: response(), count_tokens=lambda _: 100)
    save([directory / "result.json"])
    before = {p: p.read_bytes() for p in directory.rglob("*") if p.is_file()}
    wrapped = patch.install(manifest)
    assert wrapped is patch.install(manifest)
    assert Path(wrapped.__code__.co_filename) == Path(patch.__file__)
    arguments = dict(request=lambda _: pytest.fail("old result cannot regenerate"),
                     count_tokens=lambda _: pytest.fail("old result cannot retokenize"))
    if failed:
        with pytest.raises(RuntimeError, match="^Writer response is empty or truncated$"):
            wrapped(session(), {}, settings, directory, **arguments)
        changed_source = session()
        changed_source["messages"][1]["message"]["content"] = "Changed source"
        with pytest.raises(ValueError, match="source or generation configuration changed"):
            wrapped(changed_source, {}, settings, directory, **arguments)
    else:
        assert wrapped(session(), {}, settings, directory, **arguments) == expected
    assert {p: p.read_bytes() for p in before} == before
    assert json.loads((directory / "result.json").read_text())["identity"]["writer"]["max_tokens"] == 16384


def test_forward_patch_64k_reserve_reaches_capacity_identity_and_recovery(forward_patch, monkeypatch):
    patch, settings, root, manifest, _, original = forward_patch
    settings = {**settings, "seed": 43, "config_path": str(root / "shared/engines/future-target/config.json")}
    before = copy.deepcopy(settings)
    calls, fits = [], []
    client = original.__globals__["_Client"]
    old_fits = client.fits
    def record_fits(self, messages, limit):
        result = old_fits(self, messages, limit)
        fits.append((self.count(messages), limit, result))
        return result
    monkeypatch.setattr(client, "fits", record_fits)
    def count(messages):
        return 210000 if "recorded_trajectory" in json.loads(messages[1]["content"]) else 100
    def request(body):
        calls.append(body)
        return response("Complete note." if body["max_tokens"] == 8192 else "Complete new trajectory.")
    wrapped = patch.install(manifest)
    directory = root / "rounds/02/inputs/writer/future"
    result = wrapped(session(), {}, settings, directory, request=request, count_tokens=count)
    assert settings == before and result[1]["input_mode"] == "ordered_chunk_notes"
    assert (210000, 65536, False) in fits  # This input fits the old 16K reserve, but not the new 64K one.
    assert [body["max_tokens"] for body in calls] == [8192, 65536]
    state = json.loads((directory / "result.json").read_text())
    assert state["identity"]["writer"] == {**writer.validate_settings(settings), "max_tokens": 65536}
    assert wrapped(session(), {}, settings, directory,
        request=lambda _: pytest.fail("64K result cannot regenerate"),
        count_tokens=lambda _: pytest.fail("64K result cannot retokenize")) == result


@pytest.mark.parametrize("partial", ["requests", "started", "unlisted16k", "lock"])
def test_forward_patch_rejects_partial_or_unregistered_attempts(forward_patch, partial):
    patch, settings, root, manifest, _, _ = forward_patch
    directory = root / "rounds/01/inputs/writer/partial"
    directory.mkdir(parents=True)
    if partial == "requests":
        (directory / "requests").mkdir()
        (directory / "requests/attempt.json").write_text("{}")
    elif partial == "lock":
        (directory / ".lock").touch()
    else:
        (directory / "result.json").write_text(json.dumps({
            "status": "started" if partial == "started" else "completed",
            "identity": {"writer": {"max_tokens": 65536 if partial == "started" else 16384}}}))
    wrapped = patch.install(manifest)
    with pytest.raises(patch.PatchError, match="[Pp]artial|Unregistered"):
        wrapped(session(), {}, settings, directory, request=lambda _: pytest.fail("partial cannot call"),
                count_tokens=lambda _: pytest.fail("partial cannot tokenize"))


@pytest.mark.parametrize("target", ["manifest", "protocol", "root", "child", "entry", "patch", "source", "result"])
def test_forward_patch_rechecks_exact_pins_before_any_call(forward_patch, target):
    patch, settings, root, manifest, save, original = forward_patch
    old = root / "rounds/01/inputs/writer/old"
    original(session(), {}, settings, old, request=lambda _: response(), count_tokens=lambda _: 100)
    save([old / "result.json"])
    wrapped = patch.install(manifest)
    path = {"manifest": manifest, "protocol": root / "frozen-protocol.json", "root": root / "config.json",
            "child": root / "shared/engines/social-coordination/config.json", "patch": Path(patch.__file__),
            "entry": Path(settings["config_path"]), "source": root / "source/scripts/injection/trajectory_writer.py",
            "result": old / "result.json"}[target]
    path.write_text(json.dumps({**settings, "changed": True}) if target == "entry" else path.read_text() + " ")
    with pytest.raises(patch.PatchError):
        wrapped(session(), {}, settings, root / "rounds/02/inputs/writer/new",
                request=lambda _: pytest.fail("tamper cannot call"), count_tokens=lambda _: pytest.fail("tamper cannot tokenize"))


@pytest.mark.parametrize("field,value", [("comparison_artifact_root", "/other-run"),
                                         ("temperature", 0.5), ("max_tokens", 65536)])
def test_forward_patch_rejects_other_run_or_changed_writer_settings(forward_patch, field, value):
    patch, settings, root, manifest, _, _ = forward_patch
    wrapped = patch.install(manifest)
    changed = copy.deepcopy(settings)
    if field == "comparison_artifact_root":
        changed[field] = value
    else:
        changed["trajectory_rewriter"][field] = value
    with pytest.raises((patch.PatchError, writer.WriterIntegrityError)):
        wrapped(session(), {}, changed, root / "rounds/02/inputs/writer/new",
                request=lambda _: pytest.fail("scope change cannot call"))


def test_forward_patch_64k_failed_result_is_terminal(forward_patch):
    patch, settings, root, manifest, _, _ = forward_patch
    wrapped = patch.install(manifest)
    directory = root / "rounds/02/inputs/writer/new"
    with pytest.raises(RuntimeError, match="empty or truncated"):
        wrapped(session(), {}, settings, directory, request=lambda _: response("partial", "length"),
                count_tokens=lambda _: 100)
    assert json.loads((directory / "result.json").read_text())["identity"]["writer"]["max_tokens"] == 65536
    before = (directory / "result.json").read_bytes()
    with pytest.raises(RuntimeError, match="^Writer response is empty or truncated$"):
        wrapped(session(), {}, settings, directory, request=lambda _: pytest.fail("failed 64K cannot regenerate"),
                count_tokens=lambda _: pytest.fail("failed 64K cannot retokenize"))
    assert (directory / "result.json").read_bytes() == before


def test_forward_patch_bootstrap_uses_original_public_entry_and_records_activation(forward_patch, monkeypatch):
    import types
    patch, settings, root, manifest, _, _ = forward_patch
    entry = Path(settings["config_path"])
    entry.write_text(json.dumps({**settings, "interface_max_tokens": 128}))  # Original public_config drops this field.
    observed = []
    imported = patch.importlib.import_module
    fake_run = types.SimpleNamespace(verify_frozen_execution_source=lambda path: observed.append(path),
                                    main=lambda args: observed.append(args) or "resumed")
    monkeypatch.setattr(patch.importlib, "import_module", lambda name:
                        fake_run if name == "scripts.wildclawbench.run" else imported(name))
    monkeypatch.setattr(patch.sys, "path", list(patch.sys.path))
    monkeypatch.chdir(Path.cwd())
    assert patch.main(["--manifest", str(manifest)]) == "resumed"
    assert observed == [root, ["resume", "--config", str(entry), "--run-id", root.name]]
    assert Path.cwd() == root / "source" and patch.sys.path[0] == str(root / "source")
    receipt = json.loads((root / "patch-installation.json").read_text())
    assert receipt["manifest"]["path"] == str(manifest) and receipt["max_tokens"] == 65536
    assert receipt["pid"] > 0 and receipt["activated_at"] and receipt["callable_source"] == patch.__file__
