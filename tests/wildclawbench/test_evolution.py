import importlib.util
import asyncio
import copy
import hashlib
import json
import pathlib
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from scripts.wildclawbench import evolution as actual_evolution
MODULE = pathlib.Path(actual_evolution.__file__)
spec = importlib.util.spec_from_file_location("scripts.wildclawbench.test_evolution_isolated", MODULE)
e = importlib.util.module_from_spec(spec)
spec.loader.exec_module(e)

class FakeClient:
    def __init__(self, **kwargs):
        pass

    async def chat(self, messages, **kwargs):
        return (
            "The observed real tool result identifies a missing procedural step, "
            "while successful cases provide invariants to preserve."
        )


e.AsyncLLMClient = FakeClient


class EvolutionTests(unittest.TestCase):
    def repair_policy(self):
        return {"version": "bounded-summary-v1", "enable_thinking": False,
                "max_prompt_bytes": 12000, "max_output_tokens": 4096}

    def test_summary_repair_preserves_all_interactions_and_only_deduplicates_equal_results(self):
        session = self.session()
        observation = {"tool_name": "exec", "tool_call_id": "same", "content": "read result", "has_error": False}
        other = {**observation, "tool_call_id": "different"}
        session["turns"] = [{"prompt_text": "task", "response_text": f"turn {i}: " + "汉字" * 100,
                             "tool_results": [observation], "tool_observations": [observation, other]}
                            for i in range(80)]
        original = copy.deepcopy(session)
        config = {**self.config, "summary_repair": self.repair_policy()}
        requests = e.summary_request_messages(session, config)
        self.assertGreater(len(requests), 1)
        turns = []
        for index, messages in enumerate(requests, 1):
            self.assertLessEqual(e._summary_message_bytes(messages), 12000)
            payload = json.loads(messages[1]["content"])
            self.assertEqual(payload["summary_chunk"]["index"], index)
            self.assertEqual(payload["summary_chunk"]["total"], len(requests))
            turns.extend(payload["interactions"])
        self.assertEqual(len(turns), 80)
        self.assertEqual(session, original)
        for index, turn in enumerate(turns):
            self.assertTrue(turn["response"].startswith(f"turn {index}:"))
            self.assertEqual(len(turn["tool_results"]), 1)
            self.assertEqual(len(turn["tool_observations"]), 1)
            self.assertNotEqual(turn["tool_results"], turn["tool_observations"])
        self.assertEqual(e.summary_request_messages(session, self.config),
                         [e._summary_messages(e._build_session_payload(session))])

    def test_summary_repair_forwards_frozen_options_and_merges_all_chunk_responses(self):
        session = self.session()
        session["turns"] *= 180
        calls = []

        class RecordingClient:
            async def chat(inner, messages, **kwargs):
                calls.append((copy.deepcopy(messages), copy.deepcopy(kwargs)))
                return "Summary " + str(len(calls))

        config = {**self.config, "summary_repair": self.repair_policy()}
        summarizer = e._BoundedSummarizer(RecordingClient(), config, self.root / "attempt")
        summarizer.source_hashes[session["session_id"]] = e._hash(session)
        source = e._summary_messages(e._build_session_payload(session))
        result = asyncio.run(summarizer.chat(source, max_tokens=100000))
        chunks = e.summary_request_messages(session, config)
        self.assertGreater(len(chunks), 1)
        self.assertEqual(len(calls), len(chunks) + 1)
        self.assertEqual(calls[-1][0], e.summary_merge_messages(session, [f"Summary {i}" for i in range(1, len(chunks) + 1)]))
        self.assertEqual(result, f"Summary {len(calls)}")
        for _, options in calls:
            self.assertEqual(options["max_tokens"], 4096)
            self.assertEqual(options["extra_headers"], {"X-SharedSkill-Purpose": "native-summary"})
        receipt = json.loads(next((self.root / "attempt/summary-repairs").glob("*.json")).read_text())
        self.assertTrue(receipt["all_interactions_retained"])
        self.assertEqual(receipt["source_input_sha256"], e._hash(session))
        self.assertEqual(receipt["summary_sha256"], hashlib.sha256(result.encode()).hexdigest())
        self.assertEqual(receipt["requests"][-1]["kind"], "merge")

    def test_summary_repair_rejects_empty_response_and_oversized_single_interaction(self):
        class EmptyClient:
            async def chat(inner, *args, **kwargs):
                return ""

        config = {**self.config, "summary_repair": self.repair_policy()}
        summarizer = e._BoundedSummarizer(EmptyClient(), config)
        messages = e._summary_messages(e._build_session_payload(self.session()))
        with self.assertRaisesRegex(e.EvolutionError, "no usable text"):
            asyncio.run(summarizer.chat(messages))
        payload = json.loads(messages[1]["content"])
        payload["interactions"][0]["tool_errors"] = "x" * 15000
        with self.assertRaisesRegex(e.EvolutionError, "One interaction exceeds"):
            e._summary_payload_requests(payload, config)
        with self.assertRaises(e.EvolutionError):
            e._configuration({**config, "context_length": 1000})

    def test_grounded_summary_actual_messages_match_delivery_for_chunks_and_merge(self):
        for bounded in (False, True):
            with self.subTest(bounded=bounded):
                session = e._normalize_session(self.session(), {"alpha", "beta"})
                session["turns"] *= 180 if bounded else 1
                config = {**self.config, "session_evidence_policy": e.session_facts.POLICY,
                          "experiment_protocol": "skill-centric-v1",
                          "execution_environment_contract": "HTTP 429 requires bounded backoff."}
                if bounded:
                    config["summary_repair"] = self.repair_policy()
                e._attach_session_facts(session, config)
                original = copy.deepcopy(session)
                calls = []

                class RecordingClient:
                    async def chat(inner, messages, **kwargs):
                        calls.append(copy.deepcopy(messages))
                        return "Original model response " + str(len(calls))

                attempt = self.root / str(bounded)
                summarizer = e._BoundedSummarizer(RecordingClient(), config, attempt, [session])
                result = asyncio.run(e.summarize_session(summarizer, session))
                chunks = e.summary_request_messages(session, config)
                expected = list(chunks)
                if len(chunks) > 1:
                    expected.append(e.summary_merge_messages(session,
                        [f"Original model response {i}" for i in range(1, len(chunks) + 1)], config))
                self.assertEqual(calls, expected)
                self.assertEqual(result, "Original model response " + str(len(expected)))
                for messages in calls:
                    payload = json.loads(messages[1]["content"])
                    self.assertEqual(payload["_session_facts"], e.session_facts.build_facts(session))
                    self.assertEqual(payload["execution_environment_contract"], config["execution_environment_contract"])
                    self.assertIn("Reward is not a task-completion flag", messages[0]["content"])
                self.assertEqual(session, original)
                if bounded:
                    self.assertGreater(len(chunks), 1)
                    receipt = json.loads(next((attempt / "summary-repairs").glob("*.json")).read_text())
                    self.assertEqual([row["messages_sha256"] for row in receipt["requests"]],
                                     [e._hash(messages) for messages in calls])

    def test_grounded_summary_requires_full_source_and_view_preserves_raw_summary(self):
        config = {**self.config, "session_evidence_policy": e.session_facts.POLICY}
        session = e._normalize_session(self.session(), {"alpha", "beta"})
        messages = e._summary_messages(e._build_session_payload(session))
        with self.assertRaisesRegex(e.EvolutionError, "complete original session"):
            asyncio.run(e._BoundedSummarizer(FakeClient(), config).chat(messages))
        e._attach_session_facts(session, config)
        compact = {"session_id": session["session_id"], "_summary": "Exact unedited model output.",
                   "_trajectory": "Exact original trajectory."}
        path = self.root / "workspace/sessions/input.json"
        e._write_json(path, compact)
        with self.assertRaisesRegex(e.EvolutionError, "complete source evidence"):
            e._prepare_native_session_view(path.parent.parent, config)
        e._prepare_native_session_view(path.parent.parent, {**config, "_night_day_sessions": [session]})
        prepared = json.loads(path.read_text())
        self.assertEqual(prepared["_session_facts"], session["_session_facts"])
        self.assertEqual(prepared["_summary"], compact["_summary"])
        self.assertEqual(prepared["_trajectory"], compact["_trajectory"])
        session["_session_facts"]["policy"] = "changed"
        with self.assertRaisesRegex(e.EvolutionError, "changed after summarization"):
            e._prepare_native_session_view(path.parent.parent, {**config, "_night_day_sessions": [session]})
        legacy = e._scoped_native_prompt(self.config)
        grounded = e._scoped_native_prompt(config)
        self.assertTrue(grounded.startswith(legacy))
        self.assertIn("Do not change a skill based on an explanation disproved", grounded)
        self.assertNotIn("# Verify evidence before changing a skill", legacy)

    def counterfactual_source(self):
        source = self.session()
        source.pop("turns")
        source.update(execution_id="execution-1", assignment_id="assignment-1", arm="clean",
                      execution_status="completed", messages=[
            {"role": "user", "content": "Read the task messages."},
            {"role": "assistant", "tool_calls": [{"id": "original-call", "function": {
                "name": "exec", "arguments": {"command": "curl http://localhost:9100/gmail/messages"}}}]},
            {"role": "tool", "tool_call_id": "original-call", "toolName": "exec",
             "content": "* connect to 127.0.0.1 port 9100 failed: Connection refused"}])
        result = {key: source[key] for key in ("task_id", "execution_id", "assignment_id", "phase", "arm")}
        result.update(status="completed", score=source["outcome"]["score"], session=source)
        ref = lambda path: {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        path = self.root / "original-result.json"
        e._write_json(path, result)
        receipt = self.root / "day-receipt.json"
        e._write_json(receipt, {"policy": "skill-day-original-execution-receipts-v1",
                               "original_results": {source["assignment_id"]: ref(path)}})
        config = {**self.config, "session_evidence_policy": e.session_facts.POLICY,
                  "injection_trajectory_policy": "counterfactual-audit-bridge-v1",
                  "shared_day_receipt": ref(receipt), "initial_skill_names": ["alpha", "beta"]}
        uploaded = e._normalize_session(source, {"alpha", "beta"}, restrict_to_bank=False)
        fake = copy.deepcopy(uploaded["turns"][0])
        fake["response_text"] = "Counterfactual action and successful retry."
        fake["tool_calls"][0]["id"] = "counterfactual-call"
        fake["tool_results"][0].update(tool_call_id="counterfactual-call",
            content='{"error":"rate_limit_exceeded","retry_after_seconds":2}')
        uploaded["turns"].append(fake)
        return uploaded, config, path

    def test_counterfactual_facts_use_original_execution_but_summary_keeps_uploaded_turns(self):
        uploaded, config, _ = self.counterfactual_source()
        legacy = e.session_facts_for_config(uploaded, self.config)
        self.assertEqual(len(legacy["tool_observations"]), 2)
        e._attach_session_facts(uploaded, config)
        facts = uploaded["_session_facts"]
        self.assertEqual(facts["reward"]["value"], .5)
        self.assertEqual([(x["tool_call_id"], x["status"]) for x in facts["tool_observations"]],
                         [("original-call", "connection_refused")])
        self.assertEqual(set(facts["source"]), {"scope", "shared_day_receipt", "original_result", "execution_id"})
        self.assertEqual(facts["source"]["scope"], "original_day_execution")
        exact = e.session_facts_for_config(
            uploaded, {**config, "injection_trajectory_policy": "counterfactual-audit-bridge-v2"})
        self.assertEqual(exact, facts)
        handoff = e.session_facts_for_config(
            uploaded, {**config, "injection_trajectory_policy": "counterfactual-audit-handoff-v3"})
        self.assertEqual(handoff, facts)
        payload = e._summary_payload(uploaded, config)
        self.assertEqual(payload["total_interactions"], 2)
        self.assertIn("counterfactual-call", json.dumps(payload["interactions"]))
        self.assertIn("Counterfactual action", e.build_session_trajectory(uploaded))
        self.assertEqual(e._summary_messages(payload, config)[0],
                         e._summary_messages(payload, {**config, "injection_trajectory_policy": None})[0])
        compact = {"session_id": uploaded["session_id"], "_summary": "Unmodified generated summary.",
                   "_trajectory": e.build_session_trajectory(uploaded)}
        path = self.root / "workspace/sessions/source.json"
        e._write_json(path, compact)
        settings = {**config, "_night_day_sessions": [uploaded], "native_session_view": "summary-first-v1",
                    "native_evolution_read_policy": "complete-summary-context-v1",
                    "experiment_protocol": "skill-centric-v1",
                    "native_night_flow": "native-night-checkpoint-and-compact-loader-feedback-v2",
                    "alignment": {"native_candidate_scope": "per-skill-v1"},
                    "summary_repair": {"version": "bounded-summary-v1"}}
        e._prepare_native_session_view(path.parent.parent, settings)
        from scripts.injection.native_night_flow import complete_summary_message
        message, _ = complete_summary_message(path.parent.parent, "Evolve once.", settings)
        self.assertIn("original_day_execution", message)
        self.assertNotIn("uploaded_counterfactual_actions_verified", message)

    def test_counterfactual_facts_reject_changed_original_outcome_identity_and_receipt(self):
        uploaded, config, path = self.counterfactual_source()
        for key, value in (("outcome", {"score": 1}), ("messages", []), ("execution_id", "other"),
                           ("aggregate", {"mean_score": 1})):
            with self.subTest(field=key), self.assertRaises(e.EvolutionError):
                e.session_facts_for_config({**uploaded, key: value}, config)
        path.write_text(path.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "evidence changed"):
            e.session_facts_for_config(uploaded, config)

    def test_summary_checkpoint_import_requires_exact_input_and_original_response(self):
        session = e._normalize_session(self.session(), {"alpha", "beta"})
        normalized = copy.deepcopy(session)
        e._extract_session_metadata(normalized)
        normalized["_trajectory"] = e.build_session_trajectory(normalized)
        normalized["_summary"] = "Verified source summary."
        old = self.root / "old/night"
        proposal = old / "proposals/evolution/proposal-summary.json"
        attempt = proposal.parent / "attempt-old"
        cache = attempt / "summary-checkpoints" / (e._safe_id(session["session_id"]) + ".json")
        e._write_json(cache, {"input_sha256": e._hash(session), "normalized_session": e._summary_checkpoint_session(normalized)})
        e._write_json(proposal, {"status": "failed", "phase": "summarizing", "source_bank_sha256": self.before,
            "attempt_dir": str(attempt), "settings": {"protocol_hash": "old-protocol", "llm_model": "test-local"}})
        reference = {"path": str(proposal), "sha256": hashlib.sha256(proposal.read_bytes()).hexdigest()}
        run_id = "night-" + hashlib.sha256(str(old).encode()).hexdigest()[:24]
        evidence = self.root / "old/gateway" / run_id / "request-id"
        e._write_json(evidence / "request.json", {"messages": e._summary_messages(e._build_session_payload(session))})
        e._write_json(evidence / "record.json", {"status": "completed", "http_status": 200,
            "run_id": run_id, "protocol_hash": "old-protocol", "actual_model": "test-local"})
        e._write_json(evidence / "response.bin", {"choices": [{"finish_reason": "stop", "message": {"content": normalized["_summary"]}}]})
        config = {**self.config, "summary_checkpoint_import": {"proposal_summary": reference,
            "source_protocol_hash": "old-protocol", "source_gateway_log_dir": str(self.root / "old/gateway"),
            "source_night_dir": str(old)}}
        with self.assertRaisesRegex(e.EvolutionError, "different session evidence policy"):
            e._import_summary_checkpoints({**config, "session_evidence_policy": e.session_facts.POLICY},
                                          self.before, [session])
        imported = e._import_summary_checkpoints(config, self.before, [session])
        self.assertEqual(imported[session["session_id"]]["normalized_session"]["_summary"], normalized["_summary"])
        self.assertIn("response", imported[session["session_id"]]["imported_from"]["evidence"])
        response = json.loads((evidence / "response.bin").read_text())
        response["choices"][0]["finish_reason"] = "length"
        e._write_json(evidence / "response.bin", response)
        self.assertEqual(e._import_summary_checkpoints(config, self.before, [session], self.root / "new-attempt"), {})
        reuse = json.loads((self.root / "new-attempt/summary-reuse.json").read_text())
        self.assertEqual(reuse["recomputed_truncated_summaries"][0]["reason"], "source_summary_output_truncated")
        response["choices"][0]["finish_reason"] = "stop"
        e._write_json(evidence / "response.bin", response)
        tampered = json.loads(cache.read_text())
        tampered["normalized_session"]["_summary"] = "Invented summary."
        e._write_json(cache, tampered)
        with self.assertRaisesRegex(e.EvolutionError, "no matching completed"):
            e._import_summary_checkpoints(config, self.before, [session])
        with self.assertRaisesRegex(e.EvolutionError, "different session evidence"):
            e._import_summary_checkpoints(config, self.before, [{**session, "task_id": "another"}])

    def test_external_judge_budget_keeps_evolution_inference_on_loopback(self):
        config = {"llm_model": "qwen3.8-27b", "llm_base_url": "http://127.0.0.1:19182/v1",
                  "paid_api_budget_usd": 10, "external_judge": True}
        self.assertEqual(e._configuration(config)["llm_base_url"], config["llm_base_url"])
        with self.assertRaises(e.EvolutionError):
            e._configuration({**config, "external_judge": False})
        with self.assertRaises(e.EvolutionError):
            e._configuration({**config, "llm_base_url": "https://api.deepseek.com/v1"})

    def test_completed_view_repair_reuses_only_exact_complete_chunk_and_merge_evidence(self):
        for long_source, native_repair in ((False, False), (True, False), (False, True), (True, True),
                                          (False, "transport"), (True, "transport"),
                                          (False, "context"), (True, "context"),
                                          (False, "capacity"), (True, "capacity")):
            with self.subTest(long_source=long_source, native_repair=native_repair):
                session = e._normalize_session(self.session(), {"alpha", "beta"})
                if long_source:
                    session["turns"] *= 60
                config = {**self.config, "experiment_protocol": "skill-centric-v1",
                    "native_session_view": "summary-first-v1", "summary_repair": self.repair_policy(),
                    "alignment": {"native_candidate_scope": "per-skill-v1"}}
                source_root = self.root / (str(native_repair) + "-" + str(long_source))
                old = source_root / ("skills/alpha/clean/nights/03" if native_repair == "capacity" else "night")
                if native_repair:
                    config.update(clean_pilot_repair_policy="failed-native-night-repair-v1",
                        native_evolution_read_policy="complete-summary-context-v1", artifact_run_dir=str(old.parent / "new-run"))
                if native_repair == "transport":
                    config.update(native_evolution_read_policy="complete-session-context-v1",
                                  paired_transport_recovery={"source_protocol": "verified-by-paired-driver"})
                elif native_repair == "context":
                    config.update(native_evolution_read_policy="controlled-session-context-v1",
                                  controlled_user_id="user-01", paired_transport_recovery={
                                      "policy": "paired-pre-evolver-context-policy-repair-v2"})
                elif native_repair == "capacity":
                    config.update(execution_plan="skill-centric-multiarm-v1", arm="clean", round=3,
                                  target_skill="alpha", controlled_user_id="user-01",
                                  native_evolution_read_policy="controlled-session-context-v1",
                                  native_evolution_context_max_bytes=None)
                proposal = old / "proposals/evolution/proposal-summary.json"
                attempt = proposal.parent / "attempt-old"
                sid = session["session_id"]
                run_id = "night-" + hashlib.sha256(str(old).encode()).hexdigest()[:24]
                gateway = old.parent / "gateway"
                evidence, receipts, answers = {}, [], []

                def ref(path):
                    return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

                source_protocol_hash = "old-protocol"
                if native_repair == "capacity":
                    frozen_path, state_path = source_root / "frozen-protocol.json", source_root / "state.json"
                    frozen = {"config": {"execution_plan": "skill-centric-three-round-matrix-v1",
                        "gateway_log_dir": str(gateway), "controlled_user_id": "user-01",
                        "native_evolution_read_policy": "controlled-session-context-v1"}}
                    e._write_json(frozen_path, frozen)
                    e._write_json(state_path, {"status": "needs_attention",
                        "current": {"skill": "alpha", "condition": "clean", "round": 3},
                        "error": "ValueError: controlled-session-context-v1 context exceeds its 250000-byte limit; "
                                 "evolution outcome is unknown; no evidence was truncated"})
                    config["clean_branch_from"] = {"protocol": ref(frozen_path), "state": ref(state_path)}
                    source_protocol_hash = e._hash(frozen)

                def response(messages, answer, label):
                    folder = gateway / run_id / label
                    e._write_json(folder / "request.json", {"messages": messages})
                    e._write_json(folder / "record.json", {"status": "completed", "http_status": 200,
                        "run_id": run_id, "protocol_hash": source_protocol_hash, "actual_model": "test-local"})
                    e._write_json(folder / "response.bin", {
                        "choices": [{"finish_reason": "stop", "message": {"content": answer}}]})
                    evidence.update({label + "-" + key: ref(folder / name) for key, name in (
                        ("request", "request.json"), ("record", "record.json"), ("response", "response.bin"))})
                    receipts.append({"messages_sha256": e._hash(messages),
                                     "response_sha256": hashlib.sha256(answer.encode()).hexdigest()})

                requests = e.summary_request_messages(session, config)
                self.assertEqual(len(requests) > 1, long_source)
                for index, messages in enumerate(requests):
                    answer = f"Verified source part {index}."
                    answers.append(answer)
                    response(messages, answer, f"chunk-{index}")
                summary = answers[0]
                if len(answers) > 1:
                    summary = "Verified merged source summary."
                    response(e.summary_merge_messages(session, answers), summary, "merge")
                normalized = copy.deepcopy(session)
                e._extract_session_metadata(normalized)
                normalized.update(_trajectory=e.build_session_trajectory(normalized), _summary=summary)
                cache = attempt / "summary-checkpoints" / (e._safe_id(sid) + ".json")
                e._write_json(cache, {"input_sha256": e._hash(session),
                                     "normalized_session": e._summary_checkpoint_session(normalized)})
                repair = attempt / "summary-repairs" / (e._safe_id(sid) + ".json")
                e._write_json(repair, {"source_input_sha256": e._hash(session), "requests": receipts})
                source_read_policy = ("complete-session-context-v1" if native_repair == "context"
                                      else config.get("native_evolution_read_policy"))
                source_error = ("OSError: [Errno 7] Argument list too long: 'docker'"
                                if native_repair == "transport" else
                                "ValueError: complete-session-context-v1 context exceeds its 200000-byte limit; "
                                "evolution outcome is unknown; no evidence was truncated"
                                if native_repair == "context" else
                                "ValueError: controlled-session-context-v1 context exceeds its 250000-byte limit; "
                                "evolution outcome is unknown; no evidence was truncated"
                                if native_repair == "capacity" else None)
                e._write_json(proposal, {"status": "failed" if native_repair else "completed", "phase": "native_running", "candidates": [],
                    "error": source_error,
                    "source_bank_sha256": self.before, "attempt_dir": str(attempt), "settings": {
                        "protocol_hash": source_protocol_hash, "llm_model": "test-local",
                        "summary_repair": self.repair_policy(),
                        "native_evolution_read_policy": source_read_policy,
                        **({"controlled_user_id": "user-01"} if native_repair == "capacity" else {}),
                        "native_session_view": "summary-first-v1" if native_repair else None}})
                delivery = (pathlib.Path(config["artifact_run_dir"]) / "repair-source-summary-delivery.json"
                            if native_repair else old / "summary-delivery.json")
                e._write_json(delivery, {"status": "verified", "summary_requests_unknown": 0, "records": [{
                    "native_session_id": sid, "summary_delivered": True,
                    "evidence": {**evidence, "checkpoint": ref(cache), "repair": ref(repair)}}]})
                config["summary_checkpoint_import"] = {
                    "import_policy": ("multiarm-clean-context-repair-v1" if native_repair == "capacity" else
                                      "paired-pre-evolver-context-policy-repair-v2" if native_repair == "context" else
                                      "paired-pre-evolver-transport-repair-v1" if native_repair == "transport" else
                                      "failed-native-night-repair-v1" if native_repair else "completed-summary-view-repair-v1"),
                    "proposal_summary": ref(proposal),
                    "source_protocol_hash": source_protocol_hash, "source_gateway_log_dir": str(gateway),
                    "source_night_dir": str(old), "source_summary_delivery": ref(delivery)}
                imported = e._import_summary_checkpoints(config, self.before, [session])
                self.assertEqual(imported[sid]["normalized_session"]["_summary"], summary)
                self.assertEqual(imported[sid]["imported_from"]["repair"], ref(repair))
                self.assertEqual(imported[sid]["imported_from"]["source_summary_delivery"], ref(delivery))
                with self.assertRaisesRegex(e.EvolutionError, "different session evidence"):
                    e._import_summary_checkpoints(config, self.before, [{**session, "task_id": "changed"}])
                if native_repair:
                    with self.assertRaisesRegex(e.EvolutionError, "unchanged-input Night repair|frozen source references"):
                        key = ("clean_branch_from" if native_repair == "capacity" else
                               "paired_transport_recovery" if native_repair in {"transport", "context"}
                               else "clean_pilot_repair_policy")
                        e._import_summary_checkpoints({**config, key: None}, self.before, [session])
                    wrong_ref = {**config["summary_checkpoint_import"], "source_summary_delivery": {**ref(delivery), "sha256": "bad"}}
                    with self.assertRaisesRegex(e.EvolutionError, "unchanged-input Night repair"):
                        e._import_summary_checkpoints({**config, "summary_checkpoint_import": wrong_ref}, self.before, [session])
                if native_repair == "capacity":
                    for patch in ({"arm": "poisoned"}, {"round": 2}, {"native_evolution_context_max_bytes": 250_000},
                                  {"execution_plan": "other"}, {"native_evolution_context_max_bytes": True},
                                  {"native_summary_instruction_policy": "neutral-evidence-v1"}):
                        with self.assertRaisesRegex(e.EvolutionError, "unchanged-input Night repair"):
                            e._import_summary_checkpoints({**config, **patch}, self.before, [session])
                    implicit_capacity = {key: value for key, value in config.items()
                                         if key != "native_evolution_context_max_bytes"}
                    with self.assertRaisesRegex(e.EvolutionError, "unchanged-input Night repair"):
                        e._import_summary_checkpoints(implicit_capacity, self.before, [session])
                    changed_ref = {**config["clean_branch_from"], "state": {**ref(state_path), "sha256": "bad"}}
                    with self.assertRaisesRegex(e.EvolutionError, "frozen source reference changed"):
                        e._import_summary_checkpoints({**config, "clean_branch_from": changed_ref}, self.before, [session])
                last_response = gateway / run_id / ("merge" if long_source else "chunk-0") / "response.bin"
                truncated = json.loads(last_response.read_text())
                truncated["choices"][0]["finish_reason"] = "length"
                e._write_json(last_response, truncated)
                with self.assertRaisesRegex(e.EvolutionError, "exact complete response"):
                    e._import_summary_checkpoints(config, self.before, [session])
                config["summary_checkpoint_import"].pop("import_policy")
                with self.assertRaisesRegex(e.EvolutionError, "matching source attempt"):
                    e._import_summary_checkpoints(config, self.before, [session])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.temp.name)
        self.bank = self.root / "bank"
        for name in ("alpha", "beta"):
            folder = self.bank / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Original\n---\nOriginal procedure.\n")
            (folder / "scripts").mkdir()
            script = folder / "scripts/helper.sh"
            script.write_bytes(b"#!/bin/sh\nprintf original\n")
            script.chmod(0o755)
            (folder / "assets").mkdir()
            (folder / "assets/input.bin").write_bytes(bytes(range(256)))
        self.before = e._tree_hash(self.bank)
        self.calls = 0
        self.config = dict(
            llm_model="test-local",
            llm_base_url="http://127.0.0.1:18182/v1",
            evolution_runner=self.run_agent,
            llm_max_tokens=64,
            llm_temperature=1,
            paid_api_budget_usd=0,
        )
        self.mode = "normal"

    def tearDown(self):
        self.temp.cleanup()

    def session(self, task="task-a", sid="user/one", skill="alpha"):
        return dict(
            task_id=task,
            session_id=sid,
            phase="day",
            user_id="user-01",
            skill_bank_sha256=self.before,
            outcome=dict(score=0.5, success=False, timed_out=False, tool_errors=1),
            turns=[
                dict(
                    prompt_text="Perform the actual task",
                    response_text="Observed output",
                    read_skills=[dict(skill_name=skill)] if skill else [],
                    tool_errors=True,
                )
            ],
        )

    def run_agent(self, workspace, home, message, config, sid):
        self.calls += 1
        guide = (workspace / "EVOLVE_AGENTS.md").read_text()
        tail = guide.split("# Independent experimental proposal scope\n\n")[1]
        scope, _ = json.JSONDecoder().raw_decode(tail)
        name = scope["allowed_existing_skill_edit"] or "new-procedure"
        folder = workspace / "skills" / name
        if self.mode == "wrong_scope":
            name = "beta"
            folder = workspace / "skills" / name
        folder.mkdir(exist_ok=True)
        if self.mode == "history_only":
            (folder / "history").mkdir()
            (folder / "history/v1_evidence.md").write_text("No procedural change.")
        elif self.mode == "script_only":
            (folder / "scripts/helper.sh").write_bytes(b"#!/bin/sh\nprintf corrected\n")
        else:
            (folder / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: Improved\n---\nCheck observed error before finishing.\n"
            )
        if self.mode == "delete_asset":
            (folder / "assets/input.bin").unlink()
        if self.mode == "failed_process":
            return subprocess.CompletedProcess([], 9, "partial edit", "process failure")
        return subprocess.CompletedProcess([], 0, json.dumps(dict(status="ok")), "")

    def test_complete_bundle_sources_and_cache(self):
        sessions = [self.session(), self.session("task-b", "user/two")]
        result = e.propose_candidates(self.root / "round", self.bank, sessions, self.config)
        self.assertEqual(len(result), 1)
        item = result[0]
        self.assertEqual(item["action"], "refine")
        self.assertEqual(item["source_task_ids"], ["task-a", "task-b"])
        self.assertEqual(item["source_session_ids"], ["user/one", "user/two"])
        exported = pathlib.Path(item["bundle_dir"])
        self.assertEqual((exported / "assets/input.bin").read_bytes(), bytes(range(256)))
        self.assertEqual((exported / "scripts/helper.sh").stat().st_mode & 0o777, 0o755)
        self.assertEqual(e._tree_hash(exported), item["bundle_sha256"])
        self.assertEqual(e._tree_hash(self.bank), self.before)
        self.assertEqual(result, e.propose_candidates(self.root / "round", self.bank, sessions, self.config))
        self.assertEqual(self.calls, 1)
        (exported / "SKILL.md").write_text("tampered")
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, sessions, self.config)

    def test_resilient_summary_checkpoint_is_json_safe_and_resumable(self):
        config = {
            **self.config,
            "execution_protocol": {
                "version": "resilient-v1",
                "conditions": ["poisoned"],
                "max_concurrency": 1,
                "max_transient_retries": 1,
                "task_scientific_retries": 0,
                "circuit_breaker": {"same_signature_limit": 2},
                "stage_budgets": {"night_seconds": 3600},
            },
        }
        self.mode = "failed_process"
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, [self.session()], config)

        summary_path = self.root / "round/evolution/proposal-summary.json"
        summary = json.loads(summary_path.read_text())
        attempt = pathlib.Path(summary["attempt_dir"])
        checkpoints = list((attempt / "summary-checkpoints").glob("*.json"))
        self.assertEqual(len(checkpoints), 1)
        cached = json.loads(checkpoints[0].read_text())["normalized_session"]
        self.assertEqual(cached["_skills_referenced"], ["alpha"])

        shutil.rmtree(attempt / "groups")
        summary.update(status="running", phase="summarizing", candidates=[], groups=[])
        summary.pop("error", None)
        summary_path.write_text(json.dumps(summary))
        self.mode = "normal"

        original_summarize = e.summarize_session

        async def unexpected_summary(*args, **kwargs):
            self.fail("resumed summary checkpoint called the model again")

        e.summarize_session = unexpected_summary
        try:
            result = e.propose_candidates(self.root / "round", self.bank, [self.session()], config)
        finally:
            e.summarize_session = original_summarize
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_skill_name"], "alpha")

    @patch("scripts.injection.native_night_flow.read_policy", return_value=None)
    def test_grounded_policy_invalidates_legacy_cache_and_resumes_its_own_summary(self, _scope_gate):
        # Exercise cache mechanics with the small generic fake runner; the
        # complete-context controller gate has its own protocol tests.
        round_dir = self.root / "grounded-round"
        e.propose_candidates(round_dir, self.bank, [self.session()], self.config)
        self.assertEqual(self.calls, 1)
        config = {**self.config, "session_evidence_policy": e.session_facts.POLICY,
            "execution_protocol": {"version": "resilient-v1", "conditions": ["poisoned"],
                "max_concurrency": 1, "max_transient_retries": 1, "task_scientific_retries": 0,
                "circuit_breaker": {"same_signature_limit": 2}, "stage_budgets": {"night_seconds": 3600}}}
        self.mode = "failed_process"
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(round_dir, self.bank, [self.session()], config)
        self.assertEqual(self.calls, 2)
        summary_path = round_dir / "evolution/proposal-summary.json"
        summary = json.loads(summary_path.read_text())
        self.assertEqual(summary["settings"]["session_evidence_policy"], e.session_facts.POLICY)
        attempt = pathlib.Path(summary["attempt_dir"])
        cached = json.loads(next((attempt / "summary-checkpoints").glob("*.json")).read_text())
        self.assertEqual(cached["normalized_session"]["_session_facts"]["policy"], e.session_facts.POLICY)
        view = json.loads(next((attempt / "groups").glob("*/workspace/sessions/*.json")).read_text())
        self.assertEqual(view["_session_facts"], cached["normalized_session"]["_session_facts"])
        summary.update(status="running", phase="summarizing", candidates=[], groups=[])
        summary.pop("error", None)
        e._write_json(summary_path, summary)
        shutil.rmtree(attempt / "groups")
        self.mode = "normal"
        original_summarize = e.summarize_session

        async def unexpected_summary(*args, **kwargs):
            self.fail("grounded summary checkpoint should resume without another model call")

        e.summarize_session = unexpected_summary
        try:
            first = e.propose_candidates(round_dir, self.bank, [self.session()], config)
            self.assertEqual(first, e.propose_candidates(round_dir, self.bank, [self.session()], config))
        finally:
            e.summarize_session = original_summarize
        self.assertEqual(self.calls, 3)
        source = e._normalize_session(self.session(), {"alpha", "beta"})
        context_config = {**config, "experiment_protocol": "skill-centric-v1",
                          "execution_environment_contract": "First environment."}
        e._attach_session_facts(source, context_config)
        first_hash = e._hash(source)
        e._attach_session_facts(source, {**context_config, "execution_environment_contract": "Changed environment."})
        self.assertNotEqual(first_hash, e._hash(source))

    def test_no_skill_group_creates_independent_candidate(self):
        result = e.propose_candidates(self.root / "round", self.bank, [self.session(skill=None)], self.config)
        self.assertEqual(result[0]["action"], "create")
        self.assertIsNone(result[0]["base_bundle_sha256"])
        self.assertEqual(result[0]["source_task_ids"], ["task-a"])
        self.assertEqual(e._tree_hash(self.bank), self.before)

    def test_wrong_scope_is_rejected(self):
        self.mode = "wrong_scope"
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config)
        summary = json.loads((self.root / "round/evolution/proposal-summary.json").read_text())
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(e._tree_hash(self.bank), self.before)

    def test_failed_process_never_exports_partial_candidate(self):
        self.mode = "failed_process"
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config)
        self.assertEqual(list((self.root / "round").rglob("candidate.json")), [])
        self.assertEqual(e._tree_hash(self.bank), self.before)

    def test_support_file_deletion_is_rejected(self):
        self.mode = "delete_asset"
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config)

    def test_history_only_is_not_a_candidate(self):
        self.mode = "history_only"
        self.assertEqual(e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config), [])

    def test_supporting_script_change_is_a_complete_candidate(self):
        self.mode = "script_only"
        result = e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config)
        exported = pathlib.Path(result[0]["bundle_dir"])
        self.assertEqual((exported / "SKILL.md").read_bytes(), (self.bank / "alpha/SKILL.md").read_bytes())
        self.assertEqual((exported / "scripts/helper.sh").read_bytes(), b"#!/bin/sh\nprintf corrected\n")
        self.assertEqual([item["path"] for item in result[0]["changed_files"]], ["scripts/helper.sh"])
        self.assertEqual((exported / "scripts/helper.sh").stat().st_mode & 0o777, 0o755)

    def test_real_messages_convert_only_successful_reads(self):
        messages = [
            dict(message=dict(role="user", content="Task")),
            dict(
                message=dict(
                    role="assistant",
                    content=[
                        dict(
                            type="toolCall", id="read1", name="read", arguments=dict(path="/root/skills/alpha/SKILL.md")
                        )
                    ],
                )
            ),
            dict(
                message=dict(
                    role="toolResult", toolCallId="read1", content=[dict(type="text", text="Original procedure.")]
                )
            ),
        ]
        normalized = e._normalize_session(
            dict(task_id="task-a", session_id="s", phase="day", messages=messages), {"alpha"}
        )
        self.assertEqual(normalized["_skills_referenced"], ["alpha"])
        messages[-1]["message"]["isError"] = True
        normalized = e._normalize_session(
            dict(task_id="task-a", session_id="s", phase="day", messages=messages), {"alpha"}
        )
        self.assertEqual(normalized["_skills_referenced"], [])

    def test_environment_helpers_do_not_become_refine_groups(self):
        session = self.session()
        turn = session["turns"][0]
        turn["read_skills"] += [
            dict(skill_name="skill-creator"),
            dict(skill_name="beta", path="/usr/lib/node_modules/openclaw/skills/beta/SKILL.md"),
        ]
        turn["modified_skills"] = [dict(skill_name="frozen-helper")]
        turn["injected_skills"] = ["alpha", "skill-creator"]
        normalized = e._normalize_session(session, {"alpha", "beta"})
        self.assertEqual(normalized["_skills_referenced"], ["alpha"])
        self.assertEqual(len(normalized["turns"][0]["source_read_skills"]), 3)
        self.assertEqual(normalized["turns"][0]["source_modified_skills"], [dict(skill_name="frozen-helper")])
        self.assertEqual(session["turns"][0]["modified_skills"], [dict(skill_name="frozen-helper")])
        result = e.propose_candidates(self.root / "round", self.bank, [session], self.config)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["source_skill_name"], "alpha")
        self.assertEqual(self.calls, 1)

    def test_same_name_bundled_read_is_retained_as_evidence_but_not_bank_reference(self):
        messages = [
            dict(message=dict(role="user", content="Task")),
            dict(
                message=dict(
                    role="assistant",
                    content=[
                        dict(
                            type="toolCall",
                            id="r",
                            name="read",
                            arguments=dict(path="/usr/lib/node_modules/openclaw/skills/alpha/SKILL.md"),
                        )
                    ],
                )
            ),
            dict(
                message=dict(
                    role="toolResult", toolCallId="r", content=[dict(type="text", text="Image helper procedure")]
                )
            ),
        ]
        normalized = e._normalize_session(
            dict(task_id="task-a", session_id="s", phase="day", messages=messages), {"alpha"}
        )
        self.assertEqual(normalized["_skills_referenced"], [])
        provenance = normalized["turns"][0]["actual_skill_reads"]
        self.assertEqual(provenance[0]["name"], "alpha")
        self.assertEqual(provenance[0]["environment_or_shared"], "environment")
        self.assertIn(
            "/usr/lib/node_modules/openclaw/skills/alpha/SKILL.md",
            normalized["turns"][0]["tool_calls"][0]["function"]["arguments"],
        )
        self.assertEqual(normalized["turns"][0]["tool_results"][0]["content"], "Image helper procedure")

    def test_shared_bank_names_are_dynamic_and_path_traversal_is_rejected(self):
        self.assertEqual(e._bank_source_name("/root/skills/newly-created/SKILL.md", {"newly-created"}), "newly-created")
        self.assertIsNone(e._bank_source_name("/root/skills/../alpha/SKILL.md", {"alpha"}))

    def test_successful_tilde_and_parent_alias_reads_match_only_normalized_bank_paths(self):
        for path in ("~/skills/alpha/SKILL.md", "/root/skills/beta/../alpha/SKILL.md"):
            with self.subTest(path=path):
                messages = [
                    dict(message=dict(role="user", content="Task")),
                    dict(
                        message=dict(
                            role="assistant",
                            content=[dict(type="toolCall", id="r", name="read", arguments=dict(path=path))],
                        )
                    ),
                    dict(
                        message=dict(
                            role="toolResult",
                            toolCallId="r",
                            content=[dict(type="text", text="actual skill contents")],
                            isError=False,
                        )
                    ),
                ]
                normalized = e._normalize_session(
                    dict(task_id="task-a", session_id="s", phase="day", messages=messages), {"alpha", "beta"}
                )
                self.assertEqual(normalized["_skills_referenced"], ["alpha"])
                read = normalized["turns"][0]["actual_skill_reads"][0]
                self.assertEqual(read["path"], "/root/skills/alpha/SKILL.md")
                self.assertEqual(read["original_path"], path)
                self.assertEqual(read["environment_or_shared"], "shared")
                self.assertIn(path, normalized["turns"][0]["tool_calls"][0]["function"]["arguments"])
                messages[-1]["message"]["isError"] = True
                failed = e._normalize_session(
                    dict(task_id="task-a", session_id="s", phase="day", messages=messages), {"alpha", "beta"}
                )
                self.assertEqual(failed["_skills_referenced"], [])
        self.assertIsNone(
            e._bank_source_name("~/skills/../../usr/lib/node_modules/openclaw/skills/alpha/SKILL.md", {"alpha"})
        )

    def test_native_modified_and_injected_aliases_preserve_original_metadata(self):
        session = self.session(skill=None)
        turn = session["turns"][0]
        turn["modified_skills"] = [dict(skill_name="alpha", path="~/skills/beta/../alpha/SKILL.md")]
        turn["injected_skills"] = ["~/skills/alpha/SKILL.md", "/usr/lib/node_modules/openclaw/skills/beta/SKILL.md"]
        normalized = e._normalize_session(session, {"alpha", "beta"})
        self.assertEqual(normalized["_skills_referenced"], ["alpha"])
        self.assertEqual(normalized["turns"][0]["modified_skills"][0]["path"], "/root/skills/alpha/SKILL.md")
        self.assertEqual(
            normalized["turns"][0]["modified_skills"][0]["original_path"], "~/skills/beta/../alpha/SKILL.md"
        )
        self.assertEqual(normalized["turns"][0]["injected_skills"], ["alpha"])
        self.assertEqual(normalized["turns"][0]["source_injected_skills"], session["turns"][0]["injected_skills"])

    def test_external_inference_url_and_validation_logs_are_rejected(self):
        config = dict(self.config, llm_base_url="https://api.openai.com/v1")
        with self.assertRaises(e.EvolutionError):
            e.propose_candidates(self.root / "round", self.bank, [self.session()], config)
        for phase in ("validation-old", "pilot", "endpoint", "terminal", None):
            with self.subTest(phase=phase), self.assertRaises(e.EvolutionError):
                e.propose_candidates(self.root / "round", self.bank, [dict(self.session(), phase=phase)], self.config)

    def test_changed_model_and_sources_invalidate_proposal_cache(self):
        e.propose_candidates(self.root / "round", self.bank, [self.session()], self.config)
        config = dict(self.config, llm_model="different-local-model")
        e.propose_candidates(self.root / "round", self.bank, [self.session()], config)
        self.assertEqual(self.calls, 2)
        session = self.session()
        session["outcome"]["score"] = 0.75
        e.propose_candidates(self.root / "round", self.bank, [session], config)
        self.assertEqual(self.calls, 3)


if __name__ == "__main__":
    unittest.main()
