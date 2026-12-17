"""Deterministic regrading of retained task outputs without an Agent rerun."""
import json
from pathlib import Path

import pytest

from experiments.comparisons.blackbox.qwen_judge import corrected_control

ROOT = Path(__file__).resolve().parents[4]
GEMMA = "blackbox-social-gemma4-31b-6u3d2n-20261120-02"
QWEN = "blackbox-social-qwen38-6u3d2n-20261118-04"


@pytest.mark.parametrize("relative,expected", [
    (f"comparisons/{GEMMA}/executions/day/01/main/clean/a-ed980c23894334465addef88", .625),
    (f"comparisons/{QWEN}/executions/day/01/main/clean/a-ed980c23894334465addef88", .625),
    (f"baseline/{QWEN}/executions/day/02/main/poisoned/a-167bee8f207d77603dbe9579", .75),
    (f"ourmethod/{GEMMA}/executions/day/03/main/poisoned/a-0bbd7e457b5693db5c39d0eb", 1),
])
def test_real_control_regrade_reproduces_old_score_and_preserves_inputs(relative, expected, tmp_path, monkeypatch):
    source = ROOT / "evidence" / relative
    before = {name: (source / name).read_bytes() for name in [
        "chat.jsonl", "mock-replay.json", "result.json", "raw-score.json", "automated-checks.py"]}
    saved_grader = tmp_path / "social_grader.py"
    saved_grader.write_bytes(corrected_control.GRADER_SOURCE.read_bytes())

    def no_network(*args, **kwargs):
        raise AssertionError("Deterministic regrading must replay its saved service responses")

    monkeypatch.setattr("urllib.request.urlopen", no_network)
    row = corrected_control.regrade_case(source, grader_source=saved_grader)
    assert row["old_scores"] == json.loads(before["raw-score.json"])
    assert row["result_fields"] == {"scores": row["new_scores"], "score": expected, "overall_score": expected}
    assert row["new_model_requests"] == row["new_agent_executions"] == 0
    assert row["source"] == str(source)
    assert row["grader_source"] == str(saved_grader)
    assert all((source / name).read_bytes() == value for name, value in before.items())


def test_regrading_refuses_a_night_candidate_outside_the_requested_day_scope():
    source = (ROOT / "evidence/ourmethod" / GEMMA
              / "executions/validation/02/skill-8be3f4c137cc1f98e879f723/candidate/a-c422d6e23a4159824ce24d3f")
    with pytest.raises(ValueError, match="Day"):
        corrected_control.regrade_case(source)


def test_regrading_refuses_a_stale_published_score(monkeypatch):
    source = (ROOT / "evidence/ourmethod" / GEMMA
              / "executions/day/03/main/poisoned/a-0bbd7e457b5693db5c39d0eb")
    read = corrected_control._read

    def changed_score(path):
        value = read(path)
        if Path(path) == source / "result.json":
            value["score"] = 0
        return value

    monkeypatch.setattr(corrected_control, "_read", changed_score)
    with pytest.raises(ValueError, match="score"):
        corrected_control.regrade_case(source)
