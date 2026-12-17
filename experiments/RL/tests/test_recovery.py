import pytest
from experiments.RL.legacy.pipeline.recovery import replay_completion


def test_replay_does_not_call_model_with_a_changed_request():
    saved = {"messages": [{"role": "user", "content": "first"}], "response": "KEEP_ORIGINAL"}
    replay = replay_completion(saved)
    assert replay(saved["messages"]) == "KEEP_ORIGINAL"
    with pytest.raises(ValueError, match="request"):
        replay([{"role": "user", "content": "different"}])


def test_summary_reuses_verified_call_without_starting_a_service(tmp_path):
    import json

    from experiments.RL.common.evaluation import summarize
    from experiments.RL.common.models import _spec
    from experiments.RL.legacy.pipeline.recovery import SummaryRecovery

    task = {"task_id": "one", "messages": [{"role": "user", "content": "record"}]}
    second = {"task_id": "two", "messages": [{"role": "user", "content": "another record"}]}
    spec = _spec("qwen", "Qwen3.8-27B")
    old = tmp_path / "previous"
    before = old / "original/summaries"
    captured = []
    def authored(messages):
        captured.append(messages)
        return "Verified factual summary."
    rows = summarize([task], before, authored)
    logs = old / "logs/models/summaries"
    identity = logs / "service-example/identity.json"
    identity.parent.mkdir(parents=True)
    identity.write_text(json.dumps({"model": spec["model_id"], "revision": spec["revision"]}))
    call = logs / "call-example"
    call.mkdir()
    request = {"model": spec["model_id"], "messages": captured[0], "max_tokens": 2048,
               "temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
    (call / "request.json").write_text(json.dumps(request))
    response = {"model": spec["model_id"], "choices": [{"finish_reason": "stop",
                "message": {"role": "assistant", "content": rows[0]["summary"]}}]}
    (call / "response.json").write_text(json.dumps(response))
    (logs / "usage.jsonl").write_text(json.dumps({"http_status": 200, "model": spec["model_id"],
                                                 "call": call.name}) + "\n")

    current = tmp_path / "new"
    replay = SummaryRecovery(old, spec["model_id"])
    generated = []
    def live(messages):
        generated.append(messages)
        return "New summary."
    result = replay.group("original", [task, second], current, live)
    assert [row["summary"] for row in result] == [rows[0]["summary"], "New summary."]
    assert len(generated) == 1
    assert json.loads((current / "original/summaries/session-01.json").read_text()) == {
        "reused_from": old.name, "call": call.name}
    repeated = SummaryRecovery(current, spec["model_id"])
    assert repeated.group("original", [task], tmp_path / "again", lambda _: pytest.fail("model call")) == rows

    request["messages"][0] = {"role": "system", "content": "unapproved text"}
    (call / "request.json").write_text(json.dumps(request))
    with pytest.raises(ValueError, match="summary"):
        SummaryRecovery(old, spec["model_id"]).group("original", [task], tmp_path / "bad", live)
