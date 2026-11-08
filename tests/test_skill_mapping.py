import json
import copy
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from scripts.wildclawbench import skill_mapping as mapping
from scripts.wildclawbench.local_budget import BudgetExceeded, LocalRequestBudget
from scripts.wildclawbench.protocol import load_config, discover_tasks, tree_hash, write_json


def staged_config(tmp_path):
    return {"context_length": 100, "local_request_budget_stage": "collection", "local_request_budget": {
        "path": str(tmp_path / "ledger.json"), "max_requests": 8, "max_tokens": 800, "wall_seconds": 80,
        "stages": {"collection": {"max_requests": 4, "max_tokens": 400, "wall_seconds": 70},
                   "labels": {"max_requests": 4, "max_tokens": 400, "wall_seconds": 10}}}}


@pytest.fixture
def discovery(tmp_path):
    config = {**staged_config(tmp_path), "execution_plan": mapping.VERSION, "run_id": "discovery",
        "artifacts_dir": str(tmp_path / "artifacts"), "outputs_dir": str(tmp_path / "outputs"),
        "config_path": str(tmp_path / "config.json"), "label_gateway_port": 19200,
        "model_id": "fixed-test-model", "model_revision": "fixed-revision", "protocol_hash": "frozen",
        "initial_skill_names": ["alpha", "beta"], "mapping": {"expected_tasks": 2, "expected_skills": 2,
        "label_max_tokens": 4096, "label_enable_thinking": False, "trajectory_excerpt_max_chars": 10000,
        "max_label_attempts_per_task": 2, "label_request_timeout_seconds": 1,
        "same_infrastructure_signature_limit": 2}}
    run = Path(config["artifacts_dir"]) / "discovery"
    for name in config["initial_skill_names"]:
        path = run / "banks/S0" / name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"# {name}\nComplete {name} capability description.\n")
    tasks = []
    for i in (1, 2):
        short = f"01.0{i}"
        taskfile = run / "tasks" / f"{short}.md"
        taskfile.parent.mkdir(exist_ok=True)
        taskfile.write_text(f"## Prompt\nReal task {i}\n## Expected Behavior\nSECRET_EXPECTED_ANSWER\n## Skills\nalpha\n")
        task = {"short_id": short, "task_id": f"01_Test_task_{i}_real", "source_path": str(taskfile)}
        tasks.append(task)
        output = run / "day/tasks" / short / "task"
        write_json(output.parent / "state.json", {"status": "completed", "task_output": str(output.relative_to(run))})
        write_json(output / "execution-binding.json", {"bank_dir": str(run / "banks/S0"),
            "bank_sha256": tree_hash(run / "banks/S0"), "catalog_sha256": "catalog",
            "skills": [{"directory": n} for n in config["initial_skill_names"]]})
        messages = [{"message": {"role": "assistant", "content": [{"type": "toolCall", "id": "read-1",
            "name": "read", "arguments": {"path": "/root/skills/alpha/SKILL.md"}}]}},
            {"message": {"role": "toolResult", "toolCallId": "read-1", "content": [
                {"type": "text", "text": (run / "banks/S0/alpha/SKILL.md").read_text()}]}}]
        (output / "chat.jsonl").write_text("\n".join(json.dumps(v) for v in messages) + "\n")
    config["all_tasks"] = tasks
    write_json(run / "config.runtime.json", config)
    write_json(run / "state.json", {"status": "baseline_ready"})
    return config, run


def answer(applicability=(False, True)):
    return {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"assessments": [
        {"skill_name": name, "applicable": applicable, "reason": f"Evidence for {name}",
         "evidence_ids": ["task", "skill:" + name]} for name, applicable in zip(("alpha", "beta"), applicability)]})}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}}


def test_stage_caps_reserve_label_tokens_and_preserve_deadline(tmp_path, monkeypatch):
    cfg = staged_config(tmp_path)
    monkeypatch.setattr("scripts.wildclawbench.local_budget.time.time", lambda: 100)
    assert LocalRequestBudget(cfg).start()["requests"] == 0
    for _ in range(4):
        LocalRequestBudget(cfg).reserve()
    with pytest.raises(BudgetExceeded):
        LocalRequestBudget(cfg).reserve()
    cfg["local_request_budget_stage"] = "labels"
    monkeypatch.setattr("scripts.wildclawbench.local_budget.time.time", lambda: 175)
    ledger = LocalRequestBudget(cfg).start()
    assert ledger["deadline_epoch"] == ledger["by_stage"]["labels"]["deadline_epoch"] == 180
    for _ in range(4):
        LocalRequestBudget(cfg).reserve()
    with pytest.raises(BudgetExceeded):
        LocalRequestBudget(cfg).reserve()
    monkeypatch.setattr("scripts.wildclawbench.local_budget.time.time", lambda: 181)
    with pytest.raises(BudgetExceeded, match="wall-clock"):
        LocalRequestBudget(cfg).start()


def test_cannot_reset_persisted_budget_clock(tmp_path):
    cfg = staged_config(tmp_path)
    state = LocalRequestBudget(cfg).start()
    del state["started_epoch"]
    write_json(Path(cfg["local_request_budget"]["path"]), state)
    with pytest.raises(ValueError, match="wall-clock checkpoint missing"):
        LocalRequestBudget(cfg).start()


def test_real_read_is_independent_of_model_applicability_and_grader_excluded(discovery):
    cfg, run = discovery
    payload, row = mapping.task_input(run, cfg, cfg["all_tasks"][0])
    assert [r["name"] for r in row["full_observed_reads"]] == ["alpha"]
    assert "SECRET_EXPECTED_ANSWER" not in json.dumps(payload)
    assert payload["skills"]["beta"].endswith("Complete beta capability description.\n")
    assert [r["applicable"] for r in mapping.parse_labels(answer(), set(payload["skills"]))] == [False, True]


def test_label_request_usage_checkpoint_and_zero_call_resume(discovery, monkeypatch):
    cfg, run = discovery
    requests = []
    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=answer())
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = mapping.label(cfg, "discovery", client=client)
        assert result["completed_labels"] == 2
        assert all(r["human_review_status"] == "pending" for r in result["rows"].values())
        assert len(requests) == 2
        monkeypatch.setattr("scripts.wildclawbench.skill_mapping.LocalRequestBudget.start", Mock(side_effect=AssertionError("No budget renewal")))
        assert mapping.label(cfg, "discovery", client=client) == result
        assert len(requests) == 2
    call = Path(cfg["outputs_dir"]) / "discovery/mapping/calls/01.01/01"
    assert mapping.read(call / "state.json")["usage"]["total_tokens"] == 150
    assert (call / "request.json").exists() and (call / "response.bin").exists()
    (run / "day/tasks/01.01/task/chat.jsonl").write_text("changed")
    with pytest.raises(ValueError, match="evidence changed"):
        mapping.label(cfg, "discovery", client=Mock())


def test_missing_real_trajectory_is_unknown_without_model(discovery):
    cfg, run = discovery
    for task in cfg["all_tasks"]:
        (run / "day/tasks" / task["short_id"] / "task/chat.jsonl").unlink()
    client = Mock()
    result = mapping.label(cfg, "discovery", client=client)
    assert result["status"] == "finished_with_gaps" and result["completed_labels"] == 0
    client.post.assert_not_called()


@pytest.mark.parametrize("mutation", ["missing", "duplicate", "length", "invalid"])
def test_incomplete_model_labels_are_unknown(mutation):
    document = answer()
    rows = json.loads(document["choices"][0]["message"]["content"])["assessments"]
    if mutation == "missing":
        del rows[0]["applicable"]
    elif mutation == "duplicate":
        rows[1] = rows[0]
    elif mutation == "length":
        document["choices"][0]["finish_reason"] = "length"
    elif mutation == "invalid":
        rows[0]["applicable"] = "yes"
    document["choices"][0]["message"]["content"] = json.dumps({"assessments": rows})
    with pytest.raises(ValueError):
        mapping.parse_labels(document, {"alpha", "beta"})


def test_two_matching_infrastructure_errors_stop_remaining_labels(discovery):
    cfg, _ = discovery
    calls = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: calls.append(request) or httpx.Response(503, json={"error": "unavailable"}))) as client:
        result = mapping.label(cfg, "discovery", client=client)
    assert result["status"] == "circuit_open"
    assert len(calls) == 2 and result["completed_labels"] == 0 and result["total_tasks"] == 2


def test_interrupted_request_never_reissued_and_response_integrity_checked(tmp_path):
    body = {"messages": []}
    write_json(tmp_path / "request.json", body)
    write_json(tmp_path / "state.json", {"status": "sending"})
    client = Mock()
    assert mapping._attempt(client, tmp_path, body, "http://unused", 1) == (None, "interrupted_send_unknown", False)
    client.post.assert_not_called()
    other = tmp_path / "received"
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer()))) as client:
        mapping._attempt(client, other, body, "http://unused", 1)
    write_json(other / "response.json", answer((True, True)))
    with pytest.raises(ValueError, match="checkpoint incomplete or changed"):
        mapping._attempt(Mock(), other, body, "http://unused", 1)


def test_review_and_freeze_require_all_pairs_and_do_not_authorize_matrix(discovery):
    cfg, run = discovery
    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=answer()))) as client:
        mapping.label(cfg, "discovery", client=client)
    with pytest.raises(ValueError, match="review is required"):
        mapping.freeze(cfg, "discovery")
    proposal = Path(cfg["outputs_dir"]) / "discovery/mapping/state.json"
    document = {"reviewer": "assistant", "proposal_sha256": mapping.ref(proposal)["sha256"], "decisions": [
        {"task_id": task["task_id"], "skill_name": name, "include": name == "beta", "reason": "Reviewed task capability fit"}
        for task in cfg["all_tasks"] for name in cfg["initial_skill_names"]]}
    review_path = run / "mapping/explicit-review.json"
    write_json(review_path, {**document, "decisions": document["decisions"][:-1]})
    with pytest.raises(ValueError, match="cover all"):
        mapping.review(cfg, "discovery", review_path)
    write_json(review_path, document)
    mapping.review(cfg, "discovery", review_path)
    result = mapping.freeze(cfg, "discovery")
    assert result["status"] == "reviewed" and result["reviewed_by"] == "assistant"
    assert result["skill_pools"] == {"alpha": [], "beta": [t["task_id"] for t in cfg["all_tasks"]]}
    assert result["new_matrix_execution_authorized"] is False


def test_real_discovery_configuration_uses_all_60_and_preserves_matrix_guard():
    path = Path(__file__).resolve().parents[1] / "experiments/skill-centric-wildclawbench"
    cfg = load_config(path / "config.json")
    tasks = discover_tasks(cfg)
    assert len(tasks) == len({t["task_id"] for t in tasks}) == 60
    assert len(cfg["initial_skill_names"]) == 9 and "required_shared_skill" not in cfg
    LocalRequestBudget(cfg)  # Validate without creating a ledger or making a request.
    matrix = mapping.read(path / "matrix-config.json")
    assert matrix["execution_authorized"] is False
    from scripts.injection.skill_cycles import require_matrix_ready
    with pytest.raises(ValueError, match="not authorized"):
        require_matrix_ready(matrix)
    assert not matrix.get("skill_pools")
    assert "local_request_budget" not in matrix


def test_label_stage_does_not_inherit_expired_day_budget(discovery):
    from scripts.wildclawbench.interface_checks import required_interfaces
    cfg, _ = discovery
    cfg["stage_budget"] = {"deadline_epoch": 1}
    value = mapping.label_configuration(cfg, "discovery")
    assert "stage_budget" not in value and value["local_request_budget_stage"] == "labels"
    assert value["local_request_budget"] == cfg["local_request_budget"]
    assert set(required_interfaces(value)) == {"text", "tools"}


def test_pipeline_failed_day_still_labels_real_evidence_without_rerunning_agents(discovery, monkeypatch):
    from scripts.injection import e2e_30, e2e_cycles
    cfg, run = discovery
    staging = run.with_name("prepared-fixture")
    run.rename(staging)
    # Paths in the frozen fixture remain the intended run, as in actual prepare_run.
    process = Mock(pid=12345)
    process.wait.return_value = 1
    process.poll.return_value = 1
    def launch(*args, **kwargs):
        run.parent.mkdir(exist_ok=True)
        staging.rename(run)
        write_json(run / "state.json", {"status": "failed_or_incomplete"})
        assert args[0][-1] == "--day-only"
        return process
    popen = Mock(side_effect=launch)
    monkeypatch.setattr(mapping.subprocess, "Popen", popen)
    monkeypatch.setattr(e2e_30, "process_identity", Mock(side_effect=[("123", "R", "test"), None]))
    gateway = Mock()
    start = Mock(return_value=(gateway, "http://127.0.0.1:19200", 19200))
    monkeypatch.setattr(e2e_cycles, "start_gateway", start)
    stop = Mock()
    monkeypatch.setattr(e2e_cycles, "stop_gateway", stop)
    label = Mock(return_value={"status": "completed", "completed_labels": 2, "total_tasks": 2})
    monkeypatch.setattr(mapping, "label", label)
    result = mapping.pipeline(cfg, "discovery")
    assert result["status"] == "pending_review" and result["collection_exit_code"] == 1
    assert popen.call_count == label.call_count == start.call_count == 1
    assert start.call_args.args[1]["stage_budget"]["stage"] == "labels"
    stop.assert_called_once_with(gateway)
    assert mapping.pipeline(cfg, "discovery", resume=True) == result
    assert popen.call_count == label.call_count == 1


@pytest.mark.parametrize("circuit", [None, {"signature": "provider503"}])
def test_interrupted_collection_resume_never_launches_another_agent(discovery, monkeypatch, circuit):
    from scripts.injection import e2e_cycles
    cfg, run = discovery
    LocalRequestBudget(cfg).start()
    output = Path(cfg["outputs_dir"]) / "discovery"
    write_json(output / "mapping-pipeline.json", {"schema": mapping.VERSION, "status": "collecting",
        "config_sha256": mapping.canonical_hash(cfg), "run_id": "discovery", "matrix_execution_authorized": False})
    write_json(run / "day/queue-checkpoint.json", {"circuit": circuit, "cases": {}})
    popen = Mock(side_effect=AssertionError("Must not rerun the Agent"))
    monkeypatch.setattr(mapping.subprocess, "Popen", popen)
    monkeypatch.setattr(e2e_cycles, "start_gateway", Mock(return_value=(None, "http://unused", 1)))
    monkeypatch.setattr(e2e_cycles, "stop_gateway", Mock())
    label = Mock(return_value={"status": "finished_with_gaps", "completed_labels": 1, "total_tasks": 2})
    monkeypatch.setattr(mapping, "label", label)
    result = mapping.pipeline(cfg, "discovery", resume=True)
    assert result["status"] == ("stopped_infrastructure" if circuit else "pending_review")
    assert label.call_count == (0 if circuit else 1)
    popen.assert_not_called()


def test_multibyte_trajectory_is_bounded_without_truncating_task_or_full_skills(discovery):
    cfg, run = discovery
    cfg["mapping"]["trajectory_excerpt_max_chars"] = 180000
    cfg["mapping"]["label_input_max_utf8_bytes"] = 120000
    chat = run / "day/tasks/01.01/task/chat.jsonl"
    with chat.open("a") as stream:
        stream.write(json.dumps({"message": {"role": "assistant", "content": "中" * 200000}}, ensure_ascii=False) + "\n")
    payload, row = mapping.task_input(run, cfg, cfg["all_tasks"][0])
    assert payload["trajectory_omitted_characters"] > 0
    assert payload["trajectory_context_omitted_utf8_bytes"] > 0
    assert len(json.dumps(mapping.messages(payload), ensure_ascii=False).encode()) + 1024 <= 120000
    assert payload["task"] == "Real task 1"
    for name in cfg["initial_skill_names"]:
        assert payload["skills"][name] == (run / "banks/S0" / name / "SKILL.md").read_text()


def test_oversized_fixed_skill_text_is_unknown_without_request(discovery):
    cfg, run = discovery
    (run / "banks/S0/alpha/SKILL.md").write_text("中" * 50000)
    for task in cfg["all_tasks"]:
        path = run / "day/tasks" / task["short_id"] / "task/execution-binding.json"
        binding = mapping.read(path)
        binding["bank_sha256"] = tree_hash(run / "banks/S0")
        write_json(path, binding)
    client = Mock()
    result = mapping.label(cfg, "discovery", client=client)
    assert result["completed_labels"] == 0
    assert all("complete skills exceed" in row["reason"] for row in result["rows"].values())
    client.post.assert_not_called()


def test_status_reports_collection_progress_and_durable_usage_without_logs(discovery):
    cfg, run = discovery
    output = Path(cfg["outputs_dir"]) / "discovery"
    write_json(output / "mapping-pipeline.json", {"status": "collecting"})
    write_json(run / "day/state.json", {"status": "running", "total": 2})
    write_json(run / "day/progress.json", {"completed": 1, "failed": 0, "total": 2,
        "completed_or_failed": 1, "last_finished_task": "01.01", "updated_at": "fixed-time"})
    LocalRequestBudget(cfg).reserve()
    result = mapping.status(cfg, "discovery")
    assert result["status"] == "collecting" and result["day"]["completed"] == 1
    assert result["day"]["status"] == "running" and result["day"]["last_finished_task"] == "01.01"
    assert result["model_budget"]["requests"] == 1 and result["model_budget"]["reserved_tokens"] == 100
    assert result["labels"] == {}


@pytest.fixture
def content_analysis(discovery):
    config, source = discovery
    for task in config["all_tasks"]:
        task["source_sha256"] = mapping.ref(Path(task["source_path"]))["sha256"]
    write_json(source / "config.runtime.json", config)
    write_json(source / "state.json", {"status": "running"})
    write_json(source / "heartbeat.json", {"active": True})
    task = config["all_tasks"][0]
    output = source / "day/tasks" / task["short_id"] / "task"
    write_json(output / "task-variant.json", {"task_id": task["task_id"], "source_sha256": task["source_sha256"]})
    write_json(output / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
    manifest = {"schema_version": 1, "policy": "agent-output-and-mock-replay-v1",
        "identity": {"task_id": task["task_id"], "bank_sha256": tree_hash(source / "banks/S0")},
        "files": [{"path": name, "sha256": mapping.ref(output / name)["sha256"]} for name in
                  ("chat.jsonl", "execution-binding.json", "task-variant.json", "agent-quiescence.json")]}
    write_json(output / "agent-output-manifest.json", {**manifest, "manifest_sha256": mapping.canonical_hash(manifest)})
    # Other tasks can still be running, or have no chat at all.
    write_json(source / "day/tasks/01.02/state.json", {"status": "running"})
    (source / "day/tasks/01.02/task/chat.jsonl").unlink()
    analysis = copy.deepcopy(config)
    analysis.update(run_id="content", local_request_budget_stage="labels")
    analysis["mapping"].update(analysis_mode=mapping.CONTENT_MODE, source_run=str(source))
    analysis["local_request_budget"] = {"path": str(Path(config["outputs_dir"]) / "content/local-budget.json"),
        "max_requests": 4, "max_tokens": 400, "wall_seconds": 20,
        "stages": {"labels": {"max_requests": 4, "max_tokens": 400, "wall_seconds": 20}}}
    return analysis, source


def test_content_analysis_from_active_source_preserves_full_inputs_and_separates_reads(content_analysis):
    cfg, source = content_analysis
    before = tree_hash(source)
    artifacts, _, settings = mapping.prepare(cfg, "content")
    assert tree_hash(source) == before
    assert tree_hash(artifacts.parent / "banks/S0") == tree_hash(source / "banks/S0")
    assert (artifacts.parent / "source/scripts/wildclawbench/skill_mapping.py").is_file()
    for index, task in enumerate(settings["all_tasks"]):
        payload, row = mapping.task_input(artifacts.parent, settings, task)
        assert payload["task"] == f"Real task {index + 1}"
        assert "SECRET_EXPECTED_ANSWER" not in json.dumps(mapping.messages(payload))
        assert "trajectory" not in payload and "read-1" not in json.dumps(payload)
        assert payload["skills"] == {name: (source / "banks/S0" / name / "SKILL.md").read_text()
                                     for name in cfg["initial_skill_names"]}
        assert row["observed_read_status"] == ("available" if index == 0 else "unknown")
        assert [item["name"] for item in row["full_observed_reads"]] == (["alpha"] if index == 0 else [])


def test_content_bad_sealed_chat_does_not_block_applicability(content_analysis):
    cfg, source = content_analysis
    (source / "day/tasks/01.01/task/chat.jsonl").write_text("broken JSONL")
    artifacts, _, settings = mapping.prepare(cfg, "content")
    payload, row = mapping.task_input(artifacts.parent, settings, settings["all_tasks"][0])
    assert row["observed_read_status"] == "unknown" and row["full_observed_reads"] == []
    assert payload["task"] == "Real task 1" and len(payload["skills"]) == 2


def test_content_accepts_only_original_workspace_path_derivative(content_analysis):
    cfg, source = content_analysis
    original_cfg = mapping.read(source / "config.runtime.json")
    task = original_cfg["all_tasks"][1]
    official = source / "official-task.md"
    official.write_text("## Prompt\nFull unchanged task\n## Workspace Path\n```\nworkspace/original\n```\n")
    original_hash = mapping.ref(official)["sha256"]
    task.update(original_source_path=str(official), original_source_sha256=original_hash,
                source_sha256=original_hash, input_sha256="fixed-input-tree")
    workspace = source / "frozen/tasks" / task["short_id"] / "task-workspace"
    Path(task["source_path"]).write_text(official.read_text().replace("workspace/original", str(workspace)))
    write_json(source / "config.runtime.json", original_cfg)
    artifacts, _, settings = mapping.prepare(cfg, "content")
    payload, _ = mapping.task_input(artifacts.parent, settings, settings["all_tasks"][1])
    assert payload["task"] == "Full unchanged task"
    assert settings["all_tasks"][1]["source_sha256"] != original_hash
    Path(task["source_path"]).write_text("changed task")
    with pytest.raises(ValueError, match="derivative changed"):
        mapping._analysis_task_bytes(source, task)


def _reviewed_content_fixture(content_analysis):
    config, source = content_analysis
    artifacts, outputs, settings = mapping.prepare(config, "content")
    rows = {task["short_id"]: mapping.task_input(artifacts.parent, settings, task)[1]
            for task in settings["all_tasks"]}
    write_json(outputs / "state.json", {"status": "finished_with_gaps", "rows": rows})
    decisions = []
    for i, task in enumerate(settings["all_tasks"]):
        for skill in settings["initial_skill_names"]:
            assessment = "applicable" if skill == "alpha" else ("not_applicable" if i == 0 else "unknown")
            decisions.append({"task_id": task["task_id"], "short_id": task["short_id"], "skill_name": skill,
                              "include": assessment == "applicable", "assessment": assessment, "reason": "Reviewed task text"})
    document = {"reviewer": "assistant", "proposal_sha256": mapping.ref(outputs / "state.json")["sha256"],
                "decisions": decisions}
    review_path = artifacts.parent / "explicit-review.json"
    write_json(review_path, document)
    mapping.review(config, "content", review_path)
    mapping.freeze(config, "content")
    return config, source


def test_reconcile_preserves_unknowns_original_bytes_and_calls_no_models(content_analysis, monkeypatch):
    config, source = _reviewed_content_fixture(content_analysis)
    output = source / "day/tasks/01.01/task"
    write_json(output / "runtime-result.json", {"status": "completed", "score": 0})
    write_json(output / "execution.json", {"status": "agent_completed", "scoring_status": "completed"})
    before = tree_hash(source)
    monkeypatch.setattr(mapping.httpx, "Client", Mock(side_effect=AssertionError("No model or gateway")))
    monkeypatch.setattr(mapping.subprocess, "Popen", Mock(side_effect=AssertionError("No process")))
    result = mapping.reconcile(config, "reconciled", "content", ["discovery"])
    assert result["valid_rewards"] == result["zero_rewards"] == 1
    assert result["reward_unknown"] == ["01.02"]
    assert result["classifications"] == {"observed_read": 1, "applicable_candidate": 1,
                                           "not_applicable": 1, "insufficient_evidence": 1}
    assert result["model_requests"] == 0 and result["formal_execution_authorized"] is False
    assert tree_hash(source) == before
    monkeypatch.setattr(mapping, "_reconcile_execution", Mock(side_effect=AssertionError("No reparse on completed resume")))
    assert mapping.reconcile(config, "reconciled", "content", ["discovery"]) == result
    assert mapping.status(config, "reconciled") == result
    merged = mapping.read(Path(result["mapping"]["path"]))
    assert merged["task_observations"]["01.02"]["reward"] is None
    assert merged["task_observations"]["01.02"]["observed_read_status"] == "unknown"


def test_reconcile_selection_requires_proven_unexecuted_task(content_analysis):
    config, source = content_analysis
    continuation = Path(config["artifacts_dir"]) / "continuation"
    import shutil
    shutil.copytree(source / "banks", continuation / "banks")
    task = mapping.read(source / "config.runtime.json")["all_tasks"][1]
    proof_path = Path(config["outputs_dir"]) / "continuation/selection.json"
    proof = {"source_run_id": "discovery", "continuation_run_id": "continuation",
             "records": [{"short_id": task["short_id"], "task_id": task["task_id"], "eligible": False}]}
    write_json(proof_path, proof)
    settings = {"all_tasks": [task], "continuation": {"source_run_id": "discovery",
                "selection_evidence": str(proof_path), "selection_sha256": mapping.ref(proof_path)["sha256"]}}
    write_json(continuation / "config.runtime.json", settings)
    expected = {task["short_id"]: task["task_id"] for task in config["all_tasks"]}
    with pytest.raises(ValueError, match="already executed"):
        mapping._selected_executions(config, ["discovery", "continuation"], expected, tree_hash(source / "banks/S0"))
    proof["records"][0]["eligible"] = True
    write_json(proof_path, proof)
    settings["continuation"]["selection_sha256"] = mapping.ref(proof_path)["sha256"]
    write_json(continuation / "config.runtime.json", settings)
    selected, _ = mapping._selected_executions(config, ["discovery", "continuation"], expected, tree_hash(source / "banks/S0"))
    assert selected["01.01"][0] == source and selected["01.02"][0] == continuation
    (continuation / "banks/S0/alpha/SKILL.md").write_text("Different S0")
    with pytest.raises(ValueError, match="different S0"):
        mapping._selected_executions(config, ["discovery", "continuation"], expected, tree_hash(source / "banks/S0"))


def test_reconcile_recovers_capture_separately_without_overwriting_source(content_analysis, monkeypatch):
    config, source = _reviewed_content_fixture(content_analysis)
    task = config["all_tasks"][0]
    output, service = source / "day/tasks/01.01/task", source / "services/day-01.01"
    write_json(output.parent / "state.json", {"status": "failed_or_incomplete", "error_type": "JSONDecodeError"})
    write_json(output / "runtime-result.json", {"status": "completed", "score": .5})
    write_json(output / "execution.json", {"status": "agent_completed", "scoring_status": "completed"})
    record_path = service / "records/conversations.jsonl"
    record_path.parent.mkdir(parents=True)
    record_path.write_text('{"text":"PDF \\u0085 text"}\n')
    write_json(service / "native-api-drain.json", {"status": "completed", "server_thread_alive": False,
        "binding_identity": {"bank_sha256": tree_hash(source / "banks/S0")},
        "binding": mapping.ref(output / "execution-binding.json"), "final_files": {"records": mapping.ref(record_path)}})
    before = tree_hash(source)
    def capture(api, service_dir, actual_task, bank_hash, *, capture_dir):
        assert api is None and service_dir == service.resolve() and actual_task["task_id"] == task["task_id"]
        assert not capture_dir.is_relative_to(source)
        write_json(capture_dir / "upload-evidence.json", {"source": str(service_dir)})
        return {"session_id": "original-session"}
    from scripts.injection import cohort_uploads
    monkeypatch.setattr(cohort_uploads, "capture_cohort_upload", capture)
    original_verify = mapping._verified_capture
    def verify(service_dir, actual_task, bank_hash, capture_dir=None):
        if capture_dir is None:
            return original_verify(service_dir, actual_task, bank_hash)
        return [mapping.ref(capture_dir / "upload-evidence.json"), mapping.ref(capture_dir / "native-day-session.json")]
    monkeypatch.setattr(mapping, "_verified_capture", verify)
    monkeypatch.setattr(mapping.httpx, "Client", Mock(side_effect=AssertionError("No LLM")))
    result = mapping.reconcile(config, "recovered", "content", ["discovery"])
    assert result["capture_recovered"] == ["01.01"] and result["valid_rewards"] == 1
    assert result["mean_valid_reward"] == .5 and result["model_requests"] == 0
    recovered = mapping.read(Path(config["artifacts_dir"]) / "recovered/recovered/01.01/native-day-session.json")
    assert recovered["outcome"] == {"score": .5, "timed_out": False, "tool_errors": 0}
    assert tree_hash(source) == before


def test_sealed_infrastructure_failure_can_supply_reads_but_not_reward(content_analysis):
    config, source = content_analysis
    output = source / "day/tasks/01.01/task"
    write_json(output.parent / "state.json", {"status": "infrastructure_error"})
    # JSONL is LF-delimited; Unicode paragraph/line characters inside strings are data.
    chat = output / "chat.jsonl"
    chat.write_text(chat.read_text() + json.dumps({"message": {"role": "assistant", "content": "a\x85b\u2028c"}}, ensure_ascii=False) + "\n")
    manifest_path = output / "agent-output-manifest.json"
    manifest = mapping.read(manifest_path)
    for entry in manifest["files"]:
        if entry["path"] == "chat.jsonl":
            entry["sha256"] = mapping.ref(chat)["sha256"]
    manifest.pop("manifest_sha256")
    write_json(manifest_path, {**manifest, "manifest_sha256": mapping.canonical_hash(manifest)})
    row = mapping._content_observation(source, mapping.read(source / "config.runtime.json"), config["all_tasks"][0])
    assert row["observed_read_status"] == "available" and row["full_observed_reads"][0]["name"] == "alpha"


@pytest.mark.parametrize("score,score_task", [(float("nan"), None), (True, None), (.5, "another-task")])
def test_reconcile_rejects_invalid_or_cross_task_scores(content_analysis, score, score_task):
    config, source = content_analysis
    task = config["all_tasks"][0]
    output = source / "day/tasks/01.01/task"
    write_json(output / "runtime-result.json", {"task_id": score_task or task["task_id"], "status": "completed", "score": score})
    write_json(output / "execution.json", {"task_id": task["task_id"], "status": "agent_completed", "scoring_status": "completed"})
    row = mapping._reconcile_execution(source, mapping.read(source / "config.runtime.json"), task,
                                      config["mapping"], source.parent / "reconcile", tree_hash(source / "banks/S0"))
    assert row["reward_status"] == "unknown" and row["reward"] is None


def test_reconcile_capture_is_independent_of_unknown_reward_and_rejects_stale_turns(content_analysis):
    config, source = content_analysis
    task = config["all_tasks"][0]
    output, service = source / "day/tasks/01.01/task", source / "services/day-01.01"
    bank_hash = tree_hash(source / "banks/S0")
    write_json(output.parent / "state.json", {"status": "infrastructure_error"})
    write_json(output / "runtime-result.json", {"task_id": task["task_id"], "status": "infrastructure_error", "score": None})
    raw = {"session_id": "day-01.01-chat", "num_turns": 1, "turns": [{"turn_num": 1, "response": "actual tool result"}]}
    object_key = "day/sessions/day-01.01-chat.json"
    object_path = service / "shared-objects" / object_key
    write_json(object_path, raw)
    digest = mapping.ref(object_path)["sha256"]
    captured_path = service / "captured-native-uploads" / (digest + ".json")
    captured_path.parent.mkdir(parents=True)
    captured_path.write_bytes(object_path.read_bytes())
    write_json(service / "native-day-session.json", {**raw, "task_id": task["task_id"], "skill_bank_sha256": bank_hash})
    write_json(service / "upload-evidence.json", {"session_id": raw["session_id"], "num_turns": 1,
        "source_task_id_added_by_experiment_manifest": task["task_id"], "object_key": object_key,
        "uploaded_sha256": digest, "uploaded_bytes": captured_path.stat().st_size})
    manifest_path = service / "native-upload-versions/manifest.jsonl"
    manifest_path.parent.mkdir(parents=True)
    entry = {"session_id": raw["session_id"], "object_key": object_key, "sha256": digest, "num_turns": 1}
    manifest_path.write_text(json.dumps(entry) + "\n")
    drain_path = service / "native-api-drain.json"
    drain = {"status": "completed", "server_thread_alive": False, "binding_identity": {"bank_sha256": bank_hash},
        "binding": mapping.ref(output / "execution-binding.json"),
        "final_files": {"native_upload_manifest": mapping.ref(manifest_path), "native_object": mapping.ref(object_path)}}
    write_json(drain_path, drain)
    settings = mapping.read(source / "config.runtime.json")
    row = mapping._reconcile_execution(source, settings, task, config["mapping"], source.parent / "derived", bank_hash)
    assert row["reward"] is None and row["reward_status"] == "unknown" and row["capture_status"] == "completed"
    raw["turns"].append({"turn_num": 2, "response": "late result"})
    raw["num_turns"] = 2
    write_json(object_path, raw)
    manifest_path.write_text(manifest_path.read_text() + json.dumps({**entry, "sha256": mapping.ref(object_path)["sha256"], "num_turns": 2}) + "\n")
    drain["final_files"] = {"native_upload_manifest": mapping.ref(manifest_path), "native_object": mapping.ref(object_path)}
    write_json(drain_path, drain)
    with pytest.raises(ValueError, match="omits or alters final native turns"):
        mapping._verified_capture(service, task, bank_hash)
    # A mismatched capture is never accepted just because files or old completed labels exist.
    session_path = service / "native-day-session.json"
    session = mapping.read(session_path)
    session["task_id"] = "other-task"
    write_json(session_path, session)
    with pytest.raises(ValueError, match="matching task"):
        mapping._verified_capture(service, task, bank_hash)


def test_content_analyze_starts_only_gateway_and_resumes_without_calls(content_analysis, monkeypatch):
    from scripts.injection import e2e_cycles
    cfg, source = content_analysis
    before, calls = tree_hash(source), []
    start = Mock(return_value=("gateway", "http://unused", 19200))
    stop = Mock()
    monkeypatch.setattr(e2e_cycles, "start_gateway", start)
    monkeypatch.setattr(e2e_cycles, "stop_gateway", stop)
    monkeypatch.setattr(mapping.subprocess, "Popen", Mock(side_effect=AssertionError("No Day or Agent")))
    real_client = httpx.Client
    monkeypatch.setattr(mapping.httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda request: calls.append(json.loads(request.content)) or httpx.Response(200, json=answer()))))
    result = mapping.analyze(cfg, "content")
    assert result["completed_labels"] == 2 and len(calls) == 2
    assert start.call_count == 1 and stop.call_args.args == ("gateway",)
    assert tree_hash(source) == before
    assert all("trajectory" not in json.loads(body["messages"][1]["content"]) for body in calls)
    from scripts.wildclawbench.interface_checks import required_interfaces
    assert set(required_interfaces(start.call_args.args[1])) == {"text", "tools"}
    monkeypatch.setattr(mapping.LocalRequestBudget, "start", Mock(side_effect=AssertionError("No clock reset")))
    assert mapping.analyze(cfg, "content") == result
    assert len(calls) == 2 and start.call_count == 1
    with pytest.raises(ValueError, match="must use analyze"):
        mapping.pipeline(cfg, "content")


def test_content_labels_cannot_cite_trajectory_and_review_can_include_unexecuted_task(content_analysis):
    cfg, _ = content_analysis
    document = answer()
    entries = json.loads(document["choices"][0]["message"]["content"])
    entries["assessments"][0]["evidence_ids"].append("trajectory")
    document["choices"][0]["message"]["content"] = json.dumps(entries)
    with pytest.raises(ValueError, match="missing evidence"):
        mapping.parse_labels(document, {"alpha", "beta"}, allow_trajectory=False)
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer()))) as client:
        result = mapping.label(cfg, "content", client=client)
    assert result["rows"]["01.02"]["observed_read_status"] == "unknown"
    run = Path(cfg["artifacts_dir"]) / "content"
    proposal = Path(cfg["outputs_dir"]) / "content/mapping/state.json"
    document = {"reviewer": "reviewer", "proposal_sha256": mapping.ref(proposal)["sha256"], "decisions": [
        {"task_id": task["task_id"], "skill_name": name, "include": name == "beta", "reason": "Full content supports task fit"}
        for task in cfg["all_tasks"] for name in cfg["initial_skill_names"]]}
    review_file = run / "review-input.json"
    write_json(review_file, document)
    mapping.review(cfg, "content", review_file)
    frozen = mapping.freeze(cfg, "content")
    assert len(frozen["skill_pools"]["beta"]) == 2
    assert frozen["analysis_mode"] == mapping.CONTENT_MODE and frozen["new_matrix_execution_authorized"] is False


@pytest.mark.parametrize("mutation", ["task", "source_config", "budget", "snapshot"])
def test_content_analysis_freeze_rejects_source_identity_or_budget_changes(content_analysis, mutation):
    cfg, source = content_analysis
    artifacts, _, settings = mapping.prepare(cfg, "content")
    if mutation == "task":
        Path(settings["all_tasks"][0]["source_path"]).write_text("changed")
    elif mutation == "source_config":
        write_json(source / "config.runtime.json", {"changed": True, "execution_plan": mapping.VERSION})
    elif mutation == "budget":
        cfg["local_request_budget"]["max_requests"] += 1
    else:
        (artifacts.parent / "source/scripts/wildclawbench/skill_mapping.py").write_text("changed")
    with pytest.raises(ValueError, match="changed|differs"):
        mapping.prepare(cfg, "content")
