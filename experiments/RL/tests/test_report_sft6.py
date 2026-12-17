"""A completed six-epoch report keeps the two validation denominators distinct."""

import json

from experiments.RL.editor.report_sft6 import render_report


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value) + "\n")


def test_report_does_not_call_declining_epoch_six_optimal(tmp_path):
    run_id = "new-sft"
    evidence = tmp_path / "evidence/RL" / run_id
    artifacts = tmp_path / "artifacts/RL" / run_id
    for name in ("base", "checkpoint-11", "checkpoint-22", "checkpoint-33"):
        _write(evidence / "loss/historical" / name / "evaluation.json", {
            "status": "completed", "all": {"count": 12, "mean_loss": 0.6},
            "functional": {"count": 6, "mean_loss": 0.5},
        })
    history = []
    for epoch in range(1, 7):
        for step in range((epoch - 1) * 11 + 1, epoch * 11 + 1):
            history.append({"step": step, "epoch": step / 11, "loss": 0.4 / epoch})
        history.append({"step": epoch * 11, "epoch": epoch,
                        "eval_all_loss": 0.5 / epoch, "eval_functional_loss": 0.4 / epoch})
    _write(evidence / "sft/training.json", {
        "status": "completed", "optimizer_steps": 66, "wall_seconds": 5000,
        "checkpoints": [str(evidence / "sft" / f"checkpoint-{i * 11}") for i in range(1, 7)],
        "log_history": history,
    })
    _write(artifacts / "summary.json", {
        "run_id": run_id, "status": "reporting", "config": "config.json", "wall_seconds": 8000,
        "anomalies": [], "wasted_resources": {"gpu_seconds": 0, "calls": 0, "tokens": 0},
    })
    candidates = []
    predictions = []
    cases = {}
    quality_id = f"{run_id}-checkpoint-66-quality"
    for i in range(12):
        task_id = f"task-{i}"
        candidate_id = f"candidate-{i}"
        receipt = tmp_path / "evidence/RL" / quality_id / "cases" / candidate_id / "reward.json"
        _write(receipt, {"task_score": 1.0, "format_valid": True})
        candidates.append({"id": candidate_id, "task_id": task_id,
                           "source_split": "validation" if i < 6 else "test",
                           "format_valid": True, "source_fidelity": {"passed": True}})
        predictions.append({"task_id": task_id, "completion": "edit", "truncated": False})
        cases[candidate_id] = {"status": "scored", "reward": 1,
                               "evaluation_path": str(receipt.relative_to(tmp_path))}
    candidates_path = tmp_path / "datasets/synthetic/generated/candidates.jsonl"
    candidates_path.parent.mkdir(parents=True)
    candidates_path.write_text("".join(json.dumps(item) + "\n" for item in candidates))
    _write(evidence / "generation/checkpoint-66/evaluation.json", {
        "status": "awaiting_review", "predictions": predictions,
    })
    _write(tmp_path / "artifacts/RL" / quality_id / "summary.json", {
        "run_id": quality_id, "status": "completed", "planned": 12, "scored": 12, "unknown": 0,
        "candidates_path": str(candidates_path), "cases": cases, "wall_seconds": 400,
        "usage": {"deepseek_provider": {"requests": 2, "reported_tokens": 100}},
    })
    readme = tmp_path / "experiments/RL/README.md"
    readme.parent.mkdir(parents=True)
    readme.write_text("# RL\n\n## 六轮 SFT 验证实验（r26）\n\n"
                      "**状态：准备中。** 新 run `new-sft`。\n\n## 旧结果\n\n保留。\n")

    result = render_report(run_id, [66], root=tmp_path)
    report = (artifacts / "report.md").read_text()
    assert result["status"] == "completed"
    assert "12/12" in report and "6/12" in report
    assert "六轮内尚未看到拐点" in report
    assert "不能据此声称六轮最优" in report
    assert (artifacts / "training-loss.svg").is_file()
    assert (artifacts / "validation-loss.svg").is_file()
    assert "## 旧结果\n\n保留。" in readme.read_text()
