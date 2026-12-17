"""Author one fresh, same-split follow-up task per skill for downstream scoring."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from pathlib import Path

from experiments.RL.editor.deepseek_source import source_service
from experiments.RL.editor.tasks import author_request, materialize, task_specs
from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential

SPLITS = ("train", "validation", "test")


def _specs():
    selected = {}
    for spec in task_specs():
        key = spec["skill_id"], spec["split"]
        if spec["split"] == "train" and spec["scenario_seed"] == 1:
            selected.setdefault(key, spec)
        elif spec["split"] != "train" and spec["scenario_seed"] == 2:
            selected[key] = spec
    if len(selected) != 18 or any((skill, split) not in selected for skill, _ in selected for split in SPLITS):
        raise ValueError("Expected one registered follow-up specification per skill and split")
    return [selected[key] for key in sorted(selected)]


def _source_inputs(source_dataset):
    originals = {}
    for split in SPLITS:
        for line in (source_dataset / f"{split}.jsonl").read_text().splitlines():
            row = json.loads(line)
            task = json.loads((ROOT / row["task_path"]).read_text())
            originals.setdefault((row["skill_id"], split), []).append(task["initial_files"])
    return originals


def author_followups(run_id: str, *, source_config: Path, source_dataset: Path, destination: Path,
                     resume: bool = False):
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ValueError("Invalid run ID")
    source_dataset, destination = source_dataset.resolve(), destination.resolve()
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    existing = evidence.exists() or artifacts.exists() or destination.exists()
    if existing and not resume:
        raise FileExistsError("Follow-up run destination already exists")
    if resume and not (evidence.is_dir() and artifacts.is_dir() and destination.is_dir()):
        raise FileNotFoundError("A complete previous follow-up run directory is required for resume")
    config = json.loads(source_config.read_text())
    config["provider_budget"] = {
        **config["provider_budget"],
        "max_requests": 36,
        "max_tokens": 500_000,
        "max_cost_usd": 2,
    }
    config["budgets"] = {**config["budgets"], "wall_seconds": 3600, "author_attempts": 2}
    source_inputs = _source_inputs(source_dataset)
    specs = _specs()
    if resume:
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("Follow-up configuration changed before resume")
        if (evidence / "task-prompt.txt").read_bytes() != (
            ROOT / "experiments/RL/prompts/task-from-skill.txt"
        ).read_bytes():
            raise ValueError("Follow-up model prompt changed before resume")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary["run_id"] != run_id or summary["status"] != "incomplete":
            raise ValueError("Only an incomplete matching follow-up run can resume")
        save(evidence / "resume.json", {"reason": "One task failed the registered author schema twice",
                                        "additional_attempts_per_missing_task": 2})
    else:
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        destination.mkdir(parents=True)
        save(evidence / "config.json", config)
        save(evidence / "source-version.json", {
            "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        })
        (evidence / "source").mkdir()
        for name in ("followups.py", "tasks.py", "deepseek_source.py"):
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        (evidence / "task-prompt.txt").write_bytes((ROOT / "experiments/RL/prompts/task-from-skill.txt").read_bytes())
    started = time.monotonic()
    if resume:
        previous_wall = summary.get("wall_seconds", 0.0)
        summary["status"] = "running"
    else:
        previous_wall = 0.0
        summary = {"run_id": run_id, "status": "running", "planned": len(specs), "completed": 0,
                   "model_requests": 0, "rejected_attempts": 0, "unknown": 0, "tasks": []}

    def publish():
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        save(artifacts / "summary.json", summary)
        save(destination / "dataset.json", {"schema": "ds-followup-tasks-v1", "run_id": run_id,
                                            "status": summary["status"], "planned": len(specs),
                                            "completed": summary["completed"]})

    publish()
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    try:
        with source_service(config, evidence, api_key=key) as service:
            for spec in specs:
                location = destination / "tasks" / spec["skill_id"] / spec["split"] / "task.json"
                if location.is_file():
                    continue
                if time.monotonic() - started >= 3600:
                    summary["status"] = "budget_exhausted"
                    break
                skill = ROOT / config["skill_bank"] / spec["skill_id"] / "SKILL.md"
                messages, schema = author_request(spec, skill.read_text())
                selected = None
                for attempt in (range(3, 5) if resume else range(1, 3)):
                    path = evidence / "tasks" / spec["skill_id"] / spec["split"] / f"author-{attempt:02d}"
                    summary["model_requests"] += 1
                    raw = service.complete(messages, schema=schema, max_tokens=2048, temperature=0.7,
                                           output_dir=path)
                    try:
                        task = materialize(spec, json.loads(raw))
                        if task["initial_files"] in source_inputs.get((spec["skill_id"], spec["split"]), []):
                            raise ValueError("Follow-up initial files repeat a source task")
                    except (ValueError, KeyError, TypeError) as error:
                        summary["rejected_attempts"] += 1
                        save(path / "validation.json", {"status": "fail", "reason": str(error)})
                        continue
                    task["task_id"] = spec["task_id"] + "-followup"
                    save(path / "validation.json", {"status": "pass", "task_id": task["task_id"]})
                    selected = task
                    break
                if selected is None:
                    status = {"skill_id": spec["skill_id"], "split": spec["split"],
                              "status": "author_failed"}
                else:
                    save(location, selected)
                    status = {"skill_id": spec["skill_id"], "split": spec["split"],
                              "status": "completed", "task_path": str(location.relative_to(ROOT))}
                summary["tasks"] = [row for row in summary["tasks"] if (
                    row["skill_id"], row["split"]
                ) != (spec["skill_id"], spec["split"])] + [status]
                summary["completed"] = sum(row["status"] == "completed" for row in summary["tasks"])
                summary["unknown"] = sum(row["status"] != "completed" for row in summary["tasks"])
                publish()
        if summary["status"] == "running":
            summary["status"] = "completed" if summary["completed"] == len(specs) else "incomplete"
    except Exception as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        meter = evidence / "logs/provider/bridge-usage.json"
        if meter.is_file():
            summary["provider_usage"] = json.loads(meter.read_text())
        publish()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-config", type=Path, default=ROOT / "experiments/RL/configs/legacy/source-config.json")
    parser.add_argument("--source-dataset", type=Path, default=ROOT / "datasets/synthetic/ds-source-tasks-v1")
    parser.add_argument("--destination", type=Path, default=ROOT / "datasets/synthetic/ds-reward-followups-v1")
    parser.add_argument("--resume", action="store_true", help="retry missing tasks from the matching incomplete run")
    args = parser.parse_args()
    print(json.dumps(author_followups(args.run_id, source_config=args.source_config,
                                      source_dataset=args.source_dataset, destination=args.destination,
                                      resume=args.resume),
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
