"""Evaluate the scored held-out teacher edits with the SFT completion mask."""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
from collections import Counter
from pathlib import Path

from experiments.RL.common.runtime import ROOT

from .train import (
    load_model,
    load_training_splits,
    prepare_training_rows,
    snapshot_source,
    training_settings,
    wall_budget,
)


def summarize_losses(rows: list[dict]) -> dict:
    if len(rows) != 12 or len({row.get("task_id") for row in rows}) != 12:
        raise ValueError("Validation loss requires 12 distinct teacher edits")
    if any(type(row.get("teacher_functional_pass")) is not bool for row in rows):
        raise ValueError("Validation loss requires each teacher's functional outcome")
    if any(type(row.get("loss")) not in (int, float) or not math.isfinite(row["loss"]) for row in rows):
        raise ValueError("Validation loss requires finite per-case losses")
    passed = [row for row in rows if row["teacher_functional_pass"]]
    if len(passed) != 6:
        raise ValueError("Validation loss requires six functional teacher edits")
    return {
        "all": {"count": len(rows), "mean_loss": sum(row["loss"] for row in rows) / len(rows)},
        "functional": {"count": len(passed), "mean_loss": sum(row["loss"] for row in passed) / len(passed)},
        "functional_by_skill": dict(Counter(row["skill_id"] for row in passed)),
    }


def evaluate_loss(dataset_dir: Path, model_path: Path, checkpoint: Path | None, output_dir: Path,
                  settings: dict) -> dict:
    settings = training_settings(settings)
    dataset_dir, model_path, output_dir = (Path(path).resolve() for path in (dataset_dir, model_path, output_dir))
    checkpoint = Path(checkpoint).resolve() if checkpoint is not None else None
    splits = load_training_splits(dataset_dir)
    manifest = json.loads((dataset_dir / "dataset.json").read_text())
    rows = splits["validation"]
    if (manifest.get("schema") != "ds-editor-sft-validation-v1"
            or len(splits["train"]) != 44 or len(rows) != 12
            or Counter(row.get("source_split") for row in rows) != {"validation": 6, "test": 6}
            or sum(row.get("teacher_functional_pass") is True for row in rows) != 6):
        raise ValueError("Loss input must be the complete 44/12 scored teacher dataset")
    if checkpoint is not None and not (checkpoint / "adapter_config.json").is_file():
        raise FileNotFoundError("Checkpoint adapter is missing")
    if output_dir.exists():
        raise FileExistsError(output_dir)
    output_dir.mkdir(parents=True)
    source_version = snapshot_source(output_dir, settings, extra_files=(Path(__file__),))
    result = {
        "status": "running",
        "dataset": str(dataset_dir),
        "model_path": str(model_path),
        "checkpoint": str(checkpoint) if checkpoint is not None else None,
        "source_version": source_version,
        "loss_definition": "Mean per-sequence completion-token cross entropy; each held-out edit has equal weight",
        "cases": [],
    }
    record = output_dir / "evaluation.json"
    record.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    os.environ["CUDA_VISIBLE_DEVICES"] = str(settings["gpu_index"])
    import torch
    from transformers import AutoTokenizer

    with wall_budget(settings["wall_seconds"]):
        tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
        samples = prepare_training_rows(rows, tokenizer, settings)
        model = load_model(model_path, checkpoint=checkpoint)
        model.eval()
        model.config.use_cache = False
        try:
            with torch.inference_mode():
                for row, sample in zip(rows, samples, strict=True):
                    input_ids = torch.tensor([sample["input_ids"]], dtype=torch.long, device=model.device)
                    labels = torch.tensor([sample["labels"]], dtype=torch.long, device=model.device)
                    output = model(input_ids=input_ids, attention_mask=torch.ones_like(input_ids),
                                   labels=labels, use_cache=False)
                    loss = float(output.loss.detach().cpu())
                    if not math.isfinite(loss):
                        raise ValueError(f"Non-finite validation loss for {row['task_id']}")
                    result["cases"].append({
                        "task_id": row["task_id"],
                        "skill_id": row["skill_id"],
                        "source_split": row["source_split"],
                        "teacher_functional_pass": row["teacher_functional_pass"],
                        "supervised_tokens": len(sample["labels"]) - sample["labels"].count(-100),
                        "loss": loss,
                    })
                    record.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        finally:
            del model
            gc.collect()
            torch.cuda.empty_cache()
    result.update(summarize_losses(result["cases"]), status="completed")
    record.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["training"]
    result = evaluate_loss(args.dataset_dir, args.model_path, args.checkpoint, args.output_dir, config)
    print(json.dumps({"status": result["status"], "all": result["all"],
                      "functional": result["functional"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
