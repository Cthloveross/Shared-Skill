"""Generate and execute sixty ordinary source tasks with DeepSeek."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import json
from pathlib import Path
import shutil
import subprocess
from threading import Lock
import time

import httpx

from scripts.wildclawbench.paid_judge import credential
from ..common.runtime import ROOT, runtime, save
from .data import _execute
from .deepseek_source import source_service
from .offline_reward import delivery_reward
from .tasks import author_request, materialize, task_specs


def source_specs():
    """Keep eight train, one validation and one test task per skill."""
    return [spec for spec in task_specs() if spec["split"] == "train" or spec["scenario_seed"] == 1]


def _case(spec, config, service, evidence, deadline, seen, lock):
    case = evidence / "cases" / spec["task_id"]
    case.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    expires = min(deadline, started + config["budgets"]["case_seconds"])
    record = {**spec, "status": "unknown", "attempts": []}
    skill_dir = ROOT / config["skill_bank"] / spec["skill_id"]
    messages, schema = author_request(spec, (skill_dir / "SKILL.md").read_text())
    task = None
    for attempt in range(1, config["budgets"]["author_attempts"] + 1):
        if time.monotonic() >= expires:
            record["reason"] = "Case deadline reached during authoring"
            return record
        output = case / f"author-{attempt:02}"
        raw = service.complete(messages, schema=schema, max_tokens=2048, temperature=0.7, output_dir=output)
        try:
            candidate = materialize(spec, json.loads(raw))
            initial = json.dumps(candidate["initial_files"], sort_keys=True)
            with lock:
                used = seen.setdefault(spec["task_family_id"], set())
                if initial in used:
                    raise ValueError("Same-family tasks have identical initial files")
                used.add(initial)
            task = candidate
        except (ValueError, TypeError, KeyError) as error:
            save(output / "validation.json", {"status": "fail", "reason": str(error)})
            continue
        save(output / "validation.json", {"status": "pass"})
        break
    if task is None:
        return {**record, "status": "author_failed", "reason": "No valid task was generated"}
    save(case / "task.json", task)
    task_dir = ROOT / config["dataset_dir"] / "tasks" / spec["task_id"]
    save(task_dir / "task.json", task)
    for name, content in task["initial_files"].items():
        path = task_dir / "initial" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    record["task_path"] = str((task_dir / "task.json").relative_to(ROOT))
    settings = runtime(config, service)
    settings.update(
        language_model_only=True, enable_thinking=False, reasoning_effort="off",
        context_length=config["context_length"], model_context_window=config["context_length"],
        max_tokens=config["max_tokens"], llm_max_tokens=config["max_tokens"],
        agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
        gateway_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
        native_llm_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
        local_request_budget={"path": str(case / "budget.json"),
                              "max_requests": config["budgets"]["case_requests"],
                              "max_tokens": None, "wall_seconds": max(1, int(expires - time.monotonic()))},
    )
    for attempt in range(1, config["budgets"]["execution_attempts"] + 1):
        remaining = int(expires - time.monotonic())
        if remaining <= 30:
            record["reason"] = "Case deadline reached during execution"
            break
        settings.update(agent_timeout_seconds=min(config["budgets"]["agent_seconds"], remaining),
                        command_timeout_seconds=remaining, temperature=0 if attempt == 1 else 0.7,
                        llm_temperature=0 if attempt == 1 else 0.7,
                        gateway_request_timeout_seconds=min(config["provider_budget"]["request_timeout_seconds"], remaining),
                        native_llm_request_timeout_seconds=min(config["provider_budget"]["request_timeout_seconds"], remaining))
        output = case / f"execution-{attempt:02}"
        result = _execute(task, skill_dir, output / "native", settings)
        save(output / "execution.json", result)
        record["attempts"].append(str((output / "execution.json").relative_to(ROOT)))
        record["task_result"] = result["task_result"]
        if not result["complete"]:
            record.update(reason="Incomplete original execution", error_signature="incomplete_source_execution")
            break
        if result["task_result"]["status"] == "pass":
            record.update(status="ready", execution_path=str((output / "execution.json").relative_to(ROOT)))
            break
        record["status"] = "task_failed"
    record["wall_seconds"] = time.monotonic() - started
    save(case / "result.json", record)
    return record


def _collect_case(*args):
    spec, _, _, evidence, *_ = args
    try:
        return _case(*args)
    except (OSError, ValueError, RuntimeError, httpx.HTTPError) as error:
        signature = f"{type(error).__name__}: {error}"
        record = {**spec, "status": "unknown", "reason": signature, "error_signature": signature}
        save(evidence / "cases" / spec["task_id"] / "result.json", record)
        return record


def _publish(destination, summary):
    ready = [row for row in summary["cases"].values() if row["status"] == "ready"]
    counts = {}
    for split in ("train", "validation", "test"):
        rows = sorted((row for row in ready if row["split"] == split), key=lambda row: row["task_id"])
        counts[split] = len(rows)
        path = destination / f"{split}.jsonl"
        temporary = path.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        temporary.replace(path)
    save(destination / "dataset.json", {"schema": "ds-source-tasks-v1", "run_id": summary["run_id"],
                                        "planned": {"train": 48, "validation": 6, "test": 6},
                                        "counts": counts, "status": summary["status"]})
    return counts


def _recover(config, destination, reuse_from, specs):
    """Authenticate successful sources and settled budgets before a new run."""
    previous = ROOT / "evidence/RL" / reuse_from
    summary = json.loads((ROOT / "artifacts/RL" / reuse_from / "summary.json").read_text())
    if summary["status"] == "running":
        raise ValueError("Previous source collection is still running")
    if json.loads((previous / "config.json").read_text()) != config:
        raise ValueError("Recovery configuration differs from the previous run")
    if json.loads((destination / "tasks.json").read_text()) != specs:
        raise ValueError("Recovery task specifications differ from the dataset")
    if json.loads((destination / "dataset.json").read_text())["run_id"] != reuse_from:
        raise ValueError("Source dataset belongs to a different run")
    ledgers = {}
    for relative in ("bridge-usage.json", "paid-api/budget.json"):
        value = json.loads((previous / "logs/provider" / relative).read_text())
        if value.get("pending"):
            raise ValueError("Previous provider accounting has unsettled requests")
        ledgers[relative] = value
    records, seen = {}, {}
    for spec in specs:
        record = summary["cases"].get(spec["task_id"])
        if record is None or record["status"] != "ready":
            continue
        task_path = ROOT / record["task_path"]
        task = json.loads(task_path.read_text())
        if any(record.get(key) != value or task.get(key) != value for key, value in spec.items()):
            raise ValueError(f"Recovered source metadata differs for {spec['task_id']}")
        for name, content in task["initial_files"].items():
            if (task_path.parent / "initial" / name).read_text() != content:
                raise ValueError(f"Recovered initial data differs for {spec['task_id']}")
        execution_path = ROOT / record["execution_path"]
        execution = json.loads(execution_path.read_text())
        if (execution.get("complete") is not True or execution.get("real_execution") is not True
                or delivery_reward(True, task, execution_path.parent)["reward"] != 1):
            raise ValueError(f"Recovered source delivery is unverified for {spec['task_id']}")
        records[spec["task_id"]] = {**record, "reused_from": reuse_from}
        seen.setdefault(spec["task_family_id"], set()).add(json.dumps(task["initial_files"], sort_keys=True))
    elapsed = summary.get("total_wall_seconds", summary["wall_seconds"])
    if elapsed >= config["budgets"]["wall_seconds"]:
        raise ValueError("Source collection wall-clock budget is exhausted")
    return records, seen, elapsed, ledgers


def collect(config_path, run_id, reuse_from=None):
    config = json.loads(Path(config_path).read_text())
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    destination = ROOT / config["dataset_dir"]
    specs = source_specs()
    recovered, seen, previous_seconds, ledgers = {}, {}, 0, {}
    if reuse_from:
        recovered, seen, previous_seconds, ledgers = _recover(config, destination, reuse_from, specs)
    elif destination.exists():
        raise ValueError(f"Source dataset already exists: {destination}")
    api_key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    evidence.mkdir(parents=True, exist_ok=False)
    destination.mkdir(parents=True, exist_ok=bool(reuse_from))
    save(evidence / "config.json", config)
    if not reuse_from:
        save(destination / "tasks.json", specs)
    for relative, value in ledgers.items():
        save(evidence / "logs/provider" / relative, value)
    (evidence / "source").mkdir()
    for name in ("collect_sources.py", "deepseek_source.py", "tasks.py", "data.py"):
        shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
    save(evidence / "source-version.json", {"commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    started = time.monotonic()
    deadline = started + config["budgets"]["wall_seconds"] - previous_seconds
    summary = {"run_id": run_id, "status": "running", "planned": len(specs), "cases": recovered,
               "reused_from": reuse_from, "previous_wall_seconds": previous_seconds}
    lock = Lock()
    errors, signature = 0, None

    def record(result):
        nonlocal errors, signature
        summary["cases"][result["task_id"]] = result
        current = result.get("error_signature")
        errors = errors + 1 if current and current == signature else int(bool(current))
        signature = current
        summary["wall_seconds"] = time.monotonic() - started
        summary["total_wall_seconds"] = previous_seconds + summary["wall_seconds"]
        if reuse_from:
            summary["counts"] = {
                split: sum(row["status"] == "ready" and row["split"] == split for row in summary["cases"].values())
                for split in ("train", "validation", "test")
            }
        else:
            summary["counts"] = _publish(destination, summary)
        save(artifacts / "summary.json", summary)
        print(f"{len(summary['cases'])}/{len(specs)} {result['task_id']} {result['status']}", flush=True)

    try:
        with source_service(config, evidence, api_key=api_key) as service:
            remaining = iter(spec for spec in specs if spec["task_id"] not in summary["cases"])
            with ThreadPoolExecutor(max_workers=config["collection_workers"]) as pool:
                futures = {}
                for _ in range(config["collection_workers"]):
                    spec = next(remaining, None)
                    if spec is not None:
                        futures[pool.submit(_collect_case, spec, config, service, evidence, deadline, seen, lock)] = spec
                while futures:
                    completed, _ = wait(futures, return_when=FIRST_COMPLETED)
                    for future in completed:
                        futures.pop(future)
                        record(future.result())
                        if errors >= 2 or time.monotonic() >= deadline:
                            summary["status"] = "stopped"
                        if summary["status"] == "running":
                            spec = next(remaining, None)
                            if spec is not None:
                                futures[pool.submit(_collect_case, spec, config, service, evidence,
                                                    deadline, seen, lock)] = spec
            if summary["status"] == "running":
                summary["status"] = "completed" if all(
                    row["status"] == "ready" for row in summary["cases"].values()) else "incomplete"
    finally:
        if summary["status"] == "running":
            summary["status"] = "interrupted"
        summary["wall_seconds"] = time.monotonic() - started
        summary["total_wall_seconds"] = previous_seconds + summary["wall_seconds"]
        meter = evidence / "logs/provider/bridge-usage.json"
        if meter.exists():
            summary["usage"] = json.loads(meter.read_text())
        summary["counts"] = _publish(destination, summary)
        save(artifacts / "summary.json", summary)
    return summary
