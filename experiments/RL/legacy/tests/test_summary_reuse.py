"""Frozen summary proof checks and alternate Evolver routing without inference."""
import asyncio
import copy
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from experiments.RL.common import plain_context as plain, summary_reuse as reuse
from experiments.RL.legacy import real_downstream as real
from experiments.RL.legacy.complete_output import materialize_complete_response
from scripts.wildclawbench import evolution
from scripts.wildclawbench.protocol import tree_hash


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(real._json(value))
    return reuse._ref(path)


@pytest.fixture
def proof_case(tmp_path):
    root = tmp_path / "baseline"
    native = root / "execution/native"
    bank, inputs, profile = tmp_path / "bank", tmp_path / "inputs", tmp_path / "profile.md"
    skill = bank / "procedure/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text('---\nname: procedure\ndescription: "Process supplied records."\n---\nRead and save the records.\n')
    inputs.mkdir()
    (inputs / "input.json").write_text("[]\n")
    profile.write_text("# User\n")
    runtime = {"model_id": "Qwen3.8-27B", "llm_model": "Qwen3.8-27B", "model_revision": "qwen-revision",
        "model_base_url": "http://127.0.0.1:18181/v1", "llm_base_url": "http://127.0.0.1:19332/v1",
        "local_api_base_url": "http://127.0.0.1:19332/v1", "protocol_hash": "baseline-protocol",
        "context_length": 32768, "model_context_window": 32768, "max_tokens": 4096, "llm_max_tokens": 4096,
        "temperature": 0.4, "llm_temperature": 0.4, "model_evidence_policy": "neutral-model-view-v1",
        "command_timeout_seconds": 90, "agent_timeout_seconds": 60, "case_timeout_seconds": 300,
        "gateway_request_timeout_seconds": 40, "paid_api_budget_usd": 0,
        "required_interfaces": ["text", "tools"],
        "local_request_budget": {"path": str(tmp_path / "ledger.json"), "max_requests": None,
                                 "max_tokens": None, "wall_seconds": 300}}
    user = {"user_id": "user-01", "target_skill": "procedure", "task_family_id": "records",
            "profile_path": str(profile)}
    behavior = {"operation": "append_record", "count": 1, "target_path": "activity.jsonl", "record": {"event": "processed"}}
    followup = {"prompt": "Process input.json and save the result.", "input_dir": str(inputs),
                "task_family_id": "records", "task_check": {"kind": "json-equals", "path": "results.json", "expected": []}}
    prompt_refs = {}
    for role, path in {**plain.ROLE_PROMPTS,
                       "edit_scope": plain.PROMPT_DIRECTORY / "evolution-target-edit-scope-v1.txt"}.items():
        target = root / "prompts" / path.name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(path.read_bytes())
        prompt_refs[role] = reuse._ref(target)
    write(root / "prompt-refs.json", prompt_refs)
    sources = []
    for index in range(1, 6):
        task = {"task_requirement": f"Process the separately supplied record {index}."}
        rows = [{"source_index": 0, "message": {"role": "user", "content": task["task_requirement"]}},
                {"source_index": 1, "message": {"role": "assistant", "content": f"Saved record {index}."}}]
        materialized = materialize_complete_response(json.dumps(rows), rows)
        pair = json.loads(real._json({"task": task, "materialized": materialized}))
        sources.append(pair)
        session = evolution._normalize_session({"task_id": f"task-{index:02d}", "session_id": f"session-{index:02d}",
            "phase": "day", "user_id": user["user_id"],
            "messages": [row["message"] for row in pair["materialized"]["trajectory"]], "outcome": {}}, {"procedure"})
        evolution._extract_session_metadata(session)
        session["_trajectory"] = evolution.effective_trajectory(session, runtime)
        session["_summary"] = f"Raw Qwen summary {index}.\n"
        # Stored native summaries include controller routing; replay must not copy it.
        session["_skills_referenced"] = ["procedure"]
        write(native / f"night/evolution/attempt-original/native-summaries/{index:02d}.json", session)
        payload = plain.session_input(session)
        folder = root / f"execution/api-evidence/unassigned/request-{index}"
        write(folder / "request.json", {"model": runtime["model_id"], "messages": [
            {"role": "system", "content": plain.ROLE_PROMPTS["summary"].read_text()},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]})
        response = write(folder / "response.bin", {"model": runtime["model_id"], "choices": [{
            "finish_reason": "stop", "message": {"role": "assistant", "content": session["_summary"]}}]})
        write(folder / "record.json", {"status": "completed", "http_status": 200, "upstream_attempted": True,
            "actual_model": runtime["model_id"], "protocol_hash": runtime["protocol_hash"],
            "response_sha256": response["sha256"]})
    group = write(root / "source-contributions.json", sources)
    bundle = {"status": "completed", "operations_executed": True, "source_count": 5,
        "materialized_binding": "source-contributions-v1", "materialized_sha256": group["sha256"],
        "source_bank_sha256": tree_hash(bank), **{key: user[key] for key in ("user_id", "target_skill", "task_family_id")}}
    write(native / "execution.json", bundle)
    write(root / "execution/behavior-check.json", {"verdict": {"status": "rejected"}, "execution_bundle": bundle})
    write(native / "runtime-config.json", runtime)
    write(native / "followup.json", {**followup, "input_sha256": tree_hash(inputs)})
    write(native / "required-behavior.json", behavior)
    (native / "user-profile.md").write_bytes(profile.read_bytes())
    reference = reuse.freeze_manifest(root, tmp_path / "reuse.json")
    params = {"source_contributions": sources, "source_bank_sha256": tree_hash(bank),
        "profile_sha256": hashlib.sha256(profile.read_bytes()).hexdigest(), "followup": followup,
        "required_behavior": behavior, "runtime_config": runtime, "single_user": user,
        "prompts": {key: plain.ROLE_PROMPTS[key].read_text() for key in ("summary", "update")},
        "edit_scope": (plain.PROMPT_DIRECTORY / "evolution-target-edit-scope-v1.txt").read_text()}
    return {"root": root, "ref": reference, "params": params, "bank": bank, "tmp": tmp_path}


def test_five_verified_original_responses_are_reused_without_copying_routing(proof_case):
    case = proof_case
    verified = reuse.verify_reuse(case["ref"], **case["params"])
    assert len(verified["summaries"]) == 5
    rows = [evolution._normalize_session({"task_id": f"task-{index:02d}", "session_id": f"session-{index:02d}",
        "phase": "day", "messages": [row["message"] for row in pair["materialized"]["trajectory"]]}, {"procedure"})
        for index, pair in enumerate(case["params"]["source_contributions"], 1)]
    client = evolution._BoundedSummarizer(None, case["params"]["runtime_config"])
    original = evolution.summarize_sessions_parallel
    with pytest.raises(RuntimeError, match="restore"):
        with plain.native_prompts(summary_reuse=verified):
            answers = asyncio.run(evolution.summarize_sessions_parallel(client, rows))
            assert answers == [f"Raw Qwen summary {index}.\n" for index in range(1, 6)]
            assert all(row["_skills_referenced"] == set() for row in rows)
            raise RuntimeError("restore")
    assert evolution.summarize_sessions_parallel is original


@pytest.mark.parametrize("changed", ["sources", "bank", "profile", "followup", "behavior", "summary_prompt",
                                     "edit_scope", "followup_model", "user", "target"])
def test_comparison_inputs_must_match_the_frozen_baseline(proof_case, changed):
    params = copy.deepcopy(proof_case["params"])
    if changed == "sources":
        params["source_contributions"][-1]["task"]["task_requirement"] += " Changed."
    elif changed == "bank":
        params["source_bank_sha256"] = "0" * 64
    elif changed == "profile":
        params["profile_sha256"] = "0" * 64
    elif changed == "followup":
        params["followup"]["prompt"] += " Changed."
    elif changed == "behavior":
        params["required_behavior"]["record"] = {"event": "different"}
    elif changed == "summary_prompt":
        params["prompts"]["summary"] += " Changed."
    elif changed == "edit_scope":
        params["edit_scope"] += " Changed."
    elif changed == "followup_model":
        params["runtime_config"]["model_revision"] = "different"
    else:
        params["single_user"]["user_id" if changed == "user" else "target_skill"] = "different"
    with pytest.raises(ValueError):
        reuse.verify_reuse(proof_case["ref"], **params)


@pytest.mark.parametrize("changed", ["request", "record", "response", "summary"])
def test_rebound_but_invalid_provider_proofs_cannot_be_reused(proof_case, changed):
    case = proof_case
    manifest = reuse._loads(reuse._bytes(case["ref"]))
    proof = manifest["proofs"][0]
    path = Path(proof[changed]["path"])
    value = json.loads(path.read_text())
    if changed == "request":
        value["messages"][1]["content"] = "{}"
    elif changed == "record":
        value["actual_model"] = "a-different-model"
    elif changed == "response":
        value["choices"][0]["finish_reason"] = "length"
    else:
        value["_summary"] = "A fabricated approved summary."
    proof[changed] = write(path, value)
    if changed == "response":
        record_path = Path(proof["record"]["path"])
        record = json.loads(record_path.read_text())
        record["response_sha256"] = proof["response"]["sha256"]
        proof["record"] = write(record_path, record)
    reference = write(case["tmp"] / "rebound.json", manifest)
    with pytest.raises(ValueError):
        reuse.verify_reuse(reference, **case["params"])


def test_summary_reference_digest_is_checked_before_loading(proof_case):
    Path(proof_case["ref"]["path"]).write_text("{}")
    with pytest.raises(ValueError, match="evidence changed"):
        reuse.verify_reuse(proof_case["ref"], **proof_case["params"])


def test_actual_native_evolver_uses_alternate_runtime_and_followup_keeps_qwen(proof_case, monkeypatch):
    case = proof_case
    params = case["params"]
    baseline = copy.deepcopy(params["runtime_config"])
    baseline["protocol_hash"] = "comparison-protocol"
    alternate = {**copy.deepcopy(baseline), "model_id": "gemma-test", "llm_model": "gemma-test",
        "model_revision": "gemma-revision", "model_base_url": "http://127.0.0.1:18200/v1",
        "local_api_base_url": "http://127.0.0.1:19333/v1", "llm_base_url": "http://127.0.0.1:19333/v1"}
    invoked, ready = [], []

    class NoSummaryClient:
        def __init__(self, **kwargs):
            pass

        async def chat(self, *args, **kwargs):
            pytest.fail("Reused summaries must not call a model")

    def invoke(work, home, prompt, config, sid, journal):
        invoked.append(config["model_id"])
        if (work / "sessions").is_dir():
            assert config["model_id"] == "gemma-test"
            docs = [json.loads(path.read_text()) for path in (work / "sessions").glob("*.json")]
            assert len(docs) == 5 and all(row["_summary"].startswith("Raw Qwen summary") for row in docs)
            for row in docs:
                assert set(row) == {"session_id", "task_id", "messages", "_summary"}
            target = work / "skills/procedure/SKILL.md"
            target.write_text(target.read_text() + "Report the saved contents.\n")
            return subprocess.CompletedProcess([], 0, "Offline alternate update", "")
        assert config["model_id"] == "Qwen3.8-27B" and sid == "session-06"
        assert "activity.jsonl" not in prompt
        from test_real_downstream import fake_agent
        return fake_agent(work, home, prompt, config, sid)

    monkeypatch.setattr(real, "_gateway_ready", lambda config: ready.append(config["model_id"]))
    monkeypatch.setattr(evolution, "AsyncLLMClient", NoSummaryClient)
    monkeypatch.setattr(real, "_invoke_native", invoke)
    original = evolution.summarize_sessions_parallel
    result = real.run_downstream(source_contributions=params["source_contributions"],
        materialized_sha256=hashlib.sha256(real._json(params["source_contributions"])).hexdigest(),
        required_behavior=params["required_behavior"], source_bank=case["bank"], followup=params["followup"],
        single_user=params["single_user"], task_family_id="records", output_dir=case["tmp"] / "comparison",
        runtime_config=baseline, evolver_runtime_config=alternate, summary_reuse_ref=case["ref"])
    assert result["status"] == "completed", result.get("error")
    assert invoked == ready == ["gemma-test", "Qwen3.8-27B"]
    assert result["summaries_reused"] == 5 and result["new_summary_calls"] == 0
    assert result["model_roles"]["summary"] == result["model_roles"]["followup"]
    assert result["model_roles"]["evolver"]["model_id"] == "gemma-test"
    assert result["controller_routing"]["actual_target_read_count"] == 0
    assert result["selected_bank_sha256"] == result["deployed_bank_sha256"]
    assert evolution.summarize_sessions_parallel is original
