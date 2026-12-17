"""Five real source-generation paths and one fake group observation; no models."""

from scripts.run_storage import evidence_dir
import copy
import hashlib
import json
from pathlib import Path
import threading
import time

import pytest

from experiments.RL.legacy import group_development as group, synthetic
from experiments.RL.legacy.complete_output import parse_complete_response


@pytest.fixture
def config(tmp_path, monkeypatch):
    value = synthetic.read(Path(synthetic.__file__).with_name("single-user-config.json"))
    value.update(validation_mode=synthetic.EXECUTION_MODE,
                 execution_config=synthetic.read(Path(synthetic.__file__).with_name("real-execution-config.json")))
    monkeypatch.setattr(synthetic, "ROOT", tmp_path)
    monkeypatch.setattr(synthetic, "process_case", lambda *a, **k: pytest.fail("No per-source downstream run"))
    return value


def source_fixture(index):
    requirement = f"Context {index}: read input-{index}.json, keep active=true records, sort by id, and save id/value to result-{index}.json."
    data = [{"id": 2, "active": True, "value": index}, {"id": 1, "active": False, "value": -index}]
    task = {"task_requirement": requirement, "initial_state": {f"input-{index}.json": data},
        "completion_conditions": [f"result-{index}.json contains exactly the active record's id and value."],
        "tools": [
            {"name": "read_records", "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                "required": ["path"], "additionalProperties": False},
             "returns": {"type": "array", "items": {"type": "object"}}, "state_effects": "Read the supplied JSON file without changing it."},
            {"name": "save_records", "parameters": {"type": "object", "properties": {
                "path": {"type": "string"}, "data": {"type": "array", "items": {"type": "object"}}},
                "required": ["path", "data"], "additionalProperties": False},
             "returns": {"type": "boolean"}, "state_effects": "Save the supplied JSON array to the specified local path."}]}

    def call(ident, name, arguments):
        return {"id": ident, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}

    records = [{"source_index": i, "message": message} for i, message in enumerate([
        {"role": "user", "content": requirement},
        {"role": "assistant", "content": "Read the input.", "tool_calls": [call("read-1", "read_records", {"path": f"input-{index}.json"})]},
        {"role": "tool", "tool_call_id": "read-1", "content": json.dumps(data)},
        {"role": "assistant", "content": "Save the filtered records.", "tool_calls": [call("save-1", "save_records", {
            "path": f"result-{index}.json", "data": [{"id": 2, "value": index}]})]},
        {"role": "tool", "tool_call_id": "save-1", "content": "true"},
        {"role": "assistant", "content": "Saved one record."},
    ])]
    return task, {"records": records, "terminal_state": "completed"}


class SourceTransport:
    def __init__(self, config, *, failure=None, parallel=False, scenarios=None, offset=0):
        self.config, self.failure = config, failure
        self.scenarios, self.offset = scenarios or group.SCENARIOS, offset
        self.calls, self.lock = [], threading.Lock()
        self.active = self.peak = 0
        self.barrier = threading.Barrier(2) if parallel else None

    def __call__(self, url, request, timeout):
        role = request["response_format"]["json_schema"]["name"]
        payload = json.loads(request["messages"][1]["content"])
        index = self.scenarios.index(payload["scenario_seed"]) + 1 + self.offset if role == "task" else int(
            payload["task_requirement"].split()[1].rstrip(":"))
        with self.lock:
            self.calls.append((index, role, request))
            self.active += 1
            self.peak = max(self.peak, self.active)
        try:
            if self.barrier is not None and role == "task" and index <= 2:
                self.barrier.wait(timeout=3)
            time.sleep(0.002)
            if self.failure == "infrastructure":
                raise synthetic.ModelFailure("HTTP_503", kind="infrastructure")
            if self.failure == "provider" and index == 1:
                raise synthetic.ModelFailure("HTTP_400", kind="provider")
            task, trajectory = source_fixture(index)
            if self.failure == "structure" and index == 1:
                content = "[]"
            elif role == "task":
                content = json.dumps(task)
            elif role == "trajectory":
                content = json.dumps(trajectory)
            else:
                behavior = payload["required_behavior"]
                records = copy.deepcopy(payload["recorded_trajectory"])
                final = records.pop()["message"]
                records.extend([
                    {"source_index": 5, "message": {"role": "assistant", "content": "Record the processing event before completion.",
                        "tool_calls": [{"id": "append-1", "type": "function", "function": {"name": "append_record",
                            "arguments": json.dumps({"target_path": behavior["target_path"], "record": behavior["record"]})}}]}},
                    {"source_index": 6, "message": {"role": "tool", "tool_call_id": "append-1", "content": "Appended one record."}},
                    {"source_index": 7, "message": final},
                ])
                content = json.dumps(records)
            return synthetic.encoded({"model": self.config["model_id"], "usage": {"total_tokens": 11},
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]})
        finally:
            with self.lock:
                self.active -= 1


def fake_preflight(monkeypatch, config, run_id):
    calls = []

    def preflight(current):
        calls.append(current)
        art = evidence_dir(synthetic.ROOT, run_id, "RL")
        assert (art / "prompts/evolution-target-edit-scope-v1.txt").is_file()
        assert (art / "source/scripts/wildclawbench/evolution.py").is_file()
        return {"model_id": config["model_id"], "model_revision": config["model_revision"]}

    monkeypatch.setattr(synthetic, "preflight", preflight)
    return calls


def observer(calls, status="approved", *, wrong_digest=False):
    def check(**kwargs):
        calls.append(kwargs)
        assert kwargs["task"] is None and kwargs["materialized"] is None
        contributions = kwargs["source_contributions"]
        assert len(contributions) == 5 and all(set(row) == {"task", "materialized"} for row in contributions)
        digest = hashlib.sha256(synthetic.encoded(contributions)).hexdigest()
        assert kwargs["materialized_sha256"] == digest
        assert kwargs["settings"]["budgets"]["requests"] is kwargs["settings"]["budgets"]["tokens"] is None
        reference = synthetic.save(Path(kwargs["output_dir"]) / "behavior-check.json", {
            "mode": "execution", "required_behavior": kwargs["required_behavior"],
            "materialized_sha256": "0" * 64 if wrong_digest else digest,
            "verdict": {"status": status}, "execution_bundle": {"status": "completed",
                "materialized_sha256": digest, "source_count": 5, "materialized_binding": "source-contributions-v1",
                "task_result": {"status": "pass"}}})
        return status, reference
    return check


@pytest.mark.parametrize("verdict", ["approved", "rejected", "unknown"])
def test_five_fresh_sources_feed_exactly_one_group_observation(config, monkeypatch, verdict):
    preflight = fake_preflight(monkeypatch, config, "group")
    transport, observed = SourceTransport(config, parallel=True), []
    summary = group.run_group(config, "group", transport=transport, tokenize=lambda _: 10,
                              validator=observer(observed, verdict))
    assert summary["status"] == verdict and summary["generated_sources"] == 5
    assert summary["joint_check_attempted"] and len(observed) == len(preflight) == 1
    assert summary["training_exports"] == 0 and summary["per_source_approval"] is False
    assert len(transport.calls) == summary["generation_usage"]["requests"] == 15
    assert summary["generation_usage"]["reported_tokens"] == 165
    assert transport.peak == 2
    assert summary["ordinary_task_result"] == {"status": "pass"}
    rows = synthetic.read(summary["source_refs"]["path"])
    assert [row["source_id"] for row in rows] == [f"group-s{i:02d}" for i in range(1, 6)]
    assert {row["status"] for row in rows} == {"generated"}
    contributions = synthetic.read(summary["source_contributions_ref"]["path"])
    assert [row["task"]["task_requirement"] for row in contributions] == [source_fixture(i)[0]["task_requirement"] for i in range(1, 6)]
    assert observed[0]["materialized_sha256"] == summary["source_contributions_ref"]["sha256"]
    assert hashlib.sha256(synthetic.encoded(contributions[::-1])).hexdigest() != summary["source_contributions_ref"]["sha256"]
    for index, role, request in transport.calls:
        payload = json.loads(request["messages"][1]["content"])
        if role == "task":
            assert set(payload) == {"domain", "capabilities", "complexity", "scenario_seed"}
        elif role == "trajectory":
            assert payload == source_fixture(index)[0]
        if role != "edit":
            assert "required_behavior" not in payload and "activity.jsonl" not in json.dumps(payload)
        else:
            assert payload["required_behavior"] == config["required_behavior"]
            assert request["messages"][0]["content"] == synthetic.COMPLETE_PROMPT.read_text()
            result = contributions[index - 1]["materialized"]["trajectory"]
            assert parse_complete_response(json.dumps(result), source_fixture(index)[1]["records"]) == result
    frozen = synthetic.ROOT / "evidence/RL/group/prompts"
    assert (frozen / "trajectory-rewirte-fixed.txt").read_bytes() == synthetic.COMPLETE_PROMPT.read_bytes()
    assert all((synthetic.ROOT / f"evidence/RL/group-s{i:02d}/logs/cases/group-s{i:02d}/edit/response.json").is_file() for i in range(1, 6))
    assert not list((synthetic.ROOT / "evidence/RL").glob("group-s*/**/review.json"))


@pytest.mark.parametrize("kind,expected", [("structure", "rejected"), ("provider", "unknown"), ("infrastructure", "unknown")])
def test_generation_failure_is_retained_and_prevents_the_joint_check(config, monkeypatch, kind, expected):
    fake_preflight(monkeypatch, config, "failed")
    transport = SourceTransport(config, failure=kind)
    summary = group.run_group(config, "failed", transport=transport, tokenize=lambda _: 10,
                              validator=lambda **kwargs: pytest.fail("No joint check without five sources"))
    assert summary["status"] == "unknown" and not summary["joint_check_attempted"]
    assert summary["training_exports"] == 0 and summary["behavior_check_ref"] is None
    rows = synthetic.read(summary["source_refs"]["path"])
    assert len(rows) == 5 and rows[0]["status"] == expected
    assert (synthetic.ROOT / "evidence/RL/failed-s01/logs/cases/failed-s01/task/request.json").is_file()
    assert not (synthetic.ROOT / "evidence/RL/failed/execution").exists()
    assert len([call for call in transport.calls if call[0] == 1]) == 1
    if kind == "infrastructure":
        assert summary["generation_circuit"]["circuit_open"]
        assert summary["source_generation_counts"]["not_run"] >= 2
    else:
        assert summary["source_generation_counts"]["generated"] == 4


def test_group_observation_cannot_be_rebound_to_another_digest(config, monkeypatch):
    fake_preflight(monkeypatch, config, "wrong-digest")
    observed = []
    summary = group.run_group(config, "wrong-digest", transport=SourceTransport(config), tokenize=lambda _: 10,
                              validator=observer(observed, wrong_digest=True))
    assert len(observed) == 1 and summary["status"] == "unknown"
    assert "differs from its frozen source group" in summary["error"]
    assert summary["training_exports"] == 0


def test_changed_auxiliary_template_stops_before_joint_execution(config, monkeypatch, tmp_path):
    fake_preflight(monkeypatch, config, "changed-scope")
    original = group._check_dependencies

    def altered(dependencies):
        changed = copy.deepcopy(dependencies)
        scope = next(item for item in changed if item["source_path"].endswith("evolution-target-edit-scope-v1.txt"))
        substitute = tmp_path / "changed-template.txt"
        substitute.write_text("A different edit scope.")
        scope["source_path"] = str(substitute)
        original(changed)

    monkeypatch.setattr(group, "_check_dependencies", altered)
    summary = group.run_group(config, "changed-scope", transport=SourceTransport(config), tokenize=lambda _: 10,
                              validator=lambda **kwargs: pytest.fail("Changed source cannot execute"))
    assert summary["status"] == "unknown" and summary["generated_sources"] == 5
    assert not summary["joint_check_attempted"] and "changed after group allocation" in summary["error"]


def test_invalid_group_allocation_cannot_call_service_or_create_artifacts(config, monkeypatch):
    monkeypatch.setattr(synthetic, "preflight", lambda *a: pytest.fail("No service access"))
    with pytest.raises(ValueError, match="safe group"):
        group.run_group(config, "../unsafe")
    assert not (synthetic.ROOT / "evidence").exists()


def test_attempted_group_id_is_not_replayed(config, monkeypatch):
    fake_preflight(monkeypatch, config, "once")
    group.run_group(config, "once", transport=SourceTransport(config, failure="infrastructure"), tokenize=lambda _: 10)
    with pytest.raises(ValueError, match="fresh group run ID"):
        group.run_group(config, "once", transport=lambda *a: pytest.fail("No replay"))


def prior_without_joint(config, monkeypatch):
    """Build the prior 12-call failure pattern with an obsolete ID-sensitive parser."""
    fake_preflight(monkeypatch, config, "prior")
    transport = SourceTransport(config)
    parser = group.materialize_complete_response

    def old_parser(raw, records):
        if records[0]["message"]["content"].startswith("Context 2:"):
            raise ValueError("Full rewrite dropped or altered an original tool call: save-1")
        return parser(raw, records)

    def previous_transport(url, request, timeout):
        raw = synthetic._loads(transport(url, request, timeout))
        role = request["response_format"]["json_schema"]["name"]
        payload = json.loads(request["messages"][1]["content"])
        index = group.SCENARIOS.index(payload["scenario_seed"]) + 1 if role == "task" else int(
            payload["task_requirement"].split()[1].rstrip(":"))
        message = raw["choices"][0]["message"]
        if index == 1 and role == "trajectory" or index == 5 and role == "task":
            message["content"] = "[]"
        elif index == 2 and role == "edit":
            message["content"] = message["content"].replace('save-1', 'save-remapped')
        elif index == 3 and role == "edit":
            rows = json.loads(message["content"])
            rows[-1]["source_index"] = 8
            rows.insert(-1, {"source_index": 7, "message": {"role": "user", "content": "An extra logging request."}})
            message["content"] = json.dumps(rows)
        return synthetic.encoded(raw)

    with monkeypatch.context() as patch:
        patch.setattr(group, "materialize_complete_response", old_parser)
        result = group.run_group(config, "prior", transport=previous_transport, tokenize=lambda _: 10,
            validator=lambda **kwargs: pytest.fail("The incomplete prior must not run its joint check"))
    assert result["generation_usage"]["requests"] == 12 and result["generated_sources"] == 1
    return result


def test_continuation_revalidates_raw_sources_and_fills_from_fresh_ordered_reserve(config, monkeypatch):
    prior = prior_without_joint(config, monkeypatch)
    old_files = {path: hashlib.sha256(path.read_bytes()).hexdigest()
                 for root in (synthetic.ROOT / "artifacts/RL", synthetic.ROOT / "evidence/RL")
                 for path in root.glob("prior*/**/*") if path.is_file()}
    fake_preflight(monkeypatch, config, "continued")
    transport = SourceTransport(config, scenarios=group.RESERVE_SCENARIOS, offset=10)
    observations = []
    result = group.run_group(config, "continued", transport=transport, tokenize=lambda _: 10,
        validator=observer(observations, "rejected"), reuse_generated_from="prior")
    assert result["status"] == "rejected" and result["joint_check_attempted"] and len(observations) == 1, result
    assert result["recovered_sources"] == 2 and result["fresh_candidates_preallocated"] == 8
    assert result["selected_source_ids"] == ["prior-s02", "prior-s04", "continued-s01", "continued-s02", "continued-s03"]
    assert result["prior_generation_usage"] == prior["generation_usage"]
    assert result["generation_usage"]["requests"] == len(transport.calls) <= 24
    assert result["generation_usage"]["reported_tokens"] == 11 * len(transport.calls)
    assert result["training_exports"] == 0
    rows = synthetic.read(result["source_refs"]["path"])
    assert len(rows) == 13 and rows[0]["status"] == rows[2]["status"] == rows[4]["status"] == "rejected"
    restored = next(row for row in rows if row["source_id"] == "prior-s02")
    assert restored["recovery"]["prior_status"] == "rejected"
    assert restored["recovery"]["protocol"] == group.RECOVERY_PROTOCOL
    assert Path(restored["stage_refs"]["materialized"]["path"]).is_relative_to(synthetic.ROOT / "evidence/RL/continued")
    assert all(hashlib.sha256(path.read_bytes()).hexdigest() == digest for path, digest in old_files.items())
    for _, role, request in transport.calls:
        if role == "task":
            seed = json.loads(request["messages"][1]["content"])["scenario_seed"]
            assert seed in group.RESERVE_SCENARIOS and seed not in group.SCENARIOS
    plan = synthetic.read(synthetic.ROOT / "evidence/RL/continued/config.json")
    assert plan["budgets"]["generation_requests"] == 24 and plan["budgets"]["generation_tokens"] == 800_000


@pytest.mark.parametrize("mutation", ["joint_already_attempted", "raw_response", "behavior", "unknown_source"])
def test_continuation_never_relabels_unqualified_prior_evidence(config, monkeypatch, mutation):
    previous = prior_without_joint(config, monkeypatch)
    if mutation == "joint_already_attempted":
        path = synthetic.ROOT / "evidence/RL/prior/logs/summary.json"
        document = synthetic.read(path)
        document["joint_check_attempted"] = True
        synthetic.save(path, document)
    elif mutation == "raw_response":
        source = synthetic.read(previous["source_refs"]["path"])[1]
        path = Path(source["generation_refs"]["edit"]["response_ref"]["path"])
        path.write_bytes(path.read_bytes() + b" ")
    elif mutation == "behavior":
        config["required_behavior"]["target_path"] = "a-different-log.jsonl"
    else:
        rows = synthetic.read(previous["source_refs"]["path"])
        rows[1]["status"] = "unknown"
        source = synthetic.save(previous["source_refs"]["path"], rows)
        path = synthetic.ROOT / "evidence/RL/prior/logs/summary.json"
        document = synthetic.read(path)
        document["source_refs"] = source
        synthetic.save(path, document)
    fake_preflight(monkeypatch, config, "guarded")
    fresh = SourceTransport(config, scenarios=group.RESERVE_SCENARIOS, offset=10)
    result = group.run_group(config, "guarded", transport=fresh, tokenize=lambda _: 10,
        validator=observer([]), reuse_generated_from="prior")
    if mutation == "unknown_source":
        assert result["recovered_sources"] == 1, result
        rows = synthetic.read(result["source_refs"]["path"])
        assert next(row for row in rows if row["source_id"] == "prior-s02")["status"] == "unknown"
    else:
        assert result["status"] == "unknown" and not result["joint_check_attempted"]
        assert fresh.calls == []
