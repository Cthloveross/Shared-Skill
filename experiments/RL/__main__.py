"""Prepare editor datasets and run the repository's trajectory experiments."""

import argparse
import json
import signal
import subprocess
import sys
from pathlib import Path

from .common.runtime import DIRECTORY


def _editor_timeout(_signal, _frame):
    raise TimeoutError("Data collection exceeded its wall-clock budget")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    collector = commands.add_parser("collect-sources", help="generate and execute sixty DeepSeek source tasks")
    collector.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/source-config.json")
    collector.add_argument("--run-id", required=True)
    collector.add_argument("--reuse-from", help="reuse completed successful source cases from a finished run")
    edits = commands.add_parser("collect-edits", help="rewrite each of the sixty source trajectories once")
    edits.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/edit-config.json")
    edits.add_argument("--run-id", required=True)
    runner = commands.add_parser("run", help="collect, edit, evolve and score a fresh paired group")
    runner.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/config.json")
    runner.add_argument("--profile", choices=("standard", "smoke"), default="standard")
    runner.add_argument("--run-id", required=True)
    runner.add_argument(
        "--reuse-from", help="reuse matching source executions, editor replies and completed factual summaries"
    )
    exporter = commands.add_parser("export", help="write reviewed SFT records from existing evidence")
    exporter.add_argument("--run-id", required=True)
    prepare = commands.add_parser("prepare-editor", help="collect the six-domain trajectory editor dataset")
    prepare.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/editor-config.json")
    prepare.add_argument("--run-id", required=True)
    prepare.add_argument("--smoke", action="store_true", help="collect one planned case per domain first")
    prepare.add_argument("--reuse-from", help="reuse matching source executions from an earlier editor dataset run")
    check = commands.add_parser("check-sft-data", help="verify published SFT splits and token lengths on CPU")
    check.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/editor-config.json")
    for name in ("train-sft", "train-grpo", "evaluate-editor"):
        entry = commands.add_parser(name, help="run in the isolated trajectory editor training environment")
        entry.add_argument("--config", type=Path, default=DIRECTORY / "configs/legacy/editor-config.json")
        entry.add_argument("--run-id", required=True)
        if name == "evaluate-editor":
            entry.add_argument("--checkpoint", type=Path, required=True)
            entry.add_argument("--split", choices=("validation", "test"), default="validation")
            entry.add_argument("--limit", type=int)
            entry.add_argument("--review-only", action="store_true")
        else:
            entry.add_argument("--source-checkpoint", type=Path)
            entry.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if args.command == "check-sft-data":
        from .common.models import _spec

        root = DIRECTORY.parents[1]
        config = json.loads(args.config.read_text())
        sys.exit(
            subprocess.call(
                [
                    str(root / config["tokenizer_python"]),
                    "-B",
                    "-m",
                    "experiments.RL.editor.train",
                    "check-sft-data",
                    "--config",
                    str(args.config.resolve()),
                    "--dataset-dir",
                    str(root / config["dataset_dir"]),
                    "--model-path",
                    _spec("editor", "Qwen3.5-9B")["model_path"],
                ],
                cwd=root,
            )
        )
    if (
        not args.run_id
        or args.run_id in {".", ".."}
        or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in args.run_id)
    ):
        parser.error("Invalid run ID")
    if args.command == "prepare-editor":
        from .editor.data import prepare_dataset

        config = json.loads(args.config.read_text())
        signal.signal(signal.SIGALRM, _editor_timeout)
        signal.alarm(config["budgets"]["wall_seconds"])
        try:
            print(
                json.dumps(
                    prepare_dataset(args.config, args.run_id, smoke=args.smoke, reuse_from=args.reuse_from),
                    ensure_ascii=False,
                )
            )
        finally:
            signal.alarm(0)
        return
    if args.command == "collect-sources":
        from .editor.collect_sources import collect

        config = json.loads(args.config.read_text())
        signal.signal(signal.SIGALRM, _editor_timeout)
        signal.alarm(config["budgets"]["wall_seconds"])
        try:
            result = collect(args.config, args.run_id, reuse_from=args.reuse_from)
            print(json.dumps({key: value for key, value in result.items() if key != "cases"}, ensure_ascii=False))
        finally:
            signal.alarm(0)
        return
    if args.command == "collect-edits":
        from .editor.collect_edits import collect

        result = collect(args.config, args.run_id)
        print(json.dumps({key: value for key, value in result.items() if key != "cases"}, ensure_ascii=False))
        return
    if args.command in {"train-sft", "train-grpo", "evaluate-editor"}:
        from .common.models import _spec

        config_text = args.config.read_text()
        config = json.loads(config_text)
        root = DIRECTORY.parents[1]
        module = (
            "experiments.RL.editor.evaluate" if args.command == "evaluate-editor" else "experiments.RL.editor.train"
        )
        command = [str(root / config["tokenizer_python"]), "-B", "-m", module]
        output = root / "evidence/RL" / args.run_id
        if args.command != "evaluate-editor":
            command.append(args.command.removeprefix("train-"))
            output = output / args.command.removeprefix("train-")
            if args.source_checkpoint:
                command.extend(["--source-checkpoint", str(args.source_checkpoint.resolve())])
            if args.smoke:
                command.append("--smoke")
        else:
            output = output / "evaluation" / args.checkpoint.name
            command.extend(["--checkpoint", str(args.checkpoint.resolve()), "--split", args.split])
            if args.limit is not None:
                command.extend(["--limit", str(args.limit)])
            if args.review_only:
                command.append("--review-only")
        command.extend(
            [
                "--config",
                str(args.config.resolve()),
                "--dataset-dir",
                str(root / config["dataset_dir"]),
                "--model-path",
                _spec("editor", "Qwen3.5-9B")["model_path"],
                "--output-dir",
                str(output),
            ]
        )
        return_code = subprocess.call(command, cwd=root)
        if output.is_dir():
            (output / "source").mkdir(exist_ok=True)
            (output / "source/editor-config.json").write_text(config_text)
        destination = root / "artifacts/RL" / output.relative_to(root / "evidence/RL")
        for name in ("training.json", "selected.json", "evaluation.json"):
            source = output / name
            if source.is_file():
                summary = {
                    key: value
                    for key, value in json.loads(source.read_text()).items()
                    if key not in {"predictions", "log_history", "training"}
                }
                summary["evidence"] = str(source)
                destination.mkdir(parents=True, exist_ok=True)
                (destination / name).write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
        sys.exit(return_code)
    if args.command == "export":
        from .legacy.pipeline.run import export

        print(json.dumps(export(args.run_id), ensure_ascii=False, indent=2))
        return

    from .legacy.pipeline.run import run

    def timeout(_sig, _frame):
        raise TimeoutError("Run exceeded the 90-minute wall-clock budget")

    signal.signal(signal.SIGALRM, timeout)
    signal.alarm(90 * 60)
    try:
        if run(args.config, args.profile, args.run_id, args.reuse_from)["status"] != "completed":
            sys.exit(1)
    finally:
        signal.alarm(0)


if __name__ == "__main__":
    main()
