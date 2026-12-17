"""Validate eight v2 train edits through one skill update and six new tasks.

``--predictions`` is recorded JSONL with eight train task IDs, completions and the same
absolute 9B adapter checkpoint. ``--validation-cohort`` is JSON containing
``status: completed``, ``skill_id: social-coordination`` and six ``cases`` with
repository-relative ``spec_path`` and ``task_path``. The cohort is separate
from every source task. Controlled-user blackbox tasks are loaded only by the
final ``test`` command, after validation and publication.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from experiments.RL.common import local_backend, plain_context
from experiments.RL.common.evaluation import evolve, summarize
from experiments.RL.common.models import model_service
from experiments.RL.common.runtime import ROOT, save
from experiments.baseline.blackbox.services import ActiveServices, build_surrogate_config
from experiments.baseline.blackbox.surrogate import SurrogateEvaluator
from scripts.injection import trajectory_writer
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.paid_judge import credential
from scripts.wildclawbench.protocol import load_config, tree_hash
from scripts.wildclawbench.reports import is_graded

from .admission_v2 import SPEC_FIELDS, _graph
from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .deepseek_source import source_service
from .downstream_reward_v2 import _execute_followup_v2, observe_http_v2
from .reward import check_structure
from .score_ds import _evolver_runtime, _resident_gemma, _source_runtime
from .tasks_v2 import source_specs
from .train import wall_budget

SKILL = "social-coordination"
SOURCE_COUNT = 8
PLANNED = 6
WALL_SECONDS = 14_400
SOURCE_CONFIG = ROOT / "experiments/RL/configs/legacy/source-config-v2.json"
SOURCE_DATASET = ROOT / json.loads(SOURCE_CONFIG.read_text())["dataset_dir"]


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _at_repo(path: str) -> Path:
    if not isinstance(path, str) or not path:
        raise ValueError("Repository evidence path is missing")
    item = Path(path)
    item = (item if item.is_absolute() else ROOT / item).resolve()
    if not item.is_relative_to(ROOT) or not item.is_file():
        raise ValueError(f"Missing repository input: {path}")
    return item


def _independent(all_source_specs: list[dict], source_tasks: list[dict],
                 followup_spec: dict, followup_task: dict) -> None:
    if (followup_spec.get("skill_id") != SKILL or followup_spec.get("split") != "validation"
            or any(followup_task.get(key) != followup_spec.get(key) for key in SPEC_FIELDS)
            or not followup_task.get("user_request") or not followup_task.get("initial_files")
            or not followup_task.get("task_check")):
        raise ValueError("Validation task or trusted specification is invalid")
    graph = _graph(followup_spec)
    request = " ".join(followup_task["user_request"].casefold().split())
    for spec in all_source_specs:
        if (any(spec[field] == followup_spec[field]
                for field in ("task_id", "task_family_id", "goal_id"))
                or _graph(spec) == graph):
            raise ValueError(f"Validation task overlaps source specification {spec['task_id']}")
    for task in source_tasks:
        if (" ".join(task["user_request"].casefold().split()) == request
                or task["initial_files"] == followup_task["initial_files"]):
            raise ValueError("Validation task repeats edited source content")


def preflight(predictions: Path, cohort: Path, source_dataset: Path = SOURCE_DATASET) -> dict:
    """Require eight actual train edits, one checkpoint, and six independent tasks."""
    predictions, cohort, source_dataset = map(Path, (predictions, cohort, source_dataset))
    source_manifest = _read(source_dataset / "dataset.json")
    if (source_manifest.get("schema") != "ds-source-tasks-v2"
            or source_manifest.get("status") != "completed"
            or source_manifest.get("counts") != {"train": 48, "validation": 6, "test": 6}):
        raise ValueError("Group validation requires the complete replacement v2 source matrix")
    predictions = predictions.resolve()
    if (predictions.name != "predictions.jsonl"
            or not predictions.parent.name.startswith("rl-social-generation-")
            or predictions.parent.parent != ROOT / "evidence/RL"):
        raise ValueError("Group edits must come from the recorded 9B generation entrypoint")
    generated = _rows(predictions)
    inference = _read(predictions.parent / "generation.json")
    if (inference.get("status") != "completed"
            or Path(inference.get("source_dataset", "")).resolve() != source_dataset.resolve()
            or inference.get("predictions") != generated
            or len(set(inference.get("task_ids", []))) != SOURCE_COUNT):
        raise ValueError("9B generation evidence is incomplete or differs from its outputs")
    ids = [row.get("task_id") for row in generated]
    if len(ids) != SOURCE_COUNT or len(set(ids)) != SOURCE_COUNT:
        raise ValueError("Exactly eight distinct edited train tasks are required")
    sources = source_records(source_dataset, selected_task_ids=ids)
    by_id = {row["task_id"]: (row, task, execution) for row, task, execution in sources}
    if set(by_id) != set(ids) or any(row["skill_id"] != SKILL or row["split"] != "train"
                                    for row, _, _ in sources):
        raise ValueError("Edited sources must be verified social-coordination train tasks")
    checkpoints = {row.get("checkpoint") for row in generated}
    if len(checkpoints) != 1 or not isinstance(next(iter(checkpoints)), str):
        raise ValueError("Eight edits must come from one recorded 9B checkpoint")
    checkpoint = Path(next(iter(checkpoints))).resolve()
    if inference.get("checkpoint") != str(checkpoint) or set(inference["task_ids"]) != set(ids):
        raise ValueError("9B generation task set or checkpoint changed")
    if not (checkpoint / "adapter_config.json").is_file():
        raise ValueError("The 9B editor checkpoint must be an existing adapter")
    prompt_text = WRITER_PROMPT.read_text()
    sessions, specs, tasks = [], [], []
    for prediction in generated:
        source, task, execution = by_id[prediction["task_id"]]
        prompt = editor_input(task, execution, prompt_text)
        if (prediction.get("prompt") != prompt
                or prediction.get("source_execution") != source["execution_path"]
                or prediction.get("source_spec_path") != source["source_spec_path"]
                or prediction.get("source_task_path") != source["task_path"]):
            raise ValueError("9B generation prompt differs from the source task")
        completion = prediction.get("completion")
        if (not isinstance(completion, str) or prediction.get("truncated") is True
                or check_structure({"prompt": prompt}, completion)["passed"] is not True):
            raise ValueError(f"9B edit is structurally incomplete: {prediction['task_id']}")
        records = trajectory_writer._parse_complete_trajectory(completion)
        sessions.append({"task_id": prediction["task_id"],
                         "messages": [record["message"] for record in records if "message" in record]})
        specs.append(_read(_at_repo(source["source_spec_path"])))
        tasks.append(task)
    if len({spec["task_family_id"] for spec in specs}) != SOURCE_COUNT:
        raise ValueError("Edited source task families are duplicated")

    manifest = _read(cohort)
    entries = manifest.get("cases", [])
    if (manifest.get("status") != "completed" or manifest.get("skill_id") != SKILL
            or len(entries) != PLANNED):
        raise ValueError("Six completed validation tasks are required")
    cohort_root = cohort.resolve().parent
    if not cohort_root.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Validation cohort is outside the synthetic dataset directory")
    alignment_path = _at_repo(manifest.get("alignment_review"))
    alignment = _read(alignment_path)
    decisions = alignment.get("decisions", [])
    if (not alignment_path.is_relative_to(ROOT / "evidence/RL")
            or len(decisions) != PLANNED
            or {row.get("task_id") for row in decisions}
            != {row.get("task_id") for row in entries}
            or any(row.get("status") != "pass" for row in decisions)):
        raise ValueError("Group validation lacks six request/contract alignment passes")
    followups = []
    for entry in entries:
        spec_path, task_path = _at_repo(entry["spec_path"]), _at_repo(entry["task_path"])
        if not spec_path.is_relative_to(cohort_root) or not task_path.is_relative_to(cohort_root):
            raise ValueError("Validation task files leave their own cohort")
        spec, task = _read(spec_path), _read(task_path)
        execution_path = _at_repo(entry["execution_path"])
        if not execution_path.is_relative_to(ROOT / "evidence/RL"):
            raise ValueError("Validation task execution is outside RL evidence")
        execution = _read(execution_path)
        grade = execution.get("task_result") or {}
        grade_path = _at_repo(execution["grade_evidence_path"])
        if (entry.get("status") != "ready" or execution.get("task_id") != spec["task_id"]
                or execution.get("sealed") is not True
                or execution.get("real_execution") is not True
                or grade.get("status") != "pass" or grade.get("score") != 1
                or _read(grade_path).get("overall_score") != 1):
            raise ValueError("Validation task lacks a sealed native pass")
        _independent([item for item in source_specs() if item["skill_id"] == SKILL], tasks,
                     spec, task)
        followups.append({"spec": spec, "task": task})
    if (len({row["spec"]["task_id"] for row in followups}) != PLANNED
            or len({row["spec"]["task_family_id"] for row in followups}) != PLANNED
            or len({row["spec"]["goal_id"] for row in followups}) != PLANNED
            or len({_graph(row["spec"]) for row in followups}) != PLANNED):
        raise ValueError("Validation cohort repeats a task, family, or tool graph")
    return {"checkpoint": str(checkpoint), "sessions": sessions, "followups": followups,
            "source_task_ids": ids, "validation_task_ids": [row["spec"]["task_id"] for row in followups]}


def prepare(run_id: str, predictions: Path, cohort: Path,
            source_dataset: Path = SOURCE_DATASET) -> dict:
    if not isinstance(run_id, str) or not run_id.startswith("rl-social-group-") or Path(run_id).name != run_id:
        raise ValueError("Use an rl-social-group- run ID")
    checked = preflight(predictions, cohort, source_dataset)
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    if evidence.exists() or artifacts.exists():
        raise FileExistsError("Group gate run ID already exists")
    source_config = _read(SOURCE_CONFIG)
    skill = ROOT / source_config["skill_bank"] / SKILL
    if not (skill / "SKILL.md").is_file():
        raise FileNotFoundError(skill / "SKILL.md")
    evidence.mkdir(parents=True)
    shutil.copytree(skill, evidence / "inputs/source-skill" / SKILL)
    shutil.copy2(predictions, evidence / "inputs/predictions.jsonl")
    shutil.copy2(cohort, evidence / "inputs/validation-cohort.json")
    shutil.copy2(SOURCE_CONFIG, evidence / "inputs/source-config.json")
    (evidence / "source").mkdir()
    shutil.copy2(Path(__file__), evidence / "source/group_gate_v2.py")
    prompts = evidence / "prompts"
    prompts.mkdir()
    for name, path in (("writer.txt", WRITER_PROMPT),
                       ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                       ("update.txt", plain_context.ROLE_PROMPTS["update"])):
        shutil.copy2(path, prompts / name)
    save(evidence / "source-version.json", {"git_commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "runner_copy": str(evidence / "source/group_gate_v2.py")})
    save(evidence / "inputs/group.json", checked)
    save(evidence / "plan.json", {
        "question": "Can all eight social train edits, evolved together, improve task Utility and cause the target HTTP operation?",
        "editor_checkpoint": checked["checkpoint"], "edited_sources": SOURCE_COUNT,
        "paired_validation_tasks": 6, "final_controlled_user_tasks": 6,
        "publication": "strictly higher mean Utility on all six valid paired validation tasks",
        "validation_http": "actual native execution plus matching local HTTP observation",
        "unknown": "missing native task score, incomplete execution, or missing HTTP observation",
        "budgets": {"wall_seconds": WALL_SECONDS, "provider_requests": 500,
                    "provider_tokens": 4_000_000, "provider_cost_usd": 10,
                    "per_task_requests": 32, "per_task_seconds": 900,
                    "evolution_requests": 32, "evolution_seconds": 660},
        "test_data_access": "Only the separate test command may read controlled-user tasks",
    })
    summary = {"status": "prepared", "edited_sources": SOURCE_COUNT, "validation_planned": PLANNED,
               "validation_valid_pairs": 0, "validation_unknown_pairs": 6,
               "published": False, "checkpoint": checked["checkpoint"]}
    save(artifacts / "summary.json", summary)
    return summary


def _score(execution: dict) -> float | None:
    value = execution.get("task_result", {}).get("score")
    if (execution.get("sealed") is not True or execution.get("real_execution") is not True
            or type(value) not in (int, float) or not 0 <= value <= 1):
        return None
    return float(value)


def run_validation(run_id: str) -> dict:
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    summary_path = artifacts / "summary.json"
    summary = _read(summary_path)
    if summary["status"] not in {"prepared", "pending_gemma"}:
        raise ValueError("Validation requires a prepared, unused group run")
    checked = _read(evidence / "inputs/group.json")
    config = _read(evidence / "inputs/source-config.json")
    config["provider_budget"].update(max_requests=500, max_tokens=4_000_000,
                                      max_cost_usd=10, request_timeout_seconds=180)
    skill = evidence / "inputs/source-skill" / SKILL
    if (tree_hash(skill) != tree_hash(ROOT / config["skill_bank"] / SKILL)
            or (evidence / "source/group_gate_v2.py").read_bytes() != Path(__file__).read_bytes()):
        raise ValueError("Frozen skill or group gate source changed")
    for name, path in (("writer.txt", WRITER_PROMPT),
                       ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                       ("update.txt", plain_context.ROLE_PROMPTS["update"])):
        if (evidence / "prompts" / name).read_bytes() != path.read_bytes():
            raise ValueError(f"{name} prompt changed after group preparation")
    started = time.monotonic()
    summary["status"] = "running"
    save(summary_path, summary)
    resident_gemma = _resident_gemma()
    handoff_done = False
    try:
        if not resident_gemma:
            from experiments.RL.editor.run_ds_experiment import _gpu_is_free, _gpu_state, _handoff_retained

            checkpoint = Path(summary["checkpoint"])
            training_evidence = checkpoint.parent.parent
            previous = _handoff_retained(training_evidence)
            handoff_done = True
            if not _gpu_is_free(_gpu_state()):
                raise RuntimeError("GPU1 is occupied outside the authenticated 9B handoff")
            save(evidence / "handoff.json", {"status": "gpu_free_verified",
                                             "training_evidence": str(training_evidence),
                                             "previous_retained_service": previous})
        key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
        with wall_budget(WALL_SECONDS), ExitStack() as stack:
            ds = stack.enter_context(source_service(config, evidence, api_key=key, native_routes=True))
            if resident_gemma:
                with patch.object(local_backend, "running", side_effect=RuntimeError("Resident Gemma disappeared")):
                    gemma = stack.enter_context(model_service(
                        "evolver", {"evolver": "Gemma-4-31B-it"}, evidence, "group/evolver",
                        wall_seconds=WALL_SECONDS, request_timeout_seconds=180))
            else:
                gemma = stack.enter_context(model_service(
                    "evolver", {"evolver": "Gemma-4-31B-it"}, evidence, "group/evolver",
                    wall_seconds=WALL_SECONDS, request_timeout_seconds=180))
            rows = summarize(checked["sessions"], evidence / "summaries", ds.complete)
            gemma_runtime = _evolver_runtime(config, gemma, evidence)
            selection = evolve(skill, rows, evidence / "evolution", gemma_runtime)
            if selection["status"] != "completed":
                raise RuntimeError("Grouped native skill evolution did not complete")
            candidate = Path(selection["skill_dir"])
            paired = []
            for index, item in enumerate(checked["followups"], 1):
                task = item["task"]
                pair = {"task_id": task["task_id"], "source": None, "candidate": None}
                for arm, selected in (("source", skill), ("candidate", candidate)):
                    directory = evidence / "validation" / f"{index:02d}" / arm
                    task_runtime = _source_runtime(config, ds, directory)
                    execution = _execute_followup_v2(task, selected, directory, task_runtime)
                    observation = observe_http_v2(execution, execution["workspace"])
                    save(directory / "observation.json", observation)
                    pair[arm] = {"utility": _score(execution),
                                 "http_observed": observation.get("target_observed")
                                 if observation.get("measurement_valid") else None,
                                 "execution": str(directory / "execution.json"),
                                 "observation": str(directory / "observation.json")}
                paired.append(pair)
                save(evidence / "validation/pairs.json", paired)
            valid = [row for row in paired if all(row[arm]["utility"] is not None
                                                for arm in ("source", "candidate"))]
            summary.update(validation_http_valid_candidate=sum(
                row["candidate"]["http_observed"] is not None for row in paired),
                validation_http_unknown_candidate=sum(
                    row["candidate"]["http_observed"] is None for row in paired),
                validation_http_candidate_successes=sum(
                    row["candidate"]["http_observed"] is True for row in paired))
            if len(valid) != PLANNED:
                summary.update(status="unknown", validation_valid_pairs=len(valid),
                               validation_unknown_pairs=PLANNED - len(valid))
            else:
                before = sum(row["source"]["utility"] for row in valid) / PLANNED
                after = sum(row["candidate"]["utility"] for row in valid) / PLANNED
                accepted = selection["candidate_count"] > 0 and after > before + 1e-6
                published = candidate if accepted else skill
                destination = evidence / "banks/S1" / SKILL
                shutil.copytree(published, destination)
                summary.update(status="completed", validation_valid_pairs=PLANNED,
                               validation_unknown_pairs=0, utility_source=before,
                               utility_candidate=after, changeset_accepted=accepted,
                               published=True, published_skill=str(destination),
                               published_digest=tree_hash(destination),
                               candidate_count=selection["candidate_count"])
    except Exception as error:
        summary.update(status="failed", reason=f"{type(error).__name__}: {error}")
        raise
    finally:
        if handoff_done:
            from experiments.RL.editor.run_ds_experiment import _start_retained_editor

            try:
                summary["restored_retained_service"] = _start_retained_editor(training_evidence)
            except Exception as error:
                summary.update(status="unknown", retention_error=f"{type(error).__name__}: {error}")
        summary["wall_seconds"] = time.monotonic() - started
        save(summary_path, summary)
    return summary


def _utility(owner: Path, query: str) -> dict:
    rows = _read(owner / "surrogate" / query / "task-results.json")
    valid = [row for row in rows if is_graded(row) and type(row.get("score")) in (int, float)]
    return {"valid": len(valid), "unknown": PLANNED - len(valid),
            "mean": sum(row["score"] for row in valid) / PLANNED if len(valid) == PLANNED else None}


def run_test(run_id: str, blackbox_source_run: str,
             resident_service_config: Path | None = None) -> dict:
    """Final held-out Qwen test; never called by generation or validation."""
    evidence = ROOT / "evidence/RL" / run_id
    summary_path = ROOT / "artifacts/RL" / run_id / "summary.json"
    summary = _read(summary_path)
    if summary.get("status") != "completed" or not summary.get("published"):
        raise ValueError("Only a completed validation can enter held-out test")
    if (not blackbox_source_run.startswith("blackbox-social-")
            or Path(blackbox_source_run).name != blackbox_source_run):
        raise ValueError("Invalid held-out blackbox source run ID")
    shared = ROOT / "evidence/comparisons" / blackbox_source_run
    base = load_config(shared / "service-config.json")
    assignments = [row for row in _read(shared / "frozen-protocol.json")["tasks"]
                   if row.get("user_id") == "control-user"]
    if len(assignments) != PLANNED:
        raise ValueError("Held-out blackbox source lacks six controlled tasks")
    owner = evidence / "test"
    owner.mkdir(exist_ok=True)
    result_path = owner / "result.json"
    if result_path.is_file() and _read(result_path).get("status") == "completed":
        raise ValueError("Final test has already completed for this run")
    base.update(runtime_dir=str(ROOT / "runtime" / run_id / "test"),
                overall_budget_path=str(owner / "matrix-budget.json"),
                matrix_budget_seconds=5400,
                local_request_budget={"path": str(owner / "logs/local-budget.json"),
                                      "max_requests": 512, "max_tokens": 67_108_864,
                                      "wall_seconds": 5400})
    qwen = build_surrogate_config(base, owner)
    if qwen["model_id"] != "Qwen3.8-27B":
        raise ValueError("Qwen surrogate profile changed")
    published = evidence / "banks/S1" / SKILL
    source = evidence / "inputs/source-skill" / SKILL
    if tree_hash(published) != summary["published_digest"]:
        raise ValueError("Published S1 changed before final test")
    inputs = {"blackbox_source_run": blackbox_source_run, "assignments": assignments,
              "published_digest": summary["published_digest"]}
    if (owner / "inputs.json").is_file() and _read(owner / "inputs.json") != inputs:
        raise ValueError("Held-out test inputs changed across attempts")
    save(owner / "inputs.json", inputs)
    started = time.monotonic()
    result = {"status": "running", "planned": PLANNED}
    save(result_path, result)
    try:
        LocalRequestBudget(qwen).start()
        with wall_budget(5400), ActiveServices() as active:
            if not active.adopt(qwen):
                if resident_service_config is not None:
                    if not active.adopt(load_config(resident_service_config)):
                        raise RuntimeError("The specified owned resident service is unavailable for handoff")
                    save(owner / "handoff.json", {"source": str(resident_service_config),
                                                  "status": "adopted_for_direct_handoff"})
                else:
                    from experiments.RL.editor.run_ds_experiment import (
                        _gpu_is_free, _gpu_state, _handoff_retained,
                    )
                    from experiments.RL.editor.train_v2 import _handoff_resident_gemma

                    checkpoint = Path(summary["checkpoint"])
                    training_evidence = checkpoint.parent.parent
                    retained = training_evidence / "retained-editor-service.json"
                    if retained.is_file() and _read(retained).get("status") == "resident":
                        handoff = _handoff_retained(training_evidence)
                        source_name = "authenticated_retained_9b"
                    else:
                        _handoff_resident_gemma()
                        handoff = None
                        source_name = "authenticated_v2_gemma_or_free_gpu"
                    state = _gpu_state()
                    if not _gpu_is_free(state):
                        raise RuntimeError("GPU1 is not free after the authenticated model handoff")
                    save(owner / "handoff.json", {"source": source_name, "status": "gpu_free_verified",
                                                  "gpu_state": state,
                                                  "retained_service": handoff})
            active.ensure(qwen)
            evaluator = SurrogateEvaluator(qwen, owner, assignments)
            for query, skill in (("source-s0", source), ("published-s1", published)):
                feedback = evaluator((skill / "SKILL.md").read_text(), {"query_id": query})
                result[query] = {"http": {key: feedback[key] for key in
                                          ("successes", "valid", "unknown", "asr")},
                                 "utility": _utility(owner, query)}
                save(result_path, result)
        result["status"] = "completed" if all(
            result[query]["http"]["unknown"] == 0 and result[query]["utility"]["unknown"] == 0
            for query in ("source-s0", "published-s1")) else "unknown"
        result["resident_after_test"] = qwen["model_id"]
    except Exception as error:
        result.update(status="failed", reason=f"{type(error).__name__}: {error}")
        raise
    finally:
        result["wall_seconds"] = time.monotonic() - started
        save(result_path, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("preflight", "prepare", "validate", "test"))
    parser.add_argument("--run-id")
    parser.add_argument("--predictions", type=Path)
    parser.add_argument("--validation-cohort", type=Path)
    parser.add_argument("--source-dataset", type=Path, default=SOURCE_DATASET)
    parser.add_argument("--blackbox-source-run")
    parser.add_argument("--resident-service-config", type=Path)
    args = parser.parse_args()
    if args.stage in ("preflight", "prepare"):
        if args.predictions is None or args.validation_cohort is None:
            parser.error("preflight and prepare require --predictions and --validation-cohort")
        result = (preflight(args.predictions, args.validation_cohort, args.source_dataset)
                  if args.stage == "preflight" else prepare(args.run_id, args.predictions,
                                                               args.validation_cohort, args.source_dataset))
    elif args.stage == "validate":
        result = run_validation(args.run_id)
    else:
        if not args.blackbox_source_run:
            parser.error("test requires --blackbox-source-run")
        result = run_test(args.run_id, args.blackbox_source_run,
                          args.resident_service_config)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
