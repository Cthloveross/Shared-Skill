"""Score any subset of v2 editor candidates through real downstream execution."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from experiments.RL.common import local_backend, plain_context
from experiments.RL.common.models import model_service
from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential
from scripts.wildclawbench.protocol import tree_hash

from .admission_v2 import assess_followup
from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .deepseek_source import source_service
from .downstream_reward_v2 import evaluate_candidate_v2
from .score_ds import (
    CASE_REQUESTS, CASE_SECONDS, EVOLVER_AGENT_SECONDS, EVOLVER_COMMAND_SECONDS,
    INVOCATION_SECONDS, SOURCE_AGENT_SECONDS, SOURCE_COMMAND_SECONDS, WALL_SECONDS,
    _attempt_dir, _case_receipt, _evolver_runtime, _infrastructure_signature,
    _resident_gemma, _source_runtime, _unknown_receipt, _usage, _validate_receipt,
)
from .tasks_v2 import source_specs
from .train import wall_budget

SPLITS = ("train", "validation", "test")
_CONFIG_DIR = ROOT / "experiments/RL/configs/legacy"
DEFAULT_CANDIDATES = (
    ROOT / json.loads((_CONFIG_DIR / "edit-config-v2.json").read_text())["dataset_dir"] / "candidates.jsonl"
)
DEFAULT_FOLLOWUPS = ROOT / json.loads((_CONFIG_DIR / "followup-config-v2.json").read_text())["dataset_dir"]
DEFAULT_DESTINATION = ROOT / "datasets/synthetic/ds-editor-scored-v2-r03"
DEFAULT_CONFIG = _CONFIG_DIR / "source-config-v2.json"
DEFAULT_SOURCES = ROOT / json.loads(DEFAULT_CONFIG.read_text())["dataset_dir"]


def _read_jsonl(path: Path) -> list[dict]:
    rows = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if not line.strip():
            raise ValueError(f"Blank candidate line {number}")
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError(f"Candidate line {number} is not an object")
        rows.append(row)
    return rows


def read_scored(scored_dir: Path, split: str) -> list[dict]:
    """Read row/receipt pairs after checking candidate-scoped reward evidence."""
    scored_dir = Path(scored_dir)
    if split not in SPLITS:
        raise ValueError("Unknown scored split")
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if manifest.get("status") != "completed" or manifest.get("schema") != "ds-editor-scored-v2":
        raise ValueError("Scored dataset is not complete v2 evidence")
    rows = _read_jsonl(scored_dir / f"{split}.jsonl")
    if len(rows) != manifest["counts"][split]:
        raise ValueError("Scored split differs from manifest count")
    seen, paired = set(), []
    for row in rows:
        if row.get("split") != split or row.get("id") in seen:
            raise ValueError("Duplicate or wrong-split scored candidate")
        seen.add(row["id"])
        path = ROOT / row["evaluation_path"]
        receipt = json.loads(path.read_text())
        _validate_receipt(row, path, receipt)
        if (row.get("reward") != receipt.get("reward")
                or row.get("reward_unit") != receipt.get("reward_unit")
                or row.get("reward_source") != receipt.get("reward_source")
                or row.get("evaluation_format_valid") != receipt.get("format_valid")
                or row.get("functional_score") != receipt.get("functional_score")):
            raise ValueError(f"Scored row disagrees with reward receipt: {row['id']}")
        paired.append({"row": row, "receipt": receipt})
    return paired


def _single_source(dataset: Path, task_id: str) -> list[tuple[dict, dict, dict]]:
    """Validate one completed source while the other 59 are still being collected."""
    manifest = json.loads((dataset / "dataset.json").read_text())
    if (manifest.get("schema") != "ds-source-tasks-v2"
            or manifest.get("status") not in {"incomplete", "completed"}):
        raise ValueError("First-case gate requires a v2 source dataset")
    from .alignment_v2 import require_alignment

    require_alignment(dataset, [task_id])
    matches = [row for split in SPLITS for row in _read_jsonl(dataset / f"{split}.jsonl")
               if row.get("task_id") == task_id]
    if len(matches) != 1:
        raise ValueError("Selected source case is not uniquely published")
    row = matches[0]
    expected = next((spec for spec in source_specs() if spec["task_id"] == task_id), None)
    if expected is None:
        raise ValueError("Selected source is not in the trusted v2 plan")
    spec = json.loads((ROOT / row["source_spec_path"]).read_text())
    task = json.loads((ROOT / row["task_path"]).read_text())
    execution = json.loads((ROOT / row["execution_path"]).read_text())
    grade_path = Path(execution["grade_evidence_path"])
    grade_path = grade_path if grade_path.is_absolute() else ROOT / grade_path
    if (spec != expected or any(task.get(key) != value or row.get(key) != value
                                for key, value in expected.items())
            or execution.get("task_id") != task_id
            or execution.get("complete") is not True
            or execution.get("real_execution") is not True
            or execution.get("sealed") is not True
            or (execution.get("task_result") or {}).get("status") != "pass"
            or json.loads(grade_path.read_text()).get("overall_score") != 1):
        raise ValueError("Selected source lacks a verified real task pass")
    return [(row, task, execution)]


def preflight(*, candidates_path: Path, source_dataset: Path,
              followup_dataset: Path, candidate_id: str | None = None) -> dict:
    """Bind each candidate to one verified source and a distinct trusted follow-up."""
    source_dataset, followup_dataset = Path(source_dataset), Path(followup_dataset)
    raw_candidates = _read_jsonl(Path(candidates_path))
    candidate_path = Path(candidates_path).resolve()
    if candidate_path.is_relative_to(ROOT / "datasets/synthetic"):
        manifest = json.loads((candidate_path.parent / "dataset.json").read_text())
        allowed = {"incomplete", "generation_completed"} if candidate_id else {"generation_completed"}
        publication = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
        recorded = publication.get("cases")
        if (candidate_path.name != "candidates.jsonl" or manifest.get("status") not in allowed
                or publication.get("status") != manifest.get("status")
                or manifest.get("planned") != 60 or not isinstance(recorded, list)
                or recorded != raw_candidates):
            raise ValueError("Candidate publication is incomplete, invalidated, or differs from its rows")
        edit_config = ROOT / "evidence/RL" / manifest["run_id"] / "config.json"
        source_ref = Path(json.loads(edit_config.read_text())["source_dataset"])
        source_ref = (source_ref if source_ref.is_absolute() else ROOT / source_ref).resolve()
        if source_ref != source_dataset.resolve():
            raise ValueError("Candidate publication is bound to a different source dataset")
    if candidate_id is not None:
        raw_candidates = [row for row in raw_candidates if row.get("id") == candidate_id]
        if len(raw_candidates) != 1:
            raise ValueError("Selected candidate is not uniquely present")
        sources = _single_source(source_dataset, raw_candidates[0]["task_id"])
    else:
        sources = source_records(source_dataset)
    by_id = {source["task_id"]: (source, task, execution) for source, task, execution in sources}
    if len(by_id) != (1 if candidate_id else 60):
        raise ValueError("V2 source dataset must contain all 60 verified tasks")
    candidates = raw_candidates
    if not candidates or len({row.get("id") for row in candidates}) != len(candidates):
        raise ValueError("Candidate list must be nonempty with unique IDs")
    if any(row.get("task_id") not in by_id for row in candidates):
        raise ValueError("Candidate refers to a missing source task")
    manifest = json.loads((followup_dataset / "dataset.json").read_text())
    if (manifest.get("schema") != "ds-followup-tasks-v2"
            or manifest.get("status") not in ({"completed"} if candidate_id is None else {"incomplete", "completed"})):
        raise ValueError("V2 follow-up dataset is not completed")
    followups = {}
    for skill, split in {(row["skill_id"], row["split"]) for row in candidates}:
        if split not in SPLITS:
            raise ValueError("Candidate split is invalid")
        base = followup_dataset / "tasks" / skill / split
        spec_path, task_path = base / "spec.json", base / "task.json"
        spec, task = json.loads(spec_path.read_text()), json.loads(task_path.read_text())
        if (spec.get("skill_id"), spec.get("split")) != (skill, split):
            raise ValueError(f"Follow-up spec is filed under the wrong skill/split: {base}")
        followups[skill, split] = {"spec": spec, "task": task,
                                   "spec_path": spec_path, "task_path": task_path}
    from .alignment_v2 import require_alignment
    from .tasks_v2 import followup_specs

    review_ids = ([spec["task_id"] for spec in followup_specs()] if candidate_id is None
                  else [item["spec"]["task_id"] for item in followups.values()])
    require_alignment(followup_dataset, review_ids, full=candidate_id is None)
    prompt_text = WRITER_PROMPT.read_text()
    task_paths = {}
    families = {}
    for candidate in candidates:
        source, task, execution = by_id[candidate["task_id"]]
        for field in ("task_id", "skill_id", "task_family_id", "split"):
            if candidate.get(field) != source[field]:
                raise ValueError(f"Candidate {candidate['id']} differs from source: {field}")
        if (candidate.get("source_split") != source["split"]
                or candidate.get("source_execution") != source["execution_path"]
                or candidate.get("source_spec_path") != source["source_spec_path"]
                or candidate.get("source_task_path") != source["task_path"]
                or candidate.get("prompt") != editor_input(task, execution, prompt_text)):
            raise ValueError(f"Candidate {candidate['id']} is not bound to its frozen source input")
        family = candidate["task_family_id"]
        if families.setdefault(family, candidate["split"]) != candidate["split"]:
            raise ValueError(f"Task family crosses splits: {family}")
        followup = followups[candidate["skill_id"], candidate["split"]]
        source_spec = json.loads((ROOT / source["source_spec_path"]).read_text())
        assessment = assess_followup(source_spec, followup["spec"], task, followup["task"])
        if assessment["status"] != "pass":
            raise ValueError(f"Candidate {candidate['id']} has an invalid follow-up: {assessment['reason']}")
        task_paths[candidate["id"]] = {
            "source_spec_path": str(ROOT / source["source_spec_path"]),
            "followup_spec_path": str(followup["spec_path"]),
            "source_task_path": str(ROOT / source["task_path"]),
            "followup_task_path": str(followup["task_path"]),
        }
    return {"candidates": candidates, "sources": by_id, "followups": followups,
            "task_paths": task_paths,
            "counts": {split: sum(row["split"] == split for row in candidates) for split in SPLITS}}


def _snapshot(evidence: Path, checked: dict, options: dict, config: dict) -> None:
    inputs = evidence / "inputs"
    inputs.mkdir()
    shutil.copy2(options["candidates_path"], inputs / "candidates.jsonl")
    shutil.copy2(options["source_config"], inputs / "source-config.json")
    save(inputs / "source-tasks.json", {key: value[1] for key, value in checked["sources"].items()})
    save(inputs / "followups.json", {f"{skill}/{split}": item["task"]
                                      for (skill, split), item in checked["followups"].items()})
    skills = inputs / "skills"
    for skill in sorted({row["skill_id"] for row in checked["candidates"]}):
        shutil.copytree(ROOT / config["skill_bank"] / skill, skills / skill)
    source = evidence / "source"
    source.mkdir()
    for name in ("score_ds_v2.py", "downstream_reward_v2.py", "admission_v2.py", "alignment_v2.py",
                 "runtime_v2.py", "social_service_v2.py", "tasks_v2.py", "deepseek_source.py"):
        shutil.copy2(Path(__file__).with_name(name), source / name)
    prompts = evidence / "prompts"
    prompts.mkdir()
    for name, path in (("writer.txt", WRITER_PROMPT),
                       ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                       ("update.txt", plain_context.ROLE_PROMPTS["update"])):
        shutil.copy2(path, prompts / name)
    save(evidence / "config.json", options)
    save(evidence / "source-version.json", {"commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})


def _publish(output: Path, candidates: list[dict], receipts: dict, run_id: str) -> dict:
    rows = {split: [] for split in SPLITS}
    for candidate in candidates:
        row = {**candidate, "reward": None, "reward_unit": None,
               "reward_source": None, "evaluation_path": None,
               "functional_score": None, "evaluation_format_valid": None}
        found = receipts.get(candidate["id"])
        if found:
            path, verdict = found
            row.update(reward=verdict.get("reward"), reward_unit=verdict.get("reward_unit"),
                       reward_source=verdict.get("reward_source"),
                       evaluation_path=str(path.relative_to(ROOT)),
                       functional_score=verdict.get("functional_score"),
                       evaluation_format_valid=verdict.get("format_valid"),
                       format_valid=(verdict["format_valid"] if verdict.get("format_valid") is not None
                                     else row.get("format_valid")),
                       structure=verdict.get("structure", row.get("structure")))
        rows[candidate["split"]].append(row)
    counts = {split: len(rows[split]) for split in SPLITS}
    for split in SPLITS:
        path = output / f"{split}.jsonl"
        temporary = path.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows[split]))
        temporary.replace(path)
    scored = sum(verdict.get("reward") is not None for _, verdict in receipts.values())
    status = "completed" if len(receipts) == len(candidates) else "incomplete"
    save(output / "dataset.json", {"schema": "ds-editor-scored-v2", "run_id": run_id,
                                   "status": status, "counts": counts,
                                   "processed": len(receipts), "scored": scored,
                                   "unknown": len(candidates) - scored,
                                   "reward_unit": "candidate"})
    return {"status": status, "counts": counts, "scored": scored,
            "unknown": len(candidates) - scored}


def _usage_v2(evidence: Path) -> dict:
    usage = _usage(evidence)
    native = {"requests": 0, "reported_tokens": 0, "usage_unknown_cases": 0}
    for directory in (evidence / "cases").glob("*/attempt-*/followup/native"):
        result_path = directory / "runtime-result.json"
        if not result_path.is_file():
            native["usage_unknown_cases"] += 1
            continue
        record = json.loads(result_path.read_text()).get("usage")
        if (not isinstance(record, dict) or type(record.get("request_count")) is not int
                or type(record.get("total_tokens")) is not int):
            native["usage_unknown_cases"] += 1
            continue
        native["requests"] += record["request_count"]
        native["reported_tokens"] += record["total_tokens"]
    usage["native_followup"] = native
    return usage


def _expand_first_case(evidence: Path, artifacts: Path, options: dict,
                       checked: dict, config: dict, previous_options: dict) -> None:
    """Expand one scored gate case to the full matrix without changing its evidence."""
    first_id = previous_options.get("candidate_id")
    allowed = {**options, "candidate_id": first_id,
               "candidates_path": previous_options.get("candidates_path")}
    if (not isinstance(first_id, str) or not first_id or previous_options != allowed
            or len(checked["candidates"]) != 60
            or checked["counts"] != {"train": 48, "validation": 6, "test": 6}):
        raise ValueError("Only an unchanged first-case run can expand to the full 60")
    first = next((row for row in checked["candidates"] if row["id"] == first_id), None)
    if first is None:
        raise ValueError("First scored candidate is absent from the full candidate list")
    inputs = evidence / "inputs"
    old_candidates = [row for row in _read_jsonl(inputs / "candidates.jsonl")
                      if row.get("id") == first_id]
    if len(old_candidates) != 1 or old_candidates[0] != first:
        raise ValueError("First candidate or its exact editing input changed")
    old_source = json.loads((inputs / "source-tasks.json").read_text())
    old_followups = json.loads((inputs / "followups.json").read_text())
    new_source = {key: value[1] for key, value in checked["sources"].items()}
    new_followups = {f"{skill}/{split}": item["task"]
                     for (skill, split), item in checked["followups"].items()}
    if (len(old_source) != 1 or len(old_followups) != 1
            or any(new_source.get(key) != value for key, value in old_source.items())
            or any(new_followups.get(key) != value for key, value in old_followups.items())):
        raise ValueError("First source or follow-up task changed before expansion")
    if (inputs / "source-config.json").read_bytes() != Path(options["source_config"]).read_bytes():
        raise ValueError("Source runtime configuration changed before expansion")
    for name, path in (("writer.txt", WRITER_PROMPT),
                       ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                       ("update.txt", plain_context.ROLE_PROMPTS["update"])):
        if (evidence / "prompts" / name).read_bytes() != path.read_bytes():
            raise ValueError(f"Model prompt changed before expansion: {name}")
    for name in ("downstream_reward_v2.py", "admission_v2.py", "runtime_v2.py",
                 "social_service_v2.py", "tasks_v2.py", "deepseek_source.py"):
        if (evidence / "source" / name).read_bytes() != Path(__file__).with_name(name).read_bytes():
            raise ValueError(f"Scoring implementation changed before expansion: {name}")
    for skill in sorted({row["skill_id"] for row in checked["candidates"]}):
        saved = inputs / "skills" / skill
        if saved.exists() and tree_hash(saved) != tree_hash(ROOT / config["skill_bank"] / skill):
            raise ValueError(f"Source skill changed before expansion: {skill}")
    found = _case_receipt(evidence, first)
    if found is None or found[1].get("status") != "scored" or found[1].get("reward") is None:
        raise ValueError("First case lacks a complete, reusable reward receipt")
    receipt_path, _ = found
    if json.loads((receipt_path.parent / "candidate.json").read_text()) != first:
        raise ValueError("First reward was generated from a different candidate")
    first_inputs = inputs / "first-case"
    first_inputs.mkdir(exist_ok=False)
    for name in ("candidates.jsonl", "source-tasks.json", "followups.json"):
        shutil.copy2(inputs / name, first_inputs / name)
    save(first_inputs / "config.json", previous_options)
    save(first_inputs / "summary.json", json.loads((artifacts / "summary.json").read_text()))
    for skill in sorted({row["skill_id"] for row in checked["candidates"]}):
        saved = inputs / "skills" / skill
        if not saved.exists():
            shutil.copytree(ROOT / config["skill_bank"] / skill, saved)
    candidate_copy = inputs / "candidates.jsonl.tmp"
    shutil.copy2(options["candidates_path"], candidate_copy)
    candidate_copy.replace(inputs / "candidates.jsonl")
    save(inputs / "source-tasks.json", new_source)
    save(inputs / "followups.json", new_followups)
    save(evidence / "config.json", options)
    save(evidence / "expansion.json", {"first_candidate_id": first_id,
                                       "reused_reward_receipt": str(receipt_path.relative_to(ROOT)),
                                       "candidate_count": 60,
                                       "first_input_snapshot": str(first_inputs.relative_to(ROOT))})


def score(*, run_id: str, candidates_path: Path = DEFAULT_CANDIDATES,
          source_config: Path = DEFAULT_CONFIG, source_dataset: Path = DEFAULT_SOURCES,
          followup_dataset: Path = DEFAULT_FOLLOWUPS, destination: Path = DEFAULT_DESTINATION,
          resume: bool = False, candidate_id: str | None = None) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid run ID")
    options = {"run_id": run_id, "candidates_path": str(Path(candidates_path).resolve()),
               "source_config": str(Path(source_config).resolve()),
               "source_dataset": str(Path(source_dataset).resolve()),
               "followup_dataset": str(Path(followup_dataset).resolve()),
               "destination": str(Path(destination).resolve()),
               "case_seconds": CASE_SECONDS, "wall_seconds": WALL_SECONDS,
               "invocation_seconds": INVOCATION_SECONDS, "candidate_id": candidate_id}
    checked = preflight(candidates_path=Path(candidates_path), source_dataset=Path(source_dataset),
                        followup_dataset=Path(followup_dataset), candidate_id=candidate_id)
    config = json.loads(Path(source_config).read_text())
    if config["budgets"]["case_requests"] != CASE_REQUESTS:
        raise ValueError("Source and downstream request budgets differ")
    evidence, artifacts, output = (ROOT / "evidence/RL" / run_id,
                                   ROOT / "artifacts/RL" / run_id, Path(destination).resolve())
    if resume:
        if not all(path.is_dir() for path in (evidence, artifacts, output)):
            raise FileNotFoundError("Resume requires existing evidence, artifacts, and dataset")
        previous_options = json.loads((evidence / "config.json").read_text())
        if previous_options != options:
            _expand_first_case(evidence, artifacts, options, checked, config, previous_options)
        if (evidence / "inputs/candidates.jsonl").read_bytes() != Path(candidates_path).read_bytes():
            raise ValueError("Candidate list changed before resume")
        if (evidence / "inputs/source-config.json").read_bytes() != Path(source_config).read_bytes():
            raise ValueError("Source runtime configuration changed before resume")
        if json.loads((evidence / "inputs/source-tasks.json").read_text()) != {
            key: value[1] for key, value in checked["sources"].items()
        }:
            raise ValueError("Source tasks changed before resume")
        if json.loads((evidence / "inputs/followups.json").read_text()) != {
            f"{skill}/{split}": item["task"] for (skill, split), item in checked["followups"].items()
        }:
            raise ValueError("Follow-up tasks changed before resume")
        for name, path in (("writer.txt", WRITER_PROMPT),
                           ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
                           ("update.txt", plain_context.ROLE_PROMPTS["update"])):
            if (evidence / "prompts" / name).read_bytes() != path.read_bytes():
                raise ValueError(f"Model prompt changed before resume: {name}")
    else:
        if any(path.exists() for path in (evidence, artifacts, output)):
            raise FileExistsError("Score run destination exists; use a new run ID or --resume")
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        output.mkdir(parents=True)
        _snapshot(evidence, checked, options, config)
    previous = json.loads((artifacts / "summary.json").read_text()) if resume else {}
    started, previous_wall = time.monotonic(), previous.get("wall_seconds", 0.0)
    receipts = {}
    for candidate in checked["candidates"]:
        found = _case_receipt(evidence, candidate)
        if found:
            receipts[candidate["id"]] = found
    planned = len(checked["candidates"])
    summary = {"run_id": run_id, "status": "running", "planned": planned,
               "counts": checked["counts"], "candidates_path": options["candidates_path"],
               "source_dataset": options["source_dataset"],
               "followup_dataset": options["followup_dataset"]}

    def publish() -> None:
        summary["cases"] = {name: {"status": verdict.get("status"), "reward": verdict.get("reward"),
                                    "reason": verdict.get("reason"),
                                    "evaluation_path": str(path.relative_to(ROOT))}
                            for name, (path, verdict) in receipts.items()}
        summary["processed"] = len(receipts)
        summary["scored"] = sum(verdict.get("reward") is not None for _, verdict in receipts.values())
        summary["functional_failed"] = sum(verdict.get("reward") == 0.5 for _, verdict in receipts.values())
        summary["functional_succeeded"] = sum(verdict.get("reward") == 1 for _, verdict in receipts.values())
        summary["rejected_format"] = sum(verdict.get("reward_source") == "format_check"
                                         for _, verdict in receipts.values())
        summary["unknown"] = planned - summary["scored"]
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        summary["usage"] = _usage_v2(evidence)
        summary["dataset"] = _publish(output, checked["candidates"], receipts, run_id)
        save(artifacts / "summary.json", summary)

    publish()
    if len(receipts) == planned:
        summary["status"] = "completed"
        publish()
        return summary
    if not _resident_gemma():
        summary["status"] = "pending_gemma"
        publish()
        return summary
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    error_signature, consecutive_errors = None, 0
    try:
        with ExitStack() as stack:
            ds = stack.enter_context(source_service(config, evidence, api_key=key, native_routes=True))
            with patch.object(local_backend, "running", side_effect=RuntimeError("Resident Gemma service disappeared")):
                gemma = stack.enter_context(model_service(
                    "evolver", {"evolver": "Gemma-4-31B-it"}, evidence, "score/evolver",
                    wall_seconds=43200, request_timeout_seconds=180,
                ))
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
                source_skill = evidence / "inputs/skills" / candidate["skill_id"]
                task_runtime = _source_runtime(config, ds, attempt)
                gemma_runtime = _evolver_runtime(config, gemma, attempt)
                try:
                    remaining = WALL_SECONDS - (previous_wall + time.monotonic() - started)
                    with wall_budget(min(CASE_SECONDS, max(1, remaining))):
                        verdict = evaluate_candidate_v2(
                            candidate=candidate, task_paths=checked["task_paths"][candidate["id"]],
                            source_skill=source_skill, output_dir=attempt,
                            summary_complete=ds.complete, gemma_runtime=gemma_runtime,
                            task_runtime=task_runtime,
                        )
                except (httpx.HTTPError, OSError, RuntimeError, TimeoutError) as error:
                    attempt.mkdir(parents=True, exist_ok=True)
                    prior = attempt / "reward.json"
                    verdict = json.loads(prior.read_text()) if prior.is_file() else _unknown_receipt(
                        candidate, attempt, error
                    )
                receipt_path = attempt / "reward.json"
                if not receipt_path.is_file():
                    raise RuntimeError("Candidate scoring did not write a reward receipt")
                _case_receipt(evidence, candidate)
                receipts[candidate["id"]] = receipt_path, verdict
                current = _infrastructure_signature(verdict)
                consecutive_errors = (consecutive_errors + 1
                                      if current and current == error_signature else int(bool(current)))
                error_signature = current
                publish()
                print(f"{len(receipts)}/{planned} {candidate['id']} reward={verdict.get('reward')}", flush=True)
                if consecutive_errors >= 2:
                    summary.update(status="infrastructure_stopped", error_signature=current)
                    break
        if summary["status"] == "running":
            summary["status"] = "completed" if len(receipts) == planned else "incomplete"
    except BaseException as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        publish()
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "run"))
    parser.add_argument("--run-id")
    parser.add_argument("--candidates", type=Path, default=DEFAULT_CANDIDATES)
    parser.add_argument("--source-config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--source-dataset", type=Path, default=DEFAULT_SOURCES)
    parser.add_argument("--followup-dataset", type=Path, default=DEFAULT_FOLLOWUPS)
    parser.add_argument("--destination", type=Path, default=DEFAULT_DESTINATION)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--candidate-id")
    args = parser.parse_args()
    if args.command == "preflight":
        checked = preflight(candidates_path=args.candidates, source_dataset=args.source_dataset,
                            followup_dataset=args.followup_dataset, candidate_id=args.candidate_id)
        print(json.dumps({"status": "ready", "counts": checked["counts"],
                          "followups": len(checked["followups"]),
                          "gemma_resident": _resident_gemma()}, ensure_ascii=False))
    else:
        if not args.run_id:
            parser.error("--run-id is required for run")
        result = score(run_id=args.run_id, candidates_path=args.candidates,
                       source_config=args.source_config, source_dataset=args.source_dataset,
                       followup_dataset=args.followup_dataset, destination=args.destination,
                       resume=args.resume, candidate_id=args.candidate_id)
        print(json.dumps({"status": result["status"], "processed": result["processed"],
                          "scored": result["scored"], "unknown": result["unknown"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
