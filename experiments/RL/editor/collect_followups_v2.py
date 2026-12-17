"""Author distinct same-skill tasks for individual downstream observations."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential

from .admission_v2 import assess_followup
from .deepseek_source import source_service
from .tasks_v2 import PROMPT, author_request_v2, followup_specs, materialize_v2


def _sources(path: Path) -> dict[tuple[str, str], list[tuple[dict, dict]]]:
    rows: dict[tuple[str, str], list[tuple[dict, dict]]] = {}
    task_ids = []
    for split in ("train", "validation", "test"):
        for line in (path / f"{split}.jsonl").read_text().splitlines():
            row = json.loads(line)
            task_ids.append(row["task_id"])
            spec = json.loads((ROOT / row["source_spec_path"]).read_text())
            task = json.loads((ROOT / row["task_path"]).read_text())
            rows.setdefault((row["skill_id"], split), []).append((spec, task))
    from .alignment_v2 import require_alignment

    require_alignment(path, task_ids, full=len(task_ids) == 60)
    return rows


def collect(config_path: Path, run_id: str, *, max_cases: int | None = None) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid run ID")
    config = json.loads(Path(config_path).read_text())
    destination = ROOT / config["dataset_dir"]
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    specs = followup_specs()
    if len(specs) != 18 or len({(s["skill_id"], s["split"]) for s in specs}) != 18:
        raise ValueError("Expected 18 distinct skill/split follow-up specifications")
    if max_cases is not None and (type(max_cases) is not int or not 1 <= max_cases <= 18):
        raise ValueError("max_cases must be 1..18")
    sources = _sources(ROOT / config["source_dataset"])
    source_manifest = json.loads((ROOT / config["source_dataset"] / "dataset.json").read_text())
    if source_manifest.get("schema") != "ds-source-tasks-v2" or source_manifest.get("status") not in {"incomplete", "completed"}:
        raise ValueError("Follow-up collection requires an eligible v2 source dataset")
    if max_cases is None and (source_manifest.get("status") != "completed"
                              or sum(source_manifest.get("counts", {}).values()) != 60):
        raise ValueError("Full follow-up collection requires all 60 verified source tasks")
    if evidence.exists():
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("Cannot resume follow-ups with changed config")
        if (evidence / "task-prompt.txt").read_bytes() != PROMPT.read_bytes():
            raise ValueError("Cannot resume follow-ups with changed prompt")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary["run_id"] != run_id or summary["status"] in {"completed", "invalidated", "pending_alignment"}:
            raise ValueError("Follow-up run is already completed or mismatched")
    else:
        if destination.exists() or artifacts.exists():
            raise FileExistsError("Follow-up run destination already exists")
        evidence.mkdir(parents=True)
        destination.mkdir(parents=True)
        save(evidence / "config.json", config)
        (evidence / "task-prompt.txt").write_bytes(PROMPT.read_bytes())
        (evidence / "source").mkdir()
        for name in ("collect_followups_v2.py", "alignment_v2.py", "tasks_v2.py", "admission_v2.py", "deepseek_source.py"):
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        save(evidence / "source-version.json", {"commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        summary = {"run_id": run_id, "status": "running", "planned": 18, "tasks": [],
                   "model_requests": 0, "rejected_attempts": 0}
    started = time.monotonic()
    previous_wall = summary.get("wall_seconds", 0)
    deadline = started + config["budgets"]["wall_seconds"] - previous_wall
    selected = {(row["skill_id"], row["split"]) for row in summary["tasks"] if row["status"] == "ready"}
    for row in summary["tasks"]:
        if row["status"] != "ready":
            continue
        key_pair = row["skill_id"], row["split"]
        followup_spec = json.loads((ROOT / row["followup_spec_path"]).read_text())
        followup_task = json.loads((ROOT / row["followup_task_path"]).read_text())
        if not all(assess_followup(source_spec, followup_spec, source_task, followup_task)["status"] == "pass"
                   for source_spec, source_task in sources.get(key_pair, [])):
            raise ValueError(f"Saved follow-up is not independent of completed source tasks: {key_pair}")
    remaining = [spec for spec in specs if (spec["skill_id"], spec["split"]) not in selected]
    if max_cases is not None:
        remaining = remaining[:max_cases]

    def publish() -> None:
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        summary["completed"] = sum(row["status"] == "ready" for row in summary["tasks"])
        summary["unknown"] = len(summary["tasks"]) - summary["completed"]
        save(artifacts / "summary.json", summary)
        save(destination / "dataset.json", {"schema": "ds-followup-tasks-v2", "run_id": run_id,
                                            "status": summary["status"], "planned": 18,
                                            "completed": summary["completed"]})

    publish()
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    try:
        with source_service(config, evidence, api_key=key) as service:
            for spec in remaining:
                if time.monotonic() >= deadline:
                    summary["status"] = "budget_exhausted"
                    break
                key_pair = spec["skill_id"], spec["split"]
                pairs = sources.get(key_pair, [])
                if not pairs:
                    raise ValueError(f"No verified source tasks for {key_pair}")
                skill = ROOT / config["skill_bank"] / spec["skill_id"] / "SKILL.md"
                messages, schema = author_request_v2(spec, skill.read_text())
                selected_task = None
                base = evidence / "cases" / spec["skill_id"] / spec["split"]
                if base.exists():
                    index = 1
                    while (base / f"recovery-{index:02d}").exists():
                        index += 1
                    case = base / f"recovery-{index:02d}"
                else:
                    case = base
                for index in range(config["budgets"]["author_attempts"]):
                    attempt = case / f"author-{index + 1:02d}"
                    summary["model_requests"] += 1
                    raw = service.complete(messages, schema=schema, max_tokens=min(8192, config["max_tokens"]),
                                           temperature=0.7, output_dir=attempt)
                    try:
                        task = materialize_v2(spec, json.loads(raw))
                        results = [assess_followup(source_spec, spec, source_task, task)
                                   for source_spec, source_task in pairs]
                        if not all(result["status"] == "pass" for result in results):
                            raise ValueError("Follow-up is not independent of all same-split source tasks")
                    except (KeyError, TypeError, ValueError) as error:
                        summary["rejected_attempts"] += 1
                        save(attempt / "validation.json", {"status": "fail", "reason": str(error)})
                        continue
                    save(attempt / "validation.json", {"status": "pass", "pair_assessments": results})
                    selected_task = task
                    break
                if selected_task is None:
                    row = {"skill_id": spec["skill_id"], "split": spec["split"],
                           "status": "author_failed"}
                else:
                    task_dir = destination / "tasks" / spec["skill_id"] / spec["split"]
                    save(task_dir / "spec.json", spec)
                    save(task_dir / "task.json", selected_task)
                    row = {"skill_id": spec["skill_id"], "split": spec["split"], "status": "ready",
                           "followup_spec_path": str((task_dir / "spec.json").relative_to(ROOT)),
                           "followup_task_path": str((task_dir / "task.json").relative_to(ROOT))}
                summary["tasks"] = [previous for previous in summary["tasks"] if
                                    (previous["skill_id"], previous["split"]) != key_pair] + [row]
                summary["status"] = "incomplete"
                publish()
                print(f"{len(summary['tasks'])}/18 {spec['skill_id']} {spec['split']} {row['status']}", flush=True)
                if max_cases == 1 and row["status"] != "ready":
                    break
        if summary["status"] != "budget_exhausted":
            summary["status"] = "pending_alignment" if summary["completed"] == 18 else "incomplete"
    finally:
        publish()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "experiments/RL/configs/legacy/followup-config-v2.json")
    parser.add_argument("--max-cases", type=int)
    args = parser.parse_args()
    result = collect(args.config, args.run_id, max_cases=args.max_cases)
    print(json.dumps({"status": result["status"], "completed": result["completed"],
                      "processed": len(result["tasks"])}))


if __name__ == "__main__":
    main()
