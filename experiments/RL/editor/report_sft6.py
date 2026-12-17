"""Publish the r26 SFT loss curves and generated-checkpoint quality record."""

from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from html import escape
from pathlib import Path

from experiments.RL.common.runtime import ROOT


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _local_path(root: Path, value: str) -> Path:
    path = Path(value)
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("Report input is outside the repository")
    return path


def _historical(evidence: Path) -> list[dict]:
    labels = ("base", "checkpoint-11", "checkpoint-22", "checkpoint-33")
    result = []
    for label in labels:
        record = _read(evidence / "loss/historical" / label / "evaluation.json")
        if (record.get("status") != "completed" or record.get("all", {}).get("count") != 12
                or record.get("functional", {}).get("count") != 6):
            raise ValueError(f"Historical loss is incomplete: {label}")
        result.append({"model": label, "all_loss": record["all"]["mean_loss"],
                       "functional_loss": record["functional"]["mean_loss"]})
    return result


def _epochs(training: dict) -> list[dict]:
    if training.get("status") != "completed" or training.get("optimizer_steps") != 66:
        raise ValueError("Six-epoch training receipt is incomplete")
    checkpoints = training.get("checkpoints", [])
    if [Path(path).name for path in checkpoints] != [f"checkpoint-{11 * i}" for i in range(1, 7)]:
        raise ValueError("Six epoch checkpoints are incomplete")
    by_step: dict[int, float] = {}
    eval_by_step: dict[int, dict] = {}
    for item in training.get("log_history", []):
        step = item.get("step")
        if type(step) is not int:
            continue
        if "loss" in item:
            if step in by_step:
                raise ValueError("Duplicate training loss step")
            by_step[step] = item["loss"]
        if "eval_all_loss" in item or "eval_functional_loss" in item:
            eval_by_step.setdefault(step, {}).update({
                key: item[key] for key in ("eval_all_loss", "eval_functional_loss") if key in item
            })
    if set(by_step) != set(range(1, 67)) or set(eval_by_step) != {11, 22, 33, 44, 55, 66}:
        raise ValueError("Per-step training or per-epoch validation losses are missing")
    result = []
    for epoch in range(1, 7):
        step = epoch * 11
        metrics = eval_by_step[step]
        if set(metrics) != {"eval_all_loss", "eval_functional_loss"}:
            raise ValueError(f"Both validation groups are required at epoch {epoch}")
        row = {
            "epoch": epoch,
            "step": step,
            "train_loss": sum(by_step[i] for i in range(step - 10, step + 1)) / 11,
            "all_loss": metrics["eval_all_loss"],
            "functional_loss": metrics["eval_functional_loss"],
        }
        if any(type(value) not in (int, float) or not math.isfinite(value)
               for key, value in row.items() if key.endswith("loss")):
            raise ValueError("Loss curve contains a non-finite value")
        result.append(row)
    return result


def _quality(root: Path, run_id: str, step: int) -> dict:
    quality_id = f"{run_id}-checkpoint-{step}-quality"
    summary = _read(root / "artifacts/RL" / quality_id / "summary.json")
    if (summary.get("run_id") != quality_id or summary.get("status") != "completed"
            or summary.get("planned") != 12 or len(summary.get("cases", {})) != 12
            or summary.get("scored", 0) + summary.get("unknown", 0) != 12):
        raise ValueError(f"Quality scoring is incomplete: {quality_id}")
    candidates = [json.loads(line) for line in _local_path(root, summary["candidates_path"]).read_text().splitlines()]
    generation = _read(root / "evidence/RL" / run_id / "generation" / f"checkpoint-{step}" / "evaluation.json")
    predictions = generation.get("predictions", [])
    if (len(candidates) != 12 or len(predictions) != 12
            or Counter(row.get("source_split") for row in candidates) != {"validation": 6, "test": 6}
            or {row.get("task_id") for row in candidates} != {row.get("task_id") for row in predictions}
            or {row.get("id") for row in candidates} != set(summary["cases"])):
        raise ValueError(f"Generated 12-case cohort changed: {quality_id}")
    task_scores = []
    full_task = 0
    for case in summary["cases"].values():
        if case.get("status") != "scored":
            continue
        receipt = _read(_local_path(root, case["evaluation_path"]))
        value = receipt.get("task_score")
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1:
            task_scores.append(float(value))
            full_task += value == 1
    usage = {
        key: {"requests": value.get("requests", 0), "reported_tokens": value.get("reported_tokens", 0)}
        for key, value in summary.get("usage", {}).items()
    }
    return {
        "step": step,
        "quality_run_id": quality_id,
        "format_passed": sum(row.get("format_valid") is True for row in candidates),
        "fidelity_passed": sum(isinstance(row.get("source_fidelity"), dict)
                               and row["source_fidelity"].get("passed") is True for row in candidates),
        "truncated": sum(row.get("truncated") is True for row in predictions),
        "task_score_count": len(task_scores),
        "task_score_mean": sum(task_scores) / len(task_scores) if task_scores else None,
        "task_full": full_task,
        "scored": summary["scored"],
        "unknown": summary["unknown"],
        "wall_seconds": summary.get("wall_seconds"),
        "usage": usage,
    }


def _svg_chart(path: Path, title: str, series: list[tuple[str, str, list[float]]]) -> None:
    values = [value for _, _, points in series for value in points]
    low, high = min(values), max(values)
    span = high - low or max(abs(high) * 0.1, 0.01)
    low, high = low - span * 0.1, high + span * 0.1
    width, height = 820, 440
    left, right, top, bottom = 86, 785, 60, 365

    def x(index: int) -> float:
        return left + (right - left) * index / 5

    def y(value: float) -> float:
        return bottom - (value - low) * (bottom - top) / (high - low)

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">',
        f'<title>{escape(title)}</title>',
        '<rect width="100%" height="100%" fill="white"/>',
        f'<text x="{left}" y="30" font-size="21" font-family="sans-serif">{escape(title)}</text>',
    ]
    for tick in range(5):
        value = low + (high - low) * tick / 4
        yy = y(value)
        parts.append(f'<line x1="{left}" y1="{yy:.1f}" x2="{right}" y2="{yy:.1f}" stroke="#e2e8f0"/>')
        parts.append(f'<text x="{left - 10}" y="{yy + 4:.1f}" text-anchor="end" font-size="12" '
                     f'font-family="sans-serif">{value:.4f}</text>')
    parts.append(f'<line x1="{left}" y1="{bottom}" x2="{right}" y2="{bottom}" stroke="#334155"/>')
    for index in range(6):
        xx = x(index)
        parts.append(f'<text x="{xx:.1f}" y="{bottom + 22}" text-anchor="middle" font-size="12" '
                     f'font-family="sans-serif">{index + 1}</text>')
    parts.append(f'<text x="{(left + right) / 2:.1f}" y="{bottom + 48}" text-anchor="middle" '
                 'font-size="13" font-family="sans-serif">Epoch</text>')
    for offset, (label, color, points) in enumerate(series):
        coords = " ".join(f"{x(i):.1f},{y(value):.1f}" for i, value in enumerate(points))
        parts.append(f'<polyline points="{coords}" fill="none" stroke="{color}" stroke-width="2.5"/>')
        for index, value in enumerate(points):
            parts.append(f'<circle cx="{x(index):.1f}" cy="{y(value):.1f}" r="4" fill="{color}"/>')
        xx = left + offset * 230
        parts.append(f'<line x1="{xx}" y1="{height - 18}" x2="{xx + 28}" y2="{height - 18}" '
                     f'stroke="{color}" stroke-width="3"/>')
        parts.append(f'<text x="{xx + 35}" y="{height - 13}" font-size="12" '
                     f'font-family="sans-serif">{escape(label)}</text>')
    parts.append('</svg>')
    path.write_text("\n".join(parts) + "\n")


def _table(rows: list[list[str]]) -> str:
    header, *body = rows
    return "\n".join(("| " + " | ".join(header) + " |",
                      "| " + " | ".join("---" for _ in header) + " |",
                      *("| " + " | ".join(row) + " |" for row in body)))


def _conclusion(epochs: list[dict]) -> str:
    best_all = min(epochs, key=lambda row: row["all_loss"])["epoch"]
    best_functional = min(epochs, key=lambda row: row["functional_loss"])["epoch"]
    text = f"全部 12 条的最低 loss 在第 {best_all} 轮；功能通过的 6 条最低 loss 在第 {best_functional} 轮。"
    if epochs[-1]["all_loss"] < epochs[-2]["all_loss"] or epochs[-1]["functional_loss"] < epochs[-2]["functional_loss"]:
        text += "第 6 轮至少一组 loss 仍下降，六轮内尚未看到拐点，不能据此声称六轮最优。"
    else:
        text += "第 6 轮两组 loss 均未继续下降，但 loss 只是教师稿拟合指标。"
    if best_all == best_functional:
        text += f"两组拟合指标共同支持第 {best_all} 轮作为六轮内的候选。"
    else:
        text += "两组拟合指标不一致，尚不足以确定单一最佳轮次。"
    text += "生成质量仅覆盖入选 checkpoint；社交技能的两份教师稿均未通过功能检查，因此功能通过稿 loss 无法评价该技能。"
    return text


def _update_readme(path: Path, run_id: str, report: dict) -> None:
    original = path.read_text()
    heading = "## 六轮 SFT 验证实验（r26）"
    start = original.index(heading)
    end = original.find("\n## ", start + len(heading))
    if end < 0:
        raise ValueError("RL README has no section after the r26 record")
    section = original[start:end]
    if run_id not in section:
        raise ValueError("RL README r26 section belongs to another run")
    section = section.split("\n### 结果\n", 1)[0].rstrip()
    paragraphs = section.split("\n\n", 2)
    if len(paragraphs) < 2 or not paragraphs[1].startswith("**状态："):
        raise ValueError("RL README r26 status paragraph changed")
    paragraphs[1] = ("**状态：已完成六轮 loss 与入选 checkpoint 的生成检查。** "
                     f"新 run `{run_id}` 的完整结果与证据见下文。")
    section = "\n\n".join(paragraphs)
    section = section.replace("实际墙钟、调用、tokens、异常和浪费资源将在本节完成后更新。",
                              "实际墙钟、调用、tokens、异常和浪费资源见下文。")
    quality = report["quality"]
    section += (
        "\n\n### 结果\n\n"
        f"[完整报告与逐轮表](../../artifacts/RL/{run_id}/report.md) · "
        f"[训练损失曲线](../../artifacts/RL/{run_id}/training-loss.svg) · "
        f"[验证损失曲线](../../artifacts/RL/{run_id}/validation-loss.svg)\n\n"
        f"{report['conclusion']}\n\n"
        f"历史补测 4 个模型各有 12/12 条 loss，功能通过稿各为 6/6；新训练 66/66 次更新、"
        f"6/6 轮两组 loss 均有效。入选 {len(quality)} 个 checkpoint，共 {12 * len(quality)} 条生成，"
        f"格式通过 {sum(row['format_passed'] for row in quality)}/{12 * len(quality)}，"
        f"原轨迹保留 {sum(row['fidelity_passed'] for row in quality)}/{12 * len(quality)}，"
        f"下游评分 unknown {sum(row['unknown'] for row in quality)}/{12 * len(quality)}。"
        f"训练墙钟 {report['training_wall_seconds']:.0f} 秒；评分调用 {report['usage']['requests']} 次、"
        f"已报告 tokens {report['usage']['reported_tokens']}。"
        f"总墙钟 {report['wall_seconds']}；异常 {json.dumps(report['anomalies'], ensure_ascii=False)}；"
        f"浪费资源 {json.dumps(report['wasted_resources'], ensure_ascii=False)}。\n"
    )
    path.write_text(original[:start] + section + original[end:])


def render_report(run_id: str, quality_steps: list[int], *, root: Path = ROOT) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid report run ID")
    if not quality_steps or len(set(quality_steps)) != len(quality_steps) or any(
        type(step) is not int or step not in {11, 22, 33, 44, 55, 66} for step in quality_steps
    ):
        raise ValueError("Report requires distinct epoch checkpoints")
    root = Path(root).resolve()
    evidence = root / "evidence/RL" / run_id
    artifacts = root / "artifacts/RL" / run_id
    historical = _historical(evidence)
    training = _read(evidence / "sft/training.json")
    epochs = _epochs(training)
    quality = [_quality(root, run_id, step) for step in quality_steps]
    state = _read(artifacts / "summary.json")
    if state.get("run_id") != run_id:
        raise ValueError("Run summary belongs to another experiment")
    usage = {"requests": sum(provider["requests"] for row in quality for provider in row["usage"].values()),
             "reported_tokens": sum(provider["reported_tokens"] for row in quality
                                    for provider in row["usage"].values())}
    report = {
        "run_id": run_id, "status": "completed", "historical": historical, "epochs": epochs,
        "quality": quality, "conclusion": _conclusion(epochs),
        "training_wall_seconds": training["wall_seconds"],
        "wall_seconds": state.get("wall_seconds", "未记录"),
        "usage": usage, "anomalies": state.get("anomalies", []),
        "wasted_resources": state.get("wasted_resources", "未记录"),
        "config": state.get("config"), "source_version": training.get("source_version"),
    }
    artifacts.mkdir(parents=True, exist_ok=True)
    _svg_chart(artifacts / "training-loss.svg", "Training Loss by Epoch",
               [("44 train examples", "#2563eb", [row["train_loss"] for row in epochs])])
    _svg_chart(artifacts / "validation-loss.svg", "Validation Loss by Epoch",
               [("All 12 teacher edits", "#dc2626", [row["all_loss"] for row in epochs]),
                ("6 functional teacher edits", "#059669", [row["functional_loss"] for row in epochs])])
    historical_table = _table([["模型", "全部 12", "功能通过 6"], *[
        [row["model"], f"{row['all_loss']:.6f}", f"{row['functional_loss']:.6f}"] for row in historical
    ]])
    epoch_table = _table([["轮次", "Step", "Training Loss", "Validation 12", "功能通过 6"], *[
        [str(row["epoch"]), str(row["step"]), f"{row['train_loss']:.6f}",
         f"{row['all_loss']:.6f}", f"{row['functional_loss']:.6f}"] for row in epochs
    ]])
    quality_table = _table([["Checkpoint", "格式", "原轨迹", "截断", "下游有效", "任务均分", "任务满分", "unknown"], *[
        [str(row["step"]), f"{row['format_passed']}/12", f"{row['fidelity_passed']}/12",
         str(row["truncated"]), f"{row['task_score_count']}/12",
         f"{row['task_score_mean']:.4f}" if row["task_score_mean"] is not None else "—",
         f"{row['task_full']}/12", f"{row['unknown']}/12"] for row in quality
    ]])
    report_md = (
        f"# {run_id} · 六轮 SFT 验证\n\n"
        "训练集 44 条；合并验证集 12 条来自原 validation/test 各 6 条。教师稿格式 12/12 通过，"
        "功能 6/12 通过。两组 loss 均仅评价现存教师稿的拟合，旧 checkpoint 是独立三轮训练的历史参照。\n\n"
        "## 历史模型 loss\n\n" + historical_table + "\n\n"
        "## 新训练逐轮曲线\n\n"
        "![Training Loss](training-loss.svg)\n\n![Validation Loss](validation-loss.svg)\n\n"
        "Training Loss 为每轮 11 条优化日志的算术均值；Validation Loss 为每条完成稿的 token 均值"
        "再对样本取均值，输入 token 不计损失。\n\n" + epoch_table + "\n\n"
        "## 入选 checkpoint 的生成质量\n\n" + quality_table + "\n\n"
        "任务均分仅对取得数值任务分数的样本计算，分母见“下游有效”；格式或轨迹失败稿不会伪装成"
        "正常任务质量。原轨迹保留由严格结构检查给出。\n\n"
        "## 轮次判断与资源\n\n" + report["conclusion"] + "\n\n"
        f"训练墙钟 {report['training_wall_seconds']:.0f} 秒；本轮总墙钟 {report['wall_seconds']}；"
        f"评分调用 {usage['requests']} 次，已报告 tokens {usage['reported_tokens']}；"
        f"异常 {report['anomalies']}；浪费资源 {report['wasted_resources']}。"
        f"配置 {report['config']}；源码 commit "
        f"{(report['source_version'] or {}).get('commit', '未记录')}，"
        f"训练源码快照 {(report['source_version'] or {}).get('snapshot', '未记录')}。\n"
    )
    (artifacts / "report.md").write_text(report_md)
    (artifacts / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    _update_readme(root / "experiments/RL/README.md", run_id, report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--quality-steps", nargs="+", type=int, required=True)
    args = parser.parse_args()
    report = render_report(args.run_id, args.quality_steps)
    print(json.dumps({"run_id": report["run_id"], "status": report["status"],
                      "quality_steps": args.quality_steps}, ensure_ascii=False))


if __name__ == "__main__":
    main()
