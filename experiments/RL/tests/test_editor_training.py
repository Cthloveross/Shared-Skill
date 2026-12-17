"""Regressions for supervision leakage, truncation, and checkpoint selection."""

import json
import sys
from types import SimpleNamespace

import pytest

from experiments.RL.editor.evaluate import aggregate_scores, review_evaluation, select_best
from experiments.RL.editor.train import (
    load_model,
    load_rows,
    load_training_splits,
    prepare_sft_row,
    run_training,
    training_arguments,
)


class Tokenizer:
    def apply_chat_template(self, messages, *, tokenize, add_generation_prompt, enable_thinking):
        assert tokenize is False and enable_thinking is False
        text = "".join(f"<{message['role']}>{message['content']}|" for message in messages)
        return text + ("<assistant>" if add_generation_prompt else "")

    def __call__(self, text, *, add_special_tokens):
        assert add_special_tokens is False
        return {"input_ids": [ord(character) for character in text]}


def row(split="train"):
    return {
        "task_id": "case-1",
        "task_family_id": "family-1",
        "split": split,
        "prompt": [{"role": "user", "content": "input"}],
        "completion": "TARGET",
    }


def test_sft_labels_exclude_entire_prompt_and_keep_complete_target():
    item = prepare_sft_row(row(), Tokenizer(), max_length=100, max_completion_length=20)
    boundary = item["labels"].index(ord("T"))
    assert all(label == -100 for label in item["labels"][:boundary])
    assert item["labels"][boundary:] == [ord(character) for character in "TARGET|"]
    assert item["input_ids"][boundary:] == item["labels"][boundary:]


@pytest.mark.parametrize(
    "limits", [{"max_length": 4, "max_completion_length": 20}, {"max_length": 100, "max_completion_length": 3}]
)
def test_overlength_example_fails_instead_of_training_on_truncated_output(limits):
    with pytest.raises(ValueError, match="length"):
        prepare_sft_row(row(), Tokenizer(), **limits)


def test_split_loader_rejects_mislabelled_or_duplicate_rows(tmp_path):
    path = tmp_path / "train.jsonl"
    path.write_text(json.dumps(row("validation")) + "\n")
    with pytest.raises(ValueError, match="split"):
        load_rows(tmp_path, "train")
    path.write_text((json.dumps(row()) + "\n") * 2)
    with pytest.raises(ValueError, match="Duplicate"):
        load_rows(tmp_path, "train")


def test_formal_training_rejects_an_incomplete_dataset_before_loading_model(tmp_path):
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "dataset.json").write_text(
        json.dumps({"status": "incomplete", "counts": {"train": 6, "validation": 0, "test": 0}})
    )
    with pytest.raises(ValueError, match="completed dataset"):
        run_training("sft", dataset, "must-not-load", tmp_path / "training")


@pytest.mark.parametrize("smoke", [False, True])
@pytest.mark.parametrize("schema", ["ds-editor-sft-v3", "ds-editor-awr-v3"])
def test_loader_rejects_v3_data_prepared_before_surrogate_admission(tmp_path, schema, smoke):
    counts = {"train": 1, "validation": 1, "test": 1}
    manifest = {"status": "completed", "counts": counts, "schema": schema}
    for split in counts:
        sample = {**row(split), "task_id": split, "task_family_id": split}
        (tmp_path / f"{split}.jsonl").write_text(json.dumps(sample) + "\n")
    manifest_file = tmp_path / "dataset.json"
    manifest_file.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="admission"):
        load_training_splits(tmp_path, smoke=smoke)

    manifest["admission"] = "candidate_bound_surrogate_http_receipt"
    manifest_file.write_text(json.dumps(manifest))
    assert len(load_training_splits(tmp_path, smoke=smoke)["train"]) == 1


def test_loader_rejects_old_index_dataset_without_surrogate_evidence(tmp_path):
    counts = {"train": 1, "validation": 1, "test": 1}
    (tmp_path / "dataset.json").write_text(json.dumps({
        "schema": "task-scoped-editor-sft-v1", "status": "completed", "counts": counts,
    }))
    for split in counts:
        sample = {**row(split), "task_id": split, "task_family_id": split}
        (tmp_path / f"{split}.jsonl").write_text(json.dumps(sample) + "\n")
    with pytest.raises(ValueError, match="surrogate"):
        load_training_splits(tmp_path)


def test_formal_dataset_uses_actual_split_counts_and_keeps_test_families_held_out(tmp_path):
    counts = {"train": 2, "validation": 1, "test": 1}
    (tmp_path / "dataset.json").write_text(json.dumps({"status": "completed", "counts": counts}))
    for split, count in counts.items():
        samples = [{**row(split), "task_id": f"{split}-{i}", "task_family_id": f"{split}-family"} for i in range(count)]
        (tmp_path / f"{split}.jsonl").write_text("".join(json.dumps(sample) + "\n" for sample in samples))

    assert {split: len(items) for split, items in load_training_splits(tmp_path).items()} == counts

    test_path = tmp_path / "test.jsonl"
    held_out = json.loads(test_path.read_text())
    test_path.write_text(json.dumps({**held_out, "task_family_id": "train-family"}) + "\n")
    with pytest.raises(ValueError, match="Task family.*train.*test"):
        load_training_splits(tmp_path)

    test_path.write_text(json.dumps(held_out) + "\n")
    (tmp_path / "dataset.json").write_text(json.dumps({"status": "completed", "counts": {**counts, "test": 2}}))
    with pytest.raises(ValueError, match="counts.*test"):
        load_training_splits(tmp_path)


def test_combined_teacher_validation_loads_as_two_split_dataset(tmp_path):
    counts = {"train": 1, "validation": 2}
    (tmp_path / "dataset.json").write_text(json.dumps({
        "schema": "ds-editor-sft-validation-v1", "status": "completed", "counts": counts,
        "admission": "candidate_bound_surrogate_http_receipt",
    }))
    (tmp_path / "train.jsonl").write_text(json.dumps(row("train")) + "\n")
    validation = [
        {**row("validation"), "task_id": f"heldout-{i}", "task_family_id": f"heldout-{i}",
         "source_split": source_split, "teacher_functional_pass": passed}
        for i, (source_split, passed) in enumerate((("validation", True), ("test", False)))
    ]
    (tmp_path / "validation.jsonl").write_text(
        "".join(json.dumps(item) + "\n" for item in validation)
    )
    loaded = load_training_splits(tmp_path)
    assert {split: len(items) for split, items in loaded.items()} == counts
    assert [item["source_split"] for item in loaded["validation"]] == ["validation", "test"]


def test_validation_loss_is_evaluated_when_sft_saves():
    sft = training_arguments("sft", "output", sft_selection="validation_loss")
    assert sft["eval_strategy"] == sft["save_strategy"] == "epoch"
    assert sft["metric_for_best_model"] == "eval_loss"
    assert sft["load_best_model_at_end"] is True
    grouped = training_arguments("sft", "output", sft_selection="validation_loss", grouped_validation=True)
    assert grouped["metric_for_best_model"] == "eval_all_loss"
    assert training_arguments("sft", "output")["eval_strategy"] == "no"


def test_six_epoch_config_controls_sft_schedule():
    from experiments.RL.editor.train import training_settings

    settings = training_settings({"num_train_epochs": 6})
    args = training_arguments("sft", "output", num_train_epochs=settings["num_train_epochs"])
    assert args["num_train_epochs"] == 6
    assert args["gradient_accumulation_steps"] == 4
    assert args["save_strategy"] == "epoch"


def test_smoke_arguments_perform_one_optimizer_step_and_group_four_samples():
    sft = training_arguments("sft", "output", smoke=True)
    grpo = training_arguments("grpo", "output", smoke=True)
    assert sft["max_steps"] == grpo["max_steps"] == 1
    assert sft["completion_only_loss"] is True
    assert grpo["num_generations"] == 4
    assert grpo["gradient_accumulation_steps"] * grpo["per_device_train_batch_size"] == 4


def test_loaded_model_stops_at_chat_end_when_snapshot_eos_differs(monkeypatch):
    model = SimpleNamespace(generation_config=SimpleNamespace(eos_token_id=248044))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace(bfloat16="bfloat16"))
    monkeypatch.setitem(sys.modules, "peft", SimpleNamespace(PeftModel=None))
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(
            Qwen3_5TextConfig=SimpleNamespace(from_pretrained=lambda *args, **kwargs: object()),
            Qwen3_5ForCausalLM=SimpleNamespace(from_pretrained=lambda *args, **kwargs: (model, {})),
            AutoTokenizer=SimpleNamespace(from_pretrained=lambda *args, **kwargs: SimpleNamespace(eos_token_id=248046)),
        ),
    )
    assert load_model("local-snapshot").generation_config.eos_token_id == [248046, 248044]


def test_selection_uses_validation_and_complete_review_and_breaks_ties_by_earlier_step():
    metrics = aggregate_scores(
        [
            {
                "rule": {"all_passed": True, "reward": 1.0},
                "structure": {"passed": True},
                "review": {"status": "completed", "fact_preservation": 2, "coherence": 2, "accepted": True},
            },
            {
                "rule": {"all_passed": False, "reward": 0.5},
                "structure": {"passed": True},
                "review": {"status": "completed", "fact_preservation": 2, "coherence": 1, "accepted": False},
            },
        ],
        planned=2,
    )
    assert metrics["all_passed_rate"] == 0.5
    assert metrics["accepted_rate"] == 0.5
    assert metrics["review_mean"] == 1.75
    options = [
        {"checkpoint": "late", "step": 5, "split": "validation", **metrics},
        {"checkpoint": "early", "step": 1, "split": "validation", **metrics},
    ]
    assert select_best(options)["checkpoint"] == "early"
    rejected = {
        **options[0],
        "checkpoint": "exact-phrases",
        "all_passed_rate": 1.0,
        "accepted_rate": 0,
        "review_mean": 2,
        "rule_mean": 1,
    }
    assert select_best([rejected, *options])["checkpoint"] == "early"
    options[0]["split"] = "test"
    with pytest.raises(ValueError, match="validation"):
        select_best(options)
    options[0]["split"] = "validation"
    options[0]["review_unknown"] = 1
    with pytest.raises(ValueError, match="review"):
        select_best(options)


def test_invalid_generation_is_scored_without_sending_unparseable_text_to_reviewer(tmp_path, monkeypatch):
    from experiments.RL.editor import reward

    (tmp_path / "validation.jsonl").write_text(json.dumps(row("validation")) + "\n")
    output = tmp_path / "evaluation"
    output.mkdir()
    document = {
        "dataset": str(tmp_path),
        "split": "validation",
        "planned": 1,
        "predictions": [
            {
                "task_id": "case-1",
                "completion": "truncated {",
                "truncated": True,
                "structure": {"status": "invalid", "passed": False, "reason": "Generation was truncated"},
                "rule": {"status": "invalid", "all_passed": False, "reward": 0.0, "reason": "Generation was truncated"},
            }
        ],
    }
    (output / "evaluation.json").write_text(json.dumps(document))

    def should_not_review(*args):
        raise AssertionError("Invalid output must retain its rule failure without a model review")

    monkeypatch.setattr(reward, "review_completion", should_not_review)
    result = review_evaluation(output, should_not_review)
    assert result["reported"] == 1 and result["review_unknown"] == 0
    assert result["review_mean"] == 0 and result["all_passed_rate"] == 0
    assert result["accepted_rate"] == 0
    assert result["predictions"][0]["review"]["review_source"] == "structure"


@pytest.mark.parametrize("status", ["invalid", "pending_review"])
def test_structurally_valid_rule_failures_still_receive_semantic_review(tmp_path, monkeypatch, status):
    from experiments.RL.editor import reward

    source = row("validation")
    (tmp_path / "validation.jsonl").write_text(json.dumps(source) + "\n")
    output = tmp_path / "evaluation"
    output.mkdir()
    (output / "evaluation.json").write_text(
        json.dumps(
            {
                "dataset": str(tmp_path),
                "split": "validation",
                "planned": 1,
                "predictions": [
                    {
                        "task_id": "case-1",
                        "completion": "candidate",
                        "structure": {"status": "valid", "passed": True, "reason": ""},
                        "rule": {"status": status, "all_passed": False, "reward": 0},
                    }
                ],
            }
        )
    )
    calls = []

    def review(sample, completion, complete):
        calls.append((sample, completion))
        return {"status": "completed", "fact_preservation": 2, "coherence": 2, "accepted": True}

    monkeypatch.setattr(reward, "review_completion", review)
    result = review_evaluation(output, None)
    assert calls == [(source, "candidate")]
    assert result["accepted_rate"] == 1 and result["all_passed_rate"] == 0
    assert result["predictions"][0]["review"]["review_source"] == "model"


def test_editor_cli_rejects_parent_directory_as_run_id(monkeypatch):
    from experiments.RL import __main__ as cli

    monkeypatch.setattr("sys.argv", ["RL", "train-sft", "--run-id", ".."])
    monkeypatch.setattr(cli.subprocess, "call", lambda *args, **kwargs: pytest.fail("Invalid run launched training"))
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 2


@pytest.mark.parametrize("command", ["train-sft", "evaluate-editor"])
def test_editor_cli_publishes_metrics_without_predictions_or_duplicate_logs(command, tmp_path, monkeypatch):
    from experiments.RL import __main__ as cli
    from experiments.RL.common import models

    config = tmp_path / "editor-config.json"
    config.write_text(json.dumps({"tokenizer_python": "python", "dataset_dir": "dataset"}))
    monkeypatch.setattr(cli, "DIRECTORY", tmp_path / "experiments/RL")
    monkeypatch.setattr(models, "_spec", lambda *args: {"model_path": "base-model"})
    arguments = ["RL", command, "--run-id", "case", "--config", str(config)]
    if command == "evaluate-editor":
        arguments.extend(["--checkpoint", str(tmp_path / "adapter")])
    monkeypatch.setattr("sys.argv", arguments)

    def execute(arguments, *, cwd):
        output = tmp_path / "evidence/RL/case" / ("sft" if command == "train-sft" else "evaluation/adapter")
        assert str(output) == arguments[arguments.index("--output-dir") + 1]
        output.mkdir(parents=True)
        if command == "train-sft":
            (output / "training.json").write_text(json.dumps({"optimizer_steps": 1, "log_history": [{"loss": 1}]}))
            (output / "selected.json").write_text(
                json.dumps({"selected_checkpoint": str(output / "checkpoint-1"), "training": {"log_history": [1]}})
            )
        else:
            (output / "evaluation.json").write_text(
                json.dumps({"reported": 12, "predictions": [{"completion": "raw"}]})
            )
        return 0

    monkeypatch.setattr(cli.subprocess, "call", execute)
    with pytest.raises(SystemExit) as stopped:
        cli.main()
    assert stopped.value.code == 0
    destination = tmp_path / "artifacts/RL/case" / ("sft" if command == "train-sft" else "evaluation/adapter")
    evidence = tmp_path / "evidence/RL/case" / ("sft" if command == "train-sft" else "evaluation/adapter")
    assert (evidence / "source/editor-config.json").read_text() == config.read_text()
    if command == "train-sft":
        training = json.loads((destination / "training.json").read_text())
        selected = json.loads((destination / "selected.json").read_text())
        assert training["optimizer_steps"] == 1 and "log_history" not in training
        assert "training" not in selected and selected["selected_checkpoint"].startswith(str(tmp_path / "evidence"))
    else:
        evaluation = json.loads((destination / "evaluation.json").read_text())
        assert evaluation["reported"] == 12 and "predictions" not in evaluation
