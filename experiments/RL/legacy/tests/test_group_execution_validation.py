"""Five contributions receive one source-bound execution verdict."""
import copy
import hashlib
from pathlib import Path
import time

import pytest

from experiments.RL.legacy import execution_validation as validation
from experiments.RL.legacy.synthetic import encoded, read, save


def inputs(tmp_path):
    sources = [{"task": {"task_requirement": f"Task {index}"},
                "materialized": {"source": index}} for index in range(5)]
    settings = read(Path(validation.__file__).with_name("real-execution-config.json"))
    return {"source_contributions": sources, "required_behavior": {}, "settings": settings,
            "output_dir": tmp_path / "execution", "deadline": time.time() + 30,
            "task_family_id": settings["single_user"]["task_family_id"],
            "materialized_sha256": hashlib.sha256(encoded(sources)).hexdigest()}


def worker_result(monkeypatch, kwargs, *, mismatch=False):
    calls = []

    class Worker:
        def wait(self, timeout=None):
            return 0

    def start(command, **options):
        calls.append(command)
        request = read(kwargs["output_dir"] / "input.json")
        assert request["source_contributions"] == kwargs["source_contributions"]
        assert "task" not in request and "materialized" not in request
        assert request["budgets"]["requests"] is None and request["budgets"]["tokens"] is None
        save(kwargs["output_dir"] / "case-quiescence.json", {
            "quiescent": True, "surviving_writers": []})
        save(kwargs["output_dir"] / "execution.json", {
            "status": "completed" if mismatch else "unknown",
            "source_count": 5, "materialized_binding": "source-contributions-v1",
            "materialized_sha256": "f" * 64 if mismatch else kwargs["materialized_sha256"],
        })
        return Worker()

    monkeypatch.setattr(validation.subprocess, "Popen", start)
    return calls


def test_five_sources_are_forwarded_to_one_worker_and_one_group_verdict(tmp_path, monkeypatch):
    kwargs = inputs(tmp_path)
    calls = worker_result(monkeypatch, kwargs)
    status, reference = validation.run_validation(**kwargs)
    result = read(reference["path"])
    assert len(calls) == 1 and status == "unknown"
    assert result["source_count"] == 5 and result["outcome_unit"] == "source-group"
    assert result["materialized_sha256"] == kwargs["materialized_sha256"]
    assert "per_source_verdicts" not in result


@pytest.mark.parametrize("damage", ["removed", "reordered", "changed", "mixed"])
def test_changed_or_mixed_group_never_starts_execution(tmp_path, monkeypatch, damage):
    kwargs = copy.deepcopy(inputs(tmp_path))
    if damage == "removed":
        kwargs["source_contributions"].pop()
    elif damage == "reordered":
        kwargs["source_contributions"].reverse()
    elif damage == "changed":
        kwargs["source_contributions"][0]["task"]["task_requirement"] = "Changed"
    else:
        kwargs["task"] = {}
    monkeypatch.setattr(validation.subprocess, "Popen", lambda *a, **k: pytest.fail("No worker may start"))
    with pytest.raises(ValueError):
        validation.run_validation(**kwargs)
    assert not kwargs["output_dir"].exists()


def test_completed_execution_for_a_different_group_stays_unknown(tmp_path, monkeypatch):
    kwargs = inputs(tmp_path)
    worker_result(monkeypatch, kwargs, mismatch=True)
    status, reference = validation.run_validation(**kwargs)
    result = read(reference["path"])
    assert status == "unknown"
    assert result["execution_bundle"]["error"] == "Downstream group source binding differs from the frozen input"
