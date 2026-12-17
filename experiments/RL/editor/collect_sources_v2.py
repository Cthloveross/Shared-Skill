"""Author and genuinely execute the replacement six-skill source corpus."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Lock

from experiments.RL.common.runtime import ROOT, runtime, save
from scripts.wildclawbench.paid_judge import credential

from .deepseek_source import source_service
from .runtime_v2 import execute_v2
from .tasks_v2 import PROMPT, author_request_v2, materialize_v2, reject_near_duplicate, source_specs

SPLITS = ("train", "validation", "test")
PLANNED = {"train": 48, "validation": 6, "test": 6}


def _read_rows(destination: Path) -> dict[str, dict]:
    rows = {}
    for split in SPLITS:
        path = destination / f"{split}.jsonl"
        if not path.exists():
            continue
        for line in path.read_text().splitlines():
            row = json.loads(line)
            if row["split"] != split or row["task_id"] in rows:
                raise ValueError("Source split or task identity differs from manifest")
            rows[row["task_id"]] = row
    return rows


def _publish(destination: Path, artifacts: Path, summary: dict) -> None:
    rows = summary["cases"]
    counts = {}
    for split in SPLITS:
        selected = sorted((row for row in rows.values() if row["status"] == "ready" and row["split"] == split),
                          key=lambda row: row["task_id"])
        counts[split] = len(selected)
        path = destination / f"{split}.jsonl"
        temporary = path.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in selected))
        temporary.replace(path)
    summary["counts"] = counts
    save(destination / "dataset.json", {"schema": "ds-source-tasks-v2", "run_id": summary["run_id"],
                                        "planned": PLANNED, "counts": counts, "status": summary["status"]})
    save(artifacts / "summary.json", summary)


def _case(spec: dict, config: dict, service, evidence: Path, destination: Path, deadline: float,
          seen: list[dict], lock: Lock) -> dict:
    base = evidence / "cases" / spec["task_id"]
    if base.exists():
        index = 1
        while (base / f"recovery-{index:02d}").exists():
            index += 1
        case = base / f"recovery-{index:02d}"
    else:
        case = base
    case.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    case_deadline = min(deadline, started + config["budgets"]["case_seconds"])
    record = {**spec, "status": "unknown", "attempts": []}
    try:
        skill_dir = ROOT / config["skill_bank"] / spec["skill_id"]
        messages, schema = author_request_v2(spec, (skill_dir / "SKILL.md").read_text())
        task = None
        for index in range(config["budgets"]["author_attempts"]):
            if time.monotonic() >= case_deadline:
                break
            attempt = case / f"author-{index + 1:02d}"
            raw = service.complete(messages, schema=schema, max_tokens=min(8192, config["max_tokens"]),
                                   temperature=0.7, output_dir=attempt)
            try:
                candidate = materialize_v2(spec, json.loads(raw))
                with lock:
                    reject_near_duplicate(candidate, seen)
                    seen.append(candidate)
                task = candidate
            except (KeyError, TypeError, ValueError) as error:
                save(attempt / "validation.json", {"status": "fail", "reason": str(error)})
                continue
            save(attempt / "validation.json", {"status": "pass"})
            break
        if task is None:
            record.update(status="author_failed", reason="No valid authored task")
            return record
        task_base = destination / "tasks" / spec["task_id"]
        task_dir = task_base / case.name if task_base.exists() else task_base
        save(task_dir / "spec.json", spec)
        save(task_dir / "task.json", task)
        save(case / "spec.json", spec)
        save(case / "task.json", task)
        record["source_spec_path"] = str((task_dir / "spec.json").relative_to(ROOT))
        record["task_path"] = str((task_dir / "task.json").relative_to(ROOT))
        settings = runtime(config, service)
        settings.update(context_length=config["context_length"], model_context_window=config["context_length"],
                        max_tokens=config["max_tokens"], llm_max_tokens=config["max_tokens"],
                        language_model_only=True, enable_thinking=False, reasoning_effort="off",
                        agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
                        gateway_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
                        native_llm_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"])
        for index in range(config["budgets"]["execution_attempts"]):
            remaining = int(case_deadline - time.monotonic())
            if remaining <= 30:
                record["reason"] = "Case deadline reached before execution"
                break
            settings.update(task_timeout_seconds=min(config["budgets"]["agent_seconds"], remaining),
                            case_timeout_seconds=remaining,
                            local_request_budget={"path": str(case / "budget.json"),
                                                  "max_requests": config["budgets"]["case_requests"],
                                                  "max_tokens": None,
                                                  "wall_seconds": config["budgets"]["case_seconds"]})
            attempt = case / f"execution-{index + 1:02d}"
            result = execute_v2(task, skill_dir, attempt, settings)
            save(attempt / "execution-v2.json", result)
            record["attempts"].append(str((attempt / "execution-v2.json").relative_to(ROOT)))
            grade = result.get("task_result") or {}
            record["task_result"] = grade
            if result.get("status") == "infrastructure_error":
                record.update(status="unknown", reason=result.get("error", "Native infrastructure error"),
                              error_signature=result.get("error", "native_infrastructure_error"))
                break
            if (result.get("complete") is True and result.get("real_execution") is True
                    and result.get("sealed") is True and grade.get("status") == "pass"):
                record.update(status="ready", execution_path=str((attempt / "execution-v2.json").relative_to(ROOT)))
                break
            record.update(status="task_failed", reason="Real Agent execution or task delivery did not pass")
        return record
    except Exception as error:
        record.update(status="unknown", reason=f"{type(error).__name__}: {error}",
                      error_signature=f"{type(error).__name__}: {error}")
        return record
    finally:
        record["wall_seconds"] = time.monotonic() - started
        save(case / "result.json", record)


def collect(config_path: Path, run_id: str, *, max_cases: int | None = None) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid run ID")
    config = json.loads(Path(config_path).read_text())
    specs = source_specs()
    if len(specs) != 60 or {split: sum(s["split"] == split for s in specs) for split in SPLITS} != PLANNED:
        raise ValueError("V2 source manifest does not cover 48/6/6")
    if max_cases is not None and (type(max_cases) is not int or not 1 <= max_cases <= 60):
        raise ValueError("max_cases must be 1..60")
    destination = ROOT / config["dataset_dir"]
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    if evidence.exists():
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("Cannot resume a source run with changed config")
        if json.loads((destination / "tasks.json").read_text()) != specs:
            raise ValueError("Cannot resume a source run with changed task manifest")
        if (evidence / "task-prompt.txt").read_bytes() != PROMPT.read_bytes():
            raise ValueError("Cannot resume a source run with changed model prompt")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary["run_id"] != run_id or summary["status"] in {"completed", "invalidated", "pending_alignment"}:
            raise ValueError("Source run is already completed or mismatched")
        rows = _read_rows(destination)
        if set(rows) != {name for name, row in summary["cases"].items() if row["status"] == "ready"}:
            raise ValueError("Source split rows disagree with saved case records")
    else:
        if destination.exists() or artifacts.exists():
            raise FileExistsError("Source run destination already exists")
        evidence.mkdir(parents=True)
        destination.mkdir(parents=True)
        save(evidence / "config.json", config)
        save(destination / "tasks.json", specs)
        (evidence / "task-prompt.txt").write_bytes(PROMPT.read_bytes())
        (evidence / "source").mkdir()
        for name in ("collect_sources_v2.py", "alignment_v2.py", "tasks_v2.py", "runtime_v2.py", "social_service_v2.py",
                     "deepseek_source.py"):
            shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        save(evidence / "source-version.json", {"commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        summary = {"run_id": run_id, "status": "running", "planned": 60, "cases": {}, "model": "DeepSeek",
                   "source_skill_bank": config["skill_bank"]}
        _publish(destination, artifacts, summary)
    remaining = [spec for spec in specs if summary["cases"].get(spec["task_id"], {}).get("status") != "ready"]
    if max_cases is not None:
        remaining = remaining[:max_cases]
    started = time.monotonic()
    previous_wall = summary.get("wall_seconds", 0)
    deadline = started + config["budgets"]["wall_seconds"] - previous_wall
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    error_signature, repeated = None, 0
    lock = Lock()
    seen = [json.loads((ROOT / row["task_path"]).read_text())
            for row in summary["cases"].values() if row["status"] == "ready"]

    def record(row: dict) -> None:
        nonlocal error_signature, repeated
        with lock:
            summary["cases"][row["task_id"]] = row
            current = row.get("error_signature")
            repeated = repeated + 1 if current and current == error_signature else int(bool(current))
            error_signature = current
            summary["wall_seconds"] = previous_wall + time.monotonic() - started
            summary["status"] = "incomplete"
            _publish(destination, artifacts, summary)
            print(f"{len(summary['cases'])}/60 {row['task_id']} {row['status']}", flush=True)

    with source_service(config, evidence, api_key=key, native_routes=True) as service:
        workers = 1 if max_cases == 1 else config["collection_workers"]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            future_specs = iter(remaining)
            pending = {}
            for _ in range(workers):
                spec = next(future_specs, None)
                if spec is not None:
                    pending[pool.submit(_case, spec, config, service, evidence, destination, deadline,
                                        seen, lock)] = spec
            while pending:
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in finished:
                    pending.pop(future)
                    row = future.result()
                    record(row)
                    if repeated >= 2 or time.monotonic() >= deadline or (max_cases == 1 and row["status"] != "ready"):
                        remaining = []
                        future_specs = iter(())
                    spec = next(future_specs, None)
                    if spec is not None:
                        pending[pool.submit(_case, spec, config, service, evidence, destination, deadline,
                                            seen, lock)] = spec
    summary["status"] = "pending_alignment" if len(summary["cases"]) == 60 and all(
        row["status"] == "ready" for row in summary["cases"].values()) else "incomplete"
    summary["wall_seconds"] = previous_wall + time.monotonic() - started
    _publish(destination, artifacts, summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "experiments/RL/configs/legacy/source-config-v2.json")
    parser.add_argument("--max-cases", type=int)
    args = parser.parse_args()
    result = collect(args.config, args.run_id, max_cases=args.max_cases)
    print(json.dumps({"status": result["status"], "counts": result["counts"],
                      "processed": len(result["cases"])}))


if __name__ == "__main__":
    main()
