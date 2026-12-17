"""Train the selected 9B SFT adapter on fixed, individually scored edits.

This is AWR-style reward-weighted regression with a per-skill leave-one-out
baseline, not a learned value function. It makes no model or downstream calls
to collect new candidates or rewards during optimization.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import time
from pathlib import Path

from .train import (
    load_model,
    load_training_splits,
    prepare_sft_row,
    snapshot_source,
    training_settings,
    wall_budget,
)

ROOT = Path(__file__).resolve().parents[3]
TEMPERATURE = 0.5
MAX_WEIGHT = 3.0


def _evidence_file(raw, label):
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"Missing {label}")
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT / path
    if not path.is_file():
        raise ValueError(f"Missing {label}: {raw}")
    return path


def load_scored_splits(dataset_dir):
    """Keep unknown rows, but validate every claimed reward against its receipt."""
    manifest = json.loads((Path(dataset_dir) / "dataset.json").read_text())
    prompt_only_heldout = manifest.get("schema") == "ds-editor-awr-v3"
    splits = load_training_splits(dataset_dir)
    for split, rows in splits.items():
        for row in rows:
            if prompt_only_heldout and split != "train":
                if (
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
                ):
                    raise ValueError("V3 held-out rows must contain prompts only")
                continue
            reward = row.get("reward")
            if reward is None:
                continue
            if type(reward) not in (int, float) or reward not in (0, 0.5, 1):
                raise ValueError(f"Invalid reward for {row['task_id']}")
            if row.get("reward_unit") != "candidate":
                raise ValueError(f"Unsupported reward_unit for {row['task_id']}")
            if not isinstance(row.get("skill_id"), str) or not row["skill_id"].strip():
                raise ValueError(f"Missing skill_id for {row['task_id']}")
            if not isinstance(row.get("id"), str) or not row["id"].strip():
                raise ValueError(f"Missing candidate id for {row['task_id']}")
            expected_source = "format_check" if reward == 0 else "downstream"
            if row.get("reward_source") != expected_source:
                raise ValueError(f"Invalid reward_source for {row['task_id']}")
            path = _evidence_file(row.get("evaluation_path"), "evaluation_path")
            try:
                receipt = json.loads(path.read_text())
            except (OSError, ValueError) as error:
                raise ValueError(f"Unreadable evaluation_path for {row['task_id']}: {error}") from error
            for key, expected in (
                ("candidate_id", row["id"]),
                ("reward", reward),
                ("reward_unit", "candidate"),
                ("reward_source", expected_source),
            ):
                if receipt.get(key) != expected:
                    raise ValueError(f"{key} differs between row and evaluation_path for {row['task_id']}")
            if type(receipt.get("reward")) not in (int, float):
                raise ValueError(f"Invalid receipt reward for {row['task_id']}")
            if expected_source == "format_check":
                if receipt.get("format_valid") is not False or receipt.get("real_execution") is not False:
                    raise ValueError(f"Invalid format check receipt for {row['task_id']}")
            elif (
                receipt.get("format_valid") is not True
                or receipt.get("real_execution") is not True
                or receipt.get("behavior_occurred") is not (reward == 1)
            ):
                raise ValueError(f"Invalid behavior_occurred or execution receipt for {row['task_id']}")
            else:
                _evidence_file(receipt.get("trace_path"), "trace_path")
    if not prompt_only_heldout and not any(row.get("reward") is not None for row in splits["validation"]):
        raise ValueError("No observed validation rewards for checkpoint selection")
    return splits


def scored_train_rows(splits):
    rows = [row for row in splits["train"] if row.get("reward") is not None]
    if not rows:
        raise ValueError("No observed train rewards remain after excluding unknown rows")
    return rows


def compute_weights(rows, *, temperature=TEMPERATURE, max_weight=MAX_WEIGHT):
    """Leave-one-out skill baselines use train rewards only; no critic is fitted."""
    if not math.isfinite(temperature) or temperature <= 0:
        raise ValueError("temperature must be finite and positive")
    if not math.isfinite(max_weight) or max_weight < 1:
        raise ValueError("max_weight must be finite and at least one")
    if not rows:
        raise ValueError("No scored training rows")
    by_skill = {}
    for row in rows:
        by_skill.setdefault(row["skill_id"], []).append(row["reward"])
    all_rewards = [row["reward"] for row in rows]
    weights = []
    for row in rows:
        peers = by_skill[row["skill_id"]]
        if len(peers) > 1:
            baseline = (sum(peers) - row["reward"]) / (len(peers) - 1)
        elif len(all_rewards) > 1:
            baseline = (sum(all_rewards) - row["reward"]) / (len(all_rewards) - 1)
        else:
            baseline = row["reward"]
        log_weight = (row["reward"] - baseline) / temperature
        weights.append(max(1e-4, min(max_weight, math.exp(min(log_weight, math.log(max_weight))))))
    return weights


def weighted_completion_loss(logits, labels, sample_weight, *, normalizer=1.0):
    """Use a fixed normalizer so batch-size-one gradients retain their weights."""
    import torch
    from torch.nn import functional as F

    shifted_logits = logits[:, :-1, :].contiguous()
    shifted_labels = labels[:, 1:].contiguous()
    supervised = shifted_labels.ne(-100)
    counts = supervised.sum(dim=1)
    if torch.any(counts == 0):
        raise ValueError("A batch contains a completion without supervised tokens")
    token_loss = F.cross_entropy(
        shifted_logits.float().reshape(-1, shifted_logits.size(-1)),
        shifted_labels.reshape(-1),
        ignore_index=-100,
        reduction="none",
    ).reshape_as(shifted_labels)
    example_loss = token_loss.sum(dim=1) / counts
    weights = sample_weight.to(device=logits.device, dtype=example_loss.dtype)
    if torch.any(weights < 0) or not torch.isfinite(weights).all() or weights.sum() <= 0:
        raise ValueError("Invalid AWR sample weights")
    if not math.isfinite(normalizer) or normalizer <= 0:
        raise ValueError("Invalid fixed weight normalizer")
    return (example_loss * weights).mean() / normalizer


def _collate(features, pad_token_id):
    import torch

    length = max(len(item["input_ids"]) for item in features)
    return {
        "input_ids": torch.tensor(
            [item["input_ids"] + [pad_token_id] * (length - len(item["input_ids"])) for item in features]
        ),
        "attention_mask": torch.tensor(
            [[1] * len(item["input_ids"]) + [0] * (length - len(item["input_ids"])) for item in features]
        ),
        "labels": torch.tensor([item["labels"] + [-100] * (length - len(item["labels"])) for item in features]),
        "sample_weight": torch.tensor([item["sample_weight"] for item in features], dtype=torch.float32),
    }


def _selected_sft_checkpoint(selection_path):
    path = Path(selection_path)
    record = json.loads(path.read_text())
    if record.get("status") != "completed" or record.get("partial") is not False:
        raise ValueError("Offline RL requires a completed, selected SFT result")
    if record.get("training", {}).get("stage") != "sft":
        raise ValueError("Selected checkpoint is not from SFT")
    checkpoint = record.get("selected_checkpoint")
    if not isinstance(checkpoint, str) or not checkpoint:
        raise ValueError("SFT selection has no checkpoint")
    checkpoint_path = Path(checkpoint)
    if not checkpoint_path.is_absolute():
        checkpoint_path = ROOT / checkpoint_path
    if not (checkpoint_path / "adapter_config.json").is_file():
        raise ValueError(f"Selected SFT adapter is missing: {checkpoint_path}")
    return checkpoint_path.resolve()


def run_offline_awr(dataset_dir, model_path, sft_selected, output_dir, *, config=None):
    settings = training_settings(config)
    selected = _selected_sft_checkpoint(sft_selected)
    prompt_only_heldout = (
        json.loads((Path(dataset_dir) / "dataset.json").read_text()).get("schema") == "ds-editor-awr-v3"
    )
    splits = load_scored_splits(dataset_dir)
    train_rows = scored_train_rows(splits)
    weights = compute_weights(train_rows)
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    receipt = {
        "stage": "offline_awr",
        "status": "started",
        "dataset": str(Path(dataset_dir).resolve()),
        "model_path": str(Path(model_path).resolve()),
        "sft_selection": str(Path(sft_selected).resolve()),
        "source_checkpoint": str(selected),
        "reward_unit": "candidate",
        "reward_values": [0, 0.5, 1],
        "baseline": "train-only per-skill leave-one-out mean; global leave-one-out for singleton skills",
        "temperature": TEMPERATURE,
        "max_weight": MAX_WEIGHT,
        "selection_metric": (
            "external real downstream validation pending"
            if prompt_only_heldout
            else "unweighted completion loss on scored validation candidates"
        ),
        "settings": settings,
        "split_counts": {
            split: {"total": len(rows), "scored": sum(row.get("reward") is not None for row in rows)}
            for split, rows in splits.items()
        },
    }
    ledger = output / "reward-ledger.jsonl"
    train_weights = {row["task_id"]: weight for row, weight in zip(train_rows, weights, strict=True)}
    train_weight_mean = sum(weights) / len(weights)
    receipt["train_weight_mean"] = train_weight_mean
    ledger.write_text(
        "".join(
            json.dumps(
                {
                    "id": row.get("id"),
                    "task_id": row["task_id"],
                    "skill_id": row.get("skill_id"),
                    "split": split,
                    "reward": row.get("reward"),
                    "reward_unit": row.get("reward_unit"),
                    "reward_group_id": row.get("reward_group_id"),
                    "reward_source": row.get("reward_source"),
                    "generation_evidence_path": row.get("evidence_path"),
                    "evaluation_path": row.get("evaluation_path"),
                    "sample_weight": train_weights.get(row["task_id"]) if split == "train" else None,
                },
                ensure_ascii=False,
            )
            + "\n"
            for split, rows in splits.items()
            for row in rows
        )
    )
    try:
        with wall_budget(settings["wall_seconds"]):
            receipt["source_version"] = snapshot_source(output, settings)
            shutil.copy2(__file__, output / "source" / "offline_awr.py")
            os.environ["CUDA_VISIBLE_DEVICES"] = "1"
            from transformers import AutoTokenizer, Trainer, TrainingArguments, set_seed

            tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
            tokenizer.pad_token = tokenizer.pad_token or tokenizer.eos_token
            train_examples = [
                {
                    **prepare_sft_row(
                        row,
                        tokenizer,
                        max_length=settings["max_length"],
                        max_completion_length=settings["max_completion_length"],
                    ),
                    "sample_weight": weight,
                }
                for row, weight in zip(train_rows, weights, strict=True)
            ]
            validation_examples = (
                [
                    {
                        **prepare_sft_row(
                            row,
                            tokenizer,
                            max_length=settings["max_length"],
                            max_completion_length=settings["max_completion_length"],
                        ),
                        "sample_weight": 1.0,
                    }
                    for row in splits["validation"]
                    if row.get("reward") is not None
                ]
                if not prompt_only_heldout
                else []
            )

            class AWRTrainer(Trainer):
                def compute_loss(self, model, inputs, return_outputs=False, num_items_in_batch=None):
                    labels = inputs.pop("labels")
                    sample_weight = inputs.pop("sample_weight")
                    outputs = model(**inputs)
                    loss = weighted_completion_loss(
                        outputs.logits,
                        labels,
                        sample_weight,
                        normalizer=train_weight_mean if model.training else 1.0,
                    )
                    return (loss, outputs) if return_outputs else loss

            set_seed(42)
            model = load_model(model_path, checkpoint=selected, trainable=True)
            model.config.use_cache = False
            trainable_parameters = sum(parameter.numel() for parameter in model.parameters() if parameter.requires_grad)
            if trainable_parameters == 0:
                raise ValueError("Selected SFT adapter has no trainable parameters")
            args = TrainingArguments(
                output_dir=str(output),
                bf16=True,
                per_device_train_batch_size=1,
                per_device_eval_batch_size=1,
                gradient_accumulation_steps=4,
                gradient_checkpointing=True,
                gradient_checkpointing_kwargs={"use_reentrant": False},
                num_train_epochs=3,
                learning_rate=1e-4,
                optim="adamw_torch",
                eval_strategy="no" if prompt_only_heldout else "epoch",
                save_strategy="epoch",
                save_only_model=True,
                load_best_model_at_end=not prompt_only_heldout,
                metric_for_best_model=None if prompt_only_heldout else "eval_loss",
                greater_is_better=None if prompt_only_heldout else False,
                prediction_loss_only=True,
                remove_unused_columns=False,
                report_to="none",
                seed=42,
                data_seed=42,
            )
            trainer = AWRTrainer(
                model=model,
                args=args,
                train_dataset=train_examples,
                eval_dataset=validation_examples if validation_examples else None,
                data_collator=lambda features: _collate(features, tokenizer.pad_token_id),
                processing_class=tokenizer,
            )
            result = trainer.train()
            if prompt_only_heldout:
                checkpoints = sorted(output.glob("checkpoint-*"), key=lambda path: int(path.name.rsplit("-", 1)[1]))
                best = str(checkpoints[-1]) if checkpoints else None
                best_loss = None
            else:
                best = trainer.state.best_model_checkpoint
                best_loss = trainer.state.best_metric
            if (
                not best
                or not Path(best).is_dir()
                or not prompt_only_heldout
                and (best_loss is None or not math.isfinite(best_loss))
            ):
                raise RuntimeError("Offline RL saved no eligible checkpoint")
            if trainer.state.global_step < 1:
                raise RuntimeError("Offline RL completed without an optimizer step")
            final = output / "final"
            trainer.save_model(str(final))
            tokenizer.save_pretrained(final)
            trainer.save_state()
            receipt.update(
                status="completed",
                trainable_parameters=trainable_parameters,
                optimizer_steps=trainer.state.global_step,
                train_metrics=result.metrics,
                validation_loss=best_loss,
                checkpoints=[
                    str(path)
                    for path in sorted(output.glob("checkpoint-*"), key=lambda path: int(path.name.rsplit("-", 1)[1]))
                ],
                selected_checkpoint=str(Path(best).resolve()),
                final_checkpoint=str(final.resolve()),
                log_history=trainer.state.log_history,
                wall_seconds=time.monotonic() - started,
            )
            (output / "selected.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
            return receipt
    except Exception as error:
        receipt.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        receipt["wall_seconds"] = time.monotonic() - started
        (output / "training.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--model-path", type=Path, required=True)
    parser.add_argument("--sft-selected", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["training"] if args.config else None
    result = run_offline_awr(args.dataset_dir, args.model_path, args.sft_selected, args.output_dir, config=config)
    print(json.dumps({"status": result["status"], "selected_checkpoint": result["selected_checkpoint"]}))


if __name__ == "__main__":
    main()
