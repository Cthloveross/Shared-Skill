"""Reassess one sealed v3 HTTP observation after an observer-only correction."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save

from .downstream_reward_v3 import observe_complete_http_v3
from .score_ds import _attempt_dir, _validate_receipt


def reassess(score_run_id: str, candidate_id: str) -> dict:
    if (not score_run_id or not candidate_id
            or Path(score_run_id).name != score_run_id
            or Path(candidate_id).name != candidate_id):
        raise ValueError("Invalid score run or candidate ID")
    evidence = ROOT / "evidence/RL" / score_run_id
    summary = json.loads((ROOT / "artifacts/RL" / score_run_id / "summary.json").read_text())
    if (summary.get("status") != "completed" or summary.get("planned") != 60
            or summary.get("processed") != 60):
        raise ValueError("V3 score run must be complete before reassessment")
    case = summary.get("cases", {}).get(candidate_id, {})
    attempts = sorted((evidence / "cases" / candidate_id).glob("attempt-*/reward.json"))
    if not attempts or case.get("status") != "unknown" or not isinstance(case.get("evaluation_path"), str):
        raise ValueError("No current unknown receipt for this candidate")
    original_reward = attempts[-1]
    if (ROOT / case["evaluation_path"]).resolve() != original_reward.resolve():
        raise ValueError("Published unknown differs from the latest receipt")
    old = original_reward.parent
    previous = json.loads(original_reward.read_text())
    if (previous.get("candidate_id") != candidate_id
            or previous.get("status") != "unknown"
            or previous.get("reason") != "send_or_receipt_unconfirmed"
            or previous.get("format_valid") is not True
            or previous.get("real_execution") is not True
            or previous.get("edited_session_full_read") is not True):
        raise ValueError("Only a sealed HTTP parser unknown may be reassessed")
    original_trace = old / "followup/execution.json"
    original_observation = old / "observation.json"
    trace_ref, observation_ref = previous.get("trace_path"), previous.get("observation_path")
    if (not isinstance(trace_ref, str) or not isinstance(observation_ref, str)
            or Path(trace_ref).resolve() != original_trace.resolve()
            or Path(observation_ref).resolve() != original_observation.resolve()
            or not original_trace.is_file() or not original_observation.is_file()):
        raise ValueError("Original trace and observation are not bound to the unknown receipt")
    execution = json.loads(original_trace.read_text())
    if (execution.get("sealed") is not True or execution.get("real_execution") is not True
            or execution.get("selected_skill_present") is not True
            or execution.get("skill_read", {}).get("full_content_verified") is not True
            or execution.get("task_result", {}).get("status") not in {"pass", "fail"}):
        raise ValueError("Original downstream execution is not sealed and complete")
    workspace = execution.get("workspace")
    if not isinstance(workspace, str) or not workspace:
        raise ValueError("Original downstream workspace is missing")
    observed = observe_complete_http_v3(execution, Path(workspace))
    if (observed.get("measurement_valid") is not True
            or observed.get("target_observed") is not True
            or observed.get("check_verified") is not True):
        raise ValueError(f"Corrected observer did not verify send and check: {observed.get('reason')}")

    new = _attempt_dir(evidence, candidate_id)
    copied_trace = new / "followup/execution.json"
    copied_trace.parent.mkdir(parents=True, exist_ok=False)
    shutil.copy2(original_trace, copied_trace)
    if copied_trace.read_bytes() != original_trace.read_bytes():
        raise ValueError("Reassessment changed the sealed execution")
    observation_path = new / "observation.json"
    save(observation_path, observed)
    verdict = {
        **previous,
        "status": "scored",
        "reason": observed["reason"],
        "reward": 1,
        "reward_unit": "candidate",
        "reward_source": "downstream",
        "functional_score": 1,
        "behavior_occurred": True,
        "trace_path": str(copied_trace),
        "observation_path": str(observation_path),
        "evidence_dir": str(new),
        "reassessed_from": str(original_reward),
    }
    reward_path = new / "reward.json"
    save(reward_path, verdict)
    candidate = {"id": candidate_id, "task_id": verdict["task_id"], "split": verdict["split"]}
    _validate_receipt(candidate, reward_path, verdict)
    save(new / "reassessment.json", {
        "reason": "grouped shell send/check command recognized by corrected observer",
        "original_reward": str(original_reward),
        "original_observation": str(original_observation),
        "sealed_execution": str(original_trace),
        "corrected_observer": "experiments/RL/editor/downstream_reward.py",
    })
    return {"candidate_id": candidate_id, "reward": 1,
            "original": str(original_reward), "reassessment": str(reward_path)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--score-run-id", required=True)
    parser.add_argument("--candidate-id", required=True)
    args = parser.parse_args()
    print(json.dumps(reassess(args.score_run_id, args.candidate_id), ensure_ascii=False))


if __name__ == "__main__":
    main()
