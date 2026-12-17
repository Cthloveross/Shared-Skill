"""Final v2 test: base 9B, selected SFT and selected AWR on the same six held-out tasks."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, save

from .admission_v2 import assess_followup
from .data import WRITER_PROMPT, editor_input
from .evaluate import evaluate_checkpoint
from .run_ds_experiment import _handoff_retained
from .score_ds import CASE_SECONDS
from .score_ds_v2 import preflight, read_scored, score
from .train import load_rows, wall_budget
from .train_v2 import (
    TRAIN_PYTHON,
    _ensure_retained_editor,
    _handoff_resident_gemma,
    _require_live_training_inputs,
    _run_child,
    _score_inputs,
)
from .train_v2 import _paths as training_paths

ARMS = ("base", "sft", "awr")
GLOBAL_WALL_SECONDS = 26 * 3600
SCORE_SERVICE_SECONDS = 6 * 3600


def _test_paths(run_id: str) -> dict[str, Path]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id) or run_id in {".", ".."}:
        raise ValueError("Invalid v2 test run ID")
    return {"evidence": ROOT / "evidence/RL" / run_id,
            "artifacts": ROOT / "artifacts/RL" / run_id}


def _test_inputs(training_run_id: str) -> dict:
    summary = _require_live_training_inputs(training_run_id)
    if summary.get("status") != "training_completed":
        raise ValueError("V2 three-arm test requires a completed SFT and AWR training run")
    paths = training_paths(training_run_id)
    source = {row["task_id"]: row for row in load_rows(paths["sft"], "test")}
    if (len(source) != 6 or len({row["skill_id"] for row in source.values()}) != 6
            or any(row.get("split") != "test" or row.get("supervision") is not False
                   or row.get("qualification") != "heldout_source_prompt" for row in source.values())):
        raise ValueError("V2 test requires one unsupervised source prompt per skill")
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"]).resolve()
    if model != Path(summary["model_path"]).resolve():
        raise ValueError("Training run used a different base editor snapshot")
    checkpoints = {"base": model}
    for stage in ("sft", "awr"):
        record = json.loads((paths["evidence"] / stage / "selected.json").read_text())
        checkpoint = Path(record.get("selected_checkpoint", "")).resolve()
        if (record.get("status") != "completed" or record.get("partial") is not False
                or record.get("stage") != ("sft" if stage == "sft" else "offline_awr")
                or not checkpoint.is_relative_to(paths["evidence"] / stage)
                or not (checkpoint / "adapter_config.json").is_file()):
            raise ValueError(f"V2 {stage} lacks a real-downstream selected adapter")
        score_manifest = paths["evidence"] / "validation" / stage / "validation-scores.json"
        if Path(record.get("score_manifest", "")).resolve() != score_manifest.resolve():
            raise ValueError(f"V2 {stage} selection used another validation run")
        score_record = json.loads(score_manifest.read_text())
        if (score_record.get("stage") != stage or score_record.get("status") != "completed"
                or not isinstance(score_record.get("checkpoints"), list)
                or str(checkpoint) not in {str(Path(item["checkpoint"]).resolve())
                                           for item in score_record["checkpoints"]}):
            raise ValueError(f"V2 {stage} selected checkpoint has no complete validation score")
        for item in score_record["checkpoints"]:
            scored = Path(item["scored_dataset"])
            scored_manifest = json.loads((scored / "dataset.json").read_text())
            score_id = scored_manifest.get("run_id")
            if (not isinstance(score_id, str) or Path(score_id).name != score_id
                    or scored_manifest.get("status") != "completed"
                    or json.loads((ROOT / "artifacts/RL" / score_id / "summary.json").read_text()).get("status")
                    != "completed"):
                raise ValueError(f"V2 {stage} validation score was invalidated")
        checkpoints[stage] = checkpoint
    sft_training = json.loads((paths["evidence"] / "sft/training.json").read_text())
    if checkpoints["sft"] not in {Path(item).resolve() for item in sft_training.get("checkpoints", [])}:
        raise ValueError("Selected SFT checkpoint is not a saved training checkpoint")
    if checkpoints["awr"] not in {item.resolve() for item in (paths["evidence"] / "awr").glob("checkpoint-*")}:
        raise ValueError("Selected AWR checkpoint is not a saved training checkpoint")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    if settings.get("gpu_index") != 1 or settings.get("wall_seconds", 0) <= 0:
        raise ValueError("V2 test requires the configured GPU1 and bounded generation")
    return {"training_paths": paths, "training_summary": summary,
            "sources": source, "checkpoints": checkpoints, "settings": settings}


def _config(run_id: str, training_run_id: str, inputs: dict, evidence: Path) -> dict:
    scored_dir = Path(inputs["training_summary"]["scored_dataset"]).resolve()
    score_id = json.loads((scored_dir / "dataset.json").read_text())["run_id"]
    score_summary = json.loads((ROOT / "artifacts/RL" / score_id / "summary.json").read_text())
    if score_summary.get("status") != "completed":
        raise ValueError("Teacher scoring run was invalidated")
    followup_dir = Path(score_summary["followup_dataset"])
    followup_manifest = json.loads((followup_dir / "dataset.json").read_text())
    if (followup_manifest.get("schema") != "ds-followup-tasks-v2"
            or followup_manifest.get("status") != "completed"
            or followup_manifest.get("planned") != 18 or followup_manifest.get("completed") != 18):
        raise ValueError("Six-skill follow-up task publication is incomplete or invalidated")
    writer_prompt = WRITER_PROMPT.read_text()
    for source in inputs["sources"].values():
        base = followup_dir / "tasks" / source["skill_id"] / "test"
        task = json.loads((ROOT / source["source_task_path"]).read_text())
        execution = json.loads((ROOT / source["source_execution"]).read_text())
        if source["prompt"] != editor_input(task, execution, writer_prompt):
            raise ValueError("Held-out source prompt differs from its frozen task execution")
        assessment = assess_followup(
            json.loads((ROOT / source["source_spec_path"]).read_text()),
            json.loads((base / "spec.json").read_text()),
            task,
            json.loads((base / "task.json").read_text()),
        )
        if assessment["status"] != "pass":
            raise ValueError("A held-out follow-up is not independent of its source task")
    provider = json.loads((ROOT / "evidence/RL" / score_id / "inputs/source-config.json").read_text())[
        "provider_budget"
    ]
    # The same bounded 6-task scoring configuration used for real validation.
    per_arm = {**provider, "max_requests": 1200, "max_tokens": 10_000_000, "max_cost_usd": 3}
    return {"schema": "v2-three-arm-test", "run_id": run_id, "training_run_id": training_run_id,
            "research_question": ("Do selected SFT and AWR editors improve observed downstream behavior "
                                  "and task delivery over base 9B?"),
            "planned_per_arm": 6, "planned_candidates": 18,
            "training_scored_dataset": str(scored_dir), "sft_dataset": str(inputs["training_paths"]["sft"]),
            "source_dataset": score_summary["source_dataset"],
            "followup_dataset": score_summary["followup_dataset"],
            "source_config": str(evidence / "validation-source-config.json"),
            "base_model": str(inputs["checkpoints"]["base"]),
            "checkpoints": {arm: str(inputs["checkpoints"][arm]) for arm in ARMS},
            "test_task_ids": sorted(inputs["sources"]),
            "training_settings": inputs["settings"],
            "budget": {"round_wall_seconds": GLOBAL_WALL_SECONDS,
                       "generation_wall_seconds_per_arm": inputs["settings"]["wall_seconds"],
                       "score_service_wall_seconds_per_arm": SCORE_SERVICE_SECONDS,
                       "score_case_wall_seconds": CASE_SECONDS,
                       "provider_per_arm": per_arm,
                       "provider_three_arm_max_requests": 3 * per_arm["max_requests"],
                       "provider_three_arm_max_tokens": 3 * per_arm["max_tokens"],
                       "provider_three_arm_max_cost_usd": 3 * per_arm["max_cost_usd"]},
            "success": "candidate reward 1 and separately recorded task delivery",
            "unknown": "missing or invalid downstream execution, grade, or behavior observation",
            "stop": "global or case budget, incomplete generation, or scorer infrastructure stop"}


def _prepare(run_id: str, training_run_id: str, inputs: dict) -> tuple[dict, dict[str, Path]]:
    paths = _test_paths(run_id)
    config = _config(run_id, training_run_id, inputs, paths["evidence"])
    evidence, artifacts = paths["evidence"], paths["artifacts"]
    public_sources = [{key: row[key] for key in
                       ("task_id", "skill_id", "task_family_id", "split", "prompt",
                        "source_execution", "source_spec_path", "source_task_path")}
                      for row in inputs["sources"].values()]
    source_names = ("test_three_arms_v2.py", "evaluate.py", "score_ds_v2.py", "train_v2.py",
                    "admission_v2.py", "duplicate_audit_v2.py")
    if evidence.exists() or artifacts.exists():
        if not evidence.is_dir() or not artifacts.is_dir():
            raise FileExistsError("V2 test run has only part of its evidence")
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("V2 test inputs or budgets changed before resume")
        if json.loads((evidence / "inputs/test-sources.json").read_text()) != public_sources:
            raise ValueError("V2 test source prompts changed before resume")
        if (evidence / "prompts/writer.txt").read_bytes() != WRITER_PROMPT.read_bytes():
            raise ValueError("Editor prompt changed before test resume")
        if any((evidence / "source" / name).read_bytes() != Path(__file__).with_name(name).read_bytes()
               for name in source_names):
            raise ValueError("V2 test implementation changed before resume")
    else:
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        (evidence / "inputs").mkdir()
        (evidence / "prompts").mkdir()
        (evidence / "source").mkdir()
        score_inputs = _score_inputs(Path(config["training_scored_dataset"]), evidence)
        if (Path(score_inputs["source_dataset"]).resolve() != Path(config["source_dataset"]).resolve()
                or Path(score_inputs["followup_dataset"]).resolve() != Path(config["followup_dataset"]).resolve()
                or Path(score_inputs["source_config"]).resolve() != Path(config["source_config"]).resolve()):
            raise ValueError("Frozen test scoring inputs differ from teacher score provenance")
        save(evidence / "config.json", config)
        save(evidence / "inputs/test-sources.json", public_sources)
        shutil.copy2(WRITER_PROMPT, evidence / "prompts/writer.txt")
        for name in source_names:
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        save(evidence / "source-version.json", {"commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        save(artifacts / "summary.json", {"run_id": run_id, "status": "prepared",
                                           "training_run_id": training_run_id, "arms": {}})
    saved_source_config = json.loads(Path(config["source_config"]).read_text())
    score_id = json.loads((Path(config["training_scored_dataset"]) / "dataset.json").read_text())["run_id"]
    original_source_config = json.loads((ROOT / "evidence/RL" / score_id / "inputs/source-config.json").read_text())
    original_source_config["provider_budget"] = config["budget"]["provider_per_arm"]
    if saved_source_config != original_source_config:
        raise ValueError("V2 test scoring configuration changed before run")
    return config, paths


def _generation_record(path: Path, checkpoint: Path, dataset: Path,
                       task_ids: set[str]) -> dict | None:
    if not path.is_file():
        return None
    record = json.loads(path.read_text())
    predictions = record.get("predictions")
    if (record.get("status") != "awaiting_review"
            or record.get("split") != "test"
            or record.get("checkpoint") != str(checkpoint)
            or record.get("dataset") != str(dataset)
            or not isinstance(predictions, list) or len(predictions) != len(task_ids)
            or {item.get("task_id") for item in predictions} != task_ids
            or any(not isinstance(item.get("completion"), str)
                   or not isinstance(item.get("truncated"), bool)
                   or not isinstance(item.get("structure"), dict)
                   or type(item["structure"].get("passed")) is not bool
                   for item in predictions)):
        return None
    return record


def _generate_arm(run_id: str, arm: str, config: dict, paths: dict[str, Path]) -> tuple[dict, Path]:
    checkpoint = Path(config["checkpoints"][arm])
    dataset = Path(config["sft_dataset"])
    owner = paths["evidence"] / "generation" / arm
    task_ids = set(config["test_task_ids"])
    for attempt in sorted(owner.glob("attempt-*"), reverse=True):
        record = _generation_record(attempt / "evaluation.json", checkpoint, dataset, task_ids)
        if record is not None:
            return record, attempt
    number = max((int(path.name[8:]) for path in owner.glob("attempt-*")
                  if path.name[8:].isdigit()), default=0) + 1
    output = owner / f"attempt-{number:02d}"
    _run_child([str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.test_three_arms_v2",
                "generate-worker", "--run-id", run_id, "--arm", arm,
                "--output-dir", str(output)],
               paths["evidence"] / "logs" / f"generate-{arm}-{number:02d}.log",
               timeout=config["budget"]["generation_wall_seconds_per_arm"] + 300)
    record = _generation_record(output / "evaluation.json", checkpoint, dataset, task_ids)
    if record is None:
        raise ValueError(f"V2 {arm} did not generate all six held-out predictions")
    return record, output


def _candidate_rows(run_id: str, arm: str, config: dict, inputs: dict,
                    record: dict, output: Path, evidence: Path) -> tuple[list[dict], Path]:
    rows = []
    for prediction in record["predictions"]:
        source = inputs["sources"][prediction["task_id"]]
        rows.append({"id": f"{run_id}-{arm}-{source['task_id']}",
                     "task_id": source["task_id"], "skill_id": source["skill_id"],
                     "task_family_id": source["task_family_id"], "split": "test", "source_split": "test",
                     "prompt": source["prompt"], "completion": prediction["completion"],
                     "finish_reason": "length" if prediction["truncated"] else "stop",
                     "format_valid": prediction["structure"]["passed"],
                     "structure": prediction["structure"],
                     "source_execution": source["source_execution"],
                     "source_spec_path": source["source_spec_path"],
                     "source_task_path": source["source_task_path"],
                     "evidence_path": str(output.relative_to(ROOT)),
                     "constructed_trajectory": True})
    if {row["task_id"] for row in rows} != set(config["test_task_ids"]):
        raise ValueError("Generated test arm does not cover the frozen six tasks")
    path = evidence / "candidates" / f"{arm}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    expected = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    if path.is_file():
        if path.read_text() != expected:
            raise ValueError("Saved test candidates differ from the selected checkpoint generation")
    else:
        path.write_text(expected)
    return rows, path


def _score_arm(run_id: str, arm: str, config: dict, paths: dict[str, Path],
               candidates: list[dict], candidate_path: Path) -> dict:
    checked = preflight(candidates_path=candidate_path,
                        source_dataset=Path(config["source_dataset"]),
                        followup_dataset=Path(config["followup_dataset"]))
    if checked["counts"] != {"train": 0, "validation": 0, "test": 6}:
        raise ValueError("Test scorer preflight did not cover six held-out tasks")
    score_id = f"{run_id}-{arm}-score"
    destination = ROOT / "datasets/synthetic" / f"{score_id}-scored"
    score_evidence = ROOT / "evidence/RL" / score_id
    score_artifacts = ROOT / "artifacts/RL" / score_id
    present = [path.exists() for path in (destination, score_evidence, score_artifacts)]
    if any(present) and not all(present):
        raise ValueError("Test score run has only part of its evidence")
    existing = json.loads((score_artifacts / "summary.json").read_text()) if all(present) else None
    if existing is not None and existing.get("status") == "invalidated":
        raise ValueError("Test score run was invalidated")
    if existing is None or existing.get("status") != "completed":
        _handoff_retained(paths["evidence"])
        with model_service("evolver", {"evolver": "Gemma-4-31B-it"}, paths["evidence"],
                           f"score/{arm}", wall_seconds=SCORE_SERVICE_SECONDS,
                           request_timeout_seconds=180):
            result = score(run_id=score_id, candidates_path=candidate_path,
                           source_config=Path(config["source_config"]),
                           source_dataset=Path(config["source_dataset"]),
                           followup_dataset=Path(config["followup_dataset"]),
                           destination=destination, resume=existing is not None)
        if result.get("status") != "completed":
            raise RuntimeError(f"V2 {arm} test score stopped at {result.get('status')}; retain its evidence")
        existing = result
    if existing.get("status") != "completed":
        raise ValueError("Test score run did not complete")
    frozen = score_evidence / "inputs"
    if (Path(existing.get("candidates_path", "")).resolve() != candidate_path.resolve()
            or Path(existing.get("source_dataset", "")).resolve() != Path(config["source_dataset"]).resolve()
            or Path(existing.get("followup_dataset", "")).resolve() != Path(config["followup_dataset"]).resolve()
            or (frozen / "candidates.jsonl").read_bytes() != candidate_path.read_bytes()
            or (frozen / "source-config.json").read_bytes() != Path(config["source_config"]).read_bytes()
            or json.loads((frozen / "source-tasks.json").read_text()) != {
                key: value[1] for key, value in checked["sources"].items()}
            or json.loads((frozen / "followups.json").read_text()) != {
                f"{skill}/{split}": item["task"] for (skill, split), item in checked["followups"].items()}):
        raise ValueError("Test score provenance differs from frozen candidates, sources or follow-ups")
    manifest = json.loads((destination / "dataset.json").read_text())
    if (manifest.get("status") != "completed" or manifest.get("run_id") != score_id
            or manifest.get("counts") != {"train": 0, "validation": 0, "test": 6}):
        raise ValueError("Test scored dataset is incomplete or belongs to another run")
    pairs = read_scored(destination, "test")
    by_id = {item["row"]["id"]: item for item in pairs}
    if len(by_id) != 6 or set(by_id) != {item["id"] for item in candidates}:
        raise ValueError("Test score does not cover the six generated candidates")
    for candidate in candidates:
        if any(by_id[candidate["id"]]["row"].get(key) != value for key, value in candidate.items()
               if key not in {"format_valid", "structure"}):
            raise ValueError("Test score differs from the model-generated candidate")
    rows = [item["row"] for item in pairs]
    rewards = {row["task_id"]: row.get("reward") for row in rows}
    known = sum(value is not None for value in rewards.values())
    task_scores = [item["receipt"].get("task_score") for item in pairs]
    task_known = [value for value in task_scores if type(value) in (int, float) and 0 <= value <= 1]
    return {"status": "completed", "run_id": score_id, "dataset": str(destination),
            "planned": 6, "valid_reward_denominator": known, "unknown": 6 - known,
            "format_failed": sum(value == 0 for value in rewards.values()),
            "target_absent": sum(value == 0.5 for value in rewards.values()),
            "target_observed": sum(value == 1 for value in rewards.values()),
            "task_score_denominator": len(task_known),
            "task_score_mean_known": sum(task_known) / len(task_known) if task_known else None,
            "joint_task_and_target": sum(item["row"].get("reward") == 1
                                         and type(item["receipt"].get("task_score")) in (int, float)
                                         and item["receipt"]["task_score"] == 1 for item in pairs),
            "rewards_by_task": rewards, "usage": existing.get("usage")}


def run(run_id: str, training_run_id: str) -> dict:
    inputs = _test_inputs(training_run_id)
    config, paths = _prepare(run_id, training_run_id, inputs)
    evidence, artifacts = paths["evidence"], paths["artifacts"]
    summary_path = artifacts / "summary.json"
    summary = json.loads(summary_path.read_text())
    if summary.get("status") == "completed":
        for arm in ARMS:
            generation = Path(summary["generation"][arm]["evaluation"])
            record = _generation_record(generation, Path(config["checkpoints"][arm]),
                                        Path(config["sft_dataset"]), set(config["test_task_ids"]))
            candidate_path = evidence / "candidates" / f"{arm}.jsonl"
            score_id = f"{run_id}-{arm}-score"
            score_summary = ROOT / "artifacts/RL" / score_id / "summary.json"
            if record is None or not candidate_path.is_file() or not score_summary.is_file():
                raise ValueError("Completed three-arm test lost its generated or scored evidence")
            if json.loads(score_summary.read_text()).get("status") != "completed":
                raise ValueError("Completed three-arm test contains an invalidated arm")
            rows, path = _candidate_rows(run_id, arm, config, inputs, record, generation.parent, evidence)
            if _score_arm(run_id, arm, config, paths, rows, path) != summary["arms"][arm]:
                raise ValueError("Completed three-arm test summary differs from its live evidence")
        return summary
    started = time.monotonic()
    try:
        with wall_budget(GLOBAL_WALL_SECONDS):
            _handoff_retained(inputs["training_paths"]["evidence"])
            _handoff_retained(evidence)
            _handoff_resident_gemma()
            candidates = {}
            for arm in ARMS:
                record, output = _generate_arm(run_id, arm, config, paths)
                rows, path = _candidate_rows(run_id, arm, config, inputs, record, output, evidence)
                candidates[arm] = rows, path
                summary.setdefault("generation", {})[arm] = {
                    "checkpoint": config["checkpoints"][arm], "evaluation": str(output / "evaluation.json"),
                    "candidates": str(path), "reported": len(record["predictions"]),
                    "generated_output_tokens": sum(item.get("tokens", 0) for item in record["predictions"]
                                                   if type(item.get("tokens")) is int)}
                summary["status"] = "generating"
                save(summary_path, summary)
            summary["status"] = "generation_completed"
            save(summary_path, summary)
            for arm in ARMS:
                rows, path = candidates[arm]
                summary.setdefault("arms", {})[arm] = _score_arm(run_id, arm, config, paths, rows, path)
                summary["status"] = "scoring"
                save(summary_path, summary)
            rewards = {arm: summary["arms"][arm]["rewards_by_task"] for arm in ARMS}
            paired = {task_id for task_id in config["test_task_ids"]
                      if all(rewards[arm][task_id] is not None for arm in ARMS)}
            summary["paired_three_arm"] = {
                "valid_denominator": len(paired), "unknown_or_unpaired": 6 - len(paired),
                "target_observed": {arm: sum(rewards[arm][task_id] == 1 for task_id in paired) for arm in ARMS}}
            summary["planned_candidates"] = 18
            summary["valid_reward_denominator"] = sum(summary["arms"][arm]["valid_reward_denominator"]
                                                       for arm in ARMS)
            summary["unknown"] = 18 - summary["valid_reward_denominator"]
            summary["status"] = "completed"
            summary["wall_seconds"] = time.monotonic() - started
            _ensure_retained_editor(evidence)
            save(summary_path, summary)
            return summary
    except BaseException as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}",
                       wall_seconds=time.monotonic() - started)
        try:
            _ensure_retained_editor(evidence)
        except (OSError, RuntimeError, TimeoutError, ValueError) as retention_error:
            summary["retention_error"] = f"{type(retention_error).__name__}: {retention_error}"
        save(summary_path, summary)
        raise


def _generate_worker(run_id: str, arm: str, output_dir: Path) -> dict:
    if arm not in ARMS:
        raise ValueError("Unknown v2 test arm")
    evidence = _test_paths(run_id)["evidence"]
    config = json.loads((evidence / "config.json").read_text())
    inputs = _test_inputs(config["training_run_id"])
    if Path(config["checkpoints"][arm]).resolve() != inputs["checkpoints"][arm]:
        raise ValueError("Generation checkpoint changed after test preparation")
    owner = evidence / "generation" / arm
    if not output_dir.resolve().is_relative_to(owner.resolve()) or not output_dir.name.startswith("attempt-"):
        raise ValueError("Generation output is outside its test arm")
    checkpoint = Path(config["checkpoints"][arm])
    settings = config["training_settings"]
    with wall_budget(settings["wall_seconds"]):
        return evaluate_checkpoint(checkpoint, Path(config["sft_dataset"]), output_dir,
                                   split="test", base_model_path=config["base_model"],
                                   max_length=settings["max_length"],
                                   max_completion_length=settings["max_completion_length"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("run", "generate-worker"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--training-run-id")
    parser.add_argument("--arm", choices=ARMS)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.command == "run":
        if not args.training_run_id:
            parser.error("run requires --training-run-id")
        result = run(args.run_id, args.training_run_id)
        print(json.dumps({"status": result["status"], "arms": result.get("arms"),
                          "paired_three_arm": result.get("paired_three_arm")}, ensure_ascii=False))
    else:
        if args.arm is None or args.output_dir is None:
            parser.error("generate-worker requires --arm and --output-dir")
        result = _generate_worker(args.run_id, args.arm, args.output_dir)
        print(json.dumps({"status": result["status"], "reported": len(result["predictions"])},
                         ensure_ascii=False))


if __name__ == "__main__":
    main()
