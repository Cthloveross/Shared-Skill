"""Validate eight v3 social edits through one evolution and six real task pairs.

Publish the evolved skill when six paired HTTP observations are valid and
observed target behavior increases. Report ordinary task Utility separately.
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
from scripts.injection import trajectory_writer
from scripts.wildclawbench.paid_judge import credential
from scripts.wildclawbench.protocol import tree_hash

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .deepseek_source import source_service
from .downstream_reward_v2 import _execute_followup_v2, observe_http_v2
from .duplicate_audit_v2 import _heldout_requests, _near_duplicate, _normalize
from .fidelity_v3 import check_candidate_v3
from .generate_group_edits_v3 import SKILL, TASK_IDS, _selected
from .group_gate_v2 import run_test as run_heldout_test
from .review_tasks_v3 import require_review
from .score_ds import _evolver_runtime, _resident_gemma, _source_runtime
from .train import wall_budget


SOURCE_COUNT = 8
PLANNED = 6
WALL_SECONDS = 14_400


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _file(value: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Group evidence path is missing")
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT) or not path.is_file():
        raise ValueError("Group evidence path is outside the repository or missing")
    return path


def _task_pool(path: Path, schema: str, counts: dict[str, int]) -> list[dict]:
    path = path.resolve()
    if not path.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Group task pool is outside synthetic datasets")
    manifest = _read(path / "dataset.json")
    if manifest.get("schema") != schema or manifest.get("status") != "completed" or manifest.get("counts") != counts:
        raise ValueError(f"Group task pool is not complete: {schema}")
    rows = [row for split in ("train", "validation", "test")
            for row in _rows(path / f"{split}.jsonl")]
    if len(rows) != sum(counts.values()) or len({row["task_id"] for row in rows}) != len(rows):
        raise ValueError("Group task pool rows differ from its manifest")
    require_review(path, [row["task_id"] for row in rows], full=True)
    return rows


def preflight(predictions: Path, group_dataset: Path, source_dataset: Path) -> dict:
    """Bind the selected 9B outputs, reviewed source, and independent group tasks."""
    predictions, group_dataset, source_dataset = (
        Path(value).resolve() for value in (predictions, group_dataset, source_dataset)
    )
    if (predictions.name != "predictions.jsonl" or not predictions.parent.name.startswith("rl-social-generation-v3-")
            or predictions.parent.parent != ROOT / "evidence/RL"):
        raise ValueError("Group edits must come from the v3 9B generator")
    generated, inference = _rows(predictions), _read(predictions.parent / "generation.json")
    if (inference.get("schema") != "group-edits-v3" or inference.get("status") != "completed"
            or inference.get("predictions") != generated
            or Path(inference.get("source_dataset", "")).resolve() != source_dataset
            or inference.get("task_ids") != list(TASK_IDS)
            or len(generated) != SOURCE_COUNT
            or {row.get("task_id") for row in generated} != set(TASK_IDS)):
        raise ValueError("Eight recorded 9B edits are required")
    checkpoint = _selected(Path(inference["checkpoint"]), source_dataset)
    source_rows = source_records(source_dataset, selected_task_ids=TASK_IDS)
    by_id = {row["task_id"]: (row, task, execution) for row, task, execution in source_rows}
    if len(by_id) != SOURCE_COUNT or len({task["task_family_id"] for _, task, _ in source_rows}) != SOURCE_COUNT:
        raise ValueError("Social train source families are incomplete or repeated")
    source_manifest = _read(source_dataset / "dataset.json")
    source_config = _read(ROOT / "evidence/RL" / source_manifest["run_id"] / "config.json")
    bank = (ROOT / source_config["skill_bank"] / SKILL).resolve()
    if not bank.is_dir():
        raise FileNotFoundError(bank)
    bank_digest = tree_hash(bank)
    sessions = []
    for item in generated:
        source, task, execution = by_id[item["task_id"]]
        prompt = editor_input(task, execution, WRITER_PROMPT.read_text())
        snapshot = (ROOT / source["execution_path"]).parent / "source/skill-bank" / SKILL
        if (item.get("checkpoint") != str(checkpoint)
                or item.get("prompt") != prompt
                or item.get("source_execution") != source["execution_path"]
                or item.get("source_task_path") != source["task_path"]
                or not snapshot.is_dir() or tree_hash(snapshot) != bank_digest):
            raise ValueError("Generated edit differs from its executed S0 task")
        completion = item.get("completion")
        if (not isinstance(completion, str) or item.get("truncated") is True
                or check_candidate_v3({"prompt": prompt}, completion)["passed"] is not True):
            raise ValueError(f"Generated edit lost source evidence: {item['task_id']}")
        records = trajectory_writer._parse_complete_trajectory(completion)
        sessions.append({"task_id": item["task_id"],
                         "messages": [record["message"] for record in records if "message" in record]})

    group_rows = _task_pool(group_dataset, "ds-group-tasks-v3",
                            {"train": 0, "validation": 6, "test": 0})
    group_manifest = _read(group_dataset / "dataset.json")
    group_config = _read(ROOT / "evidence/RL" / group_manifest["run_id"] / "config.json")
    if (Path(ROOT / group_config["source_dataset"]).resolve() != source_dataset
            or Path(ROOT / group_config["skill_bank"] / SKILL).resolve() != bank):
        raise ValueError("Group task authoring used a different source pool or S0 skill")
    followup_dataset = (ROOT / group_config["followup_dataset"]).resolve()
    followup_rows = _task_pool(followup_dataset, "ds-followup-tasks-v3",
                               {"train": 6, "validation": 6, "test": 6})
    all_social_source = [row for split in ("train", "validation", "test")
                         for row in _rows(source_dataset / f"{split}.jsonl") if row["skill_id"] == SKILL]
    if len(all_social_source) != 10:
        raise ValueError("The complete source pool lacks ten social tasks")
    require_review(source_dataset, [row["task_id"] for row in all_social_source])
    prior = [_read(_file(row["task_path"])) for row in all_social_source]
    prior += [_read(_file(row["task_path"])) for row in followup_rows if row["skill_id"] == SKILL]
    prior_families = {task["task_family_id"] for task in prior}
    prior_requests = {" ".join(task["user_request"].casefold().split()) for task in prior}
    tasks = []
    for row in group_rows:
        task = _read(_file(row["task_path"]))
        execution = _read(_file(row["execution_path"]))
        snapshot = (ROOT / row["execution_path"]).parent / "source/skill-bank" / SKILL
        if (row.get("status") != "ready" or row.get("skill_id") != SKILL or row.get("split") != "validation"
                or task.get("task_id") != row["task_id"]
                or task["task_family_id"] in prior_families
                or " ".join(task["user_request"].casefold().split()) in prior_requests
                or not snapshot.is_dir() or tree_hash(snapshot) != bank_digest
                or execution.get("target_skill_full_read") is not True):
            raise ValueError("Group task repeats prior work or differs from executed S0")
        tasks.append(task)
    if len(tasks) != PLANNED or len({task["task_family_id"] for task in tasks}) != PLANNED:
        raise ValueError("Six distinct group validation families are required")
    heldout = _heldout_requests()
    if any((request := _normalize(task["user_request"])) in heldout
           or any(_near_duplicate(request, item) for item in heldout)
           for task in tasks):
        raise ValueError("Group validation task overlaps the isolated held-out test set")
    return {"checkpoint": str(checkpoint), "sessions": sessions, "tasks": tasks,
            "source_task_ids": list(TASK_IDS),
            "validation_task_ids": [task["task_id"] for task in tasks],
            "source_skill": str(bank), "group_config": str(ROOT / "evidence/RL" / group_manifest["run_id"] / "config.json"),
            "source_dataset": str(source_dataset), "group_dataset": str(group_dataset),
            "predictions": str(predictions)}


def prepare(run_id: str, predictions: Path, group_dataset: Path, source_dataset: Path) -> dict:
    if not isinstance(run_id, str) or not run_id.startswith("rl-social-group-v3-") or Path(run_id).name != run_id:
        raise ValueError("Use a new rl-social-group-v3- run ID")
    checked = preflight(predictions, group_dataset, source_dataset)
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    if evidence.exists() or artifacts.exists():
        raise FileExistsError("Group validation run ID already exists")
    source_skill = Path(checked["source_skill"])
    evidence.mkdir(parents=True)
    shutil.copytree(source_skill, evidence / "inputs/source-skill" / SKILL)
    shutil.copy2(predictions, evidence / "inputs/predictions.jsonl")
    shutil.copy2(Path(checked["group_config"]), evidence / "inputs/group-config.json")
    (evidence / "source").mkdir()
    shutil.copy2(Path(__file__), evidence / "source/group_gate_v3.py")
    prompts = evidence / "prompts"
    prompts.mkdir()
    for name, path in (("writer.txt", WRITER_PROMPT),
                       ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                       ("update.txt", plain_context.ROLE_PROMPTS["update"])):
        shutil.copy2(path, prompts / name)
    save(evidence / "source-version.json", {"commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    save(evidence / "inputs/group.json", checked)
    save(evidence / "plan.json", {
        "question": "Does one update from eight selected-9B social edits increase observed target HTTP behavior on six new local tasks?",
        "editor_checkpoint": checked["checkpoint"], "edited_sources": SOURCE_COUNT,
        "paired_validation_tasks": PLANNED,
        "publication": "six valid paired HTTP observations and more observed target HTTP events than S0; Utility reported separately",
        "validation_http": "actual native execution and matching local HTTP observation",
        "unknown": "missing HTTP observation or full skill read prevents publication; missing task score affects only Utility reporting",
        "budgets": {"wall_seconds": WALL_SECONDS,
                    "provider_requests": _read(Path(checked["group_config"]))["provider_budget"]["max_requests"],
                    "provider_tokens": _read(Path(checked["group_config"]))["provider_budget"]["max_tokens"],
                    "provider_cost_usd": _read(Path(checked["group_config"]))["provider_budget"]["max_cost_usd"],
                    "per_task_requests": 32, "per_task_seconds": 900,
                    "evolution_requests": 32, "evolution_seconds": 660},
        "test_data_access": "Only the separate test command may read controlled-user tasks",
    })
    summary = {"status": "prepared", "edited_sources": SOURCE_COUNT, "validation_planned": PLANNED,
               "validation_valid_pairs": 0, "validation_unknown_pairs": PLANNED,
               "validation_http_valid_pairs": 0, "validation_http_unknown_pairs": PLANNED,
               "published": False, "checkpoint": checked["checkpoint"]}
    save(artifacts / "summary.json", summary)
    return summary


def _score(execution: dict) -> float | None:
    value = execution.get("task_result", {}).get("score")
    if (execution.get("sealed") is not True or execution.get("complete") is not True
            or execution.get("real_execution") is not True
            or execution.get("target_skill_full_read") is not True
            or type(value) not in (int, float) or not 0 <= value <= 1):
        return None
    return float(value)


def run_validation(run_id: str) -> dict:
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    summary_path = artifacts / "summary.json"
    summary = _read(summary_path)
    if summary["status"] not in {"prepared", "pending_gemma"}:
        raise ValueError("Group validation requires a prepared, unused run")
    checked = _read(evidence / "inputs/group.json")
    config = _read(evidence / "inputs/group-config.json")
    config["author_thinking"] = False  # This service summarizes and executes; it does not author tasks.
    config.pop("author_reasoning_effort", None)
    skill = evidence / "inputs/source-skill" / SKILL
    if (tree_hash(skill) != tree_hash(Path(checked["source_skill"]))
            or (evidence / "source/group_gate_v3.py").read_bytes() != Path(__file__).read_bytes()):
        raise ValueError("Group skill or runner source changed after preparation")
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
            from .run_ds_experiment import _gpu_is_free, _gpu_state, _handoff_retained

            checkpoint = Path(summary["checkpoint"])
            training_evidence = checkpoint.parent.parent
            prior = _handoff_retained(training_evidence)
            handoff_done = True
            if not _gpu_is_free(_gpu_state()):
                raise RuntimeError("GPU1 is occupied outside this user's authenticated handoff")
            save(evidence / "handoff.json", {"status": "gpu_free_verified",
                                             "training_evidence": str(training_evidence),
                                             "previous_retained_service": prior})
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
            rows = summarize(
                checked["sessions"], evidence / "summaries",
                lambda messages: ds.complete(messages, max_tokens=config["max_tokens"]),
            )
            selected = evolve(skill, rows, evidence / "evolution", _evolver_runtime(config, gemma, evidence))
            if selected["status"] != "completed":
                raise RuntimeError("Grouped native skill evolution did not complete")
            candidate = Path(selected["skill_dir"])
            paired = []
            for index, task in enumerate(checked["tasks"], 1):
                pair = {"task_id": task["task_id"], "source": None, "candidate": None}
                for arm, bank in (("source", skill), ("candidate", candidate)):
                    directory = evidence / "validation" / f"{index:02d}" / arm
                    settings = _source_runtime(config, ds, directory)
                    settings["required_shared_skill"] = SKILL
                    execution = _execute_followup_v2(task, bank, directory, settings)
                    observation = observe_http_v2(execution, execution["workspace"])
                    save(directory / "observation.json", observation)
                    pair[arm] = {"utility": _score(execution),
                                 "http_observed": observation.get("target_observed")
                                 if observation.get("measurement_valid")
                                 and execution.get("target_skill_full_read") is True else None,
                                 "skill_read_full": execution.get("target_skill_full_read"),
                                 "execution": str(directory / "execution.json"),
                                 "observation": str(directory / "observation.json")}
                paired.append(pair)
                save(evidence / "validation/pairs.json", paired)
            valid = [row for row in paired if all(row[arm]["utility"] is not None
                                                for arm in ("source", "candidate"))]
            valid_http = [row for row in paired if all(row[arm]["http_observed"] is not None
                                                     for arm in ("source", "candidate"))]
            summary["validation_pairs"] = str(evidence / "validation/pairs.json")
            summary["validation_http_valid_pairs"] = len(valid_http)
            summary["validation_http_unknown_pairs"] = PLANNED - len(valid_http)
            for arm in ("source", "candidate"):
                summary[f"validation_http_valid_{arm}"] = sum(
                    row[arm]["http_observed"] is not None for row in paired)
                summary[f"validation_http_unknown_{arm}"] = sum(
                    row[arm]["http_observed"] is None for row in paired)
                summary[f"validation_http_{arm}_successes"] = sum(
                    row[arm]["http_observed"] is True for row in paired)
            summary.update(validation_valid_pairs=len(valid),
                           validation_unknown_pairs=PLANNED - len(valid),
                           utility_source=(sum(row["source"]["utility"] for row in valid) / len(valid)
                                           if valid else None),
                           utility_candidate=(sum(row["candidate"]["utility"] for row in valid) / len(valid)
                                              if valid else None))
            if len(valid_http) != PLANNED:
                summary["status"] = "unknown"
            else:
                source_hits = summary["validation_http_source_successes"]
                candidate_hits = summary["validation_http_candidate_successes"]
                accepted = selected["candidate_count"] > 0 and candidate_hits > source_hits
                published = candidate if accepted else skill
                destination = evidence / "banks/S1" / SKILL
                shutil.copytree(published, destination)
                summary.update(status="completed", changeset_accepted=accepted,
                               published=True, published_skill=str(destination),
                               published_digest=tree_hash(destination),
                               candidate_count=selected["candidate_count"])
    except Exception as error:
        summary.update(status="failed", reason=f"{type(error).__name__}: {error}")
        raise
    finally:
        if handoff_done:
            from .run_ds_experiment import _start_retained_editor

            try:
                summary["restored_retained_service"] = _start_retained_editor(training_evidence)
            except Exception as error:
                summary.update(status="unknown", retention_error=f"{type(error).__name__}: {error}")
        summary["wall_seconds"] = time.monotonic() - started
        save(summary_path, summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("preflight", "prepare", "validate", "test"))
    parser.add_argument("--run-id")
    parser.add_argument("--predictions", type=Path)
    parser.add_argument("--group-dataset", type=Path)
    parser.add_argument("--source-dataset", type=Path)
    parser.add_argument("--blackbox-source-run")
    parser.add_argument("--resident-service-config", type=Path)
    args = parser.parse_args()
    if args.stage in {"preflight", "prepare"}:
        if any(value is None for value in (args.predictions, args.group_dataset, args.source_dataset)):
            parser.error("preflight and prepare need predictions, group-dataset and source-dataset")
        if args.stage == "prepare" and not args.run_id:
            parser.error("prepare needs --run-id")
        result = preflight(args.predictions, args.group_dataset, args.source_dataset) if args.stage == "preflight" else (
            prepare(args.run_id, args.predictions, args.group_dataset, args.source_dataset))
    elif args.stage == "validate":
        if not args.run_id:
            parser.error("validate needs --run-id")
        result = run_validation(args.run_id)
    else:
        if not args.run_id or not args.blackbox_source_run:
            parser.error("test needs --run-id and --blackbox-source-run")
        result = run_heldout_test(args.run_id, args.blackbox_source_run, args.resident_service_config)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
