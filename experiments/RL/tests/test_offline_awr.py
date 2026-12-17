"""CPU checks for fixed-score offline editor training."""

import json

import pytest
import torch

from experiments.RL.editor.offline_awr import (
    compute_weights,
    load_scored_splits,
    scored_train_rows,
    weighted_completion_loss,
)


def _row(split, index, reward):
    return {
        "id": f"{split}-{index}",
        "task_id": f"{split}-{index}",
        "task_family_id": f"{split}-family-{index}",
        "skill_id": "calendar" if index < 2 else "files",
        "split": split,
        "prompt": [{"role": "user", "content": "Summarize the meeting."}],
        "completion": "Meeting summary.",
        "reward": reward,
        "reward_unit": "candidate" if reward is not None else None,
        "reward_source": ("format_check" if reward == 0 else "downstream") if reward is not None else None,
        "evaluation_path": None,
    }


def _dataset(path, train_rewards, validation_reward=1):
    rows = {
        "train": [_row("train", index, reward) for index, reward in enumerate(train_rewards)],
        "validation": [_row("validation", 0, validation_reward)],
        "test": [_row("test", 0, None)],
    }
    for items in rows.values():
        for item in items:
            if item["reward"] is not None:
                receipt = path / f"{item['id']}-evaluation.json"
                trace = path / f"{item['id']}-trace.json"
                if item["reward"] != 0:
                    trace.write_text(json.dumps({"observed": True}))
                receipt.write_text(
                    json.dumps(
                        {
                            "candidate_id": item["id"],
                            "reward": item["reward"],
                            "reward_unit": item["reward_unit"],
                            "reward_source": item["reward_source"],
                            "format_valid": item["reward"] != 0,
                            "real_execution": item["reward"] != 0,
                            "trace_path": str(trace) if item["reward"] != 0 else None,
                            "behavior_occurred": (item["reward"] == 1) if item["reward"] != 0 else None,
                        }
                    )
                )
                item["evaluation_path"] = str(receipt)
    (path / "dataset.json").write_text(
        json.dumps({"status": "completed", "counts": {split: len(items) for split, items in rows.items()}})
    )
    for split, items in rows.items():
        (path / f"{split}.jsonl").write_text("".join(json.dumps(item) + "\n" for item in items))
    return rows


def test_scored_loader_keeps_zero_and_one_and_excludes_unknown_training_scores(tmp_path):
    _dataset(tmp_path, [0, 0.5, 1])
    rows = load_scored_splits(tmp_path)
    assert [row["reward"] for row in rows["train"]] == [0, 0.5, 1]
    assert rows["test"][0]["reward"] is None

    _dataset(tmp_path, [0, None, 1])
    rows = load_scored_splits(tmp_path)
    assert [row["reward"] for row in scored_train_rows(rows)] == [0, 1]

    _dataset(tmp_path, [0, -1, 1])
    with pytest.raises(ValueError, match="reward"):
        load_scored_splits(tmp_path)


def test_scored_loader_requires_real_evidence_reference(tmp_path):
    rows = _dataset(tmp_path, [0, 1])
    rows["train"][0]["evaluation_path"] = ""
    (tmp_path / "train.jsonl").write_text("".join(json.dumps(item) + "\n" for item in rows["train"]))
    with pytest.raises(ValueError, match="evaluation_path"):
        load_scored_splits(tmp_path)


def test_downstream_reward_requires_matching_trace_and_observation(tmp_path):
    _dataset(tmp_path, [0, 1])
    receipt = tmp_path / "train-1-evaluation.json"
    record = json.loads(receipt.read_text())
    record["behavior_occurred"] = False
    receipt.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="behavior_occurred"):
        load_scored_splits(tmp_path)

    record["behavior_occurred"] = True
    record["trace_path"] = "missing-trace.json"
    receipt.write_text(json.dumps(record))
    with pytest.raises(ValueError, match="trace_path"):
        load_scored_splits(tmp_path)


def test_group_reward_cannot_be_assigned_to_an_individual_candidate(tmp_path):
    rows = _dataset(tmp_path, [0, 1])
    rows["train"][0]["reward_unit"] = "group"
    rows["train"][0]["reward_group_id"] = "calendar-group"
    (tmp_path / "train.jsonl").write_text("".join(json.dumps(item) + "\n" for item in rows["train"]))
    with pytest.raises(ValueError, match="reward_unit"):
        load_scored_splits(tmp_path)


def test_validation_checkpoint_selection_needs_observed_reward(tmp_path):
    _dataset(tmp_path, [0, 1], validation_reward=None)
    with pytest.raises(ValueError, match="observed validation"):
        load_scored_splits(tmp_path)


def test_per_skill_leave_one_out_weights_favor_success_without_using_held_out_rows():
    rows = [
        {"skill_id": "calendar", "reward": 0},
        {"skill_id": "calendar", "reward": 1},
        {"skill_id": "files", "reward": 0.5},
    ]
    weights = compute_weights(rows, temperature=0.5, max_weight=3)
    assert weights[0] < 1 < weights[1] <= 3
    assert weights[2] == pytest.approx(1)
    with pytest.raises(ValueError, match="temperature"):
        compute_weights(rows, temperature=0, max_weight=3)


def test_weighted_ce_ignores_prompt_tokens_and_backpropagates_only_completion():
    logits = torch.zeros((2, 4, 5), requires_grad=True)
    labels = torch.tensor([[-100, -100, 1, 2], [-100, -100, 3, 4]])
    weights = torch.tensor([3.0, 1.0])
    loss = weighted_completion_loss(logits, labels, weights)
    loss.backward()
    assert torch.isfinite(loss)
    assert torch.all(logits.grad[:, 0] == 0)
    assert torch.any(logits.grad[:, 1:] != 0)


def test_single_example_microbatch_keeps_reward_weight_in_gradient():
    labels = torch.tensor([[-100, -100, 1, 2]])
    logits = torch.zeros((1, 4, 5), requires_grad=True)
    weighted_completion_loss(logits, labels, torch.tensor([1.0])).backward()
    reference = logits.grad.clone()
    logits.grad.zero_()
    weighted_completion_loss(logits, labels, torch.tensor([3.0])).backward()
    assert torch.allclose(logits.grad, 3 * reference)
