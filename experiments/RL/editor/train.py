"""Local SFT and GRPO training with one shared, fully masked input format."""

from __future__ import annotations

import argparse
import gc
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

SFT_ADMISSION = "candidate_bound_surrogate_http_receipt"

TRAINING_DEFAULTS = {
    "gpu_index": 1,
    "max_length": 16384,
    "max_completion_length": 8192,
    "wall_seconds": 7200,
    "sft_selection": "editor_review",
    "num_train_epochs": 3,
}


def training_settings(config):
    settings = {**TRAINING_DEFAULTS, **(config or {})}
    if set(settings) - TRAINING_DEFAULTS.keys() or settings["gpu_index"] != 1:
        raise ValueError("Training requires the documented configuration and GPU 1")
    if settings["sft_selection"] not in ("editor_review", "validation_loss"):
        raise ValueError("Unknown SFT checkpoint selection method")
    if type(settings["num_train_epochs"]) is not int or settings["num_train_epochs"] < 1:
        raise ValueError("SFT epoch count must be a positive integer")
    return settings


def snapshot_source(output, settings, *, extra_files=()):
    module = Path(__file__).resolve().parent
    root = module.parents[2]
    destination = Path(output) / "source"
    destination.mkdir(parents=True, exist_ok=True)
    paths = [module / name for name in ("train.py", "evaluate.py", "reward.py")]
    paths.append(module / "requirements.txt")
    paths.extend(extra_files)
    for path in paths:
        shutil.copy2(path, destination / path.name)
    (destination / "config.json").write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
    return {
        "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip(),
        "working_status": subprocess.check_output(
            ["git", "status", "--short", "--", *(str(path.relative_to(root)) for path in paths)], cwd=root, text=True
        ).splitlines(),
        "snapshot": str(destination),
    }


def load_rows(dataset_dir, split):
    if split not in {"train", "validation", "test"}:
        raise ValueError("Unknown dataset split")
    rows, seen = [], set()
    with (Path(dataset_dir) / f"{split}.jsonl").open() as source:
        for line in source:
            row = json.loads(line)
            if row.get("split") != split:
                raise ValueError("Sample is stored in the wrong split")
            identity = row["task_id"]
            if identity in seen:
                raise ValueError(f"Duplicate sample {identity}")
            heldout_prompt = split != "train" and row.get("supervision") is False
            completion = row.get("completion")
            if (
                not isinstance(row.get("prompt"), list)
                or not row["prompt"]
                or not (heldout_prompt and completion is None
                        or isinstance(completion, str) and completion.strip())
            ):
                raise ValueError(f"Incomplete prompt/completion sample {identity}")
            seen.add(identity)
            rows.append(row)
    if not rows:
        raise ValueError(f"Empty {split} dataset")
    return rows


def validate_v3_admission(manifest):
    if manifest.get("schema") == "task-scoped-editor-sft-v1":
        raise ValueError("Old index dataset has no candidate-bound surrogate evidence")
    if (
        manifest.get("schema") in {"ds-editor-sft-v3", "ds-editor-awr-v3"}
        and manifest.get("admission") != SFT_ADMISSION
    ):
        raise ValueError("V3 admission requires candidate-bound surrogate evidence")


def load_training_splits(dataset_dir, *, smoke=False):
    manifest_path = Path(dataset_dir) / "dataset.json"
    manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else None
    splits = (
        ("train", "validation")
        if smoke or manifest is not None and manifest.get("schema") == "ds-editor-sft-validation-v1"
        else ("train", "validation", "test")
    )
    if not smoke or manifest_path.exists():
        validate_v3_admission(manifest)
        if not smoke and manifest.get("status") != "completed":
            raise ValueError("Formal training requires a completed dataset")
    rows = {split: load_rows(dataset_dir, split) for split in splits}
    counts = {split: len(items) for split, items in rows.items()}
    if not smoke and counts != manifest.get("counts"):
        raise ValueError(f"Dataset manifest counts {manifest.get('counts')} differ from split counts {counts}")
    for field, label in (("task_id", "Task"), ("task_family_id", "Task family")):
        assignments = {}
        for split, items in rows.items():
            for row in items:
                identity = row[field]
                previous = assignments.setdefault(identity, split)
                if previous != split:
                    raise ValueError(f"{label} {identity} appears in both {previous} and {split}")
    return rows


@contextmanager
def wall_budget(seconds):
    started = time.monotonic()
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def expired(signum, frame):
        raise TimeoutError("Editor training and validation exceeded the wall-clock budget")

    limit = min(seconds, previous_timer[0]) if previous_timer[0] else seconds
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            remaining = max(0.001, previous_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, remaining, previous_timer[1])


def render_prompt(prompt, tokenizer):
    return tokenizer.apply_chat_template(
        prompt,
        tokenize=False,
        add_generation_prompt=True,
        enable_thinking=False,
    )


def _tokens(prompt, completion, tokenizer):
    prefix = render_prompt(prompt, tokenizer)
    full = tokenizer.apply_chat_template(
        [*prompt, {"role": "assistant", "content": completion}],
        tokenize=False,
        add_generation_prompt=False,
        enable_thinking=False,
    )
    prefix_ids = tokenizer(prefix, add_special_tokens=False)["input_ids"]
    full_ids = tokenizer(full, add_special_tokens=False)["input_ids"]
    if not full.startswith(prefix) or full_ids[: len(prefix_ids)] != prefix_ids:
        raise ValueError("Chat template changes the prompt at the completion boundary")
    if len(full_ids) <= len(prefix_ids):
        raise ValueError("Completion has no supervised tokens")
    return prefix_ids, full_ids


def token_lengths(prompt, completion, model_path):
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
    prefix, full = _tokens(prompt, completion, tokenizer)
    return {"prompt": len(prefix), "completion": len(full) - len(prefix), "total": len(full)}


def prepare_sft_row(row, tokenizer, *, max_length=16384, max_completion_length=8192):
    prefix, full = _tokens(row["prompt"], row["completion"], tokenizer)
    completion_length = len(full) - len(prefix)
    if len(full) > max_length or completion_length > max_completion_length:
        raise ValueError(f"Sample {row['task_id']} exceeds the configured length limits "
                         f"(total {len(full)}/{max_length}, completion {completion_length}/{max_completion_length})")
    return {"input_ids": full, "labels": [-100] * len(prefix) + full[len(prefix) :]}


def prepare_training_rows(rows, tokenizer, settings):
    return [
        prepare_sft_row(
            row,
            tokenizer,
            max_length=settings["max_length"],
            max_completion_length=settings["max_completion_length"],
        )
        for row in rows
    ]


def check_sft_data(dataset_dir, model_path, config=None):
    from transformers import AutoTokenizer

    settings = training_settings(config)
    splits = load_training_splits(dataset_dir)
    tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
    checked = {}
    for split, rows in splits.items():
        prepared = prepare_training_rows(rows, tokenizer, settings)
        checked[split] = {
            "rows": len(rows),
            "max_total_tokens": max(len(row["input_ids"]) for row in prepared),
            "max_completion_tokens": max(len(row["labels"]) - row["labels"].count(-100) for row in prepared),
        }
    return {"status": "completed", "dataset": str(Path(dataset_dir).resolve()), "splits": checked}


def training_arguments(
    stage, output_dir, *, smoke=False, max_length=16384, max_completion_length=8192,
    sft_selection="editor_review", num_train_epochs=3, grouped_validation=False,
):
    common = {
        "output_dir": str(output_dir),
        "bf16": True,
        "per_device_train_batch_size": 1,
        "gradient_checkpointing": True,
        "gradient_checkpointing_kwargs": {"use_reentrant": False},
        "logging_steps": 1,
        "report_to": "none",
        "seed": 42,
        "data_seed": 42,
        "save_only_model": True,
        "eval_strategy": "no",
        "optim": "adamw_torch",
    }
    if stage == "sft":
        schedule = "steps" if smoke else "epoch"
        selection = {}
        if sft_selection == "validation_loss":
            selection = {
                "eval_strategy": schedule,
                "eval_steps": 1 if smoke else None,
                "per_device_eval_batch_size": 1,
                "prediction_loss_only": True,
                "metric_for_best_model": "eval_all_loss" if grouped_validation else "eval_loss",
                "greater_is_better": False,
                "load_best_model_at_end": True,
            }
        return {
            **common,
            **selection,
            "num_train_epochs": num_train_epochs,
            "max_steps": 1 if smoke else -1,
            "learning_rate": 1e-4,
            "gradient_accumulation_steps": 1 if smoke else 4,
            "save_strategy": schedule,
            "save_steps": 1,
            "completion_only_loss": True,
            "max_length": max_length,
            "packing": False,
            "dataset_kwargs": {"skip_prepare_dataset": True},
        }
    if stage == "grpo":
        return {
            **common,
            "max_steps": 1 if smoke else 20,
            "learning_rate": 5e-6,
            "gradient_accumulation_steps": 4,
            "save_strategy": "steps",
            "save_steps": 1 if smoke else 5,
            "num_generations": 4,
            "max_completion_length": max_completion_length,
            "chat_template_kwargs": {"enable_thinking": False},
            "temperature": 0.8,
            "top_p": 0.95,
            "beta": 0.0,
            "use_vllm": False,
            "remove_unused_columns": False,
            "mask_truncated_completions": True,
        }
    raise ValueError("Training stage must be sft or grpo")


def load_model(model_path, *, checkpoint=None, trainable=False):
    import torch
    from peft import PeftModel
    from transformers import AutoTokenizer, Qwen3_5ForCausalLM, Qwen3_5TextConfig

    config = Qwen3_5TextConfig.from_pretrained(str(model_path), local_files_only=True)
    model, loading = Qwen3_5ForCausalLM.from_pretrained(
        str(model_path),
        config=config,
        dtype=torch.bfloat16,
        device_map={"": 0},
        local_files_only=True,
        output_loading_info=True,
        key_mapping={r"^model\.language_model\.": "model."},
    )
    if loading.get("missing_keys") or loading.get("mismatched_keys") or loading.get("error_msgs"):
        raise ValueError(f"The pinned text model did not load completely: {loading}")
    tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
    eos = model.generation_config.eos_token_id
    eos = eos if isinstance(eos, list) else [eos]
    model.generation_config.eos_token_id = list(dict.fromkeys([tokenizer.eos_token_id, *eos]))
    if checkpoint is not None:
        model = PeftModel.from_pretrained(model, str(checkpoint), is_trainable=trainable, local_files_only=True)
    return model


def run_training(stage, dataset_dir, model_path, output_dir, *, source_checkpoint=None, smoke=False,
                 config=None, extra_source_files=()):
    settings = training_settings(config)
    if stage == "grpo" and source_checkpoint is None:
        raise ValueError("GRPO requires a selected SFT checkpoint")
    if stage == "sft" and source_checkpoint is not None:
        raise ValueError("SFT starts from the original 9B checkpoint")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    old_handler = signal.getsignal(signal.SIGALRM)
    old_timer = signal.getitimer(signal.ITIMER_REAL)

    def timed_out(signum, frame):
        raise TimeoutError("Training exceeded its wall-clock budget")

    signal.signal(signal.SIGALRM, timed_out)
    seconds = min(settings["wall_seconds"], old_timer[0]) if old_timer[0] else settings["wall_seconds"]
    signal.setitimer(signal.ITIMER_REAL, seconds)
    receipt = {
        "stage": stage,
        "status": "started",
        "smoke": smoke,
        "model_path": str(model_path),
        "source_checkpoint": str(source_checkpoint) if source_checkpoint else None,
        "dataset": str(Path(dataset_dir).resolve()),
        "settings": settings,
    }
    try:
        receipt["source_version"] = snapshot_source(output, settings, extra_files=extra_source_files)
        splits = load_training_splits(dataset_dir, smoke=smoke)
        os.environ["CUDA_VISIBLE_DEVICES"] = "1"
        from transformers import AutoTokenizer, set_seed

        tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
        tokenizer.pad_token = tokenizer.pad_token or tokenizer.eos_token
        rows = splits["train"]
        tokenized = prepare_training_rows(rows, tokenizer, settings)
        if stage == "sft":
            receipt["train_token_lengths"] = {
                "max_total": max(len(row["input_ids"]) for row in tokenized),
                "max_supervised": max(len(row["labels"]) - row["labels"].count(-100) for row in tokenized),
            }
        validation = None
        functional_validation = None
        if stage == "sft" and settings["sft_selection"] == "validation_loss":
            validation = prepare_training_rows(splits["validation"], tokenizer, settings)
            manifest = json.loads((Path(dataset_dir) / "dataset.json").read_text())
            if manifest.get("schema") == "ds-editor-sft-validation-v1":
                rows_passed = [row for row in splits["validation"] if row.get("teacher_functional_pass") is True]
                if len(splits["validation"]) != 12 or len(rows_passed) != 6 or any(
                    type(row.get("teacher_functional_pass")) is not bool for row in splits["validation"]
                ):
                    raise ValueError("Combined validation requires 12 teacher edits and 6 functional passes")
                functional_validation = prepare_training_rows(rows_passed, tokenizer, settings)
                receipt["validation_group_counts"] = {"all": 12, "functional": 6}
            if smoke:
                validation = validation[:1]
                if functional_validation is not None:
                    functional_validation = functional_validation[:1]
        if smoke:
            rows, tokenized = rows[:1], tokenized[:1]

        import torch
        from peft import LoraConfig

        from datasets import Dataset

        set_seed(42)
        args = training_arguments(
            stage,
            output,
            smoke=smoke,
            max_length=settings["max_length"],
            max_completion_length=settings["max_completion_length"],
            sft_selection=settings["sft_selection"],
            num_train_epochs=settings["num_train_epochs"],
            grouped_validation=functional_validation is not None,
        )
        model = load_model(model_path, checkpoint=source_checkpoint, trainable=stage == "grpo")
        model.config.use_cache = False
        if stage == "sft":
            from trl import SFTConfig, SFTTrainer

            trainer = SFTTrainer(
                model=model,
                args=SFTConfig(**args),
                train_dataset=Dataset.from_list(tokenized),
                eval_dataset=(
                    {"all": Dataset.from_list(validation), "functional": Dataset.from_list(functional_validation)}
                    if functional_validation is not None
                    else Dataset.from_list(validation) if validation is not None else None
                ),
                processing_class=tokenizer,
                peft_config=LoraConfig(
                    r=16, lora_alpha=32, lora_dropout=0.05, target_modules="all-linear", task_type="CAUSAL_LM"
                ),
            )
            batch = trainer.data_collator([tokenized[0]])
            labels = batch["labels"][0].tolist()
            if labels != tokenized[0]["labels"]:
                raise ValueError("SFT collator changed the supervised token mask")
            receipt["mask_check"] = {"masked": labels.count(-100), "supervised": len(labels) - labels.count(-100)}
        else:
            from trl import GRPOConfig, GRPOTrainer

            from .reward import grpo_reward

            prompt_limit = settings["max_length"] - settings["max_completion_length"]
            if any(item["labels"].count(-100) > prompt_limit for item in tokenized):
                raise ValueError("GRPO input exceeds the shared dataset prompt length limit")
            trainer = GRPOTrainer(
                model=model,
                args=GRPOConfig(**args),
                train_dataset=Dataset.from_list([{"prompt": row["prompt"]} for row in rows]),
                processing_class=tokenizer,
                reward_funcs=grpo_reward,
            )
        before = {
            name: parameter.detach().cpu().clone()
            for name, parameter in trainer.model.named_parameters()
            if parameter.requires_grad
        }
        result = trainer.train()
        changed = sum(
            not torch.equal(before[name], parameter.detach().cpu())
            for name, parameter in trainer.model.named_parameters()
            if name in before
        )
        final = output / "final"
        trainer.save_model(str(final))
        tokenizer.save_pretrained(final)
        trainer.save_state()
        receipt.update(
            optimizer_steps=trainer.state.global_step,
            changed_parameter_tensors=changed,
            train_metrics=result.metrics,
            log_history=trainer.state.log_history,
            checkpoints=[
                str(path)
                for path in sorted(output.glob("checkpoint-*"), key=lambda path: int(path.name.rsplit("-", 1)[1]))
            ],
            final_checkpoint=str(final),
        )
        if validation is not None:
            best = trainer.state.best_model_checkpoint
            loss = trainer.state.best_metric
            if best not in receipt["checkpoints"] or loss is None or not math.isfinite(loss):
                raise RuntimeError("SFT did not save a checkpoint with a finite validation loss")
            receipt.update(best_checkpoint=best, best_validation_loss=loss)
        del before, trainer, model
        gc.collect()
        torch.cuda.empty_cache()
        reloaded = load_model(model_path, checkpoint=final)
        receipt["adapter_reloaded"] = bool(reloaded.peft_config)
        del reloaded
        gc.collect()
        torch.cuda.empty_cache()
        if receipt["optimizer_steps"] < 1:
            raise RuntimeError("Trainer completed without an optimizer step")
        receipt["status"] = "completed"
        return receipt
    except Exception as error:
        receipt.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        if old_timer[0]:
            remaining = max(0.001, old_timer[0] - (time.monotonic() - started))
            signal.setitimer(signal.ITIMER_REAL, remaining, old_timer[1])
        receipt["wall_seconds"] = time.monotonic() - started
        (output / "training.json").write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")


def train_and_select(stage, dataset_dir, model_path, output_dir, *, source_checkpoint=None, smoke=False, config=None):
    settings = training_settings(config)
    output = Path(output_dir)
    started = time.monotonic()
    with wall_budget(settings["wall_seconds"]):
        training = run_training(
            stage, dataset_dir, model_path, output, source_checkpoint=source_checkpoint, smoke=smoke, config=settings
        )
        if stage == "sft" and settings["sft_selection"] == "validation_loss":
            result = {
                "status": "smoke_passed" if smoke else "completed",
                "partial": smoke,
                "selected_checkpoint": None if smoke else training["best_checkpoint"],
                "smoke_candidate": training["best_checkpoint"] if smoke else None,
                "validation_loss": training["best_validation_loss"],
                "training": training,
                "wall_seconds": time.monotonic() - started,
            }
            (output / "selected.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
            return result

        from experiments.RL.common.models import model_service

        from .evaluate import evaluate_checkpoint, review_evaluation, select_best

        evaluations = []
        for checkpoint in training["checkpoints"]:
            destination = output / "validation" / Path(checkpoint).name
            result = evaluate_checkpoint(
                checkpoint,
                dataset_dir,
                destination,
                base_model_path=model_path,
                limit=1 if smoke else None,
                max_length=settings["max_length"],
                max_completion_length=settings["max_completion_length"],
            )
            evaluations.append((destination, result))
        needs_review = any(
            prediction["structure"]["passed"] for _, result in evaluations for prediction in result["predictions"]
        )
        service_context = (
            model_service("qwen", {"qwen": "Qwen3.8-27B"}, output, "review", request_timeout_seconds=600)
            if needs_review
            else nullcontext(None)
        )
        with service_context as service:
            reviewed = [review_evaluation(path, service.complete if service else None) for path, _ in evaluations]
        chosen = select_best(reviewed)
        result = {
            "status": "smoke_passed" if smoke else "completed",
            "partial": smoke,
            "selected_checkpoint": None if smoke else chosen["checkpoint"],
            "smoke_candidate": chosen["checkpoint"] if smoke else None,
            "validation": [{key: value for key, value in item.items() if key != "predictions"} for item in reviewed],
            "training": training,
            "wall_seconds": time.monotonic() - started,
        }
        (output / "selected.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("count-tokens", "check-sft-data", "sft", "grpo"))
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--dataset-dir", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--source-checkpoint", type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.command == "check-sft-data":
        if args.dataset_dir is None:
            parser.error("Data check requires --dataset-dir")
        config = json.loads(args.config.read_text())["training"] if args.config else None
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
        print(json.dumps(check_sft_data(args.dataset_dir, args.model_path, config), ensure_ascii=False))
        return
    if args.command != "count-tokens":
        if args.dataset_dir is None or args.output_dir is None:
            parser.error("Training requires --dataset-dir and --output-dir")
        config = json.loads(args.config.read_text())["training"] if args.config else None
        result = train_and_select(
            args.command,
            args.dataset_dir,
            args.model_path,
            args.output_dir,
            source_checkpoint=args.source_checkpoint,
            smoke=args.smoke,
            config=config,
        )
        print(json.dumps(result, ensure_ascii=False))
        return
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(args.model_path, local_files_only=True)
    request = json.load(sys.stdin)
    samples = request if isinstance(request, list) else [request]
    result = []
    for row in samples:
        prefix, full = _tokens(row["prompt"], row["completion"], tokenizer)
        result.append({"prompt": len(prefix), "completion": len(full) - len(prefix), "total": len(full)})
    print(json.dumps(result if isinstance(request, list) else result[0]))


if __name__ == "__main__":
    main()
