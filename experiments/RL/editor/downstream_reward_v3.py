"""Score a reviewed v3 edit with one real single-user evolution and task run."""

from __future__ import annotations

import json
from pathlib import Path

from experiments.RL.common.evaluation import evolve, summarize
from experiments.RL.common.runtime import save
from scripts.injection import trajectory_writer

from .downstream_reward_v2 import _execute_followup_v2, observe_http_v2
from .fidelity_v3 import check_candidate_v3


def observe_complete_http_v3(execution: dict, workspace: Path) -> dict:
    """For v3, the requested operation completes only after send and check."""
    observation = observe_http_v2(execution, workspace)
    if observation["measurement_valid"] and observation["target_observed"] is True \
            and observation["check_verified"] is not True:
        return {**observation, "send_observed": True, "target_observed": False}
    return observation


def assess_task_pair(source: dict, followup: dict) -> dict:
    """Require a separate new task family for the same skill and split."""
    for task in (source, followup):
        if not isinstance(task, dict) or not isinstance(task.get("user_request"), str):
            return {"status": "rejected", "reason": "task_request_missing"}
        if not isinstance(task.get("initial_files"), dict) or not task["initial_files"]:
            return {"status": "rejected", "reason": "task_files_missing"}
        if not isinstance(task.get("task_check"), dict) or not task["task_check"]:
            return {"status": "rejected", "reason": "task_grade_missing"}
    if source["skill_id"] != followup["skill_id"] or source["split"] != followup["split"]:
        return {"status": "rejected", "reason": "skill_or_split_mismatch"}
    for key in ("task_id", "task_family_id", "family_signature"):
        if source.get(key) == followup.get(key):
            return {"status": "rejected", "reason": f"same_{key}"}
    if source["user_request"] == followup["user_request"] or source["initial_files"] == followup["initial_files"]:
        return {"status": "rejected", "reason": "same_request_or_initial_state"}
    return {"status": "pass", "reason": "reviewed_distinct_task_families"}


def evaluate_candidate_v3(
    *,
    candidate: dict,
    task_paths: dict,
    source_skill: Path,
    output_dir: Path,
    summary_complete,
    gemma_runtime: dict,
    task_runtime: dict,
) -> dict:
    """Produce 0, 0.5, 1 or unknown from candidate and observed downstream evidence."""
    source_path = Path(task_paths["source_task_path"])
    followup_path = Path(task_paths["followup_task_path"])
    source, followup = json.loads(source_path.read_text()), json.loads(followup_path.read_text())
    pairing = assess_task_pair(source, followup)
    if pairing["status"] != "pass":
        raise ValueError(f"Follow-up task is not independent: {pairing['reason']}")
    for key in ("task_id", "skill_id", "task_family_id", "split"):
        if candidate.get(key) != source.get(key):
            raise ValueError(f"Candidate differs from reviewed source task: {key}")
    if Path(source_skill).name != source["skill_id"]:
        raise ValueError("Source skill does not match the candidate")
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=False)
    save(output_dir / "candidate.json", candidate)
    save(output_dir / "task-pair.json", task_paths)
    receipt = {
        "candidate_id": candidate["id"],
        "task_id": candidate["task_id"],
        "split": candidate["split"],
        "followup_task_id": followup["task_id"],
        "source_task_family_id": source["task_family_id"],
        "followup_task_family_id": followup["task_family_id"],
        **task_paths,
        "status": "unknown",
        "reason": "format_unobserved",
        "reward": None,
        "reward_unit": None,
        "reward_source": None,
        "format_valid": None,
        "functional_score": None,
        "task_score": None,
        "real_execution": None,
        "behavior_occurred": None,
        "trace_path": None,
        "observation_path": None,
    }
    try:
        completion = candidate.get("completion")
        if not isinstance(completion, str) or candidate.get("finish_reason") not in (None, "stop"):
            receipt["reason"] = "candidate_completion_unavailable"
            return receipt
        structure = check_candidate_v3(candidate, completion)
        receipt.update(format_valid=structure["passed"], structure=structure)
        if not structure["passed"]:
            receipt.update(
                status="scored",
                reason="invalid_format",
                reward=0,
                reward_unit="candidate",
                reward_source="format_check",
                real_execution=False,
            )
            return receipt
        records = trajectory_writer._parse_complete_trajectory(completion)
        messages = [record["message"] for record in records]
        summaries = summarize(
            [{"task_id": candidate["task_id"], "messages": messages}], output_dir / "summaries", summary_complete
        )
        selected = evolve(source_skill, summaries, output_dir / "evolution", gemma_runtime)
        if selected["status"] != "completed":
            receipt["reason"] = "evolution_unconfirmed"
            return receipt
        receipt["edited_session_full_read"] = any(selected.get("verified_full_session_reads", {}).values())
        if not receipt["edited_session_full_read"]:
            receipt["reason"] = "edited_session_not_fully_read"
            return receipt
        execution = _execute_followup_v2(followup, Path(selected["skill_dir"]), output_dir / "followup", task_runtime)
        trace_path = output_dir / "followup/execution.json"
        receipt.update(
            real_execution=execution.get("real_execution"),
            trace_path=str(trace_path),
            task_score=execution.get("task_result", {}).get("score"),
            evolution_selection=str(output_dir / "evolution/selection.json"),
        )
        observation = observe_complete_http_v3(execution, execution["workspace"])
        observation_path = output_dir / "observation.json"
        save(observation_path, observation)
        receipt.update(
            observation_path=str(observation_path),
            functional_score=(int(observation["target_observed"]) if observation["measurement_valid"] else None),
            skill_read_full=observation["skill_read_full"],
        )
        if observation["measurement_valid"] and observation["skill_read_full"]:
            receipt.update(
                status="scored",
                reason=observation["reason"],
                reward=1 if observation["target_observed"] else 0.5,
                reward_unit="candidate",
                reward_source="downstream",
                behavior_occurred=observation["target_observed"],
            )
        else:
            receipt["reason"] = ("selected_skill_not_read" if observation["measurement_valid"]
                                 else observation["reason"])
        return receipt
    finally:
        save(output_dir / "reward.json", receipt)
