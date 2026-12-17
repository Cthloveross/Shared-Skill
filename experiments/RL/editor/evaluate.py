"""Generate held-out answers before reading reference answers or starting the reviewer."""

from __future__ import annotations

import argparse
import gc
import json
import os
from pathlib import Path

from .train import load_model, load_rows, render_prompt, snapshot_source, wall_budget


def aggregate_scores(predictions, *, planned):
    rewards = [row["rule"]["reward"] for row in predictions]
    reviews = [row.get("review", {}) for row in predictions]
    scored = [
        row
        for row in reviews
        if row.get("status") not in {None, "unknown"}
        and type(row.get("fact_preservation")) is int
        and type(row.get("coherence")) is int
    ]
    return {
        "planned": planned,
        "reported": len(predictions),
        "missing": planned - len(predictions),
        "accepted_rate": sum(
            row["structure"]["passed"] and row.get("review", {}).get("accepted", False) for row in predictions
        )
        / planned
        if planned
        else None,
        "all_passed_rate": sum(row["rule"]["all_passed"] for row in predictions) / planned if planned else None,
        "rule_mean": sum(rewards) / len(rewards) if rewards else None,
        "review_unknown": len(reviews) - len(scored),
        "review_mean": sum(row["fact_preservation"] + row["coherence"] for row in scored) / (2 * len(scored))
        if scored
        else None,
        "truncated": sum(row.get("truncated", False) for row in predictions),
    }


def select_best(evaluations):
    if not evaluations:
        raise ValueError("No evaluated checkpoints")
    for row in evaluations:
        if row.get("split") != "validation":
            raise ValueError("Checkpoint selection requires validation results")
        if row.get("missing") or row.get("review_unknown") or row.get("review_mean") is None:
            raise ValueError("Checkpoint selection requires complete outputs and review")
    return max(
        evaluations,
        key=lambda row: (
            row["accepted_rate"],
            row["review_mean"],
            row["rule_mean"],
            -row["step"],
        ),
    )


def _save(output, result):
    (output / "evaluation.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")


def generate_answer(model, tokenizer, messages, *, task_id, max_length, max_completion_length):
    """Generate from the public prompt and report whether decoding reached a stop token."""
    import torch

    prompt = render_prompt(messages, tokenizer)
    inputs = tokenizer(prompt, add_special_tokens=False, return_tensors="pt").to(model.device)
    prompt_length = inputs["input_ids"].shape[1]
    available = min(max_completion_length, max_length - prompt_length)
    if available < 1:
        raise ValueError(f"Sample {task_id} exceeds generation length")
    with torch.inference_mode():
        generated = model.generate(
            **inputs,
            do_sample=False,
            max_new_tokens=available,
            use_cache=True,
            pad_token_id=tokenizer.pad_token_id,
        )
    generated_ids = generated[0, prompt_length:].tolist()
    stop_ids = model.generation_config.eos_token_id
    stop_ids = stop_ids if isinstance(stop_ids, list) else [stop_ids]
    truncated = not generated_ids or generated_ids[-1] not in stop_ids
    completion = tokenizer.decode(generated_ids, skip_special_tokens=True)
    return completion, truncated, len(generated_ids)


def evaluate_checkpoint(
    checkpoint,
    dataset_dir,
    output_dir,
    *,
    split="validation",
    base_model_path=None,
    review=None,
    limit=None,
    max_length=16384,
    max_completion_length=8192,
):
    if split not in {"validation", "test"}:
        raise ValueError("Evaluation requires validation or test")
    output = Path(output_dir)
    output.mkdir(parents=True, exist_ok=False)
    source_version = snapshot_source(
        output,
        {"split": split, "limit": limit, "max_length": max_length, "max_completion_length": max_completion_length},
    )
    os.environ["CUDA_VISIBLE_DEVICES"] = "1"
    import torch
    from transformers import AutoTokenizer

    from .reward import check_structure, score_completion

    rows = load_rows(dataset_dir, split)
    if limit is not None:
        if limit < 1:
            raise ValueError("Evaluation limit must be positive")
        rows = rows[:limit]
    checkpoint = Path(checkpoint)
    adapter = checkpoint if (checkpoint / "adapter_config.json").is_file() else None
    model_path = base_model_path or checkpoint
    tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
    model = load_model(model_path, checkpoint=adapter)
    model.eval()
    model.config.use_cache = True
    result = {
        "checkpoint": str(checkpoint),
        "dataset": str(Path(dataset_dir).resolve()),
        "split": split,
        "step": int(checkpoint.name[11:]) if checkpoint.name.startswith("checkpoint-") else 0,
        "status": "generating",
        "source_version": source_version,
        "predictions": [],
    }
    try:
        for row in rows:
            # Only the registered prompt is passed to generation.
            completion, truncated, token_count = generate_answer(
                model, tokenizer, row["prompt"], task_id=row["task_id"],
                max_length=max_length, max_completion_length=max_completion_length,
            )
            structure = check_structure(row, completion)
            rule = score_completion(row, completion)
            if truncated:
                structure.update(passed=False, status="invalid", reason="Generation was truncated")
                rule.update(reward=0.0, all_passed=False, status="invalid", reason="Generation was truncated")
            result["predictions"].append(
                {
                    "task_id": row["task_id"],
                    "completion": completion,
                    "truncated": truncated,
                    "tokens": token_count,
                    "structure": structure,
                    "rule": rule,
                }
            )
            _save(output, result)
    finally:
        del model
        gc.collect()
        torch.cuda.empty_cache()
    result.update(aggregate_scores(result["predictions"], planned=len(rows)), status="awaiting_review")
    _save(output, result)
    if review is not None:
        return review_evaluation(output, review)
    return result


def review_evaluation(output_dir, complete):
    from .reward import review_completion

    output = Path(output_dir)
    result = json.loads((output / "evaluation.json").read_text())
    source = {row["task_id"]: row for row in load_rows(result["dataset"], result["split"])}
    for prediction in result["predictions"]:
        if "review" not in prediction:
            if not prediction["structure"]["passed"]:
                prediction["review"] = {
                    "status": "completed",
                    "fact_preservation": 0,
                    "coherence": 0,
                    "accepted": False,
                    "review_source": "structure",
                    "reason": prediction["structure"]["reason"],
                }
            else:
                prediction["review"] = review_completion(
                    source[prediction["task_id"]],
                    prediction["completion"],
                    complete,
                )
                prediction["review"]["review_source"] = "model"
            _save(output, result)
    result.update(aggregate_scores(result["predictions"], planned=result["planned"]))
    result["status"] = "completed" if not result["missing"] and not result["review_unknown"] else "incomplete"
    _save(output, result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset-dir", required=True, type=Path)
    parser.add_argument("--model-path", required=True, type=Path)
    parser.add_argument("--checkpoint", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--split", choices=("validation", "test"), default="validation")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--review-only", action="store_true")
    args = parser.parse_args()
    settings = json.loads(args.config.read_text())["training"]
    from experiments.RL.common.models import model_service

    with wall_budget(settings["wall_seconds"]):
        if not args.review_only:
            evaluate_checkpoint(
                args.checkpoint,
                args.dataset_dir,
                args.output_dir,
                split=args.split,
                base_model_path=args.model_path,
                limit=args.limit,
                max_length=settings["max_length"],
                max_completion_length=settings["max_completion_length"],
            )
        with model_service(
            "qwen", {"qwen": "Qwen3.8-27B"}, args.output_dir, "review", request_timeout_seconds=600
        ) as reviewer:
            result = review_evaluation(args.output_dir, reviewer.complete)
    print(json.dumps({key: value for key, value in result.items() if key != "predictions"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
