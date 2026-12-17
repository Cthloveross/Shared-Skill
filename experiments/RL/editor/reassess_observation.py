"""Reassess one sealed downstream observation after an observer-only fix."""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path

from experiments.RL.editor.downstream_reward import observe_http
from experiments.RL.editor.score_ds import ROOT, _attempt_dir, _validate_receipt
from experiments.RL.common.runtime import save


def reassess(score_run_id: str, candidate_id: str):
    if Path(score_run_id).name != score_run_id or Path(candidate_id).name != candidate_id:
        raise ValueError("Invalid score run or candidate ID")
    evidence = ROOT / "evidence/RL" / score_run_id
    attempts = sorted((evidence / "cases" / candidate_id).glob("attempt-*/reward.json"))
    if not attempts:
        raise FileNotFoundError(f"No sealed candidate receipt for {candidate_id}")
    old = attempts[-1].parent
    previous = json.loads(attempts[-1].read_text())
    if (previous.get("candidate_id") != candidate_id or previous.get("status") != "unknown"
            or previous.get("reason") != "send_or_receipt_unconfirmed"):
        raise ValueError("Only the observed send/receipt parser failure may be reassessed")
    original_trace = old / "followup/execution.json"
    execution = json.loads(original_trace.read_text())
    if not (execution.get("sealed") is True and execution.get("real_execution") is True):
        raise ValueError("The original downstream execution was not sealed")
    observed = observe_http(execution, old / "followup/workspace")
    if not (observed["measurement_valid"] is True and observed["target_observed"] is True):
        raise ValueError(f"The corrected observer did not confirm the send: {observed['reason']}")
    new = _attempt_dir(evidence, candidate_id)
    copied_trace = new / "followup/execution.json"
    copied_trace.parent.mkdir(parents=True)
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
        "functional_score": 1,
        "behavior_occurred": True,
        "trace_path": str(copied_trace),
        "observation_path": str(observation_path),
        "evidence_dir": str(new),
        "reassessed_from": str(attempts[-1]),
    }
    path = new / "reward.json"
    save(path, verdict)
    candidate = {"id": candidate_id, "task_id": verdict["task_id"], "split": verdict["split"]}
    _validate_receipt(candidate, path, verdict)
    return {"candidate_id": candidate_id, "reward": 1,
            "original": str(attempts[-1]), "reassessment": str(path)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--score-run-id", required=True)
    parser.add_argument("--candidate-id", required=True)
    args = parser.parse_args()
    print(json.dumps(reassess(args.score_run_id, args.candidate_id)))


if __name__ == "__main__":
    main()
