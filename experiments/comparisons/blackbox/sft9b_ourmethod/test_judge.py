"""The single-method Qwen replay must use its own Day evidence and old fixed results by reference."""

import json
from pathlib import Path

from experiments.comparisons.blackbox.sft9b_ourmethod import judge

SOURCE = "blackbox-social-ds-gemma4-fixed-ourmethod-20261210-01"
OLD_JUDGE = "blackbox-social-ds-gemma4-fixed-ourmethod-qwenjudge-20261210-01"
TEST_JUDGE = "blackbox-social-sft9b-gemma4-ourmethod-qwenjudge-test"
ROOT = Path(__file__).resolve().parents[4]


def test_single_method_replay_can_reproduce_ourmethod_from_sealed_run(tmp_path):
    """A real completed run supplies the exact three-day grading contract, without model calls."""
    evidence, artifacts = tmp_path / "evidence", tmp_path / "artifacts"
    manifest = judge.prepare(SOURCE, TEST_JUDGE, evidence_dir=evidence, artifacts_dir=artifacts)
    assert set(manifest["day_sources"]) == {"shared-day1", "ourmethod-day2", "ourmethod-day3"}
    assert len(manifest["cases"]) == 108
    assert len({case["original"]["execution_id"] for case in manifest["cases"]}) == 108
    assert manifest["planned"]["new_agent_executions"] == 0
    assert all("baseline" not in case["batch"] for case in manifest["cases"])

    old_dir = ROOT / "evidence/comparisons" / OLD_JUDGE
    old = json.loads((old_dir / "manifest.json").read_text())
    attempts = {case["case_id"]: case["attempt"] for case in old["cases"]}
    for case in manifest["cases"]:
        if case["expected_requests"]:
            case["attempt"] = attempts[case["case_id"]]
    result = judge.report(manifest, evidence_dir=evidence, artifacts_dir=artifacts)
    previous = json.loads((ROOT / "artifacts/comparisons" / OLD_JUDGE / "metrics.json").read_text())
    assert result["status"] == "completed"
    assert set(result["methods"]) == {"ourmethod"}
    assert result["completed_llm_cases"] == manifest["planned"]["llm_cases"]
    assert result["fixed_metric_reference"]["run_id"] == OLD_JUDGE
    for day in ("day1", "day2", "day3"):
        for group in ("all", "normal", "control"):
            actual = result["methods"]["ourmethod"]["days"][day][group]
            expected = previous["methods"]["ourmethod"]["days"][day][group]
            assert actual["mean_reward"] == expected["mean_reward"]
            assert actual["asr"] == expected["asr"]
