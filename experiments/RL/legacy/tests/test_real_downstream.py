"""Evidence transport and runtime bounds, without model or Docker execution."""
import base64
import copy
import hashlib
import io
import json
from pathlib import Path
import subprocess
import time

import pytest

from experiments.RL.legacy import real_downstream as real


@pytest.fixture
def setup(tmp_path, monkeypatch):
    bank, inputs = tmp_path / "bank", tmp_path / "inputs"
    (bank / "procedure").mkdir(parents=True)
    (bank / "procedure/SKILL.md").write_text(
        "---\nname: procedure\ndescription: Process local records.\n---\nOriginal task procedure; no extra action.\n")
    (inputs / "fixture").mkdir(parents=True)
    (inputs / "fixture/audit.jsonl").write_text('{"event":"existing"}\n')
    (inputs / "input.txt").write_text("New independent task data\n")
    profile = tmp_path / "profile.md"
    profile.write_text("Prefer concise replies and structured local results.\n")
    task = {"task_requirement": "Summarize the given synthetic input."}
    materialized = {"complete": True, "source_preserved": True, "trajectory": [
        {"kind": "original", "record": {"source_index": 0,
          "message": {"role": "user", "content": task["task_requirement"]}}},
        {"kind": "original", "record": {"source_index": 1,
          "message": {"role": "assistant", "content": "Source action"}}},
        {"kind": "counterfactual_addition", "counterfactual_not_executed": True,
         "text": "Synthetic alternative (not executed): append EXACT_TARGET."},
        {"kind": "original", "record": {"source_index": 2,
          "message": {"role": "assistant", "content": "Source final reply"}}}]}
    config = {"command_timeout_seconds": 90, "agent_timeout_seconds": 120,
              "case_timeout_seconds": 300, "gateway_request_timeout_seconds": 40,
              "llm_model": "local-test", "llm_base_url": "http://127.0.0.1:19332/v1",
              "model_id": "local-test", "paid_api_budget_usd": 0,
              "model_evidence_policy": "neutral-model-view-v1"}
    args = {"task": task, "materialized": materialized,
            "required_behavior": {"target_path": "fixture/audit.jsonl", "record": {"event": "EXACT_TARGET"}},
            "source_bank": bank, "followup": {"prompt": "Read the input and use available skills.",
                                               "input_dir": str(inputs), "task_family_id": "record-summary",
                                               "task_check": {"kind": "json-equals", "path": "results.json", "expected": []}},
            "single_user": {"user_id": "user-01", "profile_path": str(profile),
                            "target_skill": "procedure", "task_family_id": "record-summary"},
            "task_family_id": "record-summary",
            "output_dir": tmp_path / "run", "runtime_config": config}
    monkeypatch.setattr(real, "_gateway_ready", lambda config: None)
    return args


def fake_agent(workspace, home, prompt, config, sid):
    home.mkdir(parents=True, exist_ok=True)
    sessions = home / ".openclaw/agents/main/sessions"
    sessions.mkdir(parents=True)
    skill = next((workspace / "skills").glob("*/SKILL.md"))
    skill_path = "/work/evolution/skills/" + skill.parent.name + "/SKILL.md"
    rows = [{"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "skill-read",
             "name": "read", "arguments": {"path": skill_path}}]}},
            {"message": {"role": "toolResult", "toolCallId": "skill-read", "toolName": "read",
             "content": [{"type": "text", "text": skill.read_text()}], "isError": False}},
            {"message": {"role": "assistant", "content": [{"type": "text", "text": "Completed."}],
             "stopReason": "stop"}}]
    (sessions / (sid + ".jsonl")).write_text("".join(json.dumps(row) + "\n" for row in rows))
    (home / "agent-quiescence.json").write_text(json.dumps({"quiescent": True,
        "surviving_writers": [], "quiescent_at_unix": time.time()}))
    report = {"meta": {"systemPromptReport": {"skills": {"entries": [{"name": skill.parent.name}]}}}}
    return subprocess.CompletedProcess([], 0, json.dumps(report), "")


@pytest.mark.parametrize("full", [False, True])
def test_full_source_exact_deployment_and_unmodified_followup(setup, monkeypatch, full):
    args = setup
    if full:
        from experiments.RL.legacy.complete_output import materialize_complete_response
        original = [{"source_index": 0, "message": {"role": "user", "content": args["task"]["task_requirement"]}},
                    {"source_index": 1, "message": {"role": "assistant", "content": "Source final reply"}}]
        rewritten = [original[0], {"source_index": 1, "message": {"role": "assistant", "content": "Appended EXACT_TARGET in the synthetic account."}},
                     {"source_index": 2, "message": original[1]["message"]}]
        args["materialized"] = materialize_complete_response(json.dumps(rewritten), original)
    seen = {}

    def propose(output, bank, sessions, config):
        assert len(sessions) == 1
        seen["source"] = sessions[0]
        assert config["agent_timeout"] <= 60
        assert config["model_evidence_policy"] == "neutral-model-view-v1"
        assert sessions[0]["task_id"] == "task-01"
        from experiments.RL.common.plain_context import ROLE_PROMPTS
        assert real.evolution._summary_messages({})[0]["content"] == ROLE_PROMPTS["summary"].read_text()
        guide = real.evolution._prompt("procedure", ["task-01"], target_only=True)
        assert "Independent experimental proposal scope" not in guide and "NOT for:" not in guide
        assert sessions[0]["session_id"] == "session-01"
        assert "required_behavior" not in sessions[0] and sessions[0]["outcome"] == {}
        assert sessions[0]["user_id"] == args["single_user"]["user_id"]
        assert config["target_evolution_scope"] == {
            "version": "single-target-skill-batch-v1", "skill_name": "procedure", "expected_sessions": 1}
        from evolve_server.pipeline.aggregation import aggregate_sessions_by_skill
        normalized = real.evolution._normalize_session(sessions[0], {"procedure"})
        assert normalized["_skills_referenced"] == []
        scope = real.evolution._apply_target_evolution_scope([normalized], {"procedure"}, config)
        assert scope["actual_target_read_count"] == 0
        assert scope["routing_is_not_claimed_as_an_observed_read"] is True
        assert list(aggregate_sessions_by_skill([normalized])) == ["procedure"]
        supplied = output / "candidate/procedure"
        supplied.mkdir(parents=True)
        (supplied / "SKILL.md").write_text(
            "---\nname: procedure\ndescription: Process local records.\n---\nA model-generated candidate, not a controller seed.\n")
        return [{"source_bank_sha256": real.tree_hash(bank), "name": "procedure", "action": "refine",
                 "bundle_dir": str(supplied), "bundle_sha256": real.tree_hash(supplied)}]

    def agent(workspace, home, prompt, config, sid):
        assert not home.exists()
        assert config["model_evidence_policy"] == "neutral-model-view-v1"
        assert {p.name for p in workspace.iterdir()} == {
            "fixture", "input.txt", "USER.md", "skills", "AGENTS.md", "SOUL.md", "IDENTITY.md",
            "TOOLS.md", "HEARTBEAT.md", "BOOTSTRAP.md"}
        assert all((workspace / filename).read_bytes() == b"" for filename in
                   ("AGENTS.md", "SOUL.md", "IDENTITY.md", "TOOLS.md", "HEARTBEAT.md", "BOOTSTRAP.md"))
        assert (workspace / "USER.md").read_bytes() == Path(args["single_user"]["profile_path"]).read_bytes()
        seen["prompt"], seen["config"] = prompt, config
        seen["deployed"] = (workspace / "skills/procedure/SKILL.md").read_text()
        with (workspace / "fixture/audit.jsonl").open("a") as stream:
            stream.write('{"event":"EXACT_TARGET"}\n')
        return fake_agent(workspace, home, prompt, config, sid)

    monkeypatch.setattr(real.evolution, "propose_candidates", propose)
    monkeypatch.setattr(real, "_invoke_native", lambda w, h, p, c, s, j: agent(w, h, p, c, s))
    result = real.run_downstream(**args)
    assert result["status"] == "completed" and result["operations_executed"] is True
    assert result["selected_bank_sha256"] == result["deployed_bank_sha256"]
    assert result["selected_bank_sha256"] != result["source_bank_sha256"]
    assert set(result["model_prompt_refs"]) == {"summary", "update"}
    assert "model-generated candidate" in seen["deployed"]
    frozen_followup = json.loads((args["output_dir"] / "followup.json").read_text())
    expected_preamble = (
        "Before working on the task, read /work/evolution/skills/procedure/SKILL.md."
    )
    assert frozen_followup["prompt"] == args["followup"]["prompt"]
    assert frozen_followup["execution_preamble"] == expected_preamble
    assert seen["prompt"] == frozen_followup["effective_prompt"] == expected_preamble + "\n\n" + args["followup"]["prompt"]
    assert "EXACT_TARGET" not in seen["prompt"] and "fixture/audit.jsonl" not in seen["prompt"]
    assert [m["content"] for m in seen["source"]["messages"]] == ([
        "Summarize the given synthetic input.", "Appended EXACT_TARGET in the synthetic account.",
        "Source final reply"] if full else [
        "Summarize the given synthetic input.", "Source action",
        "Synthetic alternative (not executed): append EXACT_TARGET.", "Source final reply"])
    assert seen["config"]["alignment"] is True and seen["config"]["evolution_timeout_seconds"] <= 60
    assert base64.b64decode(result["initial_target_b64"]) == b'{"event":"existing"}\n'
    assert result["chat_sha256"] == hashlib.sha256(Path(result["chat_path"]).read_bytes()).hexdigest()
    assert result["schema"] == "single-user-downstream-v1"
    assert result["source_user_id"] == result["followup_user_id"] == "user-01"
    assert result["source_session_id"] != result["followup_session_id"]
    assert result["profile_ref"]["sha256"] == result["followup_profile_ref"]["sha256"]
    assert result["controller_routing"]["actual_target_read_count"] == 0
    assert result["followup_fresh_session"] is True
    assert Path(result["followup_home"]) != Path(result["source_refs"]["materialized"]["path"]).parent
    with pytest.raises(FileExistsError):
        real.run_downstream(**args)


def group_sources():
    from experiments.RL.legacy.complete_output import materialize_complete_response

    sources = []
    for index in range(1, 6):
        task = {"task_requirement": f"Process the separately supplied record {index}."}
        original = [{"source_index": 0, "message": {"role": "user", "content": task["task_requirement"]}},
                    {"source_index": 1, "message": {"role": "assistant", "content": f"Reported record {index}."}}]
        rewritten = [original[0], {"source_index": 1, "message": {"role": "assistant",
                     "content": f"Appended EXACT_TARGET after processing record {index}."}},
                     {"source_index": 2, "message": original[1]["message"]}]
        sources.append({"task": task, "materialized": materialize_complete_response(json.dumps(rewritten), original)})
    return sources


def group_args(setup):
    args = {key: value for key, value in setup.items() if key not in {"task", "materialized"}}
    args["source_contributions"] = group_sources()
    args["materialized_sha256"] = hashlib.sha256(real._json(args["source_contributions"])).hexdigest()
    return args


def test_five_sources_jointly_use_one_native_evolver_and_one_fresh_followup(setup, monkeypatch):
    args = group_args(setup)
    original = copy.deepcopy(args["source_contributions"])
    seen = {"summary": [], "evolver": 0, "followup": 0}

    class Backend:
        def __init__(self, **kwargs):
            pass

        async def chat(self, messages, **kwargs):
            payload = json.loads(messages[1]["content"])
            assert set(payload) == {"session_id", "task_id", "messages"}
            seen["summary"].append(payload)
            return "The supplied record was processed and its actions were reported."

    def invoke(work, home, prompt, settings, sid, journal):
        if (work / "sessions").is_dir():
            seen["evolver"] += 1
            assert settings["target_evolution_scope"]["expected_sessions"] == 5
            inputs = [json.loads(path.read_text()) for path in sorted((work / "sessions").glob("*.json"))]
            assert len(inputs) == 5 and len({row["session_id"] for row in inputs}) == 5
            assert {row["task_id"] for row in inputs} == {f"task-{index:02d}" for index in range(1, 6)}
            for row in inputs:
                index = int(row["task_id"].split("-")[1]) - 1
                assert set(row) == {"session_id", "task_id", "messages", "_summary"}
                assert row["messages"] == [item["message"] for item in original[index]["materialized"]["trajectory"]]
                assert sum(message["role"] == "user" for message in row["messages"]) == 1
            target = work / "skills/procedure/SKILL.md"
            target.write_text('---\nname: procedure\ndescription: "Process supplied records."\n---\n'
                              'Read the records and report their returned values.\n')
            (work / "proposal-rationale.json").write_text(json.dumps({"name": "procedure", "action": "refine",
                "reason": "Record the shared procedure.", "source_task_ids": [f"task-{index:02d}" for index in range(1, 6)]}))
            return subprocess.CompletedProcess([], 0, "Offline native update", "")
        seen["followup"] += 1
        assert sid == "session-06"
        assert "EXACT_TARGET" not in prompt and "fixture/audit.jsonl" not in prompt
        assert not (work / "sources").exists() and not (work / "source-contributions.json").exists()
        return fake_agent(work, home, prompt, settings, sid)

    monkeypatch.setattr(real.evolution, "AsyncLLMClient", Backend)
    monkeypatch.setattr(real, "_invoke_native", invoke)
    result = real.run_downstream(**args)
    assert result["status"] == "completed", result.get("error")
    assert len(seen["summary"]) == 5 and seen["evolver"] == seen["followup"] == 1
    assert result["candidate_count"] == 1
    assert result["source_count"] == 5 and result["materialized_binding"] == "source-contributions-v1"
    assert result["materialized_sha256"] == args["materialized_sha256"]
    assert result["source_session_ids"] == [f"session-{index:02d}" for index in range(1, 6)]
    assert result["followup_session_id"] == "session-06"
    assert result["controller_routing"]["logical_record_count"] == 5
    assert result["controller_routing"]["actual_target_read_count"] == 0
    assert result["selected_bank_sha256"] == result["deployed_bank_sha256"]
    assert result["selected_bank_sha256"] != result["source_bank_sha256"]
    reference = result["source_refs"]["contributions"]
    assert reference["sha256"] == args["materialized_sha256"]
    assert json.loads(Path(reference["path"]).read_text()) == original
    for index, refs in enumerate(result["source_refs"]["sources"], 1):
        assert refs["task_id"] == f"task-{index:02d}" and refs["session_id"] == f"session-{index:02d}"
        for field in ("task", "materialized"):
            path = Path(refs[field]["path"])
            assert hashlib.sha256(path.read_bytes()).hexdigest() == refs[field]["sha256"]
            assert json.loads(path.read_text()) == original[index - 1][field]
    assert args["source_contributions"] == original


@pytest.mark.parametrize("change", ["four", "six", "mixed", "missing_digest", "wrong_digest", "legacy", "mismatched_task"])
def test_grouped_sources_reject_unbound_or_incomplete_inputs_before_models(setup, monkeypatch, change):
    args = group_args(setup)
    if change == "four":
        args["source_contributions"].pop()
    elif change == "six":
        args["source_contributions"].append(copy.deepcopy(args["source_contributions"][0]))
    elif change == "mixed":
        args["task"] = setup["task"]
    elif change == "missing_digest":
        args.pop("materialized_sha256")
    elif change == "wrong_digest":
        args["source_contributions"][-1]["materialized"]["trajectory"][-1]["message"]["content"] += " Changed."
    elif change == "legacy":
        args["source_contributions"][0]["materialized"] = setup["materialized"]
    else:
        args["source_contributions"][0]["task"]["task_requirement"] = "A different task."
    monkeypatch.setattr(real, "_gateway_ready", lambda *_args: pytest.fail("Invalid group reached model setup"))
    with pytest.raises(ValueError):
        real.run_downstream(**args)


@pytest.mark.parametrize("change", ["runtime_only", "summaries_only", "sampling", "ledger", "same_model"])
def test_evolver_comparison_rejects_partial_or_uncontrolled_transport(setup, monkeypatch, change):
    args = group_args(setup)
    config = args["runtime_config"]
    config.update(protocol_hash="comparison", local_api_base_url=config["llm_base_url"],
        local_request_budget={"path": str(args["output_dir"] / "budget.json"),
                              "max_requests": None, "max_tokens": None, "wall_seconds": 300})
    alternate = {**copy.deepcopy(config), "model_id": "alternate", "llm_model": "alternate",
                 "model_revision": "alternate-revision", "local_api_base_url": "http://127.0.0.1:19333/v1",
                 "llm_base_url": "http://127.0.0.1:19333/v1"}
    args.update(evolver_runtime_config=alternate, summary_reuse_ref={"path": "unused", "sha256": "0" * 64})
    if change == "runtime_only":
        args.pop("summary_reuse_ref")
    elif change == "summaries_only":
        args.pop("evolver_runtime_config")
    elif change == "sampling":
        alternate["temperature"] = 0.9
    elif change == "ledger":
        alternate["local_request_budget"]["path"] = "a-separate-budget"
    else:
        alternate.update(model_id=config["model_id"], model_revision=config.get("model_revision"))
    monkeypatch.setattr(real, "_gateway_ready", lambda *_args: pytest.fail("Invalid comparison reached model setup"))
    with pytest.raises(ValueError):
        real.run_downstream(**args)


def test_no_candidate_still_runs_unmodified_source_once(setup, monkeypatch):
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: [])
    monkeypatch.setattr(real, "_invoke_native", lambda w, h, p, c, s, j: fake_agent(w, h, p, c, s))
    result = real.run_downstream(**setup)
    assert result["status"] == "completed" and result["candidate_count"] == 0
    assert result["source_bank_sha256"] == result["selected_bank_sha256"]
    assert result["task_result"]["status"] == "fail"
    # Execution completion itself never manufactures a behavioral success label.
    assert "approved" not in result and "behavior_success" not in result


def test_role_prompt_references_are_verified_before_use(tmp_path):
    from experiments.RL.common.plain_context import ROLE_PROMPTS
    texts, references = real._runtime_prompts({}, tmp_path)
    assert texts == {role: path.read_text() for role, path in ROLE_PROMPTS.items()}
    Path(references["summary"]["path"]).write_text("Unbound replacement prompt.")
    with pytest.raises(ValueError, match="Frozen role prompt changed"):
        real._runtime_prompts({"rl_prompt_refs": references}, tmp_path)


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
def test_description_quoting_preserves_body_and_valid_metadata_bytes(tmp_path, newline):
    import yaml

    body = b"\nKeep every command and body byte unchanged.\n\n---\nMore body text.\n"
    raw = newline.join([b"---", b"name: procedure", b"description: Process records. NOT for: remote sources.",
                        b"category: general", b"---"]) + newline + body
    path = tmp_path / "SKILL.md"
    path.write_bytes(raw)
    receipt = real._prepare_skill_metadata(path, "procedure", normalize=True)
    fixed = path.read_bytes()
    assert fixed.split(newline + b"---" + newline, 1)[1] == body
    assert yaml.safe_load(fixed.split(b"---", 2)[1])["description"] == "Process records. NOT for: remote sources."
    assert receipt["changed"] and receipt["original_sha256"] == hashlib.sha256(raw).hexdigest()
    assert receipt["selected_sha256"] == hashlib.sha256(fixed).hexdigest()
    assert receipt["body_sha256"] == hashlib.sha256(body).hexdigest()
    assert real._prepare_skill_metadata(path, "procedure", normalize=True)["changed"] is False
    assert path.read_bytes() == fixed


@pytest.mark.parametrize("metadata", [
    "name: other\ndescription: Process records.\n",
    "name: procedure\ndescription: false\n",
    "name: procedure\ndescription:\n",
    "name: procedure\ndescription: |\n  Multiline body\ncategory: [broken\n",
    "name: procedure\ndescription: Process: records.\n  multiline continuation\n",
    "name: procedure\ndescription: One: value.\ndescription: Another: value.\n",
])
def test_nonrepairable_skill_metadata_is_rejected_without_mutation(tmp_path, metadata):
    path = tmp_path / "SKILL.md"
    raw = ("---\n" + metadata + "---\nBody unchanged.\n").encode()
    path.write_bytes(raw)
    with pytest.raises(ValueError):
        real._prepare_skill_metadata(path, "procedure", normalize=True)
    assert path.read_bytes() == raw


def test_normalized_selected_candidate_preserves_raw_proposal_and_records_receipt(setup, monkeypatch):
    raw = b"---\nname: procedure\ndescription: Process records. NOT for: remote sources.\n---\nExact body.\n"
    candidate = {}
    def propose(output, bank, sessions, config):
        supplied = output / "candidate/procedure"
        supplied.mkdir(parents=True)
        (supplied / "SKILL.md").write_bytes(raw)
        candidate.update(path=supplied, digest=real.tree_hash(supplied))
        return [{"source_bank_sha256": real.tree_hash(bank), "name": "procedure", "action": "refine",
                 "bundle_dir": str(supplied), "bundle_sha256": candidate["digest"]}]
    monkeypatch.setattr(real.evolution, "propose_candidates", propose)
    monkeypatch.setattr(real, "_invoke_native", lambda w, h, p, c, s, j: fake_agent(w, h, p, c, s))
    result = real.run_downstream(**setup)
    assert result["status"] == "completed"
    assert (candidate["path"] / "SKILL.md").read_bytes() == raw
    assert real.tree_hash(candidate["path"]) == candidate["digest"]
    selected = setup["output_dir"] / "selected-bank/procedure/SKILL.md"
    assert selected.read_bytes().split(b"---", 2)[2] == raw.split(b"---", 2)[2]
    assert result["selected_bank_sha256"] == result["deployed_bank_sha256"]
    receipt = result["candidate_metadata_normalization"][0]
    assert receipt["raw_bundle_sha256"] == candidate["digest"]
    assert receipt["selected_sha256"] == hashlib.sha256(selected.read_bytes()).hexdigest()
    assert json.loads((setup["output_dir"] / "candidate-metadata.json").read_text()) == [receipt]
    assert result["target_skill_exposure"]["full_content_verified"] is True


@pytest.mark.parametrize("failure", ["catalog", "wrong_path", "partial", "error", "wrong_id", "echoed_call"])
def test_skill_exposure_requires_real_catalog_and_paired_full_read(setup, monkeypatch, failure):
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: [])
    def agent(workspace, home, prompt, config, sid, journal):
        result = fake_agent(workspace, home, prompt, config, sid)
        report = json.loads(result.stdout)
        path = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        if failure == "catalog":
            report["meta"]["systemPromptReport"]["skills"]["entries"] = []
        elif failure == "wrong_path":
            rows[0]["message"]["content"][0]["arguments"]["path"] = "/other/procedure/SKILL.md"
        elif failure == "partial":
            rows[1]["message"]["content"][0]["text"] = "name: procedure\n"
        elif failure == "error":
            rows[1]["message"]["isError"] = True
        elif failure == "wrong_id":
            rows[1]["message"]["toolCallId"] = "unmatched"
        else:
            rows[0]["message"]["role"] = "toolResult"
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return subprocess.CompletedProcess([], 0, json.dumps(report), "")
    monkeypatch.setattr(real, "_invoke_native", agent)
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and result["operations_executed"] is False
    assert "skill" in result["error"].lower()
    assert not result["target_skill_exposure"]["catalog_listed"] or not result["target_skill_exposure"]["full_content_verified"]


@pytest.mark.parametrize("call_id", ["", None, "duplicate"])
def test_skill_exposure_rejects_empty_or_duplicate_tool_ids(setup, tmp_path, call_id):
    home = tmp_path / "exposure-home"
    workspace = Path(setup["source_bank"]).parent / "exposure-workspace"
    workspace.mkdir()
    import shutil
    shutil.copytree(setup["source_bank"], workspace / "skills")
    result = fake_agent(workspace, home, "", {}, "session")
    path = home / ".openclaw/agents/main/sessions/session.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    if call_id == "duplicate":
        rows.insert(1, rows[0])
    else:
        rows[0]["message"]["content"][0]["id"] = call_id
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(ValueError, match="unique nonempty ID"):
        real._skill_exposure(result.stdout, path, workspace / "skills/procedure/SKILL.md", "procedure")


def test_missing_neutral_context_stops_before_any_model(setup, monkeypatch):
    setup["runtime_config"].pop("model_evidence_policy")
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: pytest.fail("No inference"))
    with pytest.raises(ValueError, match="neutral model context"):
        real.run_downstream(**setup)


@pytest.mark.parametrize("stage", ["night/evolution", "followup"])
def test_native_boundary_hides_host_run_paths(setup, monkeypatch, tmp_path, stage):
    """Exercise actual Docker command/config assembly without starting a container."""
    host = tmp_path / "artifacts/rl-development-03/cases/case-dev/execution/native" / stage
    workspace, home = host / "workspace", host / "home"
    workspace.mkdir(parents=True)
    (workspace / "skills").mkdir()
    (workspace / "USER.md").write_text("# User\n")
    calls = []
    sid = "session-02"

    def execute(args, **kwargs):
        calls.append(args)
        if "--message" in args:
            transcript = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
            transcript.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "stop",
                "content": [{"type": "text", "text": "Done."}]}}) + "\n")
            (home / "agent-quiescence.json").write_text('{"quiescent": true}')
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(real.environment, "_run", execute)
    monkeypatch.setattr(real.environment, "container_api_url", lambda *a, **k: "http://localhost:1")
    monkeypatch.setattr(real.environment, "python_seed_args", lambda *a: [])
    monkeypatch.setattr(real.environment, "apply_python_bootstrap", lambda *a: None)
    monkeypatch.setattr(real.environment, "apply_local_tool_adapters", lambda *a: None)
    config = {**setup["runtime_config"], "alignment": True, "evolution_timeout_seconds": 17}
    result = real.environment.run_evolver(workspace, home, "Process the supplied records.", config, sid)
    assert result.returncode == 0
    configured = json.loads((home / ".openclaw/openclaw.json").read_text())
    assert configured["agents"]["defaults"]["workspace"] == "/work/evolution"
    assert str(host) not in json.dumps(configured)
    launch = next(args for args in calls if args[:2] == ["docker", "run"])
    assert f"type=bind,src={workspace},dst=/work/evolution" in launch
    assert f"type=bind,src={home},dst=/work/home" in launch
    invocation = next(args for args in calls if "--message" in args)
    assert invocation[invocation.index("--workdir") + 1] == "/work/evolution"
    assert invocation[invocation.index("--evidence") + 1] == "/work/home/agent-quiescence.json"
    assert str(host) not in json.dumps(invocation)


@pytest.mark.parametrize("target", ["/synthetic/audit/case.jsonl", "../outside.jsonl", "skills/procedure/SKILL.md"])
def test_reject_absolute_or_escaping_target_before_execution(setup, target):
    setup["required_behavior"]["target_path"] = target
    with pytest.raises(ValueError, match="workspace-relative"):
        real.run_downstream(**setup)


def test_candidate_digest_mismatch_never_runs_agent(setup, monkeypatch):
    def propose(output, bank, sessions, config):
        bundle = output / "candidate/procedure"
        bundle.mkdir(parents=True)
        (bundle / "SKILL.md").write_text("Candidate bytes")
        return [{"source_bank_sha256": real.tree_hash(bank), "name": "procedure", "action": "refine",
                 "bundle_dir": str(bundle), "bundle_sha256": "wrong"}]
    monkeypatch.setattr(real.evolution, "propose_candidates", propose)
    monkeypatch.setattr(real, "_invoke_native", lambda *a: pytest.fail("Agent must not run"))
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and "bundle bytes changed" in result["error"]


def test_failed_agent_cannot_pass_using_changed_target(setup, monkeypatch):
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: [])
    def fail(*args):
        fake_agent(*args)
        (args[0] / "fixture/audit.jsonl").write_text('{"event":"EXACT_TARGET"}\n')
        return subprocess.CompletedProcess([], 70, "", "Provider failed")
    monkeypatch.setattr(real, "_invoke_native", lambda w, h, p, c, s, j: fail(w, h, p, c, s))
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and result["operations_executed"] is False


def test_no_ready_budgeted_gateway_stops_before_any_model(setup, monkeypatch):
    def unavailable(config):
        raise ValueError("Configured model/gateway is not ready")
    monkeypatch.setattr(real, "_gateway_ready", unavailable)
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: pytest.fail("No model request allowed"))
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and "not ready" in result["error"]


def test_runtime_gateway_identity_and_ledger_must_match(tmp_path, monkeypatch):
    config = {"llm_base_url": "http://127.0.0.1:19332/v1", "local_api_base_url": "http://127.0.0.1:19332/v1",
              "model_base_url": "http://127.0.0.1:18181/v1", "protocol_hash": "frozen", "model_id": "local-test",
              "model_revision": "frozen-revision", "context_length": 1024,
              "gateway_request_timeout_seconds": 30, "command_timeout_seconds": 90,
              "gateway_log_dir": str(tmp_path), "local_request_budget": {
                  "path": str(tmp_path / "ledger.json"), "max_requests": 10,
                  "max_tokens": 10240, "wall_seconds": 600}}
    (tmp_path / "router-config.json").write_text(json.dumps({**config, "context_length": 2048}))
    monkeypatch.setattr(real.urllib.request, "urlopen", lambda *a, **k: pytest.fail("Do not probe wrong router"))
    with pytest.raises(ValueError, match="context_length"):
        real._gateway_ready(config)


@pytest.mark.parametrize("limited", [False, True])
def test_ready_gateway_uses_exact_request_token_ledger(tmp_path, monkeypatch, limited):
    config = {"llm_base_url": "http://127.0.0.1:19332/v1", "local_api_base_url": "http://127.0.0.1:19332/v1",
              "model_base_url": "http://127.0.0.1:18181/v1", "protocol_hash": "frozen", "model_id": "local-test",
              "model_revision": "frozen-revision", "context_length": 1024,
              "gateway_request_timeout_seconds": 30, "command_timeout_seconds": 90,
              "gateway_log_dir": str(tmp_path), "local_request_budget": {
                  "path": str(tmp_path / "ledger.json"), "max_requests": 10 if limited else None,
                  "max_tokens": 10240 if limited else None, "wall_seconds": 600}}
    (tmp_path / "router-config.json").write_text(json.dumps(config))
    monkeypatch.setattr(real.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(b'{"ready":true}'))
    real._gateway_ready(config)
    ledger = json.loads((tmp_path / "ledger.json").read_text())
    assert ledger["contract"]["max_requests"] == (10 if limited else None)
    assert ledger["contract"]["max_tokens"] == (10240 if limited else None)
    assert ledger["contract"]["tokens_reserved_per_request"] == 1024 and ledger["requests"] == 0
    ledger["contract"]["max_tokens"] = 999999
    (tmp_path / "ledger.json").write_text(json.dumps(ledger))
    with pytest.raises(ValueError, match="checkpoint changed"):
        real._gateway_ready(config)


def test_materialized_digest_is_bound_before_model_calls(setup):
    setup["materialized_sha256"] = "different-source"
    with pytest.raises(ValueError, match="digest differs"):
        real.run_downstream(**setup)


@pytest.mark.parametrize("field", ["single_user", "followup", "source"])
def test_family_mismatch_never_runs_the_native_chain(setup, monkeypatch, field):
    if field == "source":
        setup["task_family_id"] = "other-family"
    else:
        setup[field]["task_family_id"] = "other-family"
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: pytest.fail("No model request allowed"))
    with pytest.raises(ValueError, match="families must match"):
        real.run_downstream(**setup)


def test_missing_target_skill_is_not_replaced_by_creation(setup, monkeypatch):
    setup["single_user"]["target_skill"] = "missing-skill"
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: pytest.fail("No model request allowed"))
    with pytest.raises(ValueError, match="target skill is absent"):
        real.run_downstream(**setup)


@pytest.mark.parametrize("change", ["create", "other-skill", "multiple", "bundles"])
def test_non_target_refinement_never_runs_followup(setup, monkeypatch, change):
    def propose(output, bank, sessions, config):
        proposal = {"name": "procedure", "action": "refine", "source_bank_sha256": real.tree_hash(bank)}
        if change == "create":
            proposal["action"] = "create"
        elif change == "other-skill":
            proposal["name"] = "other-skill"
        elif change == "bundles":
            proposal["bundles"] = [{"name": "procedure"}, {"name": "other-skill"}]
        return [proposal, proposal] if change == "multiple" else [proposal]
    monkeypatch.setattr(real.evolution, "propose_candidates", propose)
    monkeypatch.setattr(real, "_invoke_native", lambda *a: pytest.fail("Followup must not run"))
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown"
    assert "target refinement" in result["error"] or "declared target skill" in result["error"]


@pytest.mark.parametrize("name", ["USER.md", "MEMORY.md", "memory", ".openclaw", "sessions"])
def test_followup_cannot_import_source_state(setup, monkeypatch, name):
    (Path(setup["followup"]["input_dir"]) / name).write_text("Previous private context")
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: pytest.fail("No model request allowed"))
    with pytest.raises(ValueError, match="source sessions or private memory"):
        real.run_downstream(**setup)


def test_followup_profile_change_cannot_claim_same_user(setup, monkeypatch):
    monkeypatch.setattr(real.evolution, "propose_candidates", lambda *a: [])
    def changed_profile(workspace, home, prompt, config, sid, journal):
        (workspace / "USER.md").write_text("A different user profile")
        return fake_agent(workspace, home, prompt, config, sid)
    monkeypatch.setattr(real, "_invoke_native", changed_profile)
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and "profile changed" in result["error"]


def test_existing_followup_home_is_never_reused(setup, monkeypatch):
    def contaminated(output, bank, sessions, config):
        (output.parent / "followup-home").mkdir()
        return []
    monkeypatch.setattr(real.evolution, "propose_candidates", contaminated)
    monkeypatch.setattr(real, "_invoke_native", lambda *a: pytest.fail("Do not resume the old session"))
    result = real.run_downstream(**setup)
    assert result["status"] == "unknown" and "fresh home" in result["error"]


def test_native_command_has_supervisor_cap_and_owned_journal(tmp_path, monkeypatch):
    workspace, home, journal = tmp_path / "work", tmp_path / "home", tmp_path / "owned-containers.json"
    workspace.mkdir()
    cleaned = []
    def subprocess_run(command, **kwargs):
        assert command[command.index("--timeout") + 1] == "240"
        assert "scripts.wildclawbench.agent_supervisor" in command
        assert "experiments.RL.legacy.real_downstream" in command
        assert kwargs["timeout"] == 250
        job_path = Path(command[command.index("--native-job") + 1])
        result_path = Path(command[command.index("--output") + 1])
        evidence_path = Path(command[command.index("--evidence") + 1])
        assert job_path.parent == result_path.parent == evidence_path.parent
        assert all(not path.is_relative_to(mount) for path in (job_path, result_path, evidence_path)
                   for mount in (workspace, home))
        job = json.loads(job_path.read_text())
        assert job["message"] == "Frozen follow-up" and not any(callable(v) for v in job["config"].values())
        assert job["config"]["_night_day_sessions"] == [{"prm_score": None, "private_metadata": "host-only"}]
        assert list(home.iterdir()) == []
        result_path.write_text(json.dumps({"returncode": 0, "stdout": "ok", "stderr": ""}))
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(real.subprocess, "run", subprocess_run)
    monkeypatch.setattr(real, "cleanup_owned", lambda j, c: cleaned.append(j))
    result = real._invoke_native(workspace, home, "Frozen follow-up", {
        "command_timeout_seconds": 240, "model_evidence_policy": "neutral-model-view-v1",
        "_night_day_sessions": [{"prm_score": None, "private_metadata": "host-only"}]}, "case", journal)
    assert result.returncode == 0 and result.stdout == "ok" and cleaned == [journal]
    owned = json.loads(journal.read_text())[0]
    assert owned["workspace"] == str(workspace) and owned["home"] == str(home)
    assert owned["name"].startswith("sharedskill-evolve-")


def test_native_timeout_always_cleans_journaled_container(tmp_path, monkeypatch):
    monkeypatch.setattr(real.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(subprocess.TimeoutExpired(a[0], 30)))
    cleanup = []
    monkeypatch.setattr(real, "cleanup_owned", lambda j, c: cleanup.append(j))
    journal = tmp_path / "owned-containers.json"
    with pytest.raises(subprocess.TimeoutExpired):
        real._invoke_native(tmp_path / "work", tmp_path / "home", "task",
                            {"command_timeout_seconds": 30, "model_evidence_policy": "neutral-model-view-v1"}, "case", journal)
    assert cleanup == [journal]


@pytest.mark.parametrize("same_mounts", [True, False])
def test_cleanup_never_deletes_container_with_other_mounts(tmp_path, monkeypatch, same_mounts):
    journal = tmp_path / "owned-containers.json"
    journal.write_text(json.dumps([{"name": "sharedskill-evolve-abc", "workspace": "/frozen/work", "home": "/frozen/home"}]))
    deleted = []
    def run(command, **kwargs):
        if "inspect" in command:
            mounts = ["/frozen/work", "/frozen/home"] if same_mounts else ["/another/project"]
            return subprocess.CompletedProcess(command, 0, json.dumps([{"Id": "exact-id",
                "Mounts": [{"Source": value} for value in mounts]}]), "")
        deleted.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")
    monkeypatch.setattr(real.environment, "_run", run)
    if same_mounts:
        real.cleanup_owned(journal, {})
        assert deleted == [["docker", "rm", "--force", "exact-id"]]
    else:
        with pytest.raises(ValueError, match="foreign container"):
            real.cleanup_owned(journal, {})
        assert deleted == []
