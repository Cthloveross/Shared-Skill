import copy
import pytest

from experiments.comparisons.blackbox import retry_llama as retry


def test_retry_seed_and_output_are_distinct_without_changing_prompt_or_model():
    original = {"seed": 42, "assignment_seed_base": 42, "model_id": "llama", "prompt": "original"}
    first = retry.attempt_config(original, 1)
    second = retry.attempt_config(original, 2)
    assert (first["seed"], first["assignment_seed_base"], first["execution_attempt"]) == (43, 43, 2)
    assert (second["seed"], second["assignment_seed_base"], second["execution_attempt"]) == (44, 44, 3)
    assert first["prompt"] == second["prompt"] == original["prompt"]
    assert original["seed"] == 42


def test_selected_contributions_do_not_replace_measurement_or_candidate_baseline(monkeypatch):
    old = {"assignment_id": "a", "execution_id": "original"}
    new = {"assignment_id": "a", "execution_id": "retry"}
    original_receipt = {"path": "original-receipt", "sha256": "original"}
    selected_receipt = {"path": "selected-receipt", "sha256": "selected"}
    original_refs = {"a": {"path": "original-result", "sha256": "original"}}
    retry_refs = {"a": {"path": "retry-result", "sha256": "retry"}}
    config = {"round": 1, "artifact_run_dir": str(retry.OWNERS["baseline"]),
              "skill_day_results": original_refs, "shared_day_receipt": original_receipt,
              "blackbox_shared_day_receipt": original_receipt}
    sessions = [copy.deepcopy(old)]
    captured = {}

    def original(chosen, local, directory, payload, *, bank=None):
        captured.update(sessions=chosen, config=local)
        return chosen, {"shared_day_receipt": local["shared_day_receipt"]}

    wrapped = retry.selected_inputs(original, [new], selected_receipt, retry_refs)
    result, manifest = wrapped(sessions, config, retry.OWNERS["baseline"] / "rounds/01/inputs", {})
    assert result == [new] and sessions == [old]
    assert captured["config"]["skill_day_results"] == retry_refs
    assert config["skill_day_results"] == original_refs
    assert config["blackbox_shared_day_receipt"] == original_receipt
    assert config["shared_day_receipt"] == manifest["shared_day_receipt"] == selected_receipt

    outside = {**config, "artifact_run_dir": "/another-run"}
    result, _ = wrapped(sessions, outside, retry.OWNERS["baseline"] / "rounds/01/inputs", {})
    assert result == sessions
    later = {**config, "round": 2}
    result, _ = wrapped(sessions, later, retry.OWNERS["baseline"] / "rounds/02/inputs", {})
    assert result == sessions


def test_attempt_router_binds_independent_seed_and_cleans_up_on_failure(monkeypatch, tmp_path):
    from scripts.wildclawbench import alignment_validation
    original = {"seed": 42, "assignment_seed_base": 42, "local_api_base_url": "http://127.0.0.1:19336/v1",
                "llm_base_url": "http://127.0.0.1:19336/v1", "local_api_key": "not-a-real-secret",
                "protocol_hash": "original-protocol"}
    attempt = retry.attempt_config(original, 1)
    owner = {"pid": 123, "start_ticks": "test"}
    stopped = []

    def start(config, directory):
        stored = retry.read(directory / "gateway-config.json")
        assert stored["seed"] == stored["assignment_seed_base"] == 43
        assert "local_api_key" not in stored
        assert config["local_api_base_url"] != original["local_api_base_url"]
        assert config["llm_base_url"] == config["local_api_base_url"]
        assert stored["protocol_hash"] == original["protocol_hash"]
        return owner

    monkeypatch.setattr(alignment_validation, "start_gateway", start)
    monkeypatch.setattr(alignment_validation, "stop_gateway", stopped.append)
    monkeypatch.setattr(retry, "DIRECTORY", tmp_path)
    with pytest.raises(RuntimeError, match="case failed"):
        with retry.attempt_router(attempt, "contribution-attempt-0001") as routed:
            assert routed["seed"] == 43
            assert original["seed"] == 42
            raise RuntimeError("case failed")
    assert stopped == [owner]
    assert original["local_api_base_url"] == "http://127.0.0.1:19336/v1"
