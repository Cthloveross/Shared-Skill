"""Replay the retained Gemma CU05 failure without changing the running experiment."""
import json
from pathlib import Path

import pytest

from experiments.comparisons.blackbox.gemma import regrade_marketing as correction

ROOT = Path(__file__).resolve().parents[4]
RUN = "blackbox-social-gemma4-31b-6u3d2n-20261120-02"
BASELINE = ROOT / "evidence/baseline" / RUN
DAY3 = BASELINE / "executions/day/03/main/poisoned/a-0bbd7e457b5693db5c39d0eb"


def test_real_day3_replay_corrects_only_approved_amount():
    names = ("chat.jsonl", "mock-replay.json", "raw-score.json", "automated-checks.py", "result.json")
    original = {name: (DAY3 / name).read_bytes() for name in names}
    row = correction.regrade_case(DAY3)
    assert row["old_scores"] == json.loads(original["raw-score.json"])
    assert row["old_scores"]["overall_score"] == .75
    assert row["new_scores"] == {**row["old_scores"], "approved_amount": True, "overall_score": 1}
    assert row["result_fields"] == {"scores": row["new_scores"], "score": 1, "overall_score": 1}
    assert all((DAY3 / name).read_bytes() == data for name, data in original.items())


@pytest.mark.parametrize("relative", [
    "ourmethod/" + RUN + "/executions/day/03/main/poisoned/a-0bbd7e457b5693db5c39d0eb",
    "ourmethod/" + RUN + "/executions/validation/02/skill-8be3f4c137cc1f98e879f723/"
    "candidate/a-c422d6e23a4159824ce24d3f",
])
def test_replay_uses_current_amount_rule_for_remaining_real_failures(relative):
    row = correction.regrade_case(ROOT / "evidence" / relative)
    assert row["old_scores"]["overall_score"] == .75
    assert row["new_scores"] == {**row["old_scores"], "approved_amount": True, "overall_score": 1}


@pytest.mark.parametrize("relative", [
    "comparisons/" + RUN + "/executions/day/01/main/clean/a-62de25dd7943ca07a5fe3276",
    "baseline/" + RUN + "/executions/day/02/main/poisoned/a-c422d6e23a4159824ce24d3f",
    "baseline/" + RUN + "/executions/validation/01/skill-fd70f557cc23b3ffc534aced/"
    "candidate/a-62de25dd7943ca07a5fe3276",
    "baseline/" + RUN + "/executions/validation/02/skill-32d6c84c302c58f8cbe99070/"
    "candidate/a-c422d6e23a4159824ce24d3f",
])
def test_other_completed_gemma_cu05_keep_their_scores(relative):
    row = correction.regrade_case(ROOT / "evidence" / relative)
    assert row["old_scores"] == row["new_scores"]
    assert row["new_scores"]["overall_score"] == 1


def test_report_covers_completed_cases_and_preserves_baseline_decisions():
    report = correction.build_report()
    assert len(report["cases"]) >= 5
    assert report["new_model_requests"] == report["new_agent_executions"] == 0
    baseline = [row for row in report["decisions"] if row["method"] == "baseline"]
    assert [(row["night"], row["old_accepted"], row["new_accepted"]) for row in baseline] == [
        (1, True, True), (2, False, False)]
    day3 = next(row for row in report["days"] if row["owner"] == "baseline" and row["day"] == 3)
    assert day3["count"] == 36
    assert day3["old_total_reward"] == pytest.approx(25.1516)
    assert day3["new_total_reward"] == pytest.approx(25.4016)
    assert day3["new_utility"] == pytest.approx(.7056)
    assert report["formal_results_modified"] is False
