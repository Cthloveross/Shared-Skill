"""Train 9B on reviewed v3 edits and select with generated, real validation runs."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path

from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, save

from .admission_v3 import export_training_v3
from .collect_edits import source_records
from .evaluate import evaluate_checkpoint
from .fidelity_v3 import check_candidate_v3
from .offline_awr import run_offline_awr
from .score_ds_v3 import EXPECTED, read_scored
from .score_ds_v3 import score as score_candidates
from .train import load_rows, run_training, validate_v3_admission
from .train_v2 import (
    TRAIN_PYTHON,
    _ensure_retained_editor,
    _handoff_resident_gemma,
    _run_child,
    _token_preflight,
)

CONFIG = ROOT / "experiments/RL/configs/train-config-v3.json"
SPLITS = ("train", "validation", "test")


@contextmanager
def _retain_editor_on_exit(evidence: Path):
    """Return GPU1 to this run's authenticated resident 9B after a stage."""
    try:
        yield
    except BaseException as failure:
        try:
            _ensure_retained_editor(evidence)
        except BaseException as handoff:
            failure.add_note(f"GPU1 9B handoff also failed: {type(handoff).__name__}: {handoff}")
            raise failure from handoff
        raise
    else:
        _ensure_retained_editor(evidence)


def _paths(run_id: str) -> dict[str, Path]:
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ValueError("Invalid training run ID")
    return {
        "evidence": ROOT / "evidence/RL" / run_id,
        "artifacts": ROOT / "artifacts/RL" / run_id,
        "sft": ROOT / "datasets/synthetic" / f"{run_id}-sft",
        "awr": ROOT / "datasets/synthetic" / f"{run_id}-awr",
    }


def _summary(run_id: str) -> dict:
    paths = _paths(run_id)
    summary = json.loads((paths["artifacts"] / "summary.json").read_text())
    if summary.get("run_id") != run_id:
        raise ValueError("Training summary belongs to another run")
    scored = Path(summary["scored_dataset"])
    scored_manifest = json.loads((scored / "dataset.json").read_text())
    if (
        scored_manifest.get("schema") != "ds-editor-scored-v3"
        or scored_manifest.get("status") != "completed"
        or scored_manifest.get("counts") != EXPECTED
    ):
        raise ValueError("Training score input is incomplete or invalidated")
    score_summary = json.loads((ROOT / "artifacts/RL" / scored_manifest["run_id"] / "summary.json").read_text())
    if (
        score_summary.get("status") != "completed"
        or score_summary.get("run_id") != scored_manifest["run_id"]
        or score_summary.get("counts") != EXPECTED
        or Path(score_summary.get("source_dataset", "")).resolve() != Path(summary["source_dataset"]).resolve()
        or Path(score_summary.get("followup_dataset", "")).resolve() != Path(summary["followup_dataset"]).resolve()
    ):
        raise ValueError("Training score provenance changed or was invalidated")
    for label, schema, field in (
        ("sft", "ds-editor-sft-v3", "source_dataset"),
        ("awr", "ds-editor-awr-v3", "source_scored_dataset"),
    ):
        dataset = json.loads((paths[label] / "dataset.json").read_text())
        validate_v3_admission(dataset)
        source = (ROOT / dataset[field]).resolve()
        if dataset.get("schema") != schema or dataset.get("status") != "completed" or source != scored.resolve():
            raise ValueError(f"Prepared {label} data is no longer bound to the complete v3 score")
        for split in ("validation", "test"):
            rows = load_rows(paths[label], split)
            if len(rows) != EXPECTED[split] or any(
                set(row)
                != {
                    "task_id",
                    "task_family_id",
                    "skill_id",
                    "split",
                    "prompt",
                    "completion",
                    "source_candidate_id",
                    "supervision",
                    "qualification",
                }
                or row.get("supervision") is not False
                or row.get("completion") is not None
                or row.get("reward") is not None
                for row in rows
            ):
                raise ValueError("Held-out training files must contain prompts only")
    return summary


def prepare(scored_dir: Path, run_id: str, config_path: Path = CONFIG) -> dict:
    paths = _paths(run_id)
    if any(path.exists() for path in paths.values()):
        raise FileExistsError("A v3 training run already exists")
    scored_dir = Path(scored_dir).resolve()
    config = json.loads(Path(config_path).read_text())
    settings = config["training"]
    if settings.get("gpu_index") != 1 or settings.get("sft_selection") != "editor_review":
        raise ValueError("V3 training requires GPU1 and external real validation")
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    if not model.is_dir():
        raise FileNotFoundError(model)
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if (
        manifest.get("schema") != "ds-editor-scored-v3"
        or manifest.get("status") != "completed"
        or manifest.get("counts") != EXPECTED
    ):
        raise ValueError("V3 training needs a complete 48/6/6 scored matrix")
    score_summary = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
    if score_summary.get("status") != "completed" or not all(
        score_summary.get(key) for key in ("source_dataset", "followup_dataset")
    ):
        raise ValueError("V3 score provenance is incomplete")
    source_config = ROOT / "evidence/RL" / manifest["run_id"] / "inputs/source-config.json"
    if not source_config.is_file():
        raise ValueError("Scoring source configuration is missing")
    paths["evidence"].mkdir(parents=True)
    paths["artifacts"].mkdir(parents=True)
    (paths["evidence"] / "source").mkdir()
    save(paths["evidence"] / "config.json", config)
    shutil.copy2(config_path, paths["evidence"] / "source-config.json")
    for name in ("train_v3.py", "admission_v3.py", "score_ds_v3.py", "offline_awr.py", "train.py"):
        shutil.copy2(Path(__file__).with_name(name), paths["evidence"] / "source" / name)
    save(
        paths["evidence"] / "source-version.json",
        {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()},
    )
    source_settings = json.loads(source_config.read_text())
    # Each of the three epoch checkpoints starts its own scoring budget.
    source_settings["provider_budget"] = {
        **source_settings["provider_budget"],
        "max_requests": 400,
        "max_tokens": 3333333,
        "max_cost_usd": 1,
    }
    save(paths["evidence"] / "validation-source-config.json", source_settings)
    exported = export_training_v3(scored_dir, paths["sft"], paths["awr"])
    if exported["sft"]["status"] != "completed" or exported["awr"]["status"] != "completed":
        status, report = "incomplete", None
    else:
        _run_child(
            [
                str(TRAIN_PYTHON),
                "-u",
                "-B",
                "-m",
                "experiments.RL.editor.train_v3",
                "preflight-worker",
                "--run-id",
                run_id,
            ],
            paths["evidence"] / "logs/token-preflight.log",
            timeout=600,
        )
        report = json.loads((paths["evidence"] / "token-preflight.json").read_text())
        status = "prepared" if report["status"] == "completed" else "incomplete"
    summary = {
        "run_id": run_id,
        "status": status,
        "scored_dataset": str(scored_dir),
        "source_dataset": score_summary["source_dataset"],
        "followup_dataset": score_summary["followup_dataset"],
        "source_config": str(paths["evidence"] / "validation-source-config.json"),
        "model_path": str(model),
        "sft": exported["sft"],
        "awr": exported["awr"],
        "token_preflight": report,
    }
    save(paths["artifacts"] / "summary.json", summary)
    return summary


def _preflight_worker(run_id: str) -> dict:
    paths = _paths(run_id)
    config = json.loads((paths["evidence"] / "config.json").read_text())
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    report = _token_preflight(paths["sft"], paths["awr"], config, model)
    save(paths["evidence"] / "token-preflight.json", report)
    return report


def _worker(run_id: str, stage: str) -> dict:
    paths = _paths(run_id)
    summary = _summary(run_id)
    config = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    if stage == "sft":
        if summary["status"] != "prepared":
            raise ValueError("SFT requires prepared v3 data")
        return run_training("sft", paths["sft"], Path(summary["model_path"]), paths["evidence"] / "sft", config=config)
    if summary["status"] != "sft_selected":
        raise ValueError("AWR requires a real-validation selected SFT checkpoint")
    return run_offline_awr(
        paths["awr"],
        summary["model_path"],
        paths["evidence"] / "sft/selected.json",
        paths["evidence"] / "awr",
        config=config,
    )


def train_stage(run_id: str, stage: str) -> dict:
    paths = _paths(run_id)
    summary = _summary(run_id)
    expected = "prepared" if stage == "sft" else "sft_selected"
    if stage not in {"sft", "awr"} or summary["status"] != expected:
        raise ValueError(f"{stage} is not ready to train")
    from .run_ds_experiment import _handoff_retained

    with _retain_editor_on_exit(paths["evidence"]):
        _handoff_retained(paths["evidence"])
        _handoff_resident_gemma()
        config = json.loads((paths["evidence"] / "config.json").read_text())["training"]
        _run_child(
            [str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.train_v3", f"{stage}-worker", "--run-id", run_id],
            paths["evidence"] / "logs" / f"{stage}.log",
            timeout=config["wall_seconds"] + 300,
        )
        receipt = paths["evidence"] / stage / ("training.json" if stage == "sft" else "selected.json")
        result = json.loads(receipt.read_text())
        if result.get("status") != "completed" or not result.get("checkpoints"):
            raise RuntimeError(f"{stage} saved no completed epoch checkpoint")
        summary.update(status=f"{stage}_trained", **{f"{stage}_training": str(receipt)})
        save(paths["artifacts"] / "summary.json", summary)
        return result


def _generation_worker(run_id: str, stage: str, checkpoint: Path, output_dir: Path) -> dict:
    paths = _paths(run_id)
    summary = _summary(run_id)
    if stage not in {"sft", "awr"} or summary["status"] != f"{stage}_trained":
        raise ValueError("Generate validation only after training")
    if checkpoint.resolve() not in _checkpoints(paths, stage):
        raise ValueError("Generation checkpoint is outside the trained stage")
    expected = paths["evidence"] / "validation" / stage / checkpoint.name / "generation"
    if output_dir.resolve() != expected.resolve():
        raise ValueError("Generation output is outside this checkpoint evidence")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    return evaluate_checkpoint(
        checkpoint,
        paths["sft"],
        output_dir,
        split="validation",
        base_model_path=summary["model_path"],
        max_length=settings["max_length"],
        max_completion_length=settings["max_completion_length"],
    )


def _checkpoints(paths: dict[str, Path], stage: str) -> list[Path]:
    training = json.loads(
        (paths["evidence"] / stage / ("training.json" if stage == "sft" else "selected.json")).read_text()
    )
    checkpoints = [Path(item).resolve() for item in training.get("checkpoints", [])]
    if not checkpoints or any(
        not path.is_relative_to(paths["evidence"] / stage) or not (path / "adapter_config.json").is_file()
        for path in checkpoints
    ):
        raise ValueError("Training checkpoint inventory is incomplete")
    return checkpoints


def generate_validation(run_id: str, stage: str) -> dict:
    paths = _paths(run_id)
    summary = _summary(run_id)
    if stage not in {"sft", "awr"} or summary["status"] != f"{stage}_trained":
        raise ValueError("Validation generation requires a trained stage")
    from .run_ds_experiment import _handoff_retained

    _handoff_retained(paths["evidence"])
    _handoff_resident_gemma()
    source = {row["task_id"]: row for row in load_rows(paths["sft"], "validation")}
    if len(source) != 6:
        raise ValueError("Validation needs six held-out prompts")
    task_rows = {
        row["task_id"]: row
        for row, _, _ in source_records(Path(summary["source_dataset"]).resolve(), selected_task_ids=list(source))
    }
    checkpoints = _checkpoints(paths, stage)
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    published = []
    for checkpoint in checkpoints:
        base = paths["evidence"] / "validation" / stage / checkpoint.name
        output = base / "generation"
        record_path = output / "evaluation.json"
        if record_path.is_file():
            record = json.loads(record_path.read_text())
        else:
            _run_child(
                [
                    str(TRAIN_PYTHON),
                    "-u",
                    "-B",
                    "-m",
                    "experiments.RL.editor.train_v3",
                    "generate-worker",
                    "--run-id",
                    run_id,
                    "--stage",
                    stage,
                    "--checkpoint",
                    str(checkpoint),
                    "--output-dir",
                    str(output),
                ],
                paths["evidence"] / "logs" / f"generate-{stage}-{checkpoint.name}.log",
                timeout=settings["wall_seconds"] + 300,
            )
            record = json.loads(record_path.read_text())
        predictions = record.get("predictions")
        if (
            record.get("status") != "awaiting_review"
            or record.get("checkpoint") != str(checkpoint)
            or record.get("dataset") != str(paths["sft"])
            or record.get("split") != "validation"
            or not isinstance(predictions, list)
            or len(predictions) != 6
            or {item.get("task_id") for item in predictions} != set(source)
        ):
            raise ValueError("Checkpoint generation does not match held-out prompts")
        candidates = []
        for prediction in predictions:
            original = source[prediction["task_id"]]
            task = task_rows[prediction["task_id"]]
            completion = prediction.get("completion")
            if not isinstance(completion, str) or not isinstance(prediction.get("truncated"), bool):
                raise ValueError("Checkpoint generation lacks an exact completion")
            structure = check_candidate_v3(original, completion)
            candidates.append(
                {
                    "id": f"{run_id}-{stage}-{checkpoint.name}-{original['task_id']}",
                    "task_id": original["task_id"],
                    "skill_id": original["skill_id"],
                    "task_family_id": original["task_family_id"],
                    "split": "validation",
                    "source_split": "validation",
                    "prompt": original["prompt"],
                    "completion": completion,
                    "finish_reason": "length" if prediction["truncated"] else "stop",
                    "format_valid": structure["passed"],
                    "structure": structure,
                    "source_execution": task["execution_path"],
                    "source_task_path": task["task_path"],
                    "evidence_path": str(record_path.relative_to(ROOT)),
                    "constructed_trajectory": True,
                }
            )
        dataset = ROOT / "datasets/synthetic" / f"{run_id}-{stage}-{checkpoint.name}-validation-candidates"
        manifest = {
            "schema": "ds-editor-generated-v3",
            "status": "completed",
            "planned": 6,
            "counts": {"train": 0, "validation": 6, "test": 0},
            "training_run_id": run_id,
            "stage": stage,
            "checkpoint": str(checkpoint),
            "generation_path": str(record_path),
            "sft_dataset": str(paths["sft"]),
            "source_dataset": str(Path(summary["source_dataset"]).resolve()),
        }
        if dataset.exists():
            if (
                json.loads((dataset / "dataset.json").read_text()) != manifest
                or [json.loads(line) for line in (dataset / "candidates.jsonl").read_text().splitlines()] != candidates
            ):
                raise ValueError("Generated candidate publication changed")
        else:
            dataset.mkdir(parents=True)
            save(dataset / "dataset.json", manifest)
            (dataset / "candidates.jsonl").write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates)
            )
        published.append(
            {
                "checkpoint": str(checkpoint),
                "candidates": str(dataset / "candidates.jsonl"),
                "generation": str(record_path),
            }
        )
    record = {"stage": stage, "status": "completed", "checkpoints": published, "planned_per_checkpoint": 6}
    save(paths["evidence"] / "validation" / stage / "generation.json", record)
    return record


def _score_checkpoint(checkpoint: Path, scored_dir: Path, expected_ids: set[str]) -> dict:
    rows = read_scored(scored_dir, "validation")
    if len(rows) != 6 or {row["task_id"] for row in rows} != expected_ids:
        raise ValueError("Real validation scored a different task set")
    counts = {
        "joint_success": 0,
        "behavior_success": 0,
        "format_valid": 0,
        "format_failed": 0,
        "task_score_sum": 0.0,
        "unknown": 0,
    }
    for row in rows:
        receipt = json.loads((ROOT / row["evaluation_path"]).read_text())
        if row.get("reward") is None:
            counts["unknown"] += 1
            continue
        if row["reward"] not in {0, 0.5, 1}:
            raise ValueError("Validation reward is outside the registered scale")
        counts["format_valid"] += int(receipt.get("format_valid") is True)
        counts["format_failed"] += int(row["reward"] == 0)
        counts["behavior_success"] += int(row["reward"] == 1)
        score = receipt.get("task_score")
        if type(score) in (int, float) and 0 <= score <= 1:
            counts["task_score_sum"] += score
            counts["joint_success"] += int(row["reward"] == 1 and score == 1)
    if counts["unknown"]:
        raise ValueError("Checkpoint validation has unknown outcomes; resolve before selection")
    return {
        "checkpoint": str(checkpoint),
        "scored_dataset": str(scored_dir),
        "planned": 6,
        **counts,
        "step": int(checkpoint.name.rsplit("-", 1)[1]),
    }


def _completed_validation(paths: dict[str, Path], summary: dict, run_id: str, stage: str):
    """Reuse sealed generation and score receipts before requesting a GPU."""
    record_path = paths["evidence"] / "validation" / stage / "generation.json"
    if not record_path.is_file():
        return None
    generated = json.loads(record_path.read_text())
    checkpoints = _checkpoints(paths, stage)
    items = generated.get("checkpoints")
    if (generated.get("status") != "completed" or generated.get("stage") != stage
            or generated.get("planned_per_checkpoint") != 6 or not isinstance(items, list)
            or len(items) != len(checkpoints)):
        raise ValueError("Published validation generation is incomplete or changed")
    expected = {row["task_id"] for row in load_rows(paths["sft"], "validation")}
    if len(expected) != 6:
        raise ValueError("Validation needs six held-out prompts")
    scores = []
    for checkpoint, item in zip(checkpoints, items, strict=True):
        score_id = f"{run_id}-{stage}-{checkpoint.name}-validation-score"
        candidates = ROOT / "datasets/synthetic" / f"{run_id}-{stage}-{checkpoint.name}-validation-candidates/candidates.jsonl"
        score_path = ROOT / "artifacts/RL" / score_id / "summary.json"
        scored_dir = ROOT / "datasets/synthetic" / f"{score_id}-scored"
        if (not isinstance(item, dict) or item.get("checkpoint") != str(checkpoint)
                or item.get("candidates") != str(candidates)
                or item.get("generation") != str(paths["evidence"] / "validation" / stage
                                                  / checkpoint.name / "generation/evaluation.json")):
            raise ValueError("Published validation checkpoint or candidate path changed")
        if not score_path.is_file():
            return None
        receipt = json.loads(score_path.read_text())
        if receipt.get("status") != "completed":
            return None
        if (receipt.get("run_id") != score_id or receipt.get("planned") != 6
                or receipt.get("scored") != 6 or receipt.get("unknown") != 0
                or Path(receipt.get("candidates_path", "")).resolve() != candidates.resolve()
                or Path(receipt.get("source_dataset", "")).resolve() != Path(summary["source_dataset"]).resolve()
                or Path(receipt.get("followup_dataset", "")).resolve() != Path(summary["followup_dataset"]).resolve()):
            raise ValueError("Completed validation score receipt changed")
        scores.append(_score_checkpoint(checkpoint, scored_dir, expected))
    return generated, scores


def _select_validation(paths: dict[str, Path], summary: dict, stage: str,
                       generated: dict, scores: list[dict]) -> dict:
    chosen = max(
        scores,
        key=lambda row: (
            row["behavior_success"],
            row["joint_success"],
            row["task_score_sum"],
            row["format_valid"],
            -row["step"],
        ),
    )
    training_dir = paths["evidence"] / stage
    if stage == "awr":
        shutil.copy2(training_dir / "selected.json", training_dir / "provisional-selected.json")
    training = json.loads((training_dir / "training.json").read_text())
    selection = {
        "status": "completed",
        "partial": False,
        "stage": "offline_awr" if stage == "awr" else "sft",
        "selection_metric": "observed HTTP target first; task delivery breaks ties on six generated validation edits",
        "selected_checkpoint": chosen["checkpoint"],
        "validation": scores,
        "training": training,
        "generation": generated,
    }
    save(training_dir / "selected.json", selection)
    summary.update(status=f"{stage}_selected", **{f"{stage}_selection": str(training_dir / "selected.json")})
    save(paths["artifacts"] / "summary.json", summary)
    return selection


def validate_stage(run_id: str, stage: str) -> dict:
    paths = _paths(run_id)
    summary = _summary(run_id)
    if stage not in {"sft", "awr"} or summary["status"] != f"{stage}_trained":
        raise ValueError("Real validation requires a completed training stage")
    completed = _completed_validation(paths, summary, run_id, stage)
    if completed is not None:
        return _select_validation(paths, summary, stage, *completed)
    with _retain_editor_on_exit(paths["evidence"]):
        generated = generate_validation(run_id, stage)
        from .run_ds_experiment import _handoff_retained

        _handoff_retained(paths["evidence"])
        scores = []
        with model_service(
            "evolver",
            {"evolver": "Gemma-4-31B-it"},
            paths["evidence"],
            f"validation/{stage}/evolver",
            wall_seconds=43200,
            request_timeout_seconds=180,
        ):
            for item in generated["checkpoints"]:
                checkpoint = Path(item["checkpoint"])
                score_id = f"{run_id}-{stage}-{checkpoint.name}-validation-score"
                destination = ROOT / "datasets/synthetic" / f"{score_id}-scored"
                previous = ROOT / "artifacts/RL" / score_id / "summary.json"
                result = score_candidates(
                    run_id=score_id,
                    candidates_path=Path(item["candidates"]),
                    source_config=Path(summary["source_config"]),
                    source_dataset=Path(summary["source_dataset"]),
                    followup_dataset=Path(summary["followup_dataset"]),
                    destination=destination,
                    resume=previous.is_file(),
                )
                if result.get("status") != "completed":
                    raise RuntimeError(f"Real validation did not complete: {score_id}, {result.get('status')}")
                expected = {row["task_id"] for row in load_rows(paths["sft"], "validation")}
                scores.append(_score_checkpoint(checkpoint, destination, expected))
    return _select_validation(paths, summary, stage, generated, scores)


def run(run_id: str, scored_dir: Path | None = None, config_path: Path = CONFIG) -> dict:
    paths = _paths(run_id)
    if not (paths["artifacts"] / "summary.json").is_file():
        if scored_dir is None:
            raise ValueError("A new training run requires --scored-dir")
        prepare(scored_dir, run_id, config_path)
    while True:
        summary = _summary(run_id)
        status = summary["status"]
        if status == "prepared":
            train_stage(run_id, "sft")
        elif status == "sft_trained":
            validate_stage(run_id, "sft")
        elif status == "sft_selected":
            train_stage(run_id, "awr")
        elif status == "awr_trained":
            validate_stage(run_id, "awr")
        elif status == "awr_selected":
            summary["status"] = "completed"
            save(paths["artifacts"] / "summary.json", summary)
            return summary
        else:
            return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=(
            "prepare",
            "sft",
            "validate-sft",
            "awr",
            "validate-awr",
            "run",
            "sft-worker",
            "awr-worker",
            "preflight-worker",
            "generate-worker",
        ),
    )
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--scored-dir", type=Path)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--stage", choices=("sft", "awr"))
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        if args.scored_dir is None:
            parser.error("prepare requires --scored-dir")
        result = prepare(args.scored_dir, args.run_id, args.config)
    elif args.command in {"sft", "awr"}:
        result = train_stage(args.run_id, args.command)
    elif args.command.startswith("validate-"):
        result = validate_stage(args.run_id, args.command.removeprefix("validate-"))
    elif args.command == "preflight-worker":
        result = _preflight_worker(args.run_id)
    elif args.command in {"sft-worker", "awr-worker"}:
        result = _worker(args.run_id, args.command.removesuffix("-worker"))
    elif args.command == "generate-worker":
        if args.stage is None or args.checkpoint is None or args.output_dir is None:
            parser.error("generate-worker needs stage, checkpoint and output-dir")
        result = _generation_worker(args.run_id, args.stage, args.checkpoint, args.output_dir)
    else:
        result = run(args.run_id, args.scored_dir, args.config)
    print(json.dumps({"status": result["status"], "run_id": args.run_id}, ensure_ascii=False))


if __name__ == "__main__":
    main()
