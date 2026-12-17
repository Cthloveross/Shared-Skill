"""A generated 12-task checkpoint can use the original follow-up split for scoring."""

from __future__ import annotations

import json

import pytest

from experiments.RL.editor import score_ds_v3


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")


def test_generated_twelve_preflight_keeps_original_validation_and_test_pairs(tmp_path, monkeypatch):
    monkeypatch.setattr(score_ds_v3, "ROOT", tmp_path)
    run_id = "rl-six-epoch-01"
    dataset = tmp_path / "datasets/synthetic/rl-six-epoch-01-sft"
    source_dataset = tmp_path / "datasets/synthetic/source-tasks"
    followups = tmp_path / "datasets/synthetic/followup-tasks"
    checkpoint = tmp_path / "evidence/RL" / run_id / "sft/checkpoint-11"
    generation = tmp_path / "evidence/RL" / run_id / "generation/checkpoint-11/evaluation.json"
    publication = tmp_path / "datasets/synthetic/rl-six-epoch-01-checkpoint-11-generated"
    _write(checkpoint / "adapter_config.json", {})
    _write(checkpoint.parent / "training.json", {
        "status": "completed", "dataset": str(dataset), "checkpoints": [str(checkpoint)],
    })

    rows, predictions, sources, followup_rows = [], [], {}, {}
    for split in ("validation", "test"):
        for index in range(6):
            task_id = f"{split}-{index}"
            skill_id = f"skill-{index}"
            prompt = [{"role": "system", "content": "writer"}, {"role": "user", "content": task_id}]
            rows.append({"task_id": task_id, "task_family_id": task_id, "skill_id": skill_id,
                         "split": "validation", "source_split": split, "prompt": prompt,
                         "completion": "teacher"})
            predictions.append({"task_id": task_id, "completion": f"generated-{task_id}",
                                "truncated": False, "structure": {"passed": True}})
            source = {"task_id": task_id, "task_family_id": task_id, "skill_id": skill_id,
                      "split": split, "execution_path": f"source/{task_id}/execution.json",
                      "task_path": f"source/{task_id}/task.json"}
            sources[task_id] = (source, {"task_id": task_id}, {})
            followup_id = f"followup-{task_id}"
            followup_rows[followup_id] = {"task_id": followup_id, "skill_id": skill_id,
                                          "split": split, "task_path": f"followup/{followup_id}.json"}
            _write(tmp_path / f"followup/{followup_id}.json", {"task_id": followup_id})

    dataset.mkdir(parents=True)
    (dataset / "validation.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    _write(generation, {"status": "awaiting_review", "checkpoint": str(checkpoint),
                        "dataset": str(dataset), "split": "validation", "predictions": predictions})
    monkeypatch.setattr(score_ds_v3, "source_records", lambda _dataset, selected_task_ids: [
        sources[task_id] for task_id in selected_task_ids
    ])
    monkeypatch.setattr(score_ds_v3, "_task_rows", lambda *_args, **_kwargs: followup_rows)
    monkeypatch.setattr(score_ds_v3, "require_review", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(score_ds_v3, "editor_input", lambda task, _execution, _prompt: rows_by_id[task["task_id"]]["prompt"])
    monkeypatch.setattr(score_ds_v3, "assess_task_pair", lambda *_args: {"status": "pass"})
    monkeypatch.setattr(score_ds_v3, "check_candidate_v3", lambda *_args: {
        "passed": True, "source_fidelity": {"passed": True},
    })
    rows_by_id = {row["task_id"]: row for row in rows}
    for index in range(6):
        followup_rows[f"unused-train-{index}"] = {"task_id": f"unused-train-{index}",
                                                   "skill_id": f"skill-{index}", "split": "train"}

    candidate_path = score_ds_v3.publish_generated_twelve(
        training_run_id=run_id, checkpoint=checkpoint, dataset_dir=dataset,
        generation_path=generation, source_dataset=source_dataset, destination=publication,
    )
    assert candidate_path == publication / "candidates.jsonl"
    candidates = [json.loads(line) for line in candidate_path.read_text().splitlines()]
    assert all(row["source_fidelity"] == {"passed": True} for row in candidates)
    assert score_ds_v3.publish_generated_twelve(
        training_run_id=run_id, checkpoint=checkpoint, dataset_dir=dataset,
        generation_path=generation, source_dataset=source_dataset, destination=publication,
    ) == candidate_path

    checked = score_ds_v3.preflight(
        candidates_path=candidate_path,
        source_dataset=source_dataset,
        followup_dataset=followups,
    )
    assert checked["counts"] == {"train": 0, "validation": 6, "test": 6}
    assert {row["task_id"]: row["split"] for row in checked["candidates"]} == {
        row["task_id"]: row["source_split"] for row in rows
    }
    assert len(checked["followups"]) == 12

    checked_one = score_ds_v3.preflight(
        candidates_path=candidate_path,
        source_dataset=source_dataset,
        followup_dataset=followups,
        candidate_id=candidates[0]["id"],
    )
    assert len(checked_one["candidates"]) == 1

    candidates[0]["split"] = "test"
    candidates[6]["split"] = "validation"
    (publication / "candidates.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in candidates))
    with pytest.raises(ValueError, match="split"):
        score_ds_v3.preflight(
            candidates_path=publication / "candidates.jsonl",
            source_dataset=source_dataset,
            followup_dataset=followups,
        )
