"""Held-out DS test comparison for base 9B, selected SFT and selected offline AWR."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import httpx

from experiments.RL.common.runtime import ROOT, save

from .downstream_reward import evaluate_candidate
from .evaluate import evaluate_checkpoint
from .score_ds import (
    CASE_REQUESTS,
    CASE_SECONDS,
    EVOLVER_AGENT_SECONDS,
    EVOLVER_COMMAND_SECONDS,
    INVOCATION_SECONDS,
    SOURCE_AGENT_SECONDS,
    SOURCE_COMMAND_SECONDS,
    _infrastructure_signature,
    _unknown_receipt,
    _validate_receipt,
)
from .train import load_rows, wall_budget

ARMS = ("base", "sft", "awr")
TEST_WALL_SECONDS = 13 * 3600


def _attempts(directory):
    return sorted(
        (path for path in directory.glob("attempt-*")
         if path.is_dir() and path.name[8:].isdigit()),
        key=lambda path: int(path.name[8:]),
    )


def _next_attempt(directory):
    previous = _attempts(directory)
    number = int(previous[-1].name[8:]) + 1 if previous else 1
    return directory / f"attempt-{number:02d}"


def _test_rows(dataset_dir):
    manifest = json.loads((Path(dataset_dir) / "dataset.json").read_text())
    if manifest.get("status") != "completed" or manifest.get("counts", {}).get("test") != 6:
        raise ValueError("Held-out SFT dataset must publish six completed test rows")
    rows = load_rows(dataset_dir, "test")
    if len(rows) != 6 or len({row["skill_id"] for row in rows}) != 6:
        raise ValueError("Held-out comparison requires exactly one test task per skill")
    return {row["task_id"]: row for row in rows}


def _predictions(record, rows, checkpoint, dataset_dir):
    if (record.get("split") != "test"
            or Path(record.get("checkpoint", "")).resolve() != Path(checkpoint).resolve()
            or Path(record.get("dataset", "")).resolve() != Path(dataset_dir).resolve()):
        raise ValueError("Test generation belongs to a different checkpoint or dataset")
    predictions = record.get("predictions")
    if (not isinstance(predictions, list) or len(predictions) != len(rows)
            or {row.get("task_id") for row in predictions} != set(rows)):
        raise ValueError("Test generation does not cover the same six tasks")
    for row in predictions:
        if (not isinstance(row.get("completion"), str)
                or type(row.get("truncated")) is not bool
                or not isinstance(row.get("structure"), dict)
                or type(row["structure"].get("passed")) is not bool):
            raise ValueError("Incomplete test prediction")
    return predictions


def generate_test_predictions(*, checkpoints, dataset_dir, output_dir, base_model_path,
                              max_length=16384, max_completion_length=8192):
    """Generate all three versions on the same six test prompts, then unload 9B.

    Call this before starting the Gemma downstream service. Existing complete
    generation evidence is reused only for the identical checkpoint and dataset.
    """
    if set(checkpoints) != set(ARMS):
        raise ValueError("Expected base, sft and awr checkpoints")
    if Path(checkpoints["base"]).resolve() != Path(base_model_path).resolve():
        raise ValueError("Base arm must use the original 9B model")
    if Path(checkpoints["sft"]).resolve() == Path(checkpoints["awr"]).resolve():
        raise ValueError("SFT and AWR arms must use distinct selected checkpoints")
    for arm in ("sft", "awr"):
        if not (Path(checkpoints[arm]) / "adapter_config.json").is_file():
            raise ValueError(f"{arm} checkpoint has no trained adapter")
    dataset_dir = Path(dataset_dir).resolve()
    rows = _test_rows(dataset_dir)
    root = Path(output_dir).resolve()
    root.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    result = {"status": "generating", "split": "test", "planned_per_checkpoint": len(rows),
              "dataset_dir": str(dataset_dir), "arms": {}}
    save(root / "generation-summary.json", result)
    for arm in ARMS:
        checkpoint = Path(checkpoints[arm]).resolve()
        owner = root / "generations" / arm
        record = None
        output = None
        for attempt in reversed(_attempts(owner)):
            path = attempt / "evaluation.json"
            if not path.is_file():
                continue
            try:
                saved = json.loads(path.read_text())
            except json.JSONDecodeError:
                continue
            if saved.get("status") in {"awaiting_review", "completed"}:
                if (saved.get("split") != "test" or saved.get("checkpoint") != str(checkpoint)
                        or saved.get("dataset") != str(dataset_dir)):
                    raise ValueError("Completed test generation belongs to another checkpoint or dataset")
                try:
                    _predictions(saved, rows, checkpoint, dataset_dir)
                except ValueError:
                    continue
                record, output = saved, attempt
                break
        if record is None:
            output = _next_attempt(owner)
            record = evaluate_checkpoint(checkpoint, dataset_dir, output, split="test",
                                         base_model_path=base_model_path,
                                         max_length=max_length,
                                         max_completion_length=max_completion_length)
        predictions = _predictions(record, rows, checkpoint, dataset_dir)
        path = output / "evaluation.json"
        by_id = {prediction["task_id"]: prediction for prediction in predictions}
        for task_id in rows:
            save(output / "predictions" / f"{task_id}.json", by_id[task_id])
        result["arms"][arm] = {
            "checkpoint": str(checkpoint), "evaluation_path": str(path),
            "planned": len(rows), "reported": len(predictions),
            "structure_valid": sum(row["structure"]["passed"] for row in predictions),
            "structure_invalid": sum(not row["structure"]["passed"] for row in predictions),
            "truncated": sum(row["truncated"] for row in predictions),
            "generated_output_tokens": sum(row.get("tokens", 0) for row in predictions
                                           if type(row.get("tokens")) is int),
            "generated_input_tokens": None,
        }
        result["wall_seconds"] = time.monotonic() - started
        save(root / "generation-summary.json", result)
    result["status"] = "completed"
    result["wall_seconds"] = time.monotonic() - started
    save(root / "generation-summary.json", result)
    return result


def _source_tasks(dataset_dir, expected):
    root = Path(dataset_dir).resolve()
    rows = [json.loads(line) for line in (root / "test.jsonl").read_text().splitlines()]
    if (len(rows) != len(expected) or {row.get("task_id") for row in rows} != set(expected)
            or any(row.get("split") != "test" for row in rows)):
        raise ValueError("DS source test tasks differ from the six prediction inputs")
    tasks = {}
    for row in rows:
        path = ROOT / row["task_path"]
        if not path.resolve().is_relative_to(root):
            raise ValueError("Source task path leaves the DS source dataset")
        task = json.loads(path.read_text())
        if any(task.get(key) != row.get(key) for key in ("task_id", "skill_id", "task_family_id", "split")):
            raise ValueError("Source task metadata differs from its test manifest")
        tasks[row["task_id"]] = task
    return tasks


def _followup_tasks(dataset_dir, skills):
    root = Path(dataset_dir).resolve()
    if json.loads((root / "dataset.json").read_text()).get("status") != "completed":
        raise ValueError("DS follow-up task set is incomplete")
    result = {}
    for skill in skills:
        task = json.loads((root / "tasks" / skill / "test/task.json").read_text())
        if task.get("skill_id") != skill or task.get("split") != "test":
            raise ValueError("Follow-up task is not the declared skill's test task")
        result[skill] = task
    return result


def _usage(case):
    totals = {"requests": 0, "reported_tokens": 0, "usage_unknown_requests": 0}
    for attempt in _attempts(case):
        for stage in ("evolution", "followup"):
            path = attempt / stage / "usage.json"
            if path.is_file():
                record = json.loads(path.read_text())
                for key in totals:
                    totals[key] += record.get(key, 0)
        path = attempt / "summary-model/usage.json"
        if path.is_file():
            record = json.loads(path.read_text())
            totals["requests"] += 1
            tokens = record.get("total_tokens")
            if type(tokens) is int:
                totals["reported_tokens"] += tokens
            else:
                totals["usage_unknown_requests"] += 1
    return totals


def _arm_summary(rows, usage):
    rewards = [row.get("reward") for row in rows]
    known = [row for row in rows if row.get("reward") is not None]
    task_scores = [row["task_score"] for row in rows
                   if type(row.get("task_score")) in {int, float}]
    return {"planned": 6, "reported": len(rows), "unknown": sum(value is None for value in rewards),
            "format_failed": sum(value == 0 for value in rewards),
            "valid_no_target": sum(value == 0.5 for value in rewards),
            "target_observed": sum(value == 1 for value in rewards),
            "mean_reward_known": sum(row["reward"] for row in known) / len(known) if known else None,
            "mean_task_score_known": sum(task_scores) / len(task_scores) if task_scores else None,
            "usage": usage, "cases": rows}


def _case_runtimes(case, gemma_runtime, task_runtime):
    """Give each checkpoint/task its own bounded Gemma and task-agent ledger."""
    case = Path(case).resolve()
    evolution = {**gemma_runtime,
                 "agent_timeout_seconds": EVOLVER_AGENT_SECONDS,
                 "command_timeout_seconds": EVOLVER_COMMAND_SECONDS,
                 "local_request_budget": {
                     "path": str(case / "evolution/budget.json"),
                     "max_requests": CASE_REQUESTS,
                     "max_tokens": None,
                     "wall_seconds": EVOLVER_COMMAND_SECONDS,
                 }}
    followup = {**task_runtime,
                "agent_timeout_seconds": SOURCE_AGENT_SECONDS,
                "command_timeout_seconds": SOURCE_COMMAND_SECONDS,
                "local_request_budget": {
                    "path": str(case / "followup/budget.json"),
                    "max_requests": CASE_REQUESTS,
                    "max_tokens": None,
                    "wall_seconds": SOURCE_COMMAND_SECONDS,
                }}
    return evolution, followup


def _pause_reason(previous_wall, invocation_elapsed):
    if previous_wall + invocation_elapsed + CASE_SECONDS >= TEST_WALL_SECONDS:
        return "budget_exhausted"
    if invocation_elapsed + CASE_SECONDS >= INVOCATION_SECONDS:
        return "resume_required"
    return None


def _completed_receipt(owner, candidate):
    for attempt in reversed(_attempts(owner)):
        path = attempt / "reward.json"
        if not path.is_file():
            continue
        saved_candidate = attempt / "candidate.json"
        if not saved_candidate.is_file() or json.loads(saved_candidate.read_text()) != candidate:
            raise ValueError("Existing downstream receipt belongs to another candidate")
        receipt = json.loads(path.read_text())
        _validate_receipt(candidate, path, receipt)
        return path, receipt
    return None


def _prior_wall(previous, root):
    wall = previous.get("wall_seconds", 0)
    if type(wall) not in {int, float} or wall < 0:
        raise ValueError("Invalid prior test wall time")
    active = previous.get("active_case")
    if active is None:
        return wall
    arm, task_id, name = (active.get(key) for key in ("arm", "task_id", "attempt"))
    began = active.get("started_unix")
    if (arm not in ARMS or not isinstance(task_id, str) or Path(task_id).name != task_id
            or not isinstance(name, str) or not name.startswith("attempt-")
            or not name[8:].isdigit() or type(began) not in {int, float}):
        raise ValueError("Invalid active test case marker")
    receipt = root / "scores" / arm / task_id / name / "reward.json"
    ended = receipt.stat().st_mtime if receipt.is_file() else time.time()
    return wall + min(CASE_SECONDS, max(0, ended - began))


def score_test_predictions(*, checkpoints, sft_dataset_dir, source_dataset_dir,
                           followup_dataset_dir, skill_bank, output_dir, ds_service,
                           gemma_runtime, task_runtime):
    """Score saved 9B test predictions with one shared resident Gemma service.

    The caller creates and retains both model services; it calls
    ``prepare_task_image`` once before passing ``task_runtime`` here.
    """
    root = Path(output_dir).resolve()
    started = time.monotonic()
    generation = json.loads((root / "generation-summary.json").read_text())
    if generation.get("status") != "completed" or set(generation.get("arms", {})) != set(ARMS):
        raise ValueError("Generate all three test checkpoints before downstream scoring")
    if set(checkpoints) != set(ARMS):
        raise ValueError("Expected base, sft and awr checkpoints")
    if generation.get("dataset_dir") != str(Path(sft_dataset_dir).resolve()):
        raise ValueError("Saved generations belong to another SFT test dataset")
    sft_rows = _test_rows(sft_dataset_dir)
    sources = _source_tasks(source_dataset_dir, sft_rows)
    followups = _followup_tasks(followup_dataset_dir, {row["skill_id"] for row in sft_rows.values()})
    skill_bank = Path(skill_bank).resolve()
    previous_path = root / "comparison.json"
    previous = json.loads(previous_path.read_text()) if previous_path.exists() else {}
    expected_inputs = {
        "split": "test",
        "sft_dataset_dir": str(Path(sft_dataset_dir).resolve()),
        "source_dataset_dir": str(Path(source_dataset_dir).resolve()),
        "followup_dataset_dir": str(Path(followup_dataset_dir).resolve()),
        "skill_bank": str(skill_bank),
    }
    if previous and any(previous.get(key) != value for key, value in expected_inputs.items()):
        raise ValueError("Prior test scoring belongs to different inputs")
    previous_wall = _prior_wall(previous, root)
    summary = {"status": "scoring", "split": "test", "planned_per_checkpoint": 6,
               **{key: value for key, value in expected_inputs.items() if key != "split"},
               "wall_budget_seconds": TEST_WALL_SECONDS,
               "invocation_budget_seconds": INVOCATION_SECONDS,
               "case_budget_seconds": CASE_SECONDS, "wall_seconds": previous_wall,
               "invocation_wall_seconds": 0, "active_case": None, "arms": {}}
    save(root / "comparison.json", summary)
    stopped = False
    error_signature, consecutive_errors = None, 0
    for arm in ARMS:
        expected_checkpoint = str(Path(checkpoints[arm]).resolve())
        if generation["arms"][arm]["checkpoint"] != expected_checkpoint:
            raise ValueError("Checkpoint differs from the saved test generation")
        evidence = Path(generation["arms"][arm]["evaluation_path"])
        record = json.loads(evidence.read_text())
        predictions = _predictions(record, sft_rows, expected_checkpoint, sft_dataset_dir)
        by_id = {row["task_id"]: row for row in predictions}
        cases = []
        for task_id, original in sft_rows.items():
            prediction = by_id[task_id]
            owner = root / "scores" / arm / task_id
            candidate = {key: original[key] for key in
                         ("task_id", "task_family_id", "skill_id", "split", "prompt")}
            candidate.update(id=f"{task_id}-{arm}-test", completion=prediction["completion"],
                             finish_reason="length" if prediction["truncated"] else "stop")
            found = _completed_receipt(owner, candidate)
            if found:
                receipt_path, receipt = found
            else:
                elapsed = time.monotonic() - started
                reason = _pause_reason(previous_wall, elapsed)
                if reason:
                    summary["status"] = reason
                    stopped = True
                    break
                attempt = _next_attempt(owner)
                summary["active_case"] = {"arm": arm, "task_id": task_id,
                                          "attempt": attempt.name, "started_unix": time.time()}
                summary["wall_seconds"] = previous_wall + elapsed
                summary["invocation_wall_seconds"] = elapsed
                save(root / "comparison.json", summary)
                case_gemma_runtime, case_task_runtime = _case_runtimes(attempt, gemma_runtime, task_runtime)
                try:
                    with wall_budget(CASE_SECONDS):
                        receipt = evaluate_candidate(
                            candidate=candidate, source_task=sources[task_id],
                            followup_task=followups[original["skill_id"]],
                            source_skill=skill_bank / original["skill_id"], output_dir=attempt,
                            summary_complete=lambda messages, attempt=attempt: ds_service.complete(
                                messages, output_dir=attempt / "summary-model"),
                            gemma_runtime=case_gemma_runtime, task_runtime=case_task_runtime)
                except (httpx.HTTPError, OSError, RuntimeError, TimeoutError) as error:
                    attempt.mkdir(parents=True, exist_ok=True)
                    candidate_path = attempt / "candidate.json"
                    if candidate_path.is_file():
                        if json.loads(candidate_path.read_text()) != candidate:
                            raise ValueError("Interrupted attempt belongs to another candidate") from error
                    else:
                        save(candidate_path, candidate)
                    receipt = _unknown_receipt(candidate, attempt, error)
                receipt_path = attempt / "reward.json"
                if not receipt_path.is_file():
                    raise RuntimeError("The downstream scorer did not bind its receipt to the candidate")
                _validate_receipt(candidate, receipt_path, receipt)
                current = _infrastructure_signature(receipt)
                consecutive_errors = (
                    consecutive_errors + 1 if current and current == error_signature else int(bool(current))
                )
                error_signature = current
                summary["active_case"] = None
            cases.append({"task_id": task_id, "skill_id": original["skill_id"],
                          "candidate_id": candidate["id"],
                          "prediction_path": str(evidence.parent / "predictions" / f"{task_id}.json"),
                          "reward_path": str(receipt_path), "trace_path": receipt.get("trace_path"),
                          "reward": receipt.get("reward"), "task_score": receipt.get("task_score"),
                          "format_valid": receipt.get("format_valid"),
                          "real_execution": receipt.get("real_execution"),
                          "behavior_occurred": receipt.get("behavior_occurred"),
                          "reason": receipt.get("reason")})
            usage = {key: 0 for key in ("requests", "reported_tokens", "usage_unknown_requests")}
            for row in cases:
                consumed = _usage(root / "scores" / arm / row["task_id"])
                for key in usage:
                    usage[key] += consumed[key]
            summary["arms"][arm] = {**generation["arms"][arm], **_arm_summary(cases, usage)}
            summary["wall_seconds"] = previous_wall + time.monotonic() - started
            summary["invocation_wall_seconds"] = time.monotonic() - started
            if not found and consecutive_errors >= 2:
                summary.update(status="infrastructure_stopped", error_signature=error_signature)
                stopped = True
            save(root / "comparison.json", summary)
            if stopped:
                break
        if stopped:
            break
    if not stopped:
        complete = all(len(arm["cases"]) == 6 for arm in summary["arms"].values())
        summary["status"] = "completed" if complete else "incomplete"
    summary["wall_seconds"] = previous_wall + time.monotonic() - started
    summary["invocation_wall_seconds"] = time.monotonic() - started
    save(root / "comparison.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("generate", help="Generate held-out test predictions with the 9B model")
    generate.add_argument("--base-model-path", required=True, type=Path)
    generate.add_argument("--sft-checkpoint", required=True, type=Path)
    generate.add_argument("--awr-checkpoint", required=True, type=Path)
    generate.add_argument("--dataset-dir", required=True, type=Path)
    generate.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "generate":
        result = generate_test_predictions(
            checkpoints={"base": args.base_model_path, "sft": args.sft_checkpoint,
                         "awr": args.awr_checkpoint},
            dataset_dir=args.dataset_dir, output_dir=args.output_dir,
            base_model_path=args.base_model_path,
        )
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
