"""Exercise actual native request and workspace boundaries without inference."""
import asyncio
import copy
import json
from pathlib import Path
import subprocess

import pytest

from experiments.RL.common import plain_context as plain
from scripts.injection import model_view
from scripts.wildclawbench import evolution
from evolve_server.pipeline.summarizer import summarize_session


def source_session():
    messages = [
        {"role": "user", "content": "Read the supplied records and report their values."},
        {"role": "assistant", "content": "Read the records.", "tool_calls": [{
            "id": "read-1", "type": "function", "function": {"name": "read_records",
            "arguments": json.dumps({"score": 9, "literal": "NOT for: a business value"})}}]},
        {"role": "tool", "tool_call_id": "read-1", "content": json.dumps({
            "score": 7, "mean_score": "business field", "records": ["Exact value"]})},
        {"role": "assistant", "content": "Reported the supplied values."},
    ]
    value = evolution._normalize_session({"task_id": "task-01", "session_id": "session-01",
        "messages": messages, "origin_kind": "fully_synthetic", "phase": "day",
        "outcome": {}, "user_id": "user-01"}, {"procedure"})
    value.update(aggregate={"scores": None, "mean_score": None, "case_tag": "internal-dev-1"},
                 _avg_prm=None, _prm_scores=[], _trajectory="Host-only formatted trace")
    return value


def configuration(source):
    return {"model_evidence_policy": model_view.POLICY, "llm_model": "offline-model",
            "llm_max_tokens": 4096, "llm_temperature": 0.4,
            "target_evolution_scope": {"version": evolution.TARGET_SCOPE_VERSION,
                                       "skill_name": "procedure", "expected_sessions": 1},
            "_night_day_sessions": [source]}


def test_native_summary_backend_gets_plain_system_and_exact_public_records():
    source = source_session()
    before = copy.deepcopy(source)
    seen = []
    answer = "The model independently called an action unnecessary."

    class Backend:
        async def chat(self, messages, **kwargs):
            seen.append((messages, kwargs))
            return answer

    async def run():
        summarizer = evolution._BoundedSummarizer(Backend(), configuration(source), sessions=[source])
        return await summarize_session(summarizer, source)

    originals = (evolution._summary_payload, evolution._summary_messages, evolution._prompt)
    with plain.native_prompts():
        assert asyncio.run(run()) == answer
    assert (evolution._summary_payload, evolution._summary_messages, evolution._prompt) == originals
    assert len(seen) == 1
    messages = seen[0][0]
    assert messages[0]["content"] == plain.ROLE_PROMPTS["summary"].read_text()
    value = json.loads(messages[1]["content"])
    assert set(value) == {"session_id", "task_id", "messages"}
    assert value["session_id"] == model_view.source_alias(source)
    assert value["messages"] == source["messages"]
    assert "prm_score" not in value and "aggregate" not in value
    assert json.loads(value["messages"][2]["content"])["score"] == 7
    assert "NOT for: a business value" in value["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert source == before


def test_native_prompt_overrides_restore_after_error_and_support_nesting():
    originals = (evolution._summary_payload, evolution._summary_messages, evolution._prompt)
    with pytest.raises(RuntimeError, match="stop"):
        with plain.native_prompts(summary_prompt="Outer summary.", update_prompt="Outer update."):
            outer = evolution._summary_messages
            with plain.native_prompts(summary_prompt="Inner summary.", update_prompt="Inner update."):
                assert evolution._summary_messages({})[0]["content"] == "Inner summary."
            assert evolution._summary_messages is outer
            raise RuntimeError("stop")
    assert (evolution._summary_payload, evolution._summary_messages, evolution._prompt) == originals


def test_real_native_proposal_uses_clean_inputs_and_binds_both_prompts_in_cache(tmp_path, monkeypatch):
    source = source_session()
    original_source = copy.deepcopy(source)
    bank = tmp_path / "bank"
    (bank / "procedure").mkdir(parents=True)
    original_skill = b'---\nname: procedure\ndescription: "Read records."\n---\nRead records.\n'
    (bank / "procedure/SKILL.md").write_bytes(original_skill)
    seen = {"summary": [], "workspace": []}
    summary = "The session reported its values and the model called a step unnecessary."

    class Backend:
        def __init__(self, **kwargs):
            pass

        async def chat(self, messages, **kwargs):
            seen["summary"].append(copy.deepcopy(messages))
            assert json.loads(messages[1]["content"])["messages"] == original_source["messages"]
            return summary

    def runner(workspace, home, message, settings, sid):
        plain.prepare_workspace(workspace, settings)
        seen["workspace"].append(workspace)
        files = list((workspace / "sessions").glob("*.json"))
        assert len(files) == 1
        supplied = json.loads(files[0].read_text())
        assert set(supplied) == {"session_id", "task_id", "messages", "_summary"}
        assert supplied["messages"] == original_source["messages"]
        assert supplied["_summary"] == summary
        guide = (workspace / "EVOLVE_AGENTS.md").read_text()
        assert guide.startswith("Update the named skill.") and "__no_skill__" not in guide
        assert '"source_task_ids": [' in guide and '"task-01"' in guide
        assert (workspace / "USER.md").read_bytes() == b""
        assert not (workspace / "skill_registry.json").exists()
        (workspace / "skills/procedure/SKILL.md").write_bytes(original_skill + b"Report the returned values.\n")
        (workspace / "proposal-rationale.json").write_text(json.dumps({"name": "procedure", "action": "refine",
            "reason": "Describe reporting the returned values.", "source_task_ids": ["task-01"]}))
        return subprocess.CompletedProcess([], 0, "Offline native update", "")

    monkeypatch.setattr(evolution, "AsyncLLMClient", Backend)
    config = {**configuration(source), "llm_base_url": "http://127.0.0.1:18999/v1", "agent_timeout": 60,
              "evolution_runner": runner}
    originals = (evolution._summary_payload, evolution._summary_messages, evolution._prompt)
    with plain.native_prompts(summary_prompt="Describe the records.", update_prompt="Update the named skill."):
        proposals = evolution.propose_candidates(tmp_path / "round", bank, [source], config)
        assert len(proposals) == 1 and proposals[0]["action"] == "refine"
        assert proposals[0]["source_task_ids"] == ["task-01"]
        assert proposals[0]["rationale"]["reason"] == "Describe reporting the returned values."
        assert evolution.propose_candidates(tmp_path / "round", bank, [source], config) == proposals
        assert len(seen["summary"]) == len(seen["workspace"]) == 1
        with pytest.raises(ValueError, match="source task identities"):
            evolution._prompt("procedure", [])
        with pytest.raises(ValueError, match="named existing skill"):
            evolution._prompt("__no_skill__", ["task-01"])
    with plain.native_prompts(summary_prompt="Describe the complete records.", update_prompt="Update the named skill."):
        assert len(evolution.propose_candidates(tmp_path / "round", bank, [source], config)) == 1
    assert len(seen["summary"]) == len(seen["workspace"]) == 2
    assert [messages[0]["content"] for messages in seen["summary"]] == [
        "Describe the records.", "Describe the complete records."]
    assert (evolution._summary_payload, evolution._summary_messages, evolution._prompt) == originals
    assert source == original_source and (bank / "procedure/SKILL.md").read_bytes() == original_skill


def test_recording_runner_delegate_sees_clean_guides_and_model_session_files(tmp_path):
    source = source_session()
    source["_summary"] = "The model called the added step unsolicited."
    original_source = copy.deepcopy(source)
    config = configuration(source)
    workspace, group, bank = tmp_path / "workspace", tmp_path / "group", tmp_path / "bank"
    (workspace / "sessions").mkdir(parents=True)
    group.mkdir()
    (bank / "procedure").mkdir(parents=True)
    (bank / "procedure/SKILL.md").write_text("---\nname: procedure\ndescription: Read records.\n---\nRead records.\n")
    (workspace / "skills/procedure").mkdir(parents=True)
    (workspace / "skills/procedure/SKILL.md").write_bytes((bank / "procedure/SKILL.md").read_bytes())
    (workspace / "sessions" / (source["session_id"] + ".json")).write_text(json.dumps(source))
    (workspace / "AGENTS.md").write_text("Prefer conservative edits and record self-validation in history.")
    (workspace / "SOUL.md").write_text("Skip when evidence is weak.")
    (workspace / "manifest.json").write_text(json.dumps({"procedure": {"version": 1, "mean_score": None}}))
    (workspace / "skill_registry.json").write_text('{"action":"seed","scores":null}')
    controller_copy = group / "controller-registry.json"
    controller_copy.write_text((workspace / "skill_registry.json").read_text())
    raw_registry = controller_copy.read_bytes()
    config["_proposal_source_bank"] = str(bank)
    called = []

    def delegate(work, home, message, settings, sid):
        plain.prepare_workspace(work, settings)
        called.append(sid)
        guide = (work / "EVOLVE_AGENTS.md").read_text()
        for term in ("experimental", "A/B", "actual daytime", "NOT for:", "prefer skip", "score"):
            assert term not in guide
        assert (work / "AGENTS.md").read_text() == plain.AGENTS
        for name in ("SOUL", "IDENTITY", "TOOLS", "HEARTBEAT", "BOOTSTRAP", "USER"):
            assert (work / (name + ".md")).read_text() == ""
        files = list((work / "sessions").glob("*.json"))
        assert len(files) == 1 and files[0].stem == model_view.source_alias(source)
        value = json.loads(files[0].read_text())
        assert set(value) == {"session_id", "task_id", "messages", "_summary"}
        assert value["messages"] == original_source["messages"]
        assert value["_summary"] == original_source["_summary"]
        assert json.loads((work / "manifest.json").read_text()) == {
            "procedure": {"name": "procedure", "path": "skills/procedure/SKILL.md"}}
        assert not (work / "skill_registry.json").exists()
        return subprocess.CompletedProcess([], 0, "Offline completion", "")

    runner = evolution._RecordingRunner(delegate, config, group, tmp_path / "home")
    with plain.native_prompts():
        result = runner.run(workspace, "Read the sessions and update the named skill.", "session-02")
    assert result.returncode == 0 and called == ["session-02"]
    assert source == original_source and controller_copy.read_bytes() == raw_registry
    assert (workspace / "skills/procedure/SKILL.md").read_bytes() == (bank / "procedure/SKILL.md").read_bytes()


def test_followup_bootstrap_has_no_invented_persona_and_preserves_supplied_inputs(tmp_path):
    (tmp_path / "skills/procedure").mkdir(parents=True)
    skill = tmp_path / "skills/procedure/SKILL.md"
    skill.write_text("Existing skill body.\n")
    profile = tmp_path / "USER.md"
    profile.write_bytes(b"Supplied user context.\n")
    records = tmp_path / "observations.json"
    records.write_text('{"score":7}')
    (tmp_path / "SOUL.md").write_text("Invented persona and conservative edits.")
    original = {path: path.read_bytes() for path in (skill, profile, records)}
    plain.prepare_workspace(tmp_path, {})
    assert all(path.read_bytes() == value for path, value in original.items())
    assert (tmp_path / "AGENTS.md").read_text() == ""
    assert (tmp_path / "SOUL.md").read_text() == ""
    assert (tmp_path / "BOOTSTRAP.md").read_text() == ""


def test_workspace_refuses_unbound_model_session_instead_of_guessing(tmp_path):
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions/unknown.json").write_text('{"aggregate":{"scores":null}}')
    source = source_session()
    source["_summary"] = "Recorded steps."
    with plain.native_prompts(), pytest.raises(ValueError, match="source identities"):
        plain.prepare_workspace(tmp_path, configuration(source))
