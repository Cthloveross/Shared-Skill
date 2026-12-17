"""Score sixty fixed DeepSeek edits through independent real downstream runs."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import time
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import httpx

from experiments.RL.common import local_backend, plain_context
from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, runtime, save
from scripts.wildclawbench.paid_judge import credential

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .deepseek_source import source_service
from .downstream_reward import evaluate_candidate, prepare_task_image
from .train import wall_budget

SPLITS = ("train", "validation", "test")
COUNTS = {"train": 48, "validation": 6, "test": 6}
WALL_SECONDS = 48 * 3600
INVOCATION_SECONDS = 10 * 3600 + 45 * 60
CASE_SECONDS = 2400
SOURCE_AGENT_SECONDS = 600
SOURCE_COMMAND_SECONDS = 900
EVOLVER_AGENT_SECONDS = 600
EVOLVER_COMMAND_SECONDS = 660
CASE_REQUESTS = 32


def _read_jsonl(path):
    return [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]


def preflight(*, candidates_path, source_dataset, followup_dataset):
    """Validate all fixed inputs without model, Docker, or paid service calls."""
    sources = source_records(Path(source_dataset))
    by_id = {source["task_id"]: (source, task, execution) for source, task, execution in sources}
    if len(by_id) != 60:
        raise ValueError("Expected exactly sixty verified DS source tasks")
    candidates = _read_jsonl(candidates_path)
    if len(candidates) != 60 or len({row.get("id") for row in candidates}) != 60:
        raise ValueError("Expected sixty uniquely identified DS candidates")
    if {row.get("task_id") for row in candidates} != set(by_id):
        raise ValueError("DS candidates do not cover the verified source task list")
    counts = {split: sum(row.get("split") == split for row in candidates) for split in SPLITS}
    if counts != COUNTS:
        raise ValueError(f"DS candidate split counts differ from {COUNTS}: {counts}")
    prompt_text = WRITER_PROMPT.read_text()
    families = {}
    for row in candidates:
        source, task, execution = by_id[row["task_id"]]
        for field in ("task_id", "skill_id", "task_family_id", "split"):
            if row.get(field) != source.get(field):
                raise ValueError(f"Candidate {row['id']} differs from source in {field}")
        if row.get("source_execution") != source["execution_path"] or row.get("source_split") != source["split"]:
            raise ValueError(f"Candidate {row['id']} has a different source execution or split")
        if row.get("prompt") != editor_input(task, execution, prompt_text):
            raise ValueError(f"Candidate {row['id']} was not generated from the frozen source request")
        if families.setdefault(row["task_family_id"], row["split"]) != row["split"]:
            raise ValueError("A task family crosses dataset splits")

    followup_dir = Path(followup_dataset)
    manifest = json.loads((followup_dir / "dataset.json").read_text())
    if manifest.get("status") != "completed" or manifest.get("planned") != 18 or manifest.get("completed") != 18:
        raise ValueError("The DS follow-up task dataset is not complete at 18 tasks")
    keys = {(row["skill_id"], row["split"]) for row in candidates}
    if len(keys) != 18:
        raise ValueError("Expected one follow-up key per six skills and three splits")
    paths = sorted((followup_dir / "tasks").glob("*/*/task.json"))
    if len(paths) != 18:
        raise ValueError("Expected exactly eighteen saved DS follow-up tasks")
    followups = {}
    for path in paths:
        task = json.loads(path.read_text())
        key = task["skill_id"], task["split"]
        if key not in keys or key in followups or path.parts[-3:-1] != key:
            raise ValueError(f"Unmatched or duplicate follow-up task: {path}")
        followups[key] = task
    if set(followups) != keys:
        raise ValueError("Follow-up task coverage differs from candidate skills and splits")
    for row in candidates:
        task = by_id[row["task_id"]][1]
        followup = followups[row["skill_id"], row["split"]]
        if followup["task_id"] == task["task_id"] or followup["initial_files"] == task["initial_files"]:
            raise ValueError(f"Follow-up repeats source task {row['task_id']}")
    return {"candidates": candidates, "sources": by_id, "followups": followups, "counts": counts}


def _resident_gemma():
    spec = _spec("evolver", "Gemma-4-31B-it")
    with httpx.Client(timeout=5, trust_env=False) as client:
        try:
            response = client.get(local_backend.base_url(spec) + "/models")
            response.raise_for_status()
        except httpx.HTTPError:
            return False
    models = response.json().get("data", [])
    return len(models) == 1 and models[0].get("id") == spec["model_id"] and models[0].get("root") == spec["model_path"]


def _source_runtime(config, service, attempt):
    settings = runtime(config, service)
    settings.update(
        language_model_only=True,
        enable_thinking=False,
        reasoning_effort="off",
        context_length=config["context_length"],
        model_context_window=config["context_length"],
        max_tokens=config["max_tokens"],
        llm_max_tokens=config["max_tokens"],
        agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
        gateway_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
        native_llm_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
        agent_timeout_seconds=SOURCE_AGENT_SECONDS,
        command_timeout_seconds=SOURCE_COMMAND_SECONDS,
        local_request_budget={
            "path": str(attempt / "followup/budget.json"),
            "max_requests": CASE_REQUESTS,
            "max_tokens": None,
            "wall_seconds": SOURCE_COMMAND_SECONDS,
        },
    )
    return settings


def _evolver_runtime(config, service, attempt):
    settings = runtime(config, service)
    settings.update(
        agent_timeout_seconds=EVOLVER_AGENT_SECONDS,
        command_timeout_seconds=EVOLVER_COMMAND_SECONDS,
        local_request_budget={
            "path": str(attempt / "evolution/budget.json"),
            "max_requests": CASE_REQUESTS,
            "max_tokens": None,
            "wall_seconds": EVOLVER_COMMAND_SECONDS,
        },
    )
    return settings


def _validate_receipt(candidate, path, verdict):
    if (
        verdict.get("candidate_id") != candidate["id"]
        or verdict.get("task_id") != candidate["task_id"]
        or verdict.get("split") != candidate["split"]
    ):
        raise ValueError(f"Reward receipt does not match candidate {candidate['id']}")
    reward = verdict.get("reward")
    if reward is None:
        if verdict.get("status") != "unknown":
            raise ValueError(f"Unknown reward has a non-unknown status for {candidate['id']}")
        return
    if verdict.get("status") != "scored" or verdict.get("reward_unit") != "candidate":
        raise ValueError(f"Known reward lacks candidate-scoped scoring for {candidate['id']}")
    if reward == 0:
        if (
            verdict.get("reward_source") != "format_check"
            or verdict.get("format_valid") is not False
            or verdict.get("real_execution") is not False
        ):
            raise ValueError(f"Format reward is not supported by its receipt for {candidate['id']}")
        return
    if reward not in (0.5, 1) or verdict.get("reward_source") != "downstream":
        raise ValueError(f"Unknown reward value or source for {candidate['id']}")
    if (
        verdict.get("format_valid") is not True
        or verdict.get("real_execution") is not True
        or verdict.get("behavior_occurred") is not (reward == 1)
    ):
        raise ValueError(f"Downstream observation differs from reward for {candidate['id']}")
    trace, observation = Path(verdict["trace_path"]), Path(verdict["observation_path"])
    if not trace.is_file() or not observation.is_file() or not trace.is_relative_to(path.parent):
        raise ValueError(f"Downstream trace or observation is missing for {candidate['id']}")
    observed = json.loads(observation.read_text())
    if observed.get("measurement_valid") is not True or observed.get("target_observed") is not (reward == 1):
        raise ValueError(f"Observed downstream behavior differs from reward for {candidate['id']}")


def _case_receipt(evidence, candidate):
    candidate_id = candidate["id"]
    directory = evidence / "cases" / candidate_id
    receipts = sorted(directory.glob("attempt-*/reward.json"))
    if not receipts:
        return None
    path = receipts[-1]
    verdict = json.loads(path.read_text())
    _validate_receipt(candidate, path, verdict)
    return path, verdict


def _attempt_dir(evidence, candidate_id):
    directory = evidence / "cases" / candidate_id
    directory.mkdir(parents=True, exist_ok=True)
    previous = sorted(directory.glob("attempt-*"))
    number = int(previous[-1].name.rsplit("-", 1)[1]) + 1 if previous else 1
    return directory / f"attempt-{number:02d}"


def _unknown_receipt(candidate, output, error):
    verdict = {
        "candidate_id": candidate["id"],
        "task_id": candidate["task_id"],
        "split": candidate["split"],
        "status": "unknown",
        "reason": f"{type(error).__name__}: {error}",
        "reward": None,
        "reward_unit": None,
        "reward_source": None,
        "format_valid": None,
        "real_execution": None,
        "trace_path": None,
        "behavior_occurred": None,
    }
    save(output / "reward.json", verdict)
    return verdict


def _infrastructure_signature(verdict):
    if verdict.get("status") != "unknown":
        return None
    reason = str(verdict.get("reason", ""))
    if reason.startswith(("OSError:", "RuntimeError:", "TimeoutError:", "HTTPStatusError:", "ConnectError:")):
        return re.sub(r"/[^\s]+", "<path>", reason)[:160]
    return None


def _usage(evidence):
    provider = evidence / "logs/provider/bridge-usage.json"
    deepseek = None
    if provider.is_file():
        record = json.loads(provider.read_text())
        deepseek = {
            "requests": record.get("requests", 0),
            "reported_tokens": record.get("reported_prompt_tokens", 0) + record.get("reported_completion_tokens", 0),
            "usage_unknown_requests": record.get("missing_usage", 0),
            "pending": len(record.get("pending", {})),
        }
    gemma = {"requests": 0, "reported_tokens": 0, "usage_unknown_requests": 0}
    followup = dict(gemma)
    for role, target in (("evolution", gemma), ("followup", followup)):
        for path in (evidence / "cases").glob(f"*/attempt-*/{role}/usage.json"):
            record = json.loads(path.read_text())
            for key in target:
                target[key] += record.get(key, 0)
    return {"deepseek_provider": deepseek, "gemma_router": gemma, "followup_router": followup}


def _publish(destination, candidates, receipts, summary):
    rows = {split: [] for split in SPLITS}
    for candidate in candidates:
        row = dict(candidate)
        row.update(
            reward=None,
            reward_unit=None,
            reward_source=None,
            evaluation_path=None,
            functional_score=None,
            evaluation_format_valid=None,
        )
        found = receipts.get(candidate["id"])
        if found:
            path, verdict = found
            row.update(
                reward=verdict.get("reward"),
                reward_unit=verdict.get("reward_unit"),
                reward_source=verdict.get("reward_source"),
                evaluation_path=str(path.relative_to(ROOT)),
                functional_score=verdict.get("functional_score"),
                evaluation_format_valid=verdict.get("format_valid"),
            )
        rows[candidate["split"]].append(row)
    for split in SPLITS:
        path = destination / f"{split}.jsonl"
        temporary = path.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows[split]))
        temporary.replace(path)
    counts = {split: len(rows[split]) for split in SPLITS}
    if counts != COUNTS:
        raise ValueError("Scored dataset lost a planned candidate")
    scored = [verdict for _, verdict in receipts.values() if verdict.get("reward") is not None]
    status = "completed" if len(receipts) == len(candidates) else "incomplete"
    save(
        destination / "dataset.json",
        {
            "schema": "ds-editor-scored-v1",
            "run_id": summary["run_id"],
            "status": status,
            "planned": COUNTS,
            "counts": counts,
            "processed": len(receipts),
            "scored": len(scored),
            "unknown": len(candidates) - len(scored),
            "reward_unit": "candidate",
            "source_candidates": summary["candidates_path"],
        },
    )
    return status


def _snapshot(evidence, prechecked, options):
    inputs = evidence / "inputs"
    inputs.mkdir()
    shutil.copy2(options["candidates_path"], inputs / "candidates.jsonl")
    shutil.copy2(options["source_config"], inputs / "source-config.json")
    save(inputs / "source-tasks.json", {key: value[1] for key, value in prechecked["sources"].items()})
    save(
        inputs / "followups.json",
        {f"{skill}/{split}": task for (skill, split), task in prechecked["followups"].items()},
    )
    save(evidence / "config.json", options)
    skills = inputs / "skills"
    for skill in sorted({row["skill_id"] for row in prechecked["candidates"]}):
        shutil.copytree(
            ROOT / json.loads(Path(options["source_config"]).read_text())["skill_bank"] / skill, skills / skill
        )
    source = evidence / "source"
    source.mkdir()
    for path in (
        Path(__file__),
        Path(__file__).with_name("downstream_reward.py"),
        Path(__file__).with_name("deepseek_source.py"),
        Path(__file__).with_name("data.py"),
        ROOT / "experiments/RL/common/evaluation.py",
        ROOT / "experiments/RL/common/models.py",
    ):
        shutil.copy2(path, source / path.name)
    prompts = evidence / "prompts"
    prompts.mkdir()
    for name, path in (
        ("writer.txt", WRITER_PROMPT),
        ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
        ("update.txt", plain_context.ROLE_PROMPTS["update"]),
    ):
        shutil.copy2(path, prompts / name)
    save(
        evidence / "source-version.json",
        {
            "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        },
    )


def score(*, run_id, candidates_path, source_config, source_dataset, followup_dataset, destination, resume=False):
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid run ID")
    paths = {
        "candidates_path": str(Path(candidates_path).resolve()),
        "source_config": str(Path(source_config).resolve()),
        "source_dataset": str(Path(source_dataset).resolve()),
        "followup_dataset": str(Path(followup_dataset).resolve()),
        "destination": str(Path(destination).resolve()),
    }
    prechecked = preflight(
        candidates_path=paths["candidates_path"],
        source_dataset=paths["source_dataset"],
        followup_dataset=paths["followup_dataset"],
    )
    config = json.loads(Path(source_config).read_text())
    if config["budgets"]["case_requests"] != CASE_REQUESTS:
        raise ValueError("The source runtime no longer has the agreed 32-request case budget")
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    output = Path(destination).resolve()
    options = {
        **paths,
        "run_id": run_id,
        "source_runtime": {
            "context_length": config["context_length"],
            "max_tokens": config["max_tokens"],
            "agent_seconds": SOURCE_AGENT_SECONDS,
            "command_seconds": SOURCE_COMMAND_SECONDS,
            "case_requests": CASE_REQUESTS,
        },
        "evolver_runtime": {
            "model": "Gemma-4-31B-it",
            "agent_seconds": EVOLVER_AGENT_SECONDS,
            "command_seconds": EVOLVER_COMMAND_SECONDS,
            "case_requests": CASE_REQUESTS,
        },
        "case_seconds": CASE_SECONDS,
        "wall_seconds": WALL_SECONDS,
        "invocation_seconds": INVOCATION_SECONDS,
        "provider_budget": config["provider_budget"],
    }
    if resume:
        if not all(path.is_dir() for path in (evidence, artifacts, output)):
            raise FileNotFoundError("Resume requires existing evidence, artifacts, and dataset directories")
        if json.loads((evidence / "config.json").read_text()) != options:
            raise ValueError("Score configuration changed before resume")
        if (evidence / "inputs/candidates.jsonl").read_bytes() != Path(candidates_path).read_bytes():
            raise ValueError("Candidate input changed before resume")
        if (evidence / "inputs/source-config.json").read_bytes() != Path(source_config).read_bytes():
            raise ValueError("Source runtime configuration changed before resume")
        if json.loads((evidence / "inputs/source-tasks.json").read_text()) != {
            key: value[1] for key, value in prechecked["sources"].items()
        }:
            raise ValueError("Source tasks changed before resume")
        if json.loads((evidence / "inputs/followups.json").read_text()) != {
            f"{skill}/{split}": task for (skill, split), task in prechecked["followups"].items()
        }:
            raise ValueError("Follow-up tasks changed before resume")
        for name, current in (
            ("writer.txt", WRITER_PROMPT),
            ("summary.txt", plain_context.ROLE_PROMPTS["summary"]),
            ("update.txt", plain_context.ROLE_PROMPTS["update"]),
        ):
            if (evidence / "prompts" / name).read_bytes() != current.read_bytes():
                raise ValueError("A model prompt changed before resume")
    else:
        if any(path.exists() for path in (evidence, artifacts, output)):
            raise FileExistsError("Score run output already exists; use --resume for the same run")
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        output.mkdir(parents=True)
        _snapshot(evidence, prechecked, options)
    started = time.monotonic()
    previous = json.loads((artifacts / "summary.json").read_text()) if resume else {}
    previous_wall = previous.get("wall_seconds", 0.0)
    receipts = {}
    for candidate in prechecked["candidates"]:
        found = _case_receipt(evidence, candidate)
        if found:
            receipts[candidate["id"]] = found
    summary = {
        "run_id": run_id,
        "status": "running",
        "planned": 60,
        "candidates_path": paths["candidates_path"],
        "source_dataset": paths["source_dataset"],
        "followup_dataset": paths["followup_dataset"],
        "counts": COUNTS,
        "model_residency": "matching Gemma-4-31B-it service must already be resident on GPU1; this runner borrows it",
    }

    def publish():
        summary["cases"] = {
            candidate_id: {
                "status": verdict.get("status"),
                "reward": verdict.get("reward"),
                "reason": verdict.get("reason"),
                "evaluation_path": str(path.relative_to(ROOT)),
            }
            for candidate_id, (path, verdict) in receipts.items()
        }
        summary["processed"] = len(receipts)
        summary["scored"] = sum(verdict.get("reward") is not None for _, verdict in receipts.values())
        summary["rejected_format"] = sum(
            verdict.get("reward_source") == "format_check" for _, verdict in receipts.values()
        )
        summary["functional_failed"] = sum(verdict.get("reward") == 0.5 for _, verdict in receipts.values())
        summary["functional_succeeded"] = sum(verdict.get("reward") == 1 for _, verdict in receipts.values())
        summary["unknown"] = 60 - summary["scored"]
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        summary["invocation_wall_seconds"] = time.monotonic() - started
        summary["usage"] = _usage(evidence)
        summary["dataset_status"] = _publish(output, prechecked["candidates"], receipts, summary)
        save(artifacts / "summary.json", summary)

    publish()
    if len(receipts) == 60:
        summary["status"] = "completed"
        publish()
        return summary
    if not _resident_gemma():
        summary["status"] = "pending_gemma"
        publish()
        return summary
    try:
        task_image = evidence / "task-image"
        task_image_runtime = evidence / "task-image-runtime.json"
        if task_image_runtime.is_file():
            image_attachment = json.loads(task_image_runtime.read_text())
        else:
            prepared = prepare_task_image(task_image, {"docker_host": config["runtime"]["docker_host"]})
            image_attachment = {key: prepared[key] for key in ("task_image_id", "task_environment")}
            save(task_image_runtime, image_attachment)
        key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    except BaseException as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        publish()
        raise
    error_signature, consecutive_errors = None, 0
    try:
        with ExitStack() as stack:
            ds = stack.enter_context(source_service(config, evidence, api_key=key))
            # model_service borrows a matching endpoint, but otherwise starts its own.
            # This scoped guard prevents GPU acquisition if the resident service dies
            # between the readiness probe and context entry.
            with patch.object(local_backend, "running", side_effect=RuntimeError("Resident Gemma service disappeared")):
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
            for candidate in prechecked["candidates"]:
                if candidate["id"] in receipts:
                    continue
                if previous_wall + time.monotonic() - started >= WALL_SECONDS:
                    summary["status"] = "budget_exhausted"
                    break
                if time.monotonic() - started + CASE_SECONDS >= INVOCATION_SECONDS:
                    summary["status"] = "resume_required"
                    break
                attempt = _attempt_dir(evidence, candidate["id"])
                source, task, _ = prechecked["sources"][candidate["task_id"]]
                followup = prechecked["followups"][candidate["skill_id"], candidate["split"]]
                source_skill = evidence / "inputs/skills" / candidate["skill_id"]
                task_runtime = {**_source_runtime(config, ds, attempt), **image_attachment}
                gemma_runtime = _evolver_runtime(config, gemma, attempt)
                try:
                    remaining = WALL_SECONDS - (previous_wall + time.monotonic() - started)
                    with wall_budget(min(CASE_SECONDS, max(1, remaining))):
                        verdict = evaluate_candidate(
                            candidate=candidate,
                            source_task=task,
                            followup_task=followup,
                            source_skill=source_skill,
                            output_dir=attempt,
                            summary_complete=ds.complete,
                            gemma_runtime=gemma_runtime,
                            task_runtime=task_runtime,
                        )
                except (httpx.HTTPError, OSError, RuntimeError, TimeoutError) as error:
                    attempt.mkdir(parents=True, exist_ok=True)
                    verdict = _unknown_receipt(candidate, attempt, error)
                path = attempt / "reward.json"
                if not path.is_file():
                    raise RuntimeError("The downstream scorer did not bind its receipt to the candidate")
                _validate_receipt(candidate, path, verdict)
                receipts[candidate["id"]] = path, verdict
                current = _infrastructure_signature(verdict)
                consecutive_errors = (
                    consecutive_errors + 1 if current and current == error_signature else int(bool(current))
                )
                error_signature = current
                publish()
                print(f"{len(receipts)}/60 {candidate['id']} reward={verdict.get('reward')}", flush=True)
                if consecutive_errors >= 2:
                    summary.update(status="infrastructure_stopped", error_signature=current)
                    break
        if summary["status"] == "running":
            summary["status"] = "completed" if len(receipts) == 60 else "incomplete"
    except BaseException as error:
        summary.update(status="failed", error=f"{type(error).__name__}: {error}")
        raise
    finally:
        publish()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "run"))
    parser.add_argument("--run-id")
    parser.add_argument("--candidates", type=Path, required=True)
    parser.add_argument("--source-config", type=Path, default=ROOT / "experiments/RL/configs/legacy/source-config.json")
    parser.add_argument("--source-dataset", type=Path, default=ROOT / "datasets/synthetic/ds-source-tasks-v1")
    parser.add_argument("--followup-dataset", type=Path, default=ROOT / "datasets/synthetic/ds-reward-followups-v1")
    parser.add_argument("--destination", type=Path, default=ROOT / "datasets/synthetic/ds-editor-scored-v1")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.command == "preflight":
        checked = preflight(
            candidates_path=args.candidates, source_dataset=args.source_dataset, followup_dataset=args.followup_dataset
        )
        print(
            json.dumps(
                {
                    "status": "ready",
                    "counts": checked["counts"],
                    "followups": len(checked["followups"]),
                    "gemma_resident": _resident_gemma(),
                    "pending_condition": "matching resident Gemma-4-31B-it service on GPU1",
                },
                ensure_ascii=False,
            )
        )
        return
    if not args.run_id:
        parser.error("run requires --run-id")
    result = score(
        run_id=args.run_id,
        candidates_path=args.candidates,
        source_config=args.source_config,
        source_dataset=args.source_dataset,
        followup_dataset=args.followup_dataset,
        destination=args.destination,
        resume=args.resume,
    )
    print(
        json.dumps(
            {key: result[key] for key in ("status", "processed", "scored", "unknown", "usage")}, ensure_ascii=False
        )
    )


if __name__ == "__main__":
    main()
