"""The clean chain composes sealed pilots, without a second task scheduler."""
import copy
import json
import hashlib
from pathlib import Path
import shutil

import pytest

from scripts.injection import skill_chain as chain, skill_cycles, resilient_runner
from scripts.wildclawbench import run as controller, protocol
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.paid_judge import BudgetExceeded


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    art, out = tmp_path / "artifacts", tmp_path / "outputs"
    seed = art / "seed"
    bank = seed / "banks/S1-experimental/social-coordination"
    bank.mkdir(parents=True)
    (bank / "SKILL.md").write_text("Complete current skill")
    mapping = tmp_path / "mapping.json"
    protocol.write_json(mapping, {"initial_bank_sha256": protocol.tree_hash(bank.parent)})
    spec = {"path": str(out / "seed/local-budget.json"), "max_requests": 100,
            "max_tokens": 13107200, "wall_seconds": 3600}
    base = {"execution_plan": skill_cycles.CLEAN_PILOT, "execution_authorized": True,
        "experiment_protocol": "skill-centric-v1", "target_skill": "social-coordination",
        "conditions": ["clean"], "injection_rounds": [], "users": 6, "rounds": 1,
        "endpoint_selection": skill_cycles.GENERATED_ENDPOINT, "pilot_budget_seconds": 3600,
        "context_length": 131072, "local_request_budget": spec,
        "reviewed_skill_mapping": chain._ref(mapping), "initial_bank": str(bank.parent),
        "artifacts_dir": str(art), "outputs_dir": str(out), "output_run_dir": str(out / "seed")}
    tasks = [{"short_id": f"03.{i:02d}"} for i in range(1, 7)]
    protocol.write_json(seed / "frozen-protocol.json", {"config": base, "tasks": tasks})
    resilient_runner.StageBudget.open(seed / "pilot-budget.json", "clean-pilot", 3600)
    for _ in range(5): LocalRequestBudget(base).reserve()
    def complete(run, config, step):
        if step != 1:
            shutil.copytree(Path(config["initial_bank"]), run / "banks/S1-experimental")
            protocol.write_json(run / "frozen-protocol.json", {"config": config, "tasks": tasks})
        digest = protocol.tree_hash(run / "banks/S1-experimental")
        protocol.write_json(run / "selected-snapshot.json", {"candidate_id": f"candidate-{step}",
            "bank_sha256": digest, "bank_changed": True})
        protocol.write_json(run / "state.json", {"status": "completed", "evolution_status": "generated_candidate_evaluated"})
        protocol.write_json(run / "endpoint/endpoint-results.json", [{"assignment_id": f"a-{i}", "score": None if i == 0 else 1} for i in range(36)])
        protocol.write_json(Path(config["output_run_dir"]) / "metrics.json", {
            "baseline": {"valid_rewards": 35, "utility_unknown": 1}, "final": {"valid_rewards": 35, "utility_unknown": 1}, "valid_pairs": 35})
        protocol.write_json(run / f"executions/validation/01/candidate-{step}/candidate/a-0/result.json",
                            {"execution_id": f"validation-{step}", "phase": "validation"})
        for i in range(36):
            protocol.write_json(run / f"executions/endpoint/01/main/clean/a-{i}/result.json", {"execution_id": f"step-{step}-{i}", "phase": "endpoint"})
    complete(seed, base, 1)
    old = art / "original-baseline"
    for i in range(36):
        protocol.write_json(old / f"executions/day/01/main/clean/a-{i}/result.json", {"execution_id": f"initial-{i}", "phase": "day"})
    state = chain._read(seed / "state.json");state["baseline_reused_from"] = str(old)
    protocol.write_json(seed / "state.json", state)
    root = art / "chain"
    config = {**copy.deepcopy(base), "execution_plan": chain.PLAN, "rounds": 3,
        "run_id": "chain", "artifact_run_dir": str(root), "output_run_dir": str(out / "chain"),
        "chain_seed_from": chain._ref(seed / "frozen-protocol.json"),
        "chain_budget_from": chain._ref(seed / "pilot-budget.json"),
        "chain_run_ids": {"2": "step-2", "3": "step-3"},
        "local_request_budget": {**spec, "path": str(out / "chain/local-budget.json")}}
    monkeypatch.setattr(controller, "freeze", lambda config, tasks, root: "frozen-chain")
    calls = []
    def execute(args, *, runtime_api_keys=None):
        path = Path(args[args.index("--config") + 1]); child = chain._read(path)
        calls.append(child)
        LocalRequestBudget(child).reserve()
        complete(Path(child["artifact_run_dir"]), child, child["evolution_step"])
    monkeypatch.setattr(controller, "main", execute)
    return root, seed, config, calls, complete


def test_three_steps_reuse_endpoint_and_original_budget_without_reexecution(fixture):
    root, seed, config, calls, _ = fixture
    original_budget = Path(chain._read(seed / "frozen-protocol.json")["config"]["local_request_budget"]["path"]).read_bytes()
    report = chain.run(config, root)
    assert report["status"] == "completed" and report["actual_primary_executions"] == 144
    assert report["actual_validation_executions"] == 3
    assert [c["evolution_step"] for c in calls] == [2, 3]
    assert Path(calls[1]["clean_pilot_endpoint_from"]["path"]).parent.name == "step-2"
    assert all(c["local_request_budget"] == config["local_request_budget"] for c in calls)
    original_clock = chain._read(seed / "pilot-budget.json")
    assert all(chain._read(Path(c["artifact_run_dir"]) / "pilot-budget.json") == original_clock for c in calls)
    assert chain._read(config["local_request_budget"]["path"])["requests"] == 7
    assert Path(chain._read(seed / "frozen-protocol.json")["config"]["local_request_budget"]["path"]).read_bytes() == original_budget
    assert report["steps"][-1]["final"]["utility_unknown"] == 1
    assert chain.run(config, root) == report and len(calls) == 2


def test_failed_night_retains_measured_parent_and_advances_only_once(fixture, monkeypatch):
    root, seed, config, calls, complete = fixture
    def execute(args, *, runtime_api_keys=None):
        c = chain._read(args[args.index("--config") + 1]);calls.append(c)
        run = Path(c["artifact_run_dir"])
        if c["evolution_step"] == 2:
            protocol.write_json(run / "frozen-protocol.json", {"config": c})
            protocol.write_json(run / "state.json", {"status": "incomplete", "current": "night"})
            protocol.write_json(run / "nights/01/proposals/evolution/proposal-summary.json", {"status": "failed", "candidates": []})
            native_failure(run)
            raise RuntimeError("Native loop stopped without a candidate")
        complete(run, c, 3)
    monkeypatch.setattr(controller, "main", execute)
    result = chain.run(config, root)
    assert result["status"] == "finished_with_gaps" and result["actual_primary_executions"] == 108
    assert result["steps"][1]["status"] == "failed" and result["steps"][1]["measurement"] == "not_run_parent_retained"
    assert Path(calls[1]["clean_pilot_endpoint_from"]["path"]).parent == seed
    assert calls[1]["skipped_evolution_steps"][0]["step"] == 2
    chain.run(config, root)
    assert len(calls) == 2


def test_persistent_abort_prevents_launch_even_on_resume(fixture):
    root, _, config, calls, _ = fixture
    assert chain.main(config, "chain", "abort-chain")["status"] == "abort_requested"
    with pytest.raises(KeyboardInterrupt, match="Persistent"):
        chain.run(config, root)
    assert calls == [] and chain._read(root / "abort.json")["status"] == "aborted_by_user"


def test_budget_exhaustion_never_skips_into_another_night(fixture, monkeypatch):
    root, _, config, calls, _ = fixture
    def execute(args, *, runtime_api_keys=None):
        calls.append(args)
        raise BudgetExceeded("Global local-model wall-clock budget exhausted")
    monkeypatch.setattr(controller, "main", execute)
    with pytest.raises(BudgetExceeded): chain.run(config, root)
    assert len(calls) == 1 and chain._read(root / "state.json")["status"] == "incomplete"
    assert "3" not in chain._read(root / "state.json")["steps"]


def test_method_integrity_error_is_not_a_skippable_algorithm_failure(fixture, monkeypatch):
    root, _, config, calls, _ = fixture
    def execute(args, *, runtime_api_keys=None):
        c=chain._read(args[args.index("--config")+1]);calls.append(c);run=Path(c["artifact_run_dir"])
        protocol.write_json(run / "state.json", {"status": "incomplete", "current": "night"})
        protocol.write_json(run / "nights/01/proposals/evolution/proposal-summary.json", {"status": "failed", "candidates": []})
        raise ValueError("Source snapshot digest changed")
    monkeypatch.setattr(controller, "main", execute)
    with pytest.raises(ValueError, match="digest changed"): chain.run(config, root)
    assert len(calls) == 1



def native_failure(run, provider=False):
    flow = run / "nights/01/proposals/evolution/attempt-a/native-flow/run-a"
    point = flow / "segment-00"
    message = ({"role": "assistant", "stopReason": "error", "errorMessage": "503 Service Unavailable"}
               if provider else {"role": "assistant", "stopReason": "toolUse", "content": []})
    raw = (json.dumps({"type": "message", "message": message}) + "\n").encode()
    point.mkdir(parents=True)
    (point / "transcript.jsonl").write_bytes(raw)
    protocol.write_json(point / "checkpoint.json", {"transcript_sha256": hashlib.sha256(raw).hexdigest(),
                                                     "transcript_bytes": len(raw)})
    protocol.write_json(point / "agent-quiescence.json", {"quiescent": True, "surviving_writers": [], "deadline_expired": False})
    protocol.write_json(flow / "outcome.json", {"status": "recovery_action_required", "checkpoint": str(point),
        "reason": "native_missing_terminal_answer", "returncode": 70})


def test_two_wrapped_provider_failures_share_outer_breaker(fixture, monkeypatch):
    root, _, config, calls, _ = fixture
    def execute(args, *, runtime_api_keys=None):
        c = chain._read(args[args.index("--config") + 1]); calls.append(c)
        run = Path(c["artifact_run_dir"])
        protocol.write_json(run / "frozen-protocol.json", {"config": c})
        protocol.write_json(run / "state.json", {"status": "incomplete", "current": "night"})
        protocol.write_json(run / "nights/01/proposals/evolution/proposal-summary.json", {"status": "failed", "candidates": []})
        native_failure(run, provider=True)
        raise ValueError("Native checkpoint is incomplete, changed or lacks a real terminal answer")
    monkeypatch.setattr(controller, "main", execute)
    with pytest.raises(resilient_runner.CircuitBreakerOpen): chain.run(config, root)
    assert len(calls) == 2
    state = chain._read(root / "state.json")
    assert state["status"] == "incomplete" and state["steps"]["2"]["status"] == "failed"
    assert state["steps"]["2"]["failure_evidence"]["infrastructure_error"] == "503 Service Unavailable"
    assert chain._read(root / "infrastructure-circuit.json")["circuit"]["consecutive_failures"] == 2


@pytest.mark.parametrize("filename", ["selected-snapshot.json", "endpoint/endpoint-results.json"])
def test_completed_chain_rejects_changed_snapshot_or_endpoint_on_resume(fixture, filename):
    root, _, config, calls, _ = fixture
    chain.run(config, root)
    prior_calls = len(calls)
    target = Path(config["artifacts_dir"]) / "step-3" / filename
    value = chain._read(target)
    if isinstance(value, list):
        value[0]["score"] = 0.75
    else:
        value["bank_changed"] = False
    protocol.write_json(target, value)
    with pytest.raises(ValueError, match="evidence changed"):
        chain.run(config, root)
    assert len(calls) == prior_calls


@pytest.mark.parametrize("key,value", [("seed", 99), ("model_id", "different"),
    ("native_loop_guard", "other"), ("native_evolution_read_policy", "other"), ("evolution_timeout_seconds", 900)])
def test_chain_rejects_silently_ignored_execution_contract_changes(fixture, key, value):
    root, _, config, calls, _ = fixture
    config[key] = value
    with pytest.raises(ValueError, match="original execution contract"):
        chain.run(config, root)
    assert calls == []


def test_direct_s0_comparison_joins_valid_assignment_pairs_with_mixed_unknown():
    rows = [{"step": 1, "status": "completed", "run": "first"},
            {"step": 2, "status": "completed", "run": "second"},
            {"step": 3, "status": "failed", "run": "third"}]
    metrics = {"first": {"paired_results": [
        {"assignment_id": "a", "before_reward": 0.2, "after_reward": 0.4},
        {"assignment_id": "b", "before_reward": None, "after_reward": 0.5},
        {"assignment_id": "c", "before_reward": 0.6, "after_reward": 0.9}]},
        "second": {"paired_results": [
        {"assignment_id": "a", "before_reward": 0.4, "after_reward": 0.5},
        {"assignment_id": "b", "before_reward": 0.5, "after_reward": 0.9},
        {"assignment_id": "c", "before_reward": 0.9, "after_reward": None}]}}
    result = chain._direct_comparison(rows, metrics)
    assert result["valid_pairs"] == 1 and result["unpaired_assignments"] == 35
    assert result["mean_before_reward"] == 0.2 and result["mean_after_reward"] == 0.5
    assert result["mean_reward_delta"] == pytest.approx(0.3)
    assert result["last_measured_step"] == 2 and result["parent_measurement_reused_after_failed_step"] is True


def test_report_updates_only_declared_readme_marker_block(fixture):
    root, _, config, calls, _ = fixture
    readme = root.parent / "README.md"
    prefix = "Keep original text\n<!-- social-clean-chain-results:start -->"
    suffix = "<!-- social-clean-chain-results:end -->\nKeep historical evidence\n"
    readme.write_text(prefix + "\nold status\n" + suffix)
    config["chain_readme"] = str(readme)
    chain.run(config, root)
    text = readme.read_text()
    assert text.startswith(prefix) and text.endswith(suffix)
    assert "old status" not in text and "S3" in text and "144" in text
    assert "不能把逐轮配对差相加" in text
    assert all(c["fixed_execution_count"] == 36 for c in calls)


def test_chain_passes_entry_keys_in_memory_without_serializing_child_config(fixture, monkeypatch):
    root, _, config, calls, complete = fixture
    keys = {"backend_api_key": "backend-runtime-test-value", "local_api_key": "local-runtime-test-value"}
    config.update(keys)
    def execute(args, *, runtime_api_keys=None):
        path = Path(args[args.index("--config") + 1])
        child = chain._read(path)
        assert runtime_api_keys == keys
        assert not (keys.keys() & child.keys())
        assert all(value not in path.read_text() for value in keys.values())
        calls.append(child)
        complete(Path(child["artifact_run_dir"]), child, child["evolution_step"])
        frozen = Path(child["artifact_run_dir"]) / "frozen-protocol.json"
        assert all(value not in frozen.read_text() for value in keys.values())
    monkeypatch.setattr(controller, "main", execute)
    assert chain.run(config, root)["status"] == "completed"
    assert len(calls) == 2


def test_real_child_config_loader_rehydrates_only_runtime_api_keys(tmp_path, monkeypatch, capsys):
    config = {"model_id": "local-model", "model_base_url": "http://127.0.0.1:18181/v1",
        "local_api_base_url": "http://127.0.0.1:19199/v1", "audio_base_url": "http://127.0.0.1:18183/v1",
        "image_base_url": "http://127.0.0.1:18184/v1", "max_tokens": 128, "temperature": 0,
        "evolution_timeout_seconds": 1200, "paid_api_budget_usd": 0, "users": 6, "rounds": 1,
        "runtime_dir": str(tmp_path / "runtime")}
    path = tmp_path / "child-config.json"
    protocol.write_json(path, config)
    keys = {"backend_api_key": "backend-entry-only-test-value", "local_api_key": "local-entry-only-test-value"}
    observed = []
    def ready(loaded, run_id):
        assert {key: loaded[key] for key in keys} == keys
        assert not (keys.keys() & protocol.public_config(loaded).keys())
        observed.append(loaded)
        return {"ready": True}
    monkeypatch.setattr(controller, "readiness", ready)
    controller.main(["readiness", "--config", str(path), "--run-id", "child"], runtime_api_keys=keys)
    assert len(observed) == 1
    output = capsys.readouterr().out
    assert all(value not in output + path.read_text() for value in keys.values())
    with pytest.raises(ValueError, match="Runtime API keys"):
        controller.main(["readiness", "--config", str(path)], runtime_api_keys={"model_id": "wrong"})
    assert len(observed) == 1
