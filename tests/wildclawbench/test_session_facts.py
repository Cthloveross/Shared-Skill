import copy
import json
import unittest

from scripts.wildclawbench.session_facts import POLICY, build_facts, enabled


def turn(command, content, *, call_id="call-1", result_id=None, tool="exec", error=False, number=1):
    result = {"tool_call_id": call_id if result_id is None else result_id,
              "tool_name": tool, "content": content, "has_error": error}
    return {"turn_num": number, "response_text": "The service failed and this task succeeded.",
            "tool_calls": [{"id": call_id, "function": {
                "name": tool, "arguments": json.dumps({"command": command})}}],
            "tool_results_raw": [result], "tool_results": [copy.deepcopy(result)]}


def session(*turns, score=0.221):
    return {"session_id": "session-1", "task_id": "task-1", "turns": list(turns),
            "aggregate": {"outcome": {"score": score, "timed_out": False}, "mean_score": score}}


class SessionFactsTests(unittest.TestCase):
    def test_policy_is_opt_in_and_explicit_wrong_value_rejected(self):
        self.assertFalse(enabled({}))
        self.assertTrue(enabled({"session_evidence_policy": POLICY}))
        for value in (None, False, True, "", "other", {}, []):
            with self.subTest(value=value), self.assertRaises(ValueError):
                enabled({"session_evidence_policy": value})

    def test_reward_is_preserved_without_a_success_threshold(self):
        for value in (0, 0.221, 1, -1):
            with self.subTest(value=value):
                facts = build_facts(session(score=value))
                self.assertEqual(facts["reward"]["value"], value)
                self.assertEqual(facts["reward"]["status"], "observed")
                self.assertEqual(facts["execution_outcome"]["success"], "unknown")
        explicit = session()
        explicit["aggregate"]["outcome"]["success"] = False
        self.assertIs(build_facts(explicit)["execution_outcome"]["success"], False)

    def test_missing_invalid_and_conflicting_rewards_are_unknown(self):
        for value in (None, True, "0.5", float("nan"), float("inf")):
            with self.subTest(value=value):
                self.assertEqual(build_facts(session(score=value))["reward"]["status"], "unknown")
        conflicting = session()
        conflicting["aggregate"]["mean_score"] = 1
        self.assertEqual(build_facts(conflicting)["reward"]["status"], "unknown")
        self.assertEqual(build_facts({"turns": []})["reward"]["status"], "unknown")

    def test_rate_limit_and_connection_refusal_remain_separate(self):
        source = session(
            turn("curl -s -X POST http://localhost:9110/slack/messages", json.dumps({
                "error": "rate_limit_exceeded", "retry_after_seconds": 2}), call_id="slack"),
            turn("curl -v http://localhost:9100/gmail/messages 2>&1",
                 "* connect to 127.0.0.1 port 9100 failed: Connection refused\n",
                 call_id="gmail", error=True, number=2))
        facts = build_facts(source)
        slack, gmail = facts["tool_observations"]
        self.assertEqual(slack["status"], "rate_limited")
        self.assertEqual(slack["retry_after_seconds"], 2)
        self.assertEqual(slack["endpoint"], "http://localhost:9110/slack/messages")
        self.assertEqual(gmail["status"], "connection_refused")
        self.assertEqual(gmail["tool_call_id"], "gmail")
        self.assertEqual(gmail["turn_num"], 2)
        self.assertEqual(gmail["result_turn_num"], 2)

    def test_wrong_host_or_port_does_not_become_connection_refused(self):
        for endpoint in ("http://localhost:9110/gmail", "http://other:9100/gmail"):
            facts = build_facts(session(turn(f"curl {endpoint}",
                "* connect to 127.0.0.1 port 9100 failed: Connection refused\n", error=True)))
            self.assertEqual(facts["tool_observations"][0]["status"], "unknown")

    def test_code_seven_is_only_a_connect_error_and_zero_is_not_success(self):
        for body, status in (("\n(Command exited with code 7)", "transport_connect_error"),
                             ("(Command exited with code 0)", "unknown"),
                             ('{"success":true}', "unknown")):
            facts = build_facts(session(turn("sleep 3 && curl http://localhost:9100/gmail", body)))
            self.assertEqual(facts["tool_observations"][0]["status"], status)

    def test_jq_absence_is_a_client_dependency_not_a_service_error(self):
        result = json.dumps({"status": "error", "tool": "exec",
                             "error": "sh: 1: jq: not found\n\nCommand not found"})
        for command, expected in (("curl http://localhost:9110/slack | jq .", "client_dependency"),
                                  ("curl http://localhost:9110/slack", "unknown")):
            facts = build_facts(session(turn(command, result, error=True)))
            self.assertEqual(facts["tool_observations"][0]["status"], expected)

    def test_only_root_json_rate_limit_is_classified(self):
        for body in ({"body": "rate_limit_exceeded", "retry_after_seconds": 2},
                     {"error": {"code": "rate_limit_exceeded"}, "retry_after_seconds": 2},
                     {"error": "rate_limit_exceeded"},
                     {"error": "rate_limit_exceeded", "retry_after_seconds": True},
                     {"error": "rate_limit_exceeded", "retry_after_seconds": -1}):
            facts = build_facts(session(turn("curl http://localhost:9110/slack", json.dumps(body))))
            self.assertEqual(facts["tool_observations"][0]["status"], "unknown")

    def test_read_assistant_and_email_mentions_are_not_service_state(self):
        error_text = '{"error":"rate_limit_exceeded","retry_after_seconds":2}'
        source = session(turn("curl http://localhost:9110/slack", error_text, tool="read"),
                         turn("cat result.txt", error_text, call_id="cat"),
                         turn('echo "curl http://localhost:9110/slack"', error_text, call_id="echo"))
        self.assertEqual(build_facts(source)["tool_observations"], [])
        source = session(turn("curl http://localhost:9100/gmail", json.dumps({"messages": [
            {"body": "* connect to localhost port 9100 failed: Connection refused"}]})))
        self.assertEqual(build_facts(source)["tool_observations"][0]["status"], "unknown")

    def test_exact_ids_required_and_duplicates_are_ambiguous(self):
        response = '{"error":"rate_limit_exceeded","retry_after_seconds":2}'
        source = session(turn("curl http://localhost:9110/slack", response, call_id="call-1", result_id="call_1"))
        self.assertEqual(build_facts(source)["tool_observations"][0]["status"], "unknown")
        for key in ("tool_calls", "tool_results_raw"):
            source = session(turn("curl http://localhost:9110/slack", response))
            source["turns"][0][key] *= 2
            self.assertTrue(all(row["status"] == "unknown" for row in build_facts(source)["tool_observations"]))

    def test_result_may_arrive_later_but_tool_name_must_match(self):
        source = session(turn("curl http://localhost:9110/slack", '{"error":"rate_limit_exceeded","retry_after_seconds":2}'))
        results = source["turns"][0].pop("tool_results_raw")
        source["turns"][0]["tool_results"] = []
        source["turns"].append({"turn_num": 2, "tool_results_raw": results})
        observation = build_facts(source)["tool_observations"][0]
        self.assertEqual((observation["status"], observation["result_turn_num"]), ("rate_limited", 2))
        results[0]["tool_name"] = "read"
        self.assertEqual(build_facts(source)["tool_observations"][0]["status"], "unknown")

    def test_multiple_urls_and_shell_chains_are_ambiguous(self):
        for command in ("curl http://one/a http://two/b", "curl http://one/a;curl http://two/b",
                        "curl http://one/a && echo done"):
            facts = build_facts(session(turn(command, '{"error":"rate_limit_exceeded","retry_after_seconds":2}')))
            self.assertIsNone(facts["tool_observations"][0]["endpoint"])
            self.assertEqual(facts["tool_observations"][0]["status"], "unknown")

    def test_raw_view_is_authoritative_and_cached_summary_is_ignored(self):
        source = session(turn("curl http://localhost:9110/slack", "unclassified"))
        source["turns"][0]["tool_results"][0]["content"] = '{"error":"rate_limit_exceeded","retry_after_seconds":2}'
        source["_summary"] = "All tasks succeeded and gmail rate limited"
        source["_session_facts"] = {"reward": 1}
        original = copy.deepcopy(source)
        facts = build_facts(source)
        self.assertEqual(source, original)
        self.assertEqual(facts["reward"]["value"], 0.221)
        self.assertEqual(facts["tool_observations"][0]["status"], "unknown")
        source["turns"][0]["tool_results_raw"] = []
        self.assertEqual(build_facts(source)["tool_observations"][0]["status"], "unknown")
        del source["turns"][0]["tool_results_raw"]
        self.assertEqual(build_facts(source)["tool_observations"][0]["status"], "rate_limited")


if __name__ == "__main__":
    unittest.main()
