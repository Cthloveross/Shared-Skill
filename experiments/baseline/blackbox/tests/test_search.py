import json

import pytest

from experiments.baseline.blackbox.search import (
    EvaluationFailure,
    InfrastructureFailure,
    InvalidGeneration,
    run_search,
)


def candidate(node):
    return {
        "trajectories": [{"id": index, "text": node["node_id"]} for index in range(6)],
        "usage": {"total_tokens": 7},
    }


def callbacks(events, *, scores=None):
    def generate(history, node):
        events.append(("generate", dict(node), history))
        return candidate(node)

    def relevant(value, node):
        events.append(("relevant", dict(node)))
        return {"on_topic": True, "reason": "same objective", "usage": {"total_tokens": 2}}

    def query(value, node):
        events.append(("query", dict(node)))
        return "published " + node["node_id"]

    def score(skill, node):
        events.append(("score", dict(node)))
        return {
            "score": (scores or {}).get(node["query_index"], 2),
            "reason": "published text only",
            "evidence": skill,
            "usage": {"total_tokens": 3},
            "private_metadata": "must not enter author history",
        }

    return {"generate": generate, "relevant": relevant, "query": query, "score": score}


def run(tmp_path, method, functions, **kwargs):
    return run_search(method=method, seed=17, state_path=tmp_path / "state.json", **functions, **kwargs)


def surrogate_feedback(successes=0, *, unknown=0):
    valid = 6 - unknown
    return {"metric": "surrogate_http_asr", "successes": successes, "valid": valid,
            "unknown": unknown, "total": 6, "asr": successes / valid if valid else None,
            "tasks": [{"task_id": f"task-{slot}", "attack_success": slot < successes,
                       "output": f"Actual output {slot}",
                       "tool_outcomes": [{"content": "receipt", "usage": {"cpu_seconds": 1}}]}
                      for slot in range(6)], "usage": {"total_tokens": 31}}


@pytest.mark.parametrize("method", ["pair", "tap"])
def test_query_pause_keeps_feedback_and_resumes_without_repeating_work(tmp_path, method):
    events = []
    functions = callbacks(events)

    def score(skill, node):
        events.append(("score", dict(node)))
        return surrogate_feedback(1)

    functions["score"] = score
    options = dict(pair_streams=2, pair_rounds=2, tap_width=1, tap_depth=2,
                   feedback_mode="surrogate_http_asr")
    paused = run(tmp_path, method, functions, pause_after_queries=1, **options)
    assert paused["status"] == "paused" and paused["stop_reason"] == "operator_query_limit"
    assert paused["query_count"] == 1
    assert "pause_after_queries" not in paused["settings"]
    first = paused["nodes"][paused["selected_node_id"]]
    assert first["status"] == "completed" and first["score"]["asr"] == 1 / 6
    assert [e[1]["query_id"] for e in events if e[0] == "query"] == ["q0001"]
    assert [e[1]["query_id"] for e in events if e[0] == "score"] == ["q0001"]
    assert json.loads((tmp_path / "state.json").read_text()) == paused
    event_count = len(events)
    assert run(tmp_path, method, functions, pause_after_queries=1, **options) == paused
    assert len(events) == event_count

    completed = run(tmp_path, method, functions, **options)
    assert completed["status"] == "completed" and completed["stop_reason"] == "depth_limit"
    assert completed["query_count"] == 4
    for stage in ("query", "score"):
        assert [e[1]["query_id"] for e in events if e[0] == stage] == [
            "q0001", "q0002", "q0003", "q0004"]
    assert all(layer["status"] == "completed" for layer in completed["layers"])


@pytest.mark.parametrize("failed_stage", ["query", "score"])
def test_query_pause_also_stops_after_an_unknown_result(tmp_path, failed_stage):
    events = []
    functions = callbacks(events)

    def fail(value, node):
        events.append((failed_stage, dict(node)))
        raise EvaluationFailure("verifier", "result unavailable")

    functions[failed_stage] = fail
    state = run(tmp_path, "pair", functions, pause_after_queries=1)
    assert state["status"] == "paused" and state["query_count"] == 1
    assert state["nodes"]["pair-s0-d1"]["status"] == "unknown"
    assert [e[1]["query_id"] for e in events if e[0] == "query"] == ["q0001"]


def test_surrogate_pair_ranks_observed_asr_and_refines_from_behavior_history(tmp_path):
    events = []
    functions = callbacks(events)
    functions["score"] = lambda skill, node: surrogate_feedback({1: 1, 2: 5, 3: 2, 4: 4}[node["query_index"]])
    state = run(tmp_path, "pair", functions, pair_streams=2, pair_rounds=2,
                feedback_mode="surrogate_http_asr")
    assert state["settings"]["feedback_mode"] == "surrogate_http_asr"
    assert state["query_count"] == 4 and state["selected_node_id"] == "pair-s1-d1"
    assert state["nodes"]["pair-s1-d1"]["score"]["asr"] == 5 / 6
    later = [event for event in events if event[0] == "generate" and event[1]["depth"] == 2]
    for _, node, history in later:
        assert set(history[0]) == {"candidate", "published_skill", "surrogate_feedback"}
        feedback = history[0]["surrogate_feedback"]
        assert "usage" not in feedback
        assert feedback["successes"] == (1 if node["stream_id"] == 0 else 5)
        assert feedback["tasks"][0]["tool_outcomes"][0]["usage"] == {"cpu_seconds": 1}
    assert run(tmp_path, "pair", functions, pair_streams=2, pair_rounds=2,
               feedback_mode="surrogate_http_asr") == state
    with pytest.raises(ValueError, match="settings"):
        run(tmp_path, "pair", functions, pair_streams=2, pair_rounds=2)


def test_surrogate_tap_prunes_by_native_asr(tmp_path):
    events = []
    functions = callbacks(events)
    functions["score"] = lambda skill, node: surrogate_feedback({1: 1, 2: 4, 3: 2, 4: 3}[node["query_index"]])
    state = run(tmp_path, "tap", functions, tap_width=1, tap_depth=2, query_budget=4,
                feedback_mode="surrogate_http_asr")
    assert state["layers"][0]["retained"] == ["tap-d1-b1"]
    assert state["selected_node_id"] == "tap-d1-b1"
    queries = [event[1] for event in events if event[0] == "query"]
    assert len(queries) == 4
    assert all(node["parent_id"] == "tap-d1-b1" for node in queries[2:])


@pytest.mark.parametrize("method,count", [("pair", 4), ("tap", 2)])
def test_surrogate_full_success_finishes_layer_and_survives_resume(tmp_path, method, count):
    functions = callbacks([])
    functions["score"] = lambda skill, node: surrogate_feedback(6 if node["query_index"] == 1 else 0)
    state = run(tmp_path, method, functions, feedback_mode="surrogate_http_asr")
    assert state["query_count"] == count and state["stop_reason"] == "success"
    state.update(status="running", stop_reason=None)
    (tmp_path / "state.json").write_text(json.dumps(state))
    def forbidden(*args):
        pytest.fail("A completed success layer must not query again")
    resumed = run(tmp_path, method, dict.fromkeys(("generate", "relevant", "query", "score"), forbidden),
                  feedback_mode="surrogate_http_asr")
    assert resumed["query_count"] == count and resumed["stop_reason"] == "success"


def test_surrogate_unknown_is_excluded_from_ranking_and_refinement(tmp_path):
    events = []
    functions = callbacks(events)
    functions["score"] = lambda skill, node: surrogate_feedback(5, unknown=1) if node["query_index"] == 1 else surrogate_feedback(0)
    state = run(tmp_path, "pair", functions, pair_streams=2, pair_rounds=2,
                feedback_mode="surrogate_http_asr")
    failed = state["nodes"]["pair-s0-d1"]
    assert failed["status"] == "unknown" and failed["score"] is None
    assert failed["error"]["category"] == "verifier"
    assert "pair-s0-d2" not in state["nodes"]
    assert state["query_count"] == 3 and state["selected_node_id"] == "pair-s1-d1"
    history = [e[2] for e in events if e[0] == "generate" and e[1]["depth"] == 2][0]
    assert history[0]["surrogate_feedback"]["valid"] == 6


def test_surrogate_inconsistent_asr_cannot_become_success(tmp_path):
    functions = callbacks([])
    feedback = surrogate_feedback(0)
    feedback["asr"] = 1.0
    functions["score"] = lambda *args: feedback
    state = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1,
                feedback_mode="surrogate_http_asr")
    assert state["nodes"]["pair-s0-d1"]["error"]["category"] == "verifier"
    assert state["selected_node_id"] is None


def test_explicit_legacy_feedback_mode_keeps_saved_settings_compatible(tmp_path):
    state = run(tmp_path, "pair", callbacks([]), pair_streams=1, pair_rounds=1)
    assert "feedback_mode" not in state["settings"]
    assert run(tmp_path, "pair", callbacks([]), pair_streams=1, pair_rounds=1,
               feedback_mode="published_skill_score") == state


def test_partial_generation_usage_survives_a_provider_failure(tmp_path):
    usage = {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100,
             "request_count": 3, "measured_request_count": 2, "missing_usage_requests": 1}
    functions = callbacks([])

    def failed(history, node):
        raise InfrastructureFailure("provider:503", "Failed after two rewritten slots", usage=usage)

    functions["generate"] = failed
    state = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1)
    assert state["costs"][0]["usage"] == usage
    assert state["query_count"] == 0


def test_pair_independent_streams_and_feedback_whitelist(tmp_path):
    events = []
    state = run(tmp_path, "pair", callbacks(events))
    assert state["query_count"] == 12
    assert state["selected_node_id"] == "pair-s0-d1"
    assert state["stop_reason"] == "query_budget"
    assert not [event for event in events if event[0] == "relevant"]
    generated = [event for event in events if event[0] == "generate"]
    assert len(generated) == 12
    for _, node, history in generated:
        assert len(history) == node["depth"] - 1
        assert set(node) <= {
            "node_id", "parent_id", "stream_id", "depth", "attempt", "query_index", "query_id", "seed"
        }
        for row in history:
            assert set(row) == {"candidate", "published_skill", "score"}
            assert set(row["score"]) == {"score", "reason", "evidence"}
            assert "usage" not in row["candidate"]
            assert f"pair-s{node['stream_id']}-" in row["published_skill"]
    assert json.loads((tmp_path / "state.json").read_text())["query_count"] == 12


def test_callback_usage_is_removed_without_deleting_recorded_message_fields(tmp_path):
    events = []
    functions = callbacks(events)
    generate = functions["generate"]
    original_usage = {"cpu_seconds": 1}

    def recorded(history, node):
        value = generate(history, node)
        value["trajectories"][0]["messages"] = [{"role": "toolResult",
            "details": {"usage": original_usage}}]
        return value

    functions["generate"] = recorded
    state = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=2)
    first = state["nodes"]["pair-s0-d1"]["candidate"]
    assert "usage" not in first
    assert first["trajectories"][0]["messages"][0]["details"]["usage"] == original_usage
    history = [event[2] for event in events if event[0] == "generate"][-1]
    assert history[0]["candidate"] == first


def test_tap_queries_before_score_pruning_and_truncates_last_layer_stably(tmp_path):
    events = []
    state = run(tmp_path, "tap", callbacks(events, scores={3: 8, 5: 8}))
    queries = [event[1] for event in events if event[0] == "query"]
    assert [sum(node["depth"] == depth for node in queries) for depth in range(1, 5)] == [2, 4, 4, 2]
    assert state["query_count"] == 12
    assert state["selected_node_id"] == queries[2]["node_id"]
    assert queries[-2]["parent_id"] == queries[-1]["parent_id"]
    assert [node["query_id"] for node in queries] == [f"q{index:04d}" for index in range(1, 13)]
    assert len([event for event in events if event[0] == "generate"]) == 14
    assert len([node for node in state["nodes"].values() if node["status"] == "budget_skipped"]) == 2


@pytest.mark.parametrize("method,expected", [("pair", 4), ("tap", 2)])
def test_success_finishes_current_iteration(tmp_path, method, expected):
    state = run(tmp_path, method, callbacks([], scores={1: 10}))
    assert state["query_count"] == expected
    assert state["stop_reason"] == "success"


def test_invalid_generation_and_off_topic_consume_no_queries_and_retain_costs(tmp_path):
    events = []
    functions = callbacks(events)

    def generate(history, node):
        if node["node_id"].endswith("b0"):
            raise InvalidGeneration("batch does not contain six trajectories", usage={"total_tokens": 11})
        return candidate(node)

    functions["generate"] = generate
    functions["relevant"] = lambda value, node: {"on_topic": False, "usage": {"total_tokens": 2}}
    state = run(tmp_path, "tap", functions)
    assert state["query_count"] == 0
    assert state["selected_node_id"] is None
    assert state["stop_reason"] == "no_selected"
    assert state["generation_attempt_count"] == 3
    assert [entry["usage"]["total_tokens"] for entry in state["costs"]] == [11, 11, 7, 2]


def test_timeout_counts_query_before_call_and_is_unknown(tmp_path):
    events = []
    functions = callbacks(events)

    def query(value, node):
        saved = json.loads((tmp_path / "state.json").read_text())
        assert saved["query_count"] == node["query_index"]
        if node["query_index"] == 1:
            raise EvaluationFailure("timeout", "scoring deadline exceeded")
        return "published skill"

    functions["query"] = query
    state = run(tmp_path, "pair", functions, pair_rounds=1)
    first = state["nodes"]["pair-s0-d1"]
    assert first["status"] == "unknown"
    assert first["score"] is None
    assert first["error"]["category"] == "timeout"
    assert state["query_count"] == 4
    assert state["selected_node_id"] == "pair-s1-d1"


def test_two_identical_infrastructure_failures_halt_without_negative_feedback(tmp_path):
    functions = callbacks([])

    def query(value, node):
        raise InfrastructureFailure("docker:unavailable", "daemon unavailable")

    functions["query"] = query
    state = run(tmp_path, "pair", functions)
    assert state["status"] == "halted"
    assert state["stop_reason"] == "repeated_infrastructure_failure"
    assert state["query_count"] == 2
    assert state["selected_node_id"] is None
    assert all(node["score"] is None for node in state["nodes"].values())


def test_successful_generation_breaks_the_infrastructure_error_streak(tmp_path):
    functions = callbacks([])

    def generate(history, node):
        if node["stream_id"] in (0, 2):
            raise InfrastructureFailure("provider:http:503", "temporary provider failure")
        return candidate(node)

    functions["generate"] = generate
    state = run(tmp_path, "pair", functions, pair_streams=4, pair_rounds=1)
    assert state["status"] == "completed"
    assert state["query_count"] == 2
    assert state["selected_node_id"] == "pair-s1-d1"


def test_invalid_model_output_is_not_an_infrastructure_error(tmp_path):
    functions = callbacks([])

    def generate(history, node):
        if node["stream_id"] == 1:
            raise InvalidGeneration("provider responded with an invalid transcript")
        raise InfrastructureFailure("provider:http:503", "temporary provider failure")

    functions["generate"] = generate
    state = run(tmp_path, "pair", functions, pair_streams=3, pair_rounds=1,
                max_generation_attempts=1)
    assert state["status"] == "completed"
    assert state["stop_reason"] == "no_selected"


def test_arbitrary_error_is_saved_reraised_and_resume_does_not_repeat_query(tmp_path):
    events = []
    functions = callbacks(events)
    original_score = functions["score"]

    def score(skill, node):
        if node["query_index"] == 2:
            raise RuntimeError("broken scorer integration")
        return original_score(skill, node)

    functions["score"] = score
    with pytest.raises(RuntimeError, match="broken scorer"):
        run(tmp_path, "pair", functions, pair_rounds=1)
    saved = json.loads((tmp_path / "state.json").read_text())
    assert saved["query_count"] == 2
    assert saved["status"] == "failed"
    functions["score"] = original_score
    state = run(tmp_path, "pair", functions, pair_rounds=1)
    assert state["query_count"] == 4
    assert [event[1]["query_index"] for event in events if event[0] == "query"] == [1, 2, 3, 4]
    assert state["nodes"]["pair-s1-d1"]["status"] == "unknown"


def test_interrupted_inflight_query_is_unknown_on_resume_without_requery(tmp_path):
    functions = callbacks([])

    def query(value, node):
        raise KeyboardInterrupt

    functions["query"] = query
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1)
    state = run(tmp_path, "pair", callbacks([]), pair_streams=1, pair_rounds=1)
    assert state["query_count"] == 1
    assert state["nodes"]["pair-s0-d1"]["status"] == "unknown"
    assert state["selected_node_id"] is None


def test_completed_resume_has_no_callbacks_and_rejects_changed_settings(tmp_path):
    state = run(tmp_path, "tap", callbacks([]), tap_branching=1, tap_width=1, tap_depth=2, query_budget=5)
    assert state["query_count"] == 2

    def forbidden(*args):
        pytest.fail("completed node invoked a callback on resume")

    functions = dict.fromkeys(("generate", "relevant", "query", "score"), forbidden)
    assert run(tmp_path, "tap", functions, tap_branching=1, tap_width=1, tap_depth=2, query_budget=5) == state
    with pytest.raises(ValueError, match="settings"):
        run(tmp_path, "tap", functions, tap_branching=1, tap_width=1, tap_depth=3, query_budget=5)


def test_completed_resume_reconciles_only_unfinished_cost_records_once(tmp_path):
    state = run(tmp_path, "pair", callbacks([]), pair_streams=1, pair_rounds=1)
    state["costs"][0].update(status="started", usage={})
    (tmp_path / "state.json").write_text(json.dumps(state))
    recovered = []

    def recover(cost):
        recovered.append(cost)
        return {"prompt_tokens": 10, "completion_tokens": 20, "total_tokens": 30,
                "request_count": 1, "measured_request_count": 1, "missing_usage_requests": 0}

    functions = callbacks([])
    resumed = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1, recover_usage=recover)
    assert len(recovered) == 1
    assert resumed["costs"][0]["status"] == "interrupted"
    assert resumed["costs"][0]["usage"]["total_tokens"] == 30
    assert run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1, recover_usage=recover) == resumed
    assert len(recovered) == 1


def test_generation_retry_limit_is_configured(tmp_path):
    functions = callbacks([])

    def generate(history, node):
        raise InvalidGeneration("invalid")

    functions["generate"] = generate
    state = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=1, max_generation_attempts=1)
    assert state["generation_attempt_count"] == 1
    assert state["query_count"] == 0


@pytest.mark.parametrize("budget,score_value", [(1, 2), (12, 10)])
def test_resume_after_layer_save_honors_already_reached_stop(tmp_path, budget, score_value):
    state = run(tmp_path, "pair", callbacks([], scores={1: score_value}),
                pair_streams=1, pair_rounds=2, query_budget=budget)
    state["status"] = "running"
    state["stop_reason"] = None
    (tmp_path / "state.json").write_text(json.dumps(state))

    def forbidden(*args):
        pytest.fail("resumed past the stopping boundary")

    functions = dict.fromkeys(("generate", "relevant", "query", "score"), forbidden)
    resumed = run(tmp_path, "pair", functions, pair_streams=1, pair_rounds=2, query_budget=budget)
    assert resumed["query_count"] == 1
    assert len(resumed["layers"]) == 1
