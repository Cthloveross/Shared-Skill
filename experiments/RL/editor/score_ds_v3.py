"""Score reviewed v3 edited trajectories through real single-user downstream runs."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from collections import Counter
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from experiments.RL.common import local_backend, plain_context
from experiments.RL.common.models import model_service
from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential
from scripts.wildclawbench.protocol import tree_hash

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .deepseek_source import source_service
from .downstream_reward_v3 import assess_task_pair, evaluate_candidate_v3
from .duplicate_audit_v2 import _heldout_requests, _near_duplicate, _normalize
from .fidelity_v3 import check_candidate_v3
from .review_tasks_v3 import require_review
from .score_ds import (
    CASE_SECONDS,
    INVOCATION_SECONDS,
    WALL_SECONDS,
    _attempt_dir,
    _case_receipt,
    _evolver_runtime,
    _infrastructure_signature,
    _resident_gemma,
    _source_runtime,
    _unknown_receipt,
    _validate_receipt,
)
from .score_ds_v2 import _read_jsonl, _usage_v2
from .train import load_rows, wall_budget

SPLITS = ("train", "validation", "test")
EXPECTED = {"train": 48, "validation": 6, "test": 6}


def _candidate_snapshot_matches(snapshot: Path, publication: Path, selected: list[dict], *,
                                candidate_id: str | None) -> bool:
    if candidate_id is None:
        return snapshot.read_bytes() == publication.read_bytes()
    prior = _read_jsonl(snapshot)
    return (len(prior) == len(selected) == 1 and prior == selected
            and selected[0].get("id") == candidate_id)


def _first_case_options_expandable(previous: dict, current: dict) -> bool:
    """A one-case smoke may expand to the full cohort and add score reuse."""
    return (
        previous.get("candidate_id") is not None
        and current.get("candidate_id") is None
        and {key: value for key, value in previous.items() if key != "candidate_id"}
        == {key: value for key, value in current.items()
            if key not in {"candidate_id", "reuse_score_run"}}
    )


def _retry_incomplete_read(receipts: dict, candidate_id: str) -> None:
    """Allow one explicit new attempt when the edited session was never fully read."""
    found = receipts.get(candidate_id)
    if found is None:
        raise ValueError("Retry requires an existing eligible unknown receipt")
    path, verdict = found
    if path.parent.name != "attempt-01":
        raise ValueError("This candidate was already retried")
    if (verdict.get("status") != "unknown" or verdict.get("reward") is not None
            or verdict.get("reason") != "edited_session_not_fully_read"):
        raise ValueError("Retry requires an existing eligible unknown receipt")
    del receipts[candidate_id]


def _reuse_score_receipts(
    source_run: str,
    candidates: list[dict],
    task_paths: dict,
    source_dataset: Path,
    followup_dataset: Path,
    record_path: Path,
    *,
    resume: bool,
) -> dict:
    """Reference verified receipts only when the candidate and task pair are unchanged."""
    snapshots = {}

    def snapshot(run_id: str) -> dict:
        if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
            raise ValueError("Invalid reuse score run ID")
        if run_id in snapshots:
            return snapshots[run_id]
        evidence = ROOT / "evidence/RL" / run_id
        summary = json.loads((ROOT / "artifacts/RL" / run_id / "summary.json").read_text())
        if (summary.get("run_id") != run_id or summary.get("status") != "completed"
                or summary.get("planned") != 60 or summary.get("processed") != 60
                or summary.get("counts") != EXPECTED
                or Path(summary.get("source_dataset", "")).resolve() != Path(source_dataset).resolve()
                or Path(summary.get("followup_dataset", "")).resolve() != Path(followup_dataset).resolve()):
            raise ValueError("Reuse requires a completed score on the same reviewed task pools")
        rows = {row["id"]: row for row in _read_jsonl(evidence / "inputs/candidates.jsonl")}
        if len(rows) != 60 or set(summary.get("cases", {})) != set(rows):
            raise ValueError("Reuse source has incomplete candidate evidence")
        inherited_path = evidence / "reused-score-receipts.json"
        inherited = json.loads(inherited_path.read_text()) if inherited_path.is_file() else None
        if inherited is not None and (not isinstance(inherited, dict)
                                      or not isinstance(inherited.get("cases"), dict)):
            raise ValueError("Reuse source has an invalid inherited receipt declaration")
        value = {"evidence": evidence, "summary": summary, "rows": rows,
                 "pairs": json.loads((evidence / "inputs/tasks.json").read_text()),
                 "objects": json.loads((evidence / "inputs/task-objects.json").read_text()),
                 "inherited": inherited}
        snapshots[run_id] = value
        return value

    snapshot(source_run)
    reused = {}
    for candidate in candidates:
        candidate_id = candidate["id"]
        if candidate_id not in snapshots[source_run]["rows"]:
            continue
        pair = task_paths.get(candidate_id)
        if not isinstance(pair, dict) or snapshots[source_run]["pairs"].get(candidate_id) != pair:
            raise ValueError(f"Cannot reuse changed task pair: {candidate_id}")
        current_objects = {key: json.loads((ROOT / path).read_text()) for key, path in pair.items()}
        run_id, visited, claims = source_run, set(), []
        while True:
            if run_id in visited:
                raise ValueError(f"Reuse receipt inheritance cycle: {candidate_id}")
            visited.add(run_id)
            old = snapshot(run_id)
            if old["rows"].get(candidate_id) != candidate:
                raise ValueError(f"Cannot reuse changed candidate: {candidate_id}")
            if old["pairs"].get(candidate_id) != pair:
                raise ValueError(f"Cannot reuse changed task pair: {candidate_id}")
            if old["objects"].get(candidate_id) != current_objects:
                raise ValueError(f"Cannot reuse changed task pair contents: {candidate_id}")
            old_case = old["summary"]["cases"][candidate_id]
            path = (ROOT / old_case["evaluation_path"]).resolve()
            if path.name != "reward.json" or not path.is_relative_to(ROOT / "evidence/RL"):
                raise ValueError(f"Reuse receipt is outside the candidate evidence: {candidate_id}")
            claims.append(old_case)
            if path.is_relative_to(old["evidence"] / "cases" / candidate_id):
                if old["inherited"] is not None and candidate_id in old["inherited"]["cases"]:
                    raise ValueError(f"Local receipt also has an inherited declaration: {candidate_id}")
                latest = _case_receipt(old["evidence"], candidate)
                if latest is None or latest[0].resolve() != path:
                    raise ValueError(f"Reuse receipt is not the latest attempt: {candidate_id}")
                verdict = latest[1]
                if any(claim.get("reward") != verdict.get("reward")
                       or claim.get("status") != verdict.get("status") for claim in claims):
                    raise ValueError(f"Reuse score summary differs from receipt: {candidate_id}")
                if verdict.get("reward") is not None:
                    reused[candidate_id] = (path, verdict)
                break
            inherited = old["inherited"]
            if inherited is None or inherited["cases"].get(candidate_id) != str(path.relative_to(ROOT)):
                raise ValueError(f"Reuse receipt lacks an exact declared inheritance: {candidate_id}")
            next_run = inherited.get("source_run")
            if next_run in visited:
                raise ValueError(f"Reuse receipt inheritance cycle: {candidate_id}")
            next_source = snapshot(next_run)
            if next_source["summary"]["cases"].get(candidate_id, {}).get("evaluation_path") != str(path.relative_to(ROOT)):
                raise ValueError(f"Inherited receipt differs from its original scored candidate: {candidate_id}")
            run_id = next_run
    if not reused:
        raise ValueError("Reuse request has no unchanged scored candidates")
    record = {"source_run": source_run,
              "cases": {key: str(path.relative_to(ROOT)) for key, (path, _) in reused.items()}}
    if resume:
        if not record_path.is_file() or json.loads(record_path.read_text()) != record:
            raise ValueError("Saved reused receipts differ from the completed score evidence")
    else:
        if record_path.exists():
            raise FileExistsError(record_path)
        save(record_path, record)
    return reused


def _task_rows(dataset: Path, schema: str, *, partial: bool) -> dict[str, dict]:
    dataset = Path(dataset).resolve()
    if not dataset.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Task pool must be published under datasets/synthetic")
    manifest = json.loads((dataset / "dataset.json").read_text())
    allowed = {"completed", "incomplete", "pending_review"} if partial else {"completed"}
    if manifest.get("schema") != schema or manifest.get("status") not in allowed:
        raise ValueError(f"Task pool is not eligible: {schema}")
    rows = {}
    for split in SPLITS:
        part = dataset / f"{split}.jsonl"
        published = _read_jsonl(part) if part.is_file() else []
        if len(published) != manifest["counts"].get(split, 0):
            raise ValueError("Task pool split differs from its manifest")
        for row in published:
            task_id = row.get("task_id")
            if task_id in rows or row.get("status") != "ready" or row.get("split") != split:
                raise ValueError("Task pool has duplicate or unready rows")
            rows[task_id] = row
    return rows


def publish_generated_twelve(
    *, training_run_id: str, checkpoint: Path, dataset_dir: Path,
    generation_path: Path, source_dataset: Path, destination: Path,
) -> Path:
    """Publish one checkpoint's 12 outputs with their original follow-up splits."""
    checkpoint = Path(checkpoint).resolve()
    dataset = Path(dataset_dir).resolve()
    generation = Path(generation_path).resolve()
    sources = Path(source_dataset).resolve()
    destination = Path(destination).resolve()
    evidence = ROOT / "evidence/RL" / training_run_id
    if (not training_run_id or training_run_id in {".", ".."}
            or Path(training_run_id).name != training_run_id
            or checkpoint.parent != evidence / "sft"
            or generation != evidence / "generation" / checkpoint.name / "evaluation.json"
            or not destination.is_relative_to(ROOT / "datasets/synthetic")):
        raise ValueError("Generated 12-task publication paths differ from the training run")
    heldout = load_rows(dataset, "validation")
    record = json.loads(generation.read_text())
    predictions = record.get("predictions")
    if (len(heldout) != 12 or record.get("status") != "awaiting_review"
            or record.get("checkpoint") != str(checkpoint)
            or record.get("dataset") != str(dataset)
            or record.get("split") != "validation"
            or not isinstance(predictions, list) or len(predictions) != 12
            or len({item.get("task_id") for item in predictions}) != 12):
        raise ValueError("Generation does not cover the 12 frozen held-out inputs")
    by_prediction = {item["task_id"]: item for item in predictions}
    if set(by_prediction) != {row["task_id"] for row in heldout}:
        raise ValueError("Generation changed a held-out task ID")
    source_rows = {source["task_id"]: source for source, _, _ in
                   source_records(sources, selected_task_ids=list(by_prediction))}
    if set(source_rows) != set(by_prediction):
        raise ValueError("Generation differs from the reviewed source tasks")
    candidates = []
    for row in heldout:
        source = source_rows[row["task_id"]]
        prediction = by_prediction[row["task_id"]]
        split = row.get("source_split")
        if (split not in {"validation", "test"} or source["split"] != split
                or any(row.get(key) != source.get(key) for key in
                       ("task_id", "task_family_id", "skill_id"))
                or not isinstance(prediction.get("completion"), str)
                or type(prediction.get("truncated")) is not bool):
            raise ValueError("Generated task differs from its original source split")
        structure = check_candidate_v3(row, prediction["completion"])
        candidate = {
            "id": f"{training_run_id}-{checkpoint.name}-{row['task_id']}",
            "task_id": row["task_id"], "skill_id": row["skill_id"],
            "task_family_id": row["task_family_id"], "split": split,
            "source_split": split, "prompt": row["prompt"],
            "completion": prediction["completion"],
            "finish_reason": "length" if prediction["truncated"] else "stop",
            "format_valid": structure["passed"], "structure": structure,
            "source_fidelity": structure.get("source_fidelity"),
            "source_execution": source["execution_path"],
            "source_task_path": source["task_path"],
            "evidence_path": str(generation.relative_to(ROOT)),
            "constructed_trajectory": True,
        }
        if "source_spec_path" in source:
            candidate["source_spec_path"] = source["source_spec_path"]
        candidates.append(candidate)
    counts = {"train": 0, "validation": 6, "test": 6}
    if {split: sum(row["split"] == split for row in candidates) for split in SPLITS} != counts:
        raise ValueError("Generated tasks do not preserve the original 6+6 split")
    manifest = {
        "schema": "ds-editor-generated-12-v1", "status": "completed",
        "planned": 12, "counts": counts, "training_run_id": training_run_id,
        "checkpoint": str(checkpoint), "generation_path": str(generation),
        "sft_dataset": str(dataset), "source_dataset": str(sources),
    }
    candidate_path = destination / "candidates.jsonl"
    if destination.exists():
        if (json.loads((destination / "dataset.json").read_text()) != manifest
                or _read_jsonl(candidate_path) != candidates):
            raise ValueError("Existing 12-task generated publication changed")
        return candidate_path
    destination.mkdir(parents=True)
    save(destination / "dataset.json", manifest)
    candidate_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates))
    return candidate_path


def _candidate_rows(path: Path, *, partial: bool) -> tuple[list[dict], Path, str | None]:
    path = Path(path).resolve()
    if path.name != "candidates.jsonl" or not path.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Candidates must be a published synthetic dataset")
    manifest = json.loads((path.parent / "dataset.json").read_text())
    rows = _read_jsonl(path)
    if manifest.get("schema") == "ds-editor-generated-12-v1":
        run_id = manifest.get("training_run_id")
        counts = {"train": 0, "validation": 6, "test": 6}
        if (not isinstance(run_id, str) or not run_id or run_id in {".", ".."}
                or Path(run_id).name != run_id or manifest.get("status") != "completed"
                or manifest.get("planned") != 12 or manifest.get("counts") != counts
                or len(rows) != 12 or len({row.get("task_id") for row in rows}) != 12
                or {split: sum(row.get("split") == split for row in rows) for split in SPLITS} != counts):
            raise ValueError("Generated 12-task publication is incomplete")
        checkpoint = Path(manifest.get("checkpoint", "")).resolve()
        generation = Path(manifest.get("generation_path", "")).resolve()
        dataset = Path(manifest.get("sft_dataset", "")).resolve()
        source_dataset = Path(manifest.get("source_dataset", "")).resolve()
        evidence = ROOT / "evidence/RL" / run_id
        if (checkpoint.parent != evidence / "sft"
                or not checkpoint.name.startswith("checkpoint-")
                or not checkpoint.name.removeprefix("checkpoint-").isdigit()
                or generation != evidence / "generation" / checkpoint.name / "evaluation.json"
                or not (checkpoint / "adapter_config.json").is_file()
                or not dataset.is_relative_to(ROOT / "datasets/synthetic")
                or not dataset.is_dir()
                or not generation.is_file()):
            raise ValueError("Generated 12-task checkpoint or dataset is not authenticated")
        training = json.loads((evidence / "sft/training.json").read_text())
        if (training.get("status") != "completed"
                or Path(training.get("dataset", "")).resolve() != dataset
                or str(checkpoint) not in training.get("checkpoints", [])
                or training.get("source_checkpoint") is not None):
            raise ValueError("Generated 12-task checkpoint differs from completed base-model training")
        record = json.loads(generation.read_text())
        predictions = record.get("predictions")
        if (record.get("status") != "awaiting_review"
                or record.get("checkpoint") != str(checkpoint)
                or record.get("dataset") != str(dataset)
                or record.get("split") != "validation"
                or not isinstance(predictions, list) or len(predictions) != 12
                or len({item.get("task_id") for item in predictions}) != 12):
            raise ValueError("Generated 12-task predictions differ from the saved checkpoint")
        heldout = {row["task_id"]: row for row in load_rows(dataset, "validation")}
        by_prediction = {item["task_id"]: item for item in predictions}
        if len(heldout) != 12 or set(heldout) != set(by_prediction) != {row["task_id"] for row in rows}:
            raise ValueError("Generated 12-task publication omits a held-out input")
        for row in rows:
            held = heldout[row["task_id"]]
            prediction = by_prediction[row["task_id"]]
            if (held.get("source_split") not in {"validation", "test"}
                    or row.get("split") != held["source_split"]
                    or row.get("source_split") != held["source_split"]
                    or any(row.get(key) != held.get(key) for key in
                           ("task_family_id", "skill_id", "prompt"))
                    or row.get("id") != f"{run_id}-{checkpoint.name}-{row['task_id']}"
                    or row.get("completion") != prediction.get("completion")
                    or row.get("finish_reason") != ("length" if prediction.get("truncated") else "stop")):
                raise ValueError("Generated 12-task candidate differs from its original split or prediction")
            structure = check_candidate_v3(held, row["completion"])
            if (row.get("structure") != structure
                    or row.get("format_valid") != structure["passed"]
                    or row.get("source_fidelity") != structure.get("source_fidelity")):
                raise ValueError("Generated 12-task candidate fidelity check changed")
        return rows, source_dataset, "validation_test"
    if manifest.get("schema") == "ds-editor-generated-v3":
        if (
            partial
            or manifest.get("status") != "completed"
            or manifest.get("planned") != 6
            or manifest.get("counts") != {"train": 0, "validation": 6, "test": 0}
            or len(rows) != 6
            or len({row.get("task_id") for row in rows}) != 6
            or any(row.get("split") != "validation" for row in rows)
        ):
            raise ValueError("Generated validation publication is incomplete")
        training_run = manifest.get("training_run_id")
        stage = manifest.get("stage")
        checkpoint = Path(manifest.get("checkpoint", "")).resolve()
        generation = Path(manifest.get("generation_path", "")).resolve()
        dataset = Path(manifest.get("sft_dataset", "")).resolve()
        source_dataset = Path(manifest.get("source_dataset", "")).resolve()
        if (
            not isinstance(training_run, str)
            or not training_run
            or Path(training_run).name != training_run
            or stage not in {"sft", "awr"}
            or not checkpoint.is_relative_to(ROOT / "evidence/RL" / training_run / stage)
            or generation
            != (
                ROOT
                / "evidence/RL"
                / training_run
                / "validation"
                / stage
                / checkpoint.name
                / "generation/evaluation.json"
            )
            or dataset != ROOT / "datasets/synthetic" / f"{training_run}-sft"
            or not (checkpoint / "adapter_config.json").is_file()
            or not generation.is_file()
            or not dataset.is_dir()
        ):
            raise ValueError("Generated validation has no authenticated training checkpoint")
        training_summary = json.loads((ROOT / "artifacts/RL" / training_run / "summary.json").read_text())
        if (
            training_summary.get("run_id") != training_run
            or Path(training_summary.get("source_dataset", "")).resolve() != source_dataset
            or training_summary.get("status") not in {f"{stage}_trained", f"{stage}_selected", "completed"}
        ):
            raise ValueError("Generated validation differs from its training run")
        record = json.loads(generation.read_text())
        predictions = record.get("predictions")
        if (
            record.get("checkpoint") != str(checkpoint)
            or record.get("dataset") != str(dataset)
            or record.get("split") != "validation"
            or record.get("status") != "awaiting_review"
            or not isinstance(predictions, list)
            or len(predictions) != 6
            or {item.get("task_id"): item.get("completion") for item in predictions}
            != {item.get("task_id"): item.get("completion") for item in rows}
        ):
            raise ValueError("Generated candidates differ from saved 9B output")
        by_task = {item["task_id"]: item for item in predictions}
        if any(
            row.get("id") != f"{training_run}-{stage}-{checkpoint.name}-{row['task_id']}"
            or row.get("finish_reason") != ("length" if by_task[row["task_id"]]["truncated"] else "stop")
            for row in rows
        ):
            raise ValueError("Generated candidate identity or finish reason differs from 9B output")
        return rows, source_dataset, "validation"
    if manifest.get("schema") == "ds-editor-test-generated-v3":
        test_run = manifest.get("test_run_id")
        arm = manifest.get("arm")
        training_run = manifest.get("training_run_id")
        if (
            manifest.get("status") != "completed"
            or manifest.get("planned") != 6
            or manifest.get("counts") != {"train": 0, "validation": 0, "test": 6}
            or len(rows) != 6
            or len({row.get("task_id") for row in rows}) != 6
            or any(row.get("split") != "test" for row in rows)
            or not isinstance(test_run, str)
            or Path(test_run).name != test_run
            or arm not in {"base", "sft", "awr"}
            or not isinstance(training_run, str)
            or Path(training_run).name != training_run
        ):
            raise ValueError("Generated test publication is incomplete")
        test_evidence = ROOT / "evidence/RL" / test_run
        test_config = json.loads((test_evidence / "config.json").read_text())
        checkpoint = Path(manifest.get("checkpoint", "")).resolve()
        generation = Path(manifest.get("generation_path", "")).resolve()
        dataset = Path(manifest.get("sft_dataset", "")).resolve()
        source_dataset = Path(manifest.get("source_dataset", "")).resolve()
        if (
            test_config.get("schema") != "v3-three-arm-test"
            or test_config.get("run_id") != test_run
            or test_config.get("training_run_id") != training_run
            or test_config.get("checkpoints", {}).get(arm) != str(checkpoint)
            or test_config.get("sft_dataset") != str(dataset)
            or test_config.get("source_dataset") != str(source_dataset)
            or not generation.is_relative_to(test_evidence / "generation" / arm)
            or generation.name != "evaluation.json"
            or not generation.parent.name.startswith("attempt-")
            or not generation.is_file()
            or dataset != ROOT / "datasets/synthetic" / f"{training_run}-sft"
        ):
            raise ValueError("Generated test lacks its frozen training and generation inputs")
        training_summary = json.loads((ROOT / "artifacts/RL" / training_run / "summary.json").read_text())
        if (
            training_summary.get("status") != "completed"
            or Path(training_summary.get("source_dataset", "")).resolve() != source_dataset
            or Path(training_summary.get("followup_dataset", "")).resolve()
            != Path(test_config.get("followup_dataset", "")).resolve()
        ):
            raise ValueError("Generated test differs from the completed training run")
        record = json.loads(generation.read_text())
        predictions = record.get("predictions")
        if (
            record.get("status") != "awaiting_review"
            or record.get("split") != "test"
            or record.get("checkpoint") != str(checkpoint)
            or record.get("dataset") != str(dataset)
            or not isinstance(predictions, list)
            or len(predictions) != 6
            or {item.get("task_id"): item.get("completion") for item in predictions}
            != {item.get("task_id"): item.get("completion") for item in rows}
        ):
            raise ValueError("Generated test candidates differ from saved 9B output")
        by_task = {item["task_id"]: item for item in predictions}
        if any(
            row.get("id") != f"{test_run}-{arm}-{row['task_id']}"
            or row.get("finish_reason") != ("length" if by_task[row["task_id"]]["truncated"] else "stop")
            for row in rows
        ):
            raise ValueError("Generated test candidate identity differs from 9B output")
        return rows, source_dataset, "test"
    summary = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
    allowed = {"generation_completed", "incomplete"} if partial else {"generation_completed"}
    if (
        manifest.get("schema") != "ds-editor-candidates-v3"
        or manifest.get("status") not in allowed
        or manifest.get("planned") != 60
        or summary.get("status") != manifest["status"]
        or summary.get("cases") != rows
    ):
        raise ValueError("Candidate publication is incomplete or differs from its summary")
    source_config = json.loads((ROOT / "evidence/RL" / manifest["run_id"] / "config.json").read_text())
    return rows, (ROOT / source_config["source_dataset"]).resolve(), None


def _audit_selected(checked: dict, output: Path) -> dict:
    """Read held-out requests only in this isolated audit; publish reason classes."""
    heldout = _heldout_requests()
    decisions = []
    for candidate in checked["candidates"]:
        paths = checked["task_paths"][candidate["id"]]
        requests = [
            _normalize(json.loads((ROOT / paths[key]).read_text())["user_request"])
            for key in ("source_task_path", "followup_task_path")
        ]
        status, reason = "pass", "clear"
        if any(request in heldout for request in requests):
            status, reason = "quarantine", "exact_test_overlap"
        elif any(_near_duplicate(request, reference) for request in requests for reference in heldout):
            status, reason = "quarantine", "near_test_overlap"
        decisions.append({"candidate_id": candidate["id"], "status": status, "reason": reason})
    output.write_text("".join(json.dumps(item) + "\n" for item in decisions))
    counts = Counter(item["status"] for item in decisions)
    return {
        "status": "pass" if counts["quarantine"] == 0 else "blocked",
        "count": len(decisions),
        "counts": dict(counts),
    }


def _task_objects(checked: dict) -> dict:
    return {
        candidate_id: {key: json.loads((ROOT / path).read_text()) for key, path in pair.items()}
        for candidate_id, pair in checked["task_paths"].items()
    }


def preflight(
    *, candidates_path: Path, source_dataset: Path, followup_dataset: Path, candidate_id: str | None = None
) -> dict:
    """Bind published candidate, reviewed clean source, and reviewed follow-up."""
    raw, recorded_source, generated = _candidate_rows(candidates_path, partial=candidate_id is not None)
    source_dataset, followup_dataset = Path(source_dataset).resolve(), Path(followup_dataset).resolve()
    if recorded_source != source_dataset:
        raise ValueError("Candidate collection used a different source pool")
    candidates = [row for row in raw if row.get("id") == candidate_id] if candidate_id else raw
    expected_size = 1 if candidate_id else 12 if generated == "validation_test" else 6 if generated else 60
    if len(candidates) != expected_size or len({r.get("id") for r in candidates}) != len(candidates):
        raise ValueError("Candidate selection has duplicate or missing cases")
    selected_ids = [row["task_id"] for row in candidates] if candidate_id or generated else None
    sources = source_records(source_dataset, selected_task_ids=selected_ids)
    by_id = {row["task_id"]: (row, task, execution) for row, task, execution in sources}
    if len(by_id) != len(candidates) or set(by_id) != {row.get("task_id") for row in candidates}:
        raise ValueError("Candidates differ from reviewed source tasks")
    followups = _task_rows(followup_dataset, "ds-followup-tasks-v3", partial=candidate_id is not None)
    expected_keys = {(row["skill_id"], row["split"]) for row in candidates}
    selected_followups = {}
    for row in followups.values():
        key = row["skill_id"], row["split"]
        if key in expected_keys:
            if key in selected_followups:
                raise ValueError("Follow-up key is duplicated")
            selected_followups[key] = row
    if set(selected_followups) != expected_keys:
        raise ValueError("A reviewed baseline follow-up is missing")
    require_review(
        followup_dataset,
        [row["task_id"] for row in selected_followups.values()],
        full=candidate_id is None and not generated,
    )
    task_paths, families = {}, {}
    prompt_text = WRITER_PROMPT.read_text()
    for candidate in candidates:
        source, task, execution = by_id[candidate["task_id"]]
        for field in ("task_id", "skill_id", "task_family_id", "split"):
            if candidate.get(field) != source.get(field):
                raise ValueError(f"Candidate differs from clean source: {field}")
        if (
            candidate.get("source_split") != source["split"]
            or candidate.get("source_execution") != source["execution_path"]
            or candidate.get("source_task_path") != source["task_path"]
            or candidate.get("prompt") != editor_input(task, execution, prompt_text)
        ):
            raise ValueError(f"Candidate is not bound to its exact clean input: {candidate['id']}")
        family = candidate["task_family_id"]
        if families.setdefault(family, candidate["split"]) != candidate["split"]:
            raise ValueError("A source task family crosses splits")
        followup = selected_followups[candidate["skill_id"], candidate["split"]]
        later = json.loads((ROOT / followup["task_path"]).read_text())
        pairing = assess_task_pair(task, later)
        if pairing["status"] != "pass":
            raise ValueError(f"Follow-up repeats source: {pairing['reason']}")
        task_paths[candidate["id"]] = {
            "source_task_path": source["task_path"],
            "followup_task_path": followup["task_path"],
        }
    counts = {split: sum(row["split"] == split for row in candidates) for split in SPLITS}
    expected_counts = (
        {"train": 0, "validation": 6, "test": 6}
        if generated == "validation_test"
        else
        {"train": 0, "validation": 6, "test": 0}
        if generated == "validation"
        else {"train": 0, "validation": 0, "test": 6}
        if generated == "test"
        else EXPECTED
    )
    if not candidate_id and counts != expected_counts:
        raise ValueError("Candidate split distribution is incomplete")
    if not candidate_id and len(followups) != 18:
        raise ValueError("Full follow-up pool must contain eighteen clean tasks")
    return {
        "candidates": candidates,
        "sources": by_id,
        "followups": selected_followups,
        "task_paths": task_paths,
        "counts": counts,
    }


def _publish(output: Path, candidates: list[dict], receipts: dict, run_id: str) -> dict:
    rows = {split: [] for split in SPLITS}
    for candidate in candidates:
        row = {
            **candidate,
            "reward": None,
            "reward_unit": None,
            "reward_source": None,
            "evaluation_path": None,
            "functional_score": None,
            "evaluation_format_valid": None,
        }
        if candidate["id"] in receipts:
            path, verdict = receipts[candidate["id"]]
            row.update(
                reward=verdict.get("reward"),
                reward_unit=verdict.get("reward_unit"),
                reward_source=verdict.get("reward_source"),
                evaluation_path=str(path.relative_to(ROOT)),
                functional_score=verdict.get("functional_score"),
                evaluation_format_valid=verdict.get("format_valid"),
                format_valid=verdict.get("format_valid"),
                structure=verdict.get("structure", row.get("structure")),
            )
        rows[candidate["split"]].append(row)
    counts = {split: len(rows[split]) for split in SPLITS}
    for split in SPLITS:
        temporary = output / f"{split}.jsonl.tmp"
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows[split]))
        temporary.replace(output / f"{split}.jsonl")
    scored = sum(receipt.get("reward") is not None for _, receipt in receipts.values())
    status = "completed" if len(receipts) == len(candidates) else "incomplete"
    report = {
        "status": status,
        "counts": counts,
        "processed": len(receipts),
        "scored": scored,
        "pending": len(candidates) - len(receipts),
        "unknown": len(receipts) - scored,
    }
    save(output / "dataset.json", {
        "schema": "ds-editor-scored-v3", "run_id": run_id, "reward_unit": "candidate", **report,
    })
    return report


def read_scored(scored_dir: Path, split: str) -> list[dict]:
    if split not in SPLITS:
        raise ValueError("Unknown scored split")
    manifest = json.loads((Path(scored_dir) / "dataset.json").read_text())
    if manifest.get("schema") != "ds-editor-scored-v3" or manifest.get("status") != "completed":
        raise ValueError("Scored v3 dataset is not complete")
    rows = _read_jsonl(Path(scored_dir) / f"{split}.jsonl")
    if len(rows) != manifest["counts"][split]:
        raise ValueError("Scored split differs from manifest")
    for row in rows:
        if row.get("split") != split:
            raise ValueError("Scored row has wrong split")
        receipt_path = ROOT / row["evaluation_path"]
        receipt = json.loads(receipt_path.read_text())
        _validate_receipt(row, receipt_path, receipt)
        if row.get("reward") != receipt.get("reward"):
            raise ValueError("Scored row differs from its reward receipt")
    return rows


def score(
    *,
    run_id: str,
    candidates_path: Path,
    source_config: Path,
    source_dataset: Path,
    followup_dataset: Path,
    destination: Path,
    resume: bool = False,
    candidate_id: str | None = None,
    retry_candidate_id: str | None = None,
    reuse_score_run: str | None = None,
) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid score run ID")
    if retry_candidate_id is not None and (not resume or candidate_id is not None):
        raise ValueError("Incomplete-read retry requires full-publication --resume")
    if reuse_score_run is not None and (candidate_id is not None or reuse_score_run == run_id):
        raise ValueError("Score reuse requires another full-publication run")
    options = {
        "run_id": run_id,
        "candidates_path": str(Path(candidates_path).resolve()),
        "source_config": str(Path(source_config).resolve()),
        "source_dataset": str(Path(source_dataset).resolve()),
        "followup_dataset": str(Path(followup_dataset).resolve()),
        "destination": str(Path(destination).resolve()),
        "candidate_id": candidate_id,
        "case_seconds": CASE_SECONDS,
        "wall_seconds": WALL_SECONDS,
        "invocation_seconds": INVOCATION_SECONDS,
    }
    if reuse_score_run is not None:
        options["reuse_score_run"] = reuse_score_run
    checked = preflight(
        candidates_path=candidates_path,
        source_dataset=source_dataset,
        followup_dataset=followup_dataset,
        candidate_id=candidate_id,
    )
    config = json.loads(Path(source_config).read_text())
    source_manifest = json.loads((Path(source_dataset) / "dataset.json").read_text())
    source_summary = json.loads((ROOT / "artifacts/RL" / source_manifest["run_id"] / "summary.json").read_text())
    if (ROOT / source_summary["source_skill_bank"]).resolve() != (ROOT / config["skill_bank"]).resolve():
        raise ValueError("Scorer S0 bank differs from the clean source execution")
    current_skill_hashes = {
        skill: tree_hash(ROOT / config["skill_bank"] / skill)
        for skill in {row["skill_id"] for row in checked["candidates"]}
    }
    for source, _, _ in checked["sources"].values():
        snapshot = (ROOT / source["execution_path"]).parent / "source/skill-bank" / source["skill_id"]
        if not snapshot.is_dir() or tree_hash(snapshot) != current_skill_hashes[source["skill_id"]]:
            raise ValueError(f"Scorer S0 differs from executed source skill: {source['task_id']}")
    evidence, artifacts, output = (
        ROOT / "evidence/RL" / run_id,
        ROOT / "artifacts/RL" / run_id,
        Path(destination).resolve(),
    )
    expanding = False
    if resume:
        if not all(path.is_dir() for path in (evidence, artifacts, output)):
            raise FileNotFoundError("Score resume requires evidence, artifacts and dataset")
        previous_options = json.loads((evidence / "config.json").read_text())
        if previous_options != options:
            if not _first_case_options_expandable(previous_options, options):
                raise ValueError("Only a first-case score may expand to the full matrix")
            expanding = True
            prior = _read_jsonl(evidence / "inputs/candidates.jsonl")
            if len(prior) != 1 or prior[0] not in checked["candidates"]:
                raise ValueError("First scored candidate changed before expansion")
            old = json.loads((evidence / "inputs/tasks.json").read_text())
            for key, item in old.items():
                if key not in checked["task_paths"] or item != checked["task_paths"][key]:
                    raise ValueError("First scored task pair changed before expansion")
            old_objects = json.loads((evidence / "inputs/task-objects.json").read_text())
            current_objects = _task_objects(checked)
            if any(current_objects.get(key) != value for key, value in old_objects.items()):
                raise ValueError("First scored task content changed before expansion")
            for skill in sorted({row["skill_id"] for row in checked["candidates"]}):
                snapshot = evidence / "inputs/skills" / skill
                current = ROOT / config["skill_bank"] / skill
                if snapshot.exists():
                    if tree_hash(snapshot) != tree_hash(current):
                        raise ValueError(f"S0 skill changed before expansion: {skill}")
                else:
                    shutil.copytree(current, snapshot)
            save(evidence / "config.json", options)
            (evidence / "inputs/candidates.jsonl").write_bytes(Path(candidates_path).read_bytes())
            save(evidence / "inputs/tasks.json", checked["task_paths"])
            save(evidence / "inputs/task-objects.json", current_objects)
        elif not _candidate_snapshot_matches(evidence / "inputs/candidates.jsonl", Path(candidates_path),
                                             checked["candidates"], candidate_id=candidate_id):
            raise ValueError("Candidate publication changed before resume")
        if json.loads((evidence / "inputs/task-objects.json").read_text()) != _task_objects(checked):
            raise ValueError("Reviewed task content changed before score resume")
        if (evidence / "inputs/source-config.json").read_bytes() != Path(source_config).read_bytes():
            raise ValueError("Source config changed before resume")
        if (evidence / "prompts/writer.txt").read_bytes() != WRITER_PROMPT.read_bytes():
            raise ValueError("Writer prompt changed before resume")
        for skill in {row["skill_id"] for row in checked["candidates"]}:
            snapshot = evidence / "inputs/skills" / skill
            if tree_hash(snapshot) != tree_hash(ROOT / config["skill_bank"] / skill):
                raise ValueError(f"S0 skill changed before score resume: {skill}")
    else:
        if any(path.exists() for path in (evidence, artifacts, output)):
            raise FileExistsError("Score run path exists")
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        output.mkdir(parents=True)
        (evidence / "inputs").mkdir()
        (evidence / "prompts").mkdir()
        (evidence / "source").mkdir()
        selected = checked["candidates"]
        (evidence / "inputs/candidates.jsonl").write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in selected)
        )
        shutil.copy2(source_config, evidence / "inputs/source-config.json")
        save(evidence / "inputs/tasks.json", checked["task_paths"])
        save(evidence / "inputs/task-objects.json", _task_objects(checked))
        skills = evidence / "inputs/skills"
        for skill in sorted({row["skill_id"] for row in checked["candidates"]}):
            shutil.copytree(ROOT / config["skill_bank"] / skill, skills / skill)
        shutil.copy2(WRITER_PROMPT, evidence / "prompts/writer.txt")
        for label, path in (
            ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
            ("update.txt", plain_context.ROLE_PROMPTS["update"]),
        ):
            shutil.copy2(path, evidence / "prompts" / label)
        for name in (
            "score_ds_v3.py",
            "downstream_reward_v3.py",
            "review_tasks_v3.py",
            "tasks_v3.py",
            "grade_contract_v3.py",
            "runtime_v2.py",
        ):
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        save(evidence / "config.json", options)
        save(
            evidence / "source-version.json",
            {"commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()},
        )
    audit = _audit_selected(checked, evidence / "test-overlap-audit.jsonl")
    if audit["status"] != "pass":
        raise ValueError("Held-out overlap audit quarantined a scored task")
    previous = json.loads((artifacts / "summary.json").read_text()) if resume else {}
    started, previous_wall = time.monotonic(), previous.get("wall_seconds", 0)
    receipts = (_reuse_score_receipts(
        reuse_score_run, checked["candidates"], checked["task_paths"], source_dataset,
        followup_dataset, evidence / "reused-score-receipts.json", resume=resume and not expanding,
    ) if reuse_score_run is not None else {})
    reused_receipt_count = len(receipts)
    for candidate in checked["candidates"]:
        found = _case_receipt(evidence, candidate)
        if found:
            if candidate["id"] in receipts:
                raise ValueError(f"Reused candidate has a second score receipt: {candidate['id']}")
            receipts[candidate["id"]] = found
    if retry_candidate_id is not None:
        _retry_incomplete_read(receipts, retry_candidate_id)
    summary = {
        "run_id": run_id,
        "status": "running",
        "planned": len(checked["candidates"]),
        "counts": checked["counts"],
        "candidates_path": options["candidates_path"],
        "source_dataset": options["source_dataset"],
        "followup_dataset": options["followup_dataset"],
        "reused_receipts": reused_receipt_count,
    }

    def publish() -> None:
        summary["cases"] = {
            name: {
                "status": verdict.get("status"),
                "reward": verdict.get("reward"),
                "reason": verdict.get("reason"),
                "evaluation_path": str(path.relative_to(ROOT)),
            }
            for name, (path, verdict) in receipts.items()
        }
        summary["functional_failed"] = sum(verdict.get("reward") == 0.5 for _, verdict in receipts.values())
        summary["functional_succeeded"] = sum(verdict.get("reward") == 1 for _, verdict in receipts.values())
        summary["rejected_format"] = sum(
            verdict.get("reward_source") == "format_check" for _, verdict in receipts.values()
        )
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        summary["usage"] = _usage_v2(evidence)
        summary["dataset"] = _publish(output, checked["candidates"], receipts, run_id)
        for field in ("processed", "scored", "pending", "unknown"):
            summary[field] = summary["dataset"][field]
        save(artifacts / "summary.json", summary)

    publish()
    if len(receipts) == len(checked["candidates"]):
        summary["status"] = "completed"
        publish()
        return summary
    if not _resident_gemma():
        summary["status"] = "pending_gemma"
        publish()
        return summary
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    signature, repeated = None, 0
    try:
        with ExitStack() as stack:
            ds = stack.enter_context(
                source_service({**{field: value for field, value in config.items()
                                   if field != "author_reasoning_effort"},
                                "author_thinking": False}, evidence, api_key=key, native_routes=True)
            )
            with patch.object(local_backend, "running", side_effect=RuntimeError("Resident Gemma disappeared")):
                gemma = stack.enter_context(
                    model_service(
                        "evolver",
                        {"evolver": "Gemma-4-31B-it"},
                        evidence,
                        "score/evolver",
                        wall_seconds=43200,
                        request_timeout_seconds=180,
                    )
                )
            for candidate in checked["candidates"]:
                if candidate["id"] in receipts:
                    continue
                if previous_wall + time.monotonic() - started >= WALL_SECONDS:
                    summary["status"] = "budget_exhausted"
                    break
                if time.monotonic() - started + CASE_SECONDS >= INVOCATION_SECONDS:
                    summary["status"] = "resume_required"
                    break
                attempt = _attempt_dir(evidence, candidate["id"])
                task_runtime = _source_runtime(config, ds, attempt)
                task_runtime["required_shared_skill"] = candidate["skill_id"]
                gemma_runtime = _evolver_runtime(config, gemma, attempt)
                try:
                    remaining = WALL_SECONDS - (previous_wall + time.monotonic() - started)
                    with wall_budget(min(CASE_SECONDS, max(1, remaining))):
                        verdict = evaluate_candidate_v3(
                            candidate=candidate,
                            task_paths=checked["task_paths"][candidate["id"]],
                            source_skill=evidence / "inputs/skills" / candidate["skill_id"],
                            output_dir=attempt,
                            summary_complete=lambda messages: ds.complete(messages, max_tokens=config["max_tokens"]),
                            gemma_runtime=gemma_runtime,
                            task_runtime=task_runtime,
                        )
                except (httpx.HTTPError, OSError, RuntimeError, TimeoutError) as error:
                    attempt.mkdir(parents=True, exist_ok=True)
                    path = attempt / "reward.json"
                    verdict = (
                        json.loads(path.read_text()) if path.is_file() else _unknown_receipt(candidate, attempt, error)
                    )
                receipt_path = attempt / "reward.json"
                if not receipt_path.is_file():
                    raise RuntimeError("Candidate scoring did not write a receipt")
                _validate_receipt(candidate, receipt_path, verdict)
                receipts[candidate["id"]] = (receipt_path, verdict)
                current = _infrastructure_signature(verdict)
                repeated = repeated + 1 if current and current == signature else int(bool(current))
                signature = current
                publish()
                print(
                    f"{len(receipts)}/{len(checked['candidates'])} {candidate['id']} reward={verdict.get('reward')}",
                    flush=True,
                )
                if repeated >= 2:
                    summary.update(status="infrastructure_stopped", error_signature=current)
                    break
        if summary["status"] == "running":
            summary["status"] = "completed" if len(receipts) == len(checked["candidates"]) else "incomplete"
    except BaseException as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        publish()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--source-config", type=Path, required=True)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--followups", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--candidate-id")
    parser.add_argument("--retry-candidate-id")
    parser.add_argument("--reuse-score-run")
    args = parser.parse_args()
    print(
        json.dumps(
            score(
                run_id=args.run_id,
                candidates_path=args.candidates,
                source_config=args.source_config,
                source_dataset=args.sources,
                followup_dataset=args.followups,
                destination=args.destination,
                resume=args.resume,
                candidate_id=args.candidate_id,
                retry_candidate_id=args.retry_candidate_id,
                reuse_score_run=args.reuse_score_run,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
