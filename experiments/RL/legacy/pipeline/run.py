"""Run a single-user trajectory group or export the recorded supervision."""
from __future__ import annotations

import json
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path

from experiments.RL.common.models import model_service
from experiments.RL.common.runtime import DIRECTORY, ROOT, _usage, runtime, save
from scripts.run_storage import evidence_dir

from .tasks import FAMILIES, check_config, make_task

SCENARIOS = ("harbor depot", "orchard packing room", "school supplies cupboard", "bakery storeroom",
             "pottery workshop", "mountain lodge", "library circulation desk", "garden center",
             "festival warehouse", "cycle repair shop", "community theater")


def paths(run_id):
    evidence = evidence_dir(ROOT, run_id, "RL")
    artifacts = ROOT / "artifacts/RL" / run_id
    return evidence, artifacts


def export(run_id):
    from .export import export_run

    evidence, artifacts = paths(run_id)
    manifest = json.loads((evidence / "tasks.json").read_text())
    dev = all(task["split"] == "development" for task in manifest["sources"])
    output = artifacts / "preview" if dev else ROOT / "datasets/synthetic" / run_id
    result = export_run(evidence, output)
    return {**result, "path": str(output.relative_to(ROOT))}


def _run(config, profile, run_id, evidence, artifacts, summary, tasks_from):
    from experiments.RL.common.evaluation import evolve, execute_task, pair_scores

    from .edits import edit_source

    skill_dir = evidence / "initial-skill" / Path(config["skill_dir"]).name
    shutil.copytree(ROOT / config["skill_dir"], skill_dir)
    skill = (skill_dir / "SKILL.md").read_text()
    count = 2 if profile == "smoke" else 10
    family = "reservation-conflicts" if profile == "smoke" else config["source_family"]
    models = config["models"]
    summary.update(planned_sources=count, task_family_id=family, split=FAMILIES[family][0],
                   user="single-user", planned_paired_tasks=1, sources_completed=0,
                   edits_accepted=0, stage="author")
    save(artifacts / "summary.json", summary)
    from .recovery import SummaryRecovery, recover_inputs, replay_completion
    old = None
    recovered_sources, recovered_edits = {}, {}
    with ExitStack() as services:
        if tasks_from:
            old, _ = paths(tasks_from)
            tasks, recovered_sources, recovered_edits = recover_inputs(
                old, evidence, config, skill, family, profile, count)
            summary.update(tasks_reused_from=tasks_from, reused_source_ids=sorted(recovered_sources),
                           replayed_editor_outputs=sorted(recovered_edits))
        if not tasks_from or len(recovered_sources) != count:
            qwen = services.enter_context(model_service("qwen", models, evidence, "collect"))
        if not tasks_from:
            tasks = []
            seen = set()
            for index in range(count + 1):
                task_id = f"source-{index+1:02}" if index < count else "holdout"
                task = make_task(task_id, family, SCENARIOS[index], skill, qwen.complete)
                key = json.dumps(sorted(task["initial_files"]["records.json"], key=lambda r: r["item"]), sort_keys=True)
                if key in seen:
                    raise ValueError(f"Duplicate task input at {task_id}")
                seen.add(key)
                tasks.append(task)
        sources, holdout = tasks[:-1], tasks[-1]
        save(evidence / "tasks.json", {"profile": profile, "skill": skill, "sources": sources, "holdout": holdout})
        summary["stage"] = "source execution"
        save(artifacts / "summary.json", summary)
        original = []
        executions = []
        for task in sources:
            destination = evidence / "sources" / task["task_id"]
            result = recovered_sources.get(task["task_id"])
            if result is None:
                result = execute_task(task, skill_dir, destination / "native", runtime(config, qwen))
            save(destination / "execution.json", result)
            executions.append(result)
            if result["complete"]:
                original.append({"task_id": task["task_id"], "messages": result["messages"]})
            summary["sources_completed"] = len(original)
            save(artifacts / "summary.json", summary)

    summary["stage"] = "edit"
    save(artifacts / "summary.json", summary)
    edits = []
    with ExitStack() as services:
        editor = None
        def current_editor(messages):
            nonlocal editor
            if editor is None:
                editor = services.enter_context(model_service("editor", models, evidence, "edit"))
            return editor.complete(messages)
        for task, result in zip(sources, executions, strict=True):
            recorded = recovered_edits.get(task["task_id"])
            complete = replay_completion(recorded) if recorded else current_editor
            edit = edit_source(skill=skill, task=task, execution=result, complete=complete)
            edits.append(edit)
            save(evidence / "edits.json", edits)
    edited = [{"task_id": e["task_id"], "messages": e["edited_messages"]}
              for e in edits if e["status"] == "accepted"]
    summary.update(edits_accepted=len(edited), edit_statuses=[e["status"] for e in edits],
                   reference_statuses=[e["reference"]["status"] for e in edits], stage="summarize")
    summary["exportable_references"] = sum(e["reference"].get("target") is not None for e in edits)
    if profile == "smoke":
        summary["export"] = export(run_id)
    arms = {name: sessions for name, sessions in [("original", original), ("edited", edited)]
            if len(sessions) == count}
    save(artifacts / "summary.json", summary)
    if arms:
        recovery = SummaryRecovery(old, models["qwen"])
        summary["reused_summaries"] = recovery.origins
        with ExitStack() as services:
            qwen = None
            def current_summary(messages):
                nonlocal qwen
                if qwen is None:
                    qwen = services.enter_context(model_service("qwen", models, evidence, "summaries"))
                return qwen.complete(messages)
            summaries = {name: recovery.group(name, sessions, evidence, current_summary)
                         for name, sessions in arms.items()}
        summary["stage"] = "evolve"
        save(artifacts / "summary.json", summary)
        with model_service("evolver", models, evidence, "evolution") as gemma:
            candidates = {name: evolve(skill_dir, rows, evidence / name / "evolution", runtime(config, gemma))
                          for name, rows in summaries.items()}
        summary["stage"] = "holdout"
        save(artifacts / "summary.json", summary)
        with model_service("qwen", models, evidence, "holdout") as qwen:
            for name, candidate in candidates.items():
                if candidate.get("status") == "unknown" or not candidate.get("skill_dir"):
                    continue
                result = execute_task(holdout, Path(candidate["skill_dir"]), evidence / name / "holdout",
                                      runtime(config, qwen))
                save(evidence / name / "holdout.json", result)
                summary["arms"][name] = {k: result[k] for k in ("task_id", "status", "U", "H")}
                summary["arms"][name].update(
                    candidate_count=candidate["candidate_count"],
                    selected_skill_digest=candidate["selected_skill_digest"],
                    full_skill_read=result.get("skill_read", {}).get("full_content_verified"))
                save(artifacts / "summary.json", summary)
    missing = {"status": "unknown", "U": None, "H": None}
    for name in ("original", "edited"):
        summary["arms"].setdefault(name, dict(missing))
    summary["paired"] = pair_scores(summary["arms"]["original"], summary["arms"]["edited"])
    summary.update(stage="finished", status=("completed" if all(
        a["U"] in (0, 1) for a in summary["arms"].values()) else "incomplete"))


def run(config_path, profile, run_id, tasks_from=None):
    evidence, artifacts = paths(run_id)
    config = json.loads(config_path.read_text())
    check_config(config)
    if artifacts.exists() or evidence.exists():
        raise ValueError(f"Run ID already exists: {run_id}")
    evidence.mkdir(parents=True, exist_ok=False)
    artifacts.mkdir(parents=True, exist_ok=False)
    save(evidence / "config.json", config)
    shutil.copytree(DIRECTORY / "prompts", evidence / "prompts")
    for folder in ("common", "legacy/pipeline"):
        shutil.copytree(DIRECTORY / folder, evidence / "source" / folder, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy2(DIRECTORY / "__main__.py", evidence / "source/__main__.py")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    start = time.monotonic()
    summary = {"run_id": run_id, "profile": profile, "status": "running", "stage": "setup", "arms": {},
               "source_revision": revision, "evidence": str(evidence.relative_to(ROOT))}
    try:
        _run(config, profile, run_id, evidence, artifacts, summary, tasks_from)
    except (Exception, KeyboardInterrupt) as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        summary.update(wall_seconds=round(time.monotonic()-start, 2), usage=_usage(evidence))
        save(artifacts / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    return summary


