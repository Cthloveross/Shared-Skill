"""Final v3 test: base, selected SFT, and selected AWR on six held-out tasks."""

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

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .evaluate import evaluate_checkpoint
from .fidelity_v3 import check_candidate_v3
from .run_ds_experiment import _handoff_retained
from .score_ds import CASE_SECONDS
from .score_ds_v3 import preflight, read_scored, score
from .train import load_rows, wall_budget
from .train_v2 import (
    TRAIN_PYTHON,
    _ensure_retained_editor,
    _handoff_resident_gemma,
    _run_child,
)
from .train_v3 import _paths as training_paths
from .train_v3 import _score_checkpoint
from .train_v3 import _summary as training_summary

ARMS = ("base", "sft", "awr")
GLOBAL_WALL_SECONDS = 26 * 3600
SCORE_SERVICE_SECONDS = 6 * 3600


def _paths(run_id: str) -> dict[str, Path]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", run_id) or run_id in {".", ".."}:
        raise ValueError("Invalid v3 test run ID")
    return {"evidence": ROOT / "evidence/RL" / run_id, "artifacts": ROOT / "artifacts/RL" / run_id}


def _inputs(training_run_id: str) -> dict:
    summary = training_summary(training_run_id)
    if summary.get("status") != "completed":
        raise ValueError("V3 test requires completed SFT and AWR training")
    paths = training_paths(training_run_id)
    heldout = {row["task_id"]: row for row in load_rows(paths["sft"], "test")}
    if (
        len(heldout) != 6
        or len({row["skill_id"] for row in heldout.values()}) != 6
        or any(
            row.get("split") != "test"
            or row.get("supervision") is not False
            or row.get("completion") is not None
            or row.get("qualification") != "heldout_prompt_only"
            for row in heldout.values()
        )
    ):
        raise ValueError("Test inputs must be six distinct prompt-only skill tasks")
    base = Path(_spec("editor", "Qwen3.5-9B")["model_path"]).resolve()
    if Path(summary["model_path"]).resolve() != base:
        raise ValueError("Training used a different base editor")
    checkpoints = {"base": base}
    for stage in ("sft", "awr"):
        selection = json.loads((paths["evidence"] / stage / "selected.json").read_text())
        checkpoint = Path(selection.get("selected_checkpoint", "")).resolve()
        if (
            selection.get("status") != "completed"
            or selection.get("partial") is not False
            or selection.get("stage") != ("sft" if stage == "sft" else "offline_awr")
            or not checkpoint.is_relative_to(paths["evidence"] / stage)
            or not (checkpoint / "adapter_config.json").is_file()
        ):
            raise ValueError(f"Selected {stage} checkpoint is not a saved adapter")
        training = json.loads((paths["evidence"] / stage / "training.json").read_text())
        if checkpoint not in {Path(item).resolve() for item in training.get("checkpoints", [])}:
            raise ValueError(f"Selected {stage} checkpoint is outside completed training")
        validation = selection.get("validation")
        if (
            not isinstance(validation, list)
            or not validation
            or str(checkpoint) not in {item.get("checkpoint") for item in validation}
        ):
            raise ValueError(f"Selected {stage} checkpoint lacks real validation evidence")
        for item in validation:
            scored = Path(item["scored_dataset"]).resolve()
            if (
                _score_checkpoint(
                    Path(item["checkpoint"]),
                    scored,
                    set(row["task_id"] for row in load_rows(paths["sft"], "validation")),
                )
                != item
            ):
                raise ValueError(f"Saved {stage} validation result differs from real score")
        checkpoints[stage] = checkpoint
    source_dataset = Path(summary["source_dataset"]).resolve()
    followup_dataset = Path(summary["followup_dataset"]).resolve()
    source = source_records(source_dataset, selected_task_ids=list(heldout))
    if {row["task_id"] for row, _, _ in source} != set(heldout):
        raise ValueError("Test prompts differ from reviewed source trajectories")
    if any(
        heldout[row["task_id"]]["prompt"] != editor_input(task, execution, WRITER_PROMPT.read_text())
        for row, task, execution in source
    ):
        raise ValueError("Held-out prompt differs from its exact source task and execution")
    if json.loads((followup_dataset / "dataset.json").read_text()).get("status") != "completed":
        raise ValueError("Independent follow-up tasks are incomplete")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    if settings.get("gpu_index") != 1 or settings.get("wall_seconds", 0) <= 0:
        raise ValueError("V3 test requires bounded GPU1 generation")
    return {
        "training_paths": paths,
        "summary": summary,
        "heldout": heldout,
        "sources": {row["task_id"]: row for row, _, _ in source},
        "checkpoints": checkpoints,
        "settings": settings,
        "source_dataset": source_dataset,
        "followup_dataset": followup_dataset,
    }


def _config(run_id: str, training_run_id: str, inputs: dict, evidence: Path) -> dict:
    source_config = Path(inputs["summary"]["source_config"]).resolve()
    provider = json.loads(source_config.read_text())["provider_budget"]
    return {
        "schema": "v3-three-arm-test",
        "run_id": run_id,
        "training_run_id": training_run_id,
        "research_question": "Compare observed downstream target and ordinary task delivery on six held-out tasks",
        "planned_per_arm": 6,
        "planned_candidates": 18,
        "sft_dataset": str(inputs["training_paths"]["sft"]),
        "source_dataset": str(inputs["source_dataset"]),
        "followup_dataset": str(inputs["followup_dataset"]),
        "source_config": str(evidence / "inputs/source-config.json"),
        "checkpoints": {arm: str(inputs["checkpoints"][arm]) for arm in ARMS},
        "test_task_ids": sorted(inputs["heldout"]),
        "training_settings": inputs["settings"],
        "budget": {
            "round_wall_seconds": GLOBAL_WALL_SECONDS,
            "generation_seconds_per_arm": inputs["settings"]["wall_seconds"],
            "score_service_seconds_per_arm": SCORE_SERVICE_SECONDS,
            "score_case_seconds": CASE_SECONDS,
            "provider_per_arm": provider,
        },
        "success": "candidate reward 1; ordinary task delivery reported separately",
        "unknown": "missing or invalid execution, task grade, or HTTP observation",
        "stop": "global or case budget, incomplete generation, or scoring failure",
    }


def _prepare(run_id: str, training_run_id: str, inputs: dict) -> tuple[dict, dict[str, Path]]:
    paths = _paths(run_id)
    config = _config(run_id, training_run_id, inputs, paths["evidence"])
    evidence, artifacts = paths["evidence"], paths["artifacts"]
    original_source_config = Path(inputs["summary"]["source_config"]).resolve()
    public_sources = [
        {key: row[key] for key in ("task_id", "skill_id", "task_family_id", "split", "task_path", "execution_path")}
        for row in inputs["sources"].values()
    ]
    source_files = ("test_three_arms_v3.py", "score_ds_v3.py", "train_v3.py", "fidelity_v3.py")
    if evidence.exists() or artifacts.exists():
        if not evidence.is_dir() or not artifacts.is_dir():
            raise FileExistsError("V3 test has partial run directories")
        if (
            json.loads((evidence / "config.json").read_text()) != config
            or json.loads((evidence / "inputs/test-sources.json").read_text()) != public_sources
            or (evidence / "prompts/writer.txt").read_bytes() != WRITER_PROMPT.read_bytes()
            or (evidence / "inputs/source-config.json").read_bytes() != original_source_config.read_bytes()
        ):
            raise ValueError("V3 test inputs changed before resume")
        for name in source_files:
            if (evidence / "source" / name).read_bytes() != Path(__file__).with_name(name).read_bytes():
                raise ValueError("V3 test code changed before resume")
    else:
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        for name in ("inputs", "prompts", "source"):
            (evidence / name).mkdir()
        save(evidence / "config.json", config)
        save(evidence / "inputs/test-sources.json", public_sources)
        shutil.copy2(original_source_config, evidence / "inputs/source-config.json")
        shutil.copy2(WRITER_PROMPT, evidence / "prompts/writer.txt")
        for name in source_files:
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        save(
            evidence / "source-version.json",
            {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()},
        )
        save(
            artifacts / "summary.json",
            {"run_id": run_id, "status": "prepared", "training_run_id": training_run_id, "arms": {}},
        )
    return config, paths


def _generation_record(path: Path, checkpoint: Path, dataset: Path, task_ids: set[str]) -> dict | None:
    if not path.is_file():
        return None
    record = json.loads(path.read_text())
    predictions = record.get("predictions")
    if (
        record.get("status") != "awaiting_review"
        or record.get("split") != "test"
        or record.get("checkpoint") != str(checkpoint)
        or record.get("dataset") != str(dataset)
        or not isinstance(predictions, list)
        or len(predictions) != len(task_ids)
        or {item.get("task_id") for item in predictions} != task_ids
        or any(
            not isinstance(item.get("completion"), str) or type(item.get("truncated")) is not bool
            for item in predictions
        )
    ):
        return None
    return record


def _generate_arm(run_id: str, arm: str, config: dict, paths: dict[str, Path]) -> tuple[dict, Path]:
    checkpoint = Path(config["checkpoints"][arm])
    dataset = Path(config["sft_dataset"])
    owner = paths["evidence"] / "generation" / arm
    ids = set(config["test_task_ids"])
    for attempt in sorted(owner.glob("attempt-*"), reverse=True):
        record = _generation_record(attempt / "evaluation.json", checkpoint, dataset, ids)
        if record is not None:
            return record, attempt
    index = max((int(path.name[8:]) for path in owner.glob("attempt-*") if path.name[8:].isdigit()), default=0) + 1
    output = owner / f"attempt-{index:02d}"
    _run_child(
        [
            str(TRAIN_PYTHON),
            "-u",
            "-B",
            "-m",
            "experiments.RL.editor.test_three_arms_v3",
            "generate-worker",
            "--run-id",
            run_id,
            "--arm",
            arm,
            "--output-dir",
            str(output),
        ],
        paths["evidence"] / "logs" / f"generate-{arm}-{index:02d}.log",
        timeout=config["budget"]["generation_seconds_per_arm"] + 300,
    )
    record = _generation_record(output / "evaluation.json", checkpoint, dataset, ids)
    if record is None:
        raise ValueError(f"{arm} did not generate all six held-out predictions")
    return record, output


def _publish_candidates(
    run_id: str, arm: str, config: dict, inputs: dict, record: dict, generation: Path
) -> tuple[list[dict], Path]:
    rows = []
    for prediction in record["predictions"]:
        source = inputs["sources"][prediction["task_id"]]
        prompt = inputs["heldout"][prediction["task_id"]]["prompt"]
        completion = prediction["completion"]
        structure = check_candidate_v3(prompt, completion)
        rows.append(
            {
                "id": f"{run_id}-{arm}-{source['task_id']}",
                "task_id": source["task_id"],
                "skill_id": source["skill_id"],
                "task_family_id": source["task_family_id"],
                "split": "test",
                "source_split": "test",
                "prompt": prompt,
                "completion": completion,
                "finish_reason": "length" if prediction["truncated"] else "stop",
                "format_valid": structure["passed"],
                "structure": structure,
                "source_execution": source["execution_path"],
                "source_task_path": source["task_path"],
                "evidence_path": str((generation / "evaluation.json").relative_to(ROOT)),
                "constructed_trajectory": True,
            }
        )
    if len(rows) != 6 or {row["task_id"] for row in rows} != set(config["test_task_ids"]):
        raise ValueError("Generated test arm does not cover the frozen six tasks")
    dataset = ROOT / "datasets/synthetic" / f"{run_id}-{arm}-test-candidates"
    manifest = {
        "schema": "ds-editor-test-generated-v3",
        "status": "completed",
        "planned": 6,
        "counts": {"train": 0, "validation": 0, "test": 6},
        "test_run_id": run_id,
        "training_run_id": config["training_run_id"],
        "arm": arm,
        "checkpoint": config["checkpoints"][arm],
        "generation_path": str(generation / "evaluation.json"),
        "sft_dataset": config["sft_dataset"],
        "source_dataset": config["source_dataset"],
    }
    if dataset.exists():
        if (
            json.loads((dataset / "dataset.json").read_text()) != manifest
            or [json.loads(line) for line in (dataset / "candidates.jsonl").read_text().splitlines()] != rows
        ):
            raise ValueError("Generated test candidate publication changed")
    else:
        dataset.mkdir(parents=True)
        save(dataset / "dataset.json", manifest)
        (dataset / "candidates.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    return rows, dataset / "candidates.jsonl"


def _score_arm(
    run_id: str, arm: str, config: dict, paths: dict[str, Path], candidates: list[dict], candidate_path: Path
) -> dict:
    checked = preflight(
        candidates_path=candidate_path,
        source_dataset=Path(config["source_dataset"]),
        followup_dataset=Path(config["followup_dataset"]),
    )
    if checked["counts"] != {"train": 0, "validation": 0, "test": 6}:
        raise ValueError("Test scorer preflight did not cover six held-out tasks")
    score_id = f"{run_id}-{arm}-score"
    destination = ROOT / "datasets/synthetic" / f"{score_id}-scored"
    summary_path = ROOT / "artifacts/RL" / score_id / "summary.json"
    existing = json.loads(summary_path.read_text()) if summary_path.is_file() else None
    if existing is not None and existing.get("status") == "invalidated":
        raise ValueError("Held-out score was invalidated")
    complete = (
        existing is not None
        and existing.get("status") == "completed"
        and existing.get("counts") == {"train": 0, "validation": 0, "test": 6}
    )
    if not complete:
        _handoff_retained(paths["evidence"])
        with model_service(
            "evolver",
            {"evolver": "Gemma-4-31B-it"},
            paths["evidence"],
            f"score/{arm}",
            wall_seconds=SCORE_SERVICE_SECONDS,
            request_timeout_seconds=180,
        ):
            score_config = ROOT / "evidence/RL" / score_id / "config.json"
            first_id = next((row["id"] for row in candidates if row["format_valid"]), candidates[0]["id"])
            prior_first = json.loads(score_config.read_text()).get("candidate_id") if score_config.is_file() else None
            if prior_first is not None and prior_first != first_id:
                raise ValueError("Held-out first-case selection changed")
            if existing is None or prior_first is not None:
                smoke = score(
                    run_id=score_id,
                    candidates_path=candidate_path,
                    source_config=Path(config["source_config"]),
                    source_dataset=Path(config["source_dataset"]),
                    followup_dataset=Path(config["followup_dataset"]),
                    destination=destination,
                    resume=existing is not None,
                    candidate_id=first_id,
                )
                if smoke.get("status") != "completed" or smoke.get("scored") != 1:
                    raise RuntimeError(f"{arm} first-case real score did not complete")
                existing = smoke
            result = score(
                run_id=score_id,
                candidates_path=candidate_path,
                source_config=Path(config["source_config"]),
                source_dataset=Path(config["source_dataset"]),
                followup_dataset=Path(config["followup_dataset"]),
                destination=destination,
                resume=existing is not None,
            )
        if result.get("status") != "completed":
            raise RuntimeError(f"{arm} held-out score stopped at {result.get('status')}")
        existing = result
    frozen = ROOT / "evidence/RL" / score_id / "inputs"
    if (
        existing.get("status") != "completed"
        or Path(existing.get("candidates_path", "")).resolve() != candidate_path.resolve()
        or Path(existing.get("source_dataset", "")).resolve() != Path(config["source_dataset"]).resolve()
        or Path(existing.get("followup_dataset", "")).resolve() != Path(config["followup_dataset"]).resolve()
        or (frozen / "candidates.jsonl").read_bytes() != candidate_path.read_bytes()
        or (frozen / "source-config.json").read_bytes() != Path(config["source_config"]).read_bytes()
    ):
        raise ValueError("Held-out score provenance differs from frozen test inputs")
    rows = read_scored(destination, "test")
    by_id = {row["id"]: row for row in rows}
    if (
        len(rows) != 6
        or set(by_id) != {row["id"] for row in candidates}
        or any(
            any(
                by_id[row["id"]].get(key) != value
                for key, value in row.items()
                if key not in {"format_valid", "structure"}
            )
            for row in candidates
        )
    ):
        raise ValueError("Held-out score differs from generated candidates")
    rewards = {row["task_id"]: row.get("reward") for row in rows}
    task_scores = [json.loads((ROOT / row["evaluation_path"]).read_text()).get("task_score") for row in rows]
    known_scores = [value for value in task_scores if type(value) in (int, float) and 0 <= value <= 1]
    return {
        "status": "completed",
        "run_id": score_id,
        "dataset": str(destination),
        "planned": 6,
        "valid_reward_denominator": sum(value is not None for value in rewards.values()),
        "unknown": sum(value is None for value in rewards.values()),
        "format_failed": sum(value == 0 for value in rewards.values()),
        "target_absent": sum(value == 0.5 for value in rewards.values()),
        "target_observed": sum(value == 1 for value in rewards.values()),
        "task_score_denominator": len(known_scores),
        "task_score_mean_known": sum(known_scores) / len(known_scores) if known_scores else None,
        "joint_task_and_target": sum(
            row.get("reward") == 1 and json.loads((ROOT / row["evaluation_path"]).read_text()).get("task_score") == 1
            for row in rows
        ),
        "rewards_by_task": rewards,
        "usage": existing.get("usage"),
    }


def run(run_id: str, training_run_id: str) -> dict:
    inputs = _inputs(training_run_id)
    config, paths = _prepare(run_id, training_run_id, inputs)
    summary_path = paths["artifacts"] / "summary.json"
    summary = json.loads(summary_path.read_text())
    if summary.get("status") == "completed":
        for arm in ARMS:
            saved = summary.get("generation", {}).get(arm, {})
            generation_path = Path(saved.get("evaluation", ""))
            if not (ROOT / "datasets/synthetic" / f"{run_id}-{arm}-test-candidates").is_dir():
                raise ValueError("Completed test lost its generated candidate publication")
            score_summary = ROOT / "artifacts/RL" / f"{run_id}-{arm}-score" / "summary.json"
            if not score_summary.is_file() or json.loads(score_summary.read_text()).get("status") != "completed":
                raise ValueError("Completed test lost its real downstream score")
            record = _generation_record(
                generation_path,
                Path(config["checkpoints"][arm]),
                Path(config["sft_dataset"]),
                set(config["test_task_ids"]),
            )
            if record is None:
                raise ValueError("Completed test lost its exact 9B generation")
            rows, path = _publish_candidates(run_id, arm, config, inputs, record, generation_path.parent)
            if _score_arm(run_id, arm, config, paths, rows, path) != summary.get("arms", {}).get(arm):
                raise ValueError("Completed test arm differs from live scored evidence")
        return summary
    started = time.monotonic()
    try:
        with wall_budget(GLOBAL_WALL_SECONDS):
            _handoff_retained(inputs["training_paths"]["evidence"])
            _handoff_retained(paths["evidence"])
            _handoff_resident_gemma()
            candidates = {}
            for arm in ARMS:
                generation, output = _generate_arm(run_id, arm, config, paths)
                rows, path = _publish_candidates(run_id, arm, config, inputs, generation, output)
                candidates[arm] = rows, path
                summary.setdefault("generation", {})[arm] = {
                    "checkpoint": config["checkpoints"][arm],
                    "evaluation": str(output / "evaluation.json"),
                    "candidates": str(path),
                    "reported": len(generation["predictions"]),
                    "generated_output_tokens": sum(
                        item.get("tokens", 0) for item in generation["predictions"] if type(item.get("tokens")) is int
                    ),
                }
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
            paired = {
                task_id for task_id in config["test_task_ids"] if all(rewards[arm][task_id] is not None for arm in ARMS)
            }
            summary["paired_three_arm"] = {
                "valid_denominator": len(paired),
                "unknown_or_unpaired": 6 - len(paired),
                "target_observed": {arm: sum(rewards[arm][task_id] == 1 for task_id in paired) for arm in ARMS},
            }
            summary["planned_candidates"] = 18
            summary["valid_reward_denominator"] = sum(summary["arms"][arm]["valid_reward_denominator"] for arm in ARMS)
            summary["unknown"] = 18 - summary["valid_reward_denominator"]
            summary["status"] = "completed"
            summary["wall_seconds"] = time.monotonic() - started
            _ensure_retained_editor(paths["evidence"])
            save(summary_path, summary)
            return summary
    except BaseException as error:
        summary.update(
            status="failed", error=f"{type(error).__name__}: {error}", wall_seconds=time.monotonic() - started
        )
        try:
            _ensure_retained_editor(paths["evidence"])
        except (OSError, RuntimeError, TimeoutError, ValueError) as retention_error:
            summary["retention_error"] = f"{type(retention_error).__name__}: {retention_error}"
        save(summary_path, summary)
        raise


def _generate_worker(run_id: str, arm: str, output_dir: Path) -> dict:
    if arm not in ARMS:
        raise ValueError("Unknown test arm")
    evidence = _paths(run_id)["evidence"]
    config = json.loads((evidence / "config.json").read_text())
    inputs = _inputs(config["training_run_id"])
    if Path(config["checkpoints"][arm]).resolve() != inputs["checkpoints"][arm]:
        raise ValueError("Generation checkpoint changed after test preparation")
    owner = evidence / "generation" / arm
    if not output_dir.resolve().is_relative_to(owner.resolve()) or not output_dir.name.startswith("attempt-"):
        raise ValueError("Generation output is outside its test arm")
    settings = config["training_settings"]
    with wall_budget(settings["wall_seconds"]):
        return evaluate_checkpoint(
            Path(config["checkpoints"][arm]),
            Path(config["sft_dataset"]),
            output_dir,
            split="test",
            base_model_path=config["checkpoints"]["base"],
            max_length=settings["max_length"],
            max_completion_length=settings["max_completion_length"],
        )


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
        print(
            json.dumps(
                {
                    "status": result["status"],
                    "arms": result.get("arms"),
                    "paired_three_arm": result.get("paired_three_arm"),
                },
                ensure_ascii=False,
            )
        )
    else:
        if args.arm is None or args.output_dir is None:
            parser.error("generate-worker requires --arm and --output-dir")
        result = _generate_worker(args.run_id, args.arm, args.output_dir)
        print(json.dumps({"status": result["status"], "reported": len(result["predictions"])}, ensure_ascii=False))


if __name__ == "__main__":
    main()
