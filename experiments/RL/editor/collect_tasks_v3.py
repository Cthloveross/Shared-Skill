"""Collect new tasks, private checks, and genuine clean Agent executions.

The author sees a skill and the public task format, never held-out tasks. A
candidate task is immutable once the Agent starts. Source, downstream, and
group-validation pools all use the same execution and admission rules.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

import httpx

from experiments.RL.common.runtime import ROOT, runtime, save
from scripts.wildclawbench.paid_judge import BudgetExceeded, credential

from .deepseek_source import source_service
from .runtime_v2 import execute_v2, prepare_v2
from .tasks_v3 import PROMPT, author_request_v3, followup_slots, group_slots, materialize_v3, source_slots

SPLITS = ("train", "validation", "test")
SLOTS = {"source": source_slots, "followup": followup_slots, "group": group_slots}
SCHEMAS = {"source": "ds-source-tasks-v3", "followup": "ds-followup-tasks-v3",
           "group": "ds-group-tasks-v3"}


def _run_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("Invalid run ID")
    return value


def _dataset(path: str | Path, expected_schema: str, *, allow_partial: bool) -> tuple[dict, list[dict]]:
    root = (ROOT / path).resolve()
    if not root.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Task input must be a synthetic dataset")
    manifest = json.loads((root / "dataset.json").read_text())
    if manifest.get("schema") != expected_schema or manifest.get("status") not in (
        {"completed", "pending_review", "incomplete"} if allow_partial else {"completed"}
    ):
        raise ValueError("Prior task pool is not eligible")
    rows = []
    for split in SPLITS:
        part = root / f"{split}.jsonl"
        if part.exists():
            rows.extend(json.loads(line) for line in part.read_text().splitlines())
    if len(rows) != sum(manifest.get("counts", {}).values()) or any(
        row.get("status") != "ready" or row.get("split") not in SPLITS for row in rows
    ):
        raise ValueError("Prior task pool differs from its ready manifest")
    return manifest, rows


def _prior(config: dict, kind: str, *, partial: bool) -> list[dict]:
    if kind == "source":
        return []
    from .review_tasks_v3 import require_review

    source = config.get("source_dataset")
    if not source:
        raise ValueError("Downstream tasks require a source dataset")
    _, rows = _dataset(source, SCHEMAS["source"], allow_partial=partial)
    require_review(ROOT / source, [row["task_id"] for row in rows], full=not partial)
    if kind == "followup":
        return rows
    followup = config.get("followup_dataset")
    if not followup:
        raise ValueError("Group tasks require a follow-up dataset")
    _, later = _dataset(followup, SCHEMAS["followup"], allow_partial=partial)
    require_review(ROOT / followup, [row["task_id"] for row in later], full=not partial)
    return rows + later


def _normalize(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def _independent(task: dict, others: list[dict]) -> None:
    """Reject identical requests or a repeated program-derived operation family."""
    own = _normalize(task["user_request"])
    for row in others:
        other = json.loads((ROOT / row["task_path"]).read_text())
        if row["skill_id"] == task["skill_id"] and (
            task["task_family_id"] == other.get("task_family_id")
            or task["family_signature"] == other.get("family_signature")
        ):
            raise ValueError("Task repeats a semantic operation family")
        if own == _normalize(other["user_request"]):
            raise ValueError("Task request exactly repeats an existing task")


def _settings(config: dict, service, case: Path, remaining: int, skill_id: str) -> dict:
    values = runtime(config, service)
    values.update(context_length=config["context_length"], model_context_window=config["context_length"],
                  max_tokens=config["max_tokens"], llm_max_tokens=config["max_tokens"],
                  language_model_only=True, enable_thinking=False, reasoning_effort="off",
                  required_shared_skill=skill_id,
                  agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
                  gateway_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
                  native_llm_request_timeout_seconds=config["provider_budget"]["request_timeout_seconds"],
                  task_timeout_seconds=min(config["budgets"]["agent_seconds"], remaining),
                  case_timeout_seconds=remaining,
                  local_request_budget={"path": str(case / "agent-budget.json"),
                                        "max_requests": config["budgets"]["case_requests"],
                                        "max_tokens": config["budgets"].get("case_tokens"),
                                        "wall_seconds": config["budgets"]["case_seconds"]})
    return values


def _execution_status(task: dict, result: dict) -> tuple[str, str, str | None]:
    if result.get("status") == "infrastructure_error":
        signature = str(result.get("error") or "native_infrastructure_error")
        return "unknown", "native_infrastructure_error", signature
    if result.get("real_execution") is not True or result.get("complete") is not True:
        return "unknown", "incomplete_public_trajectory", None
    if result.get("sealed") is not True:
        return "unknown", "unsealed_workspace_or_missing_grade", None
    grade = result.get("task_result") or {}
    if grade.get("status") == "unknown":
        return "unknown", "task_grade_unknown", None
    if (grade.get("status"), grade.get("score")) not in {("pass", 1), ("fail", 0)}:
        raise ValueError("Native task grade has an inconsistent status")
    if result.get("target_skill_full_read") is not True:
        return "ineligible", "target_skill_not_read_in_full", None
    source = Path(result["task_source_path"]).parent / "task.json"
    if json.loads(source.read_text()) != task:
        raise ValueError("Executed task differs from the published authored task")
    grade_file = Path(result["grade_evidence_path"])
    raw = json.loads(grade_file.read_text())
    if (raw.get("overall_score") != grade["score"] or not raw.get("checks")
            or raw["checks"] != grade.get("checks")):
        raise ValueError("Native score differs from the sealed grading evidence")
    return "ready", "sealed_execution_with_task_grade", None


def _case(slot: dict, config: dict, service, evidence: Path, destination: Path,
          deadline: float, others: list[dict], reused_author: Path | None = None) -> dict:
    base = evidence / "cases" / slot["task_id"]
    if base.exists():
        index = 1
        while (base / f"recovery-{index:02d}").exists():
            index += 1
        case = base / f"recovery-{index:02d}"
    else:
        case = base
    case.mkdir(parents=True, exist_ok=False)
    began = time.monotonic()
    case_deadline = min(deadline, began + config["budgets"]["case_seconds"])
    row = {**slot, "status": "unknown", "reason": "not_started", "author_attempts": [],
           "execution_attempts": []}
    try:
        skill_dir = ROOT / config["skill_bank"] / slot["skill_id"]
        avoid_families = [row["family_descriptor"] for row in others
                          if row["skill_id"] == slot["skill_id"] and row.get("family_descriptor")]
        messages, schema = author_request_v3(
            slot, (skill_dir / "SKILL.md").read_text(), avoid_families=avoid_families)
        task = None
        for index in range(config["budgets"]["author_attempts"]):
            if time.monotonic() >= case_deadline:
                row.update(reason="case_deadline_before_authoring")
                break
            output = case / f"author-{index + 1:02d}"
            row["author_attempts"].append(str(output.relative_to(ROOT)))
            try:
                if reused_author is not None and index == 0:
                    old_request = json.loads((reused_author.parent / "request.json").read_text())
                    old_messages = old_request["messages"]
                    old_public = json.loads(old_messages[1]["content"])
                    new_public = json.loads(messages[1]["content"])
                    old_public.pop("response_schema")
                    new_public.pop("response_schema")
                    old_public.pop("excluded_core_workflows", None)
                    new_public.pop("excluded_core_workflows", None)
                    if (old_messages[0] != messages[0] or old_public != new_public
                            or old_request.get("model") != service.model_id
                            or old_request.get("thinking") != {"type": "enabled"}):
                        raise ValueError("Reused author response has different task inputs")
                    output.mkdir()
                    shutil.copytree(reused_author.parent, output / "original-author-evidence")
                    raw = reused_author.read_text()
                    row["reused_author_response_path"] = str(reused_author.relative_to(ROOT))
                else:
                    raw = service.complete(messages, schema=schema,
                                           max_tokens=config["budgets"]["author_max_tokens"],
                                           temperature=config.get("author_temperature", 0), output_dir=output)
            except (httpx.HTTPError, TimeoutError) as error:
                row.update(status="unknown", reason="author_provider_error",
                           error_signature=f"{type(error).__name__}:{error}")
                return row
            except BudgetExceeded:
                row.update(status="budget_exhausted", reason="provider_budget_exhausted")
                return row
            except ValueError as error:
                save(output / "validation.json", {"status": "rejected", "reason": str(error)})
                continue
            (output / "output.txt").write_text(raw)
            try:
                authored = json.loads(raw)
                candidate = materialize_v3(slot, authored)
                _independent(candidate, others)
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
                save(output / "validation.json", {"status": "rejected", "reason": str(error)})
                continue
            save(output / "validation.json", {"status": "pass"})
            row["author_response_path"] = str((output / "output.txt").relative_to(ROOT))
            task = candidate
            break
        if task is None:
            row.update(status="author_failed", reason="no_valid_task_and_grade")
            return row

        task_base = destination / "tasks" / slot["task_id"]
        task_dir = task_base / case.name if task_base.exists() else task_base
        save(task_dir / "task.json", task)
        save(case / "task.json", task)
        row.update(task_family_id=task["task_family_id"], family_signature=task["family_signature"],
                   capability_mix=slot.get("capability_mix"),
                   family_descriptor=task.get("family_descriptor"),
                   task_path=str((task_dir / "task.json").relative_to(ROOT)))
        for index in range(config["budgets"]["execution_attempts"]):
            remaining = int(case_deadline - time.monotonic())
            if remaining <= 30:
                row.update(status="unknown", reason="case_deadline_before_execution")
                break
            output = case / f"execution-{index + 1:02d}"
            try:
                result = execute_v2(task, skill_dir, output,
                                    _settings(config, service, case, remaining, slot["skill_id"]))
            except BudgetExceeded:
                row.update(status="budget_exhausted", reason="case_execution_budget_exhausted")
                return row
            except (httpx.HTTPError, TimeoutError, OSError) as error:
                row.update(status="unknown", reason="native_infrastructure_error",
                           error_signature=f"{type(error).__name__}:{error}")
                return row
            except Exception as error:
                row.update(status="program_error", reason=f"{type(error).__name__}: {error}")
                raise
            result_path = output / "execution-v3.json"
            save(result_path, result)
            row["execution_attempts"].append(str(result_path.relative_to(ROOT)))
            row["execution_path"] = str(result_path.relative_to(ROOT))
            row["grade_evidence_path"] = str(Path(result["grade_evidence_path"]).relative_to(ROOT))
            row["task_result"] = result.get("task_result")
            status, reason, signature = _execution_status(task, result)
            row.update(status=status, reason=reason)
            if signature is not None:
                row["error_signature"] = signature
            if status == "ready" or status == "unknown":
                break
        return row
    finally:
        usage = [ROOT / directory / "usage.json" for directory in row["author_attempts"]]
        row.update(_author_usage(path for path in usage if path.is_file()))
        row["wall_seconds"] = time.monotonic() - began
        save(case / "result.json", row)


def _author_usage(paths) -> dict[str, int]:
    tokens = [json.loads(path.read_text()).get("total_tokens") for path in paths]
    return {"author_requests": len(tokens),
            "author_tokens_reported": sum(value for value in tokens if type(value) is int),
            "author_usage_unknown": sum(type(value) is not int for value in tokens)}


def _run_author_usage(evidence: Path) -> dict[str, int]:
    cases = evidence / "cases"
    # Archived copies of previously generated responses carry no charge in this run.
    return _author_usage(path for pattern in ("*/author-*/usage.json", "*/recovery-*/author-*/usage.json")
                         for path in cases.glob(pattern))


def _counts(slots: list[dict]) -> dict[str, int]:
    return dict(Counter(slot["split"] for slot in slots))


def _publish(destination: Path, artifacts: Path, summary: dict, slots: list[dict]) -> None:
    counts = {}
    for split in SPLITS:
        rows = sorted((row for row in summary["cases"].values()
                       if row["status"] == "ready" and row["split"] == split),
                      key=lambda row: row["task_id"])
        counts[split] = len(rows)
        part = destination / f"{split}.jsonl"
        temporary = part.with_suffix(part.suffix + ".tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        temporary.replace(part)
    summary["counts"] = counts
    summary["status_counts"] = dict(Counter(row["status"] for row in summary["cases"].values()))
    save(destination / "dataset.json", {"schema": SCHEMAS[summary["kind"]],
                                        "run_id": summary["run_id"], "status": summary["status"],
                                        "planned": _counts(slots), "counts": counts})
    save(artifacts / "summary.json", summary)


@contextmanager
def _publication_lock(destination: Path):
    with (destination / ".publication.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def update_published_summary(destination: Path, artifacts: Path, slots: list[dict], change):
    """Apply one case or review update to the latest published run state."""
    with _publication_lock(destination):
        summary = json.loads((artifacts / "summary.json").read_text())
        change(summary)
        _publish(destination, artifacts, summary, slots)
        return summary


def _selected_slots(slots: list[dict], cases: dict, *, task_id: str | None,
                    max_cases: int | None) -> list[dict]:
    if task_id is not None and max_cases is not None:
        raise ValueError("task_id and max_cases cannot be combined")
    if task_id is not None and not any(slot["task_id"] == task_id for slot in slots):
        raise ValueError("Task ID is not a planned slot")
    if task_id is not None and cases.get(task_id, {}).get("status") == "ready":
        raise ValueError("Selected task is already ready")
    remaining = [slot for slot in slots if cases.get(slot["task_id"], {}).get("status") != "ready"]
    if task_id is not None:
        return [slot for slot in remaining if slot["task_id"] == task_id]
    return remaining[:max_cases] if max_cases is not None else remaining


def _reuse_ready_cases(dataset: Path, replaced: set[str], skill_bank: str,
                       slots: list[dict]) -> dict[str, dict]:
    """Reference reviewed, ready source evidence from a prior pool."""
    from .review_tasks_v3 import require_review

    dataset = Path(dataset).resolve()
    manifest, rows = _dataset(dataset, SCHEMAS["source"], allow_partial=True)
    prior = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
    planned = {slot["task_id"] for slot in slots}
    by_id = {row["task_id"]: row for row in rows}
    if (prior.get("kind") != "source" or prior.get("status") != manifest.get("status")
            or prior.get("source_skill_bank") != skill_bank
            or manifest.get("planned") != _counts(slots)
            or not set(by_id) <= planned or not replaced <= planned
            or not planned - replaced <= set(by_id)
            or any(prior["cases"].get(task_id) != row for task_id, row in by_id.items())):
        raise ValueError("Prior source pool or replacement slots differ from the planned pool")
    inherited_ids = sorted(set(by_id) - replaced)
    if inherited_ids:
        require_review(dataset, inherited_ids, full=False)
    reference = str(dataset.relative_to(ROOT))
    return {task_id: row if row.get("reused_from") is not None else {**row, "reused_from": reference}
            for task_id, row in by_id.items() if task_id in inherited_ids}


def collect(config_path: Path, run_id: str, kind: str, *, max_cases: int | None = None,
            task_id: str | None = None, reused_author: Path | None = None,
            reused_dataset: Path | None = None, replace_task_ids: set[str] | None = None) -> dict:
    _run_id(run_id)
    if kind not in SLOTS:
        raise ValueError("Unknown task pool")
    config = json.loads(Path(config_path).read_text())
    for key in ("context_length", "max_tokens"):
        if type(config.get(key)) is not int or config[key] <= 0:
            raise ValueError(f"Invalid model setting: {key}")
    timeout = config.get("provider_budget", {}).get("request_timeout_seconds")
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Invalid provider request timeout")
    writer_output = config.get("writer_max_tokens")
    writer_timeout = config.get("writer_request_timeout_seconds")
    if (writer_output is None) != (writer_timeout is None) or writer_output is not None and (
        type(writer_output) is not int or not config["max_tokens"] < writer_output <= 65536
        or type(writer_timeout) is not int or not timeout <= writer_timeout <= 900
    ):
        raise ValueError("Invalid extended author output allowance")
    budgets = config["budgets"]
    for key in ("wall_seconds", "case_seconds", "agent_seconds", "case_requests",
                "author_attempts", "author_max_tokens", "execution_attempts"):
        if type(budgets.get(key)) is not int or budgets[key] <= 0:
            raise ValueError(f"Invalid task budget: {key}")
    if (budgets["case_seconds"] > budgets["wall_seconds"]
            or budgets["agent_seconds"] > budgets["case_seconds"]
            or budgets["author_max_tokens"] > config.get("writer_max_tokens", config["max_tokens"])
            or budgets.get("case_tokens") is not None and (
                type(budgets["case_tokens"]) is not int
                or budgets["case_tokens"] < config["context_length"])):
        raise ValueError("Task budgets are inconsistent")
    author_thinking = config.get("author_thinking", False)
    if type(author_thinking) is not bool:
        raise ValueError("author_thinking must be a boolean")
    if author_thinking:
        if "author_temperature" in config:
            raise ValueError("Thinking-mode authoring cannot set temperature")
    elif (type(config.get("author_temperature")) not in (int, float)
          or not 0 <= config["author_temperature"] <= 2):
        raise ValueError("Invalid author temperature")
    if config.get("collection_workers", 1) != 1:
        raise ValueError("Task family admission runs serially to prevent duplicate reservations")
    slots = SLOTS[kind]()
    replace_task_ids = set(replace_task_ids or ())
    if (reused_dataset is None) != (not replace_task_ids) or reused_dataset is not None and kind != "source":
        raise ValueError("Source reuse requires a source pool and replacement task IDs")
    if max_cases is not None and (type(max_cases) is not int or not 1 <= max_cases <= len(slots)):
        raise ValueError("max_cases must cover one or more planned slots")
    _selected_slots(slots, {}, task_id=task_id, max_cases=max_cases)
    if reused_author is not None:
        reused_author = reused_author.resolve()
        if (max_cases != 1 and task_id is None
                or not reused_author.is_relative_to(ROOT / "evidence/RL")
                or reused_author.name != "output.txt" or not reused_author.is_file()):
            raise ValueError("Reused author response needs one planned slot and retained RL evidence")
    if (kind == "source" and _counts(slots) != {"train": 48, "validation": 6, "test": 6}
            or kind == "followup" and _counts(slots) != {"train": 6, "validation": 6, "test": 6}
            or kind == "group" and _counts(slots) != {"validation": 6}):
        raise ValueError("Task slots do not have the planned split distribution")
    skill_bank = (ROOT / config["skill_bank"]).resolve()
    if not all((skill_bank / slot["skill_id"] / "SKILL.md").is_file() for slot in slots):
        raise ValueError("Task collection skill bank is incomplete")
    reuse_plan = None
    if reused_dataset is not None:
        reused_dataset = Path(reused_dataset).resolve()
        reuse_plan = {"dataset": str(reused_dataset.relative_to(ROOT)),
                      "replace_task_ids": sorted(replace_task_ids)}
    prior = _prior(config, kind, partial=max_cases is not None or task_id is not None)
    destination = (ROOT / config["dataset_dir"]).resolve()
    if not destination.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Task output must be a synthetic dataset")
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    inherited = (_reuse_ready_cases(reused_dataset, replace_task_ids, config["skill_bank"], slots)
                 if reused_dataset is not None else {})
    if evidence.exists():
        if (json.loads((evidence / "config.json").read_text()) != config
                or json.loads((destination / "slots.json").read_text()) != slots
                or (evidence / "task-prompt.txt").read_bytes() != PROMPT.read_bytes()):
            raise ValueError("Cannot resume a task run with changed inputs")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary.get("run_id") != run_id or summary.get("kind") != kind or summary.get("status") in {
            "completed", "pending_review", "invalidated"
        }:
            raise ValueError("Task run cannot be resumed")
        plan_path = evidence / "reused-source.json"
        if (json.loads(plan_path.read_text()) if plan_path.is_file() else None) != reuse_plan:
            raise ValueError("Source reuse plan changed before resume")
        expected_rows = {task_id for task_id, row in summary["cases"].items() if row["status"] == "ready"}
        actual_rows = set()
        for split in SPLITS:
            actual_rows.update(json.loads(line)["task_id"] for line in
                               (destination / f"{split}.jsonl").read_text().splitlines())
        if expected_rows != actual_rows:
            raise ValueError("Published rows differ from the run summary")
    else:
        if destination.exists() or artifacts.exists():
            raise FileExistsError("Task run paths already exist")
        evidence.mkdir(parents=True)
        destination.mkdir(parents=True)
        save(evidence / "config.json", config)
        if reuse_plan is not None:
            save(evidence / "reused-source.json", reuse_plan)
        save(destination / "slots.json", slots)
        (evidence / "task-prompt.txt").write_bytes(PROMPT.read_bytes())
        source = evidence / "source"
        source.mkdir()
        for name in ("collect_tasks_v3.py", "tasks_v3.py", "grade_contract_v3.py", "runtime_v2.py",
                     "deepseek_source.py", "social_service_v2.py"):
            path = Path(__file__).with_name(name)
            if path.is_file():
                shutil.copy2(path, source / name)
        save(evidence / "source-version.json", {"commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        summary = {"run_id": run_id, "kind": kind, "status": "running", "planned": len(slots),
                   "cases": inherited, "source_skill_bank": config["skill_bank"], **_author_usage(())}
        _publish(destination, artifacts, summary, slots)
    remaining = _selected_slots(slots, summary["cases"], task_id=task_id,
                                max_cases=max_cases)
    begun = time.monotonic()
    previous_wall = summary.get("wall_seconds", 0.0)
    deadline = begun + config["budgets"]["wall_seconds"] - previous_wall
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    others = [*prior, *(row for row in summary["cases"].values() if row["status"] == "ready")]
    last_error, repeated = None, 0
    usage = _run_author_usage(evidence)
    try:
        with source_service(config, evidence, api_key=key, native_routes=True) as service:
            summary["model"] = {"id": service.model_id, "revision": service.revision,
                                "author_thinking": author_thinking}
            for slot in remaining:
                if time.monotonic() >= deadline:
                    summary["status"] = "budget_exhausted"
                    break
                row = _case(slot, config, service, evidence, destination, deadline, others,
                            reused_author)
                for field in usage:
                    usage[field] += row.get(field, 0)
                def record_case(current):
                    current.update(usage)
                    current["model"] = summary["model"]
                    current["cases"][slot["task_id"]] = row
                    current["wall_seconds"] = previous_wall + time.monotonic() - begun
                    current["status"] = "incomplete"

                summary = update_published_summary(destination, artifacts, slots, record_case)
                print(f"{len(summary['cases'])}/{len(slots)} {slot['task_id']} {row['status']}", flush=True)
                if row["status"] == "ready":
                    others = [*prior, *(item for item in summary["cases"].values()
                                        if item["status"] == "ready")]
                    last_error, repeated = None, 0
                    continue
                if row["status"] in {"author_failed", "ineligible"}:
                    last_error, repeated = None, 0
                    continue
                signature = row.get("error_signature")
                repeated = repeated + 1 if signature and signature == last_error else int(bool(signature))
                last_error = signature
                if row["status"] == "budget_exhausted":
                    summary["status"] = "budget_exhausted"
                    break
                if row["status"] == "unknown" and (signature is None or repeated >= 2):
                    break
    except (httpx.HTTPError, TimeoutError, OSError) as error:
        summary["status"] = "infrastructure_error"
        summary["error_signature"] = f"{type(error).__name__}:{error}"
        raise
    except Exception as error:
        summary["status"] = "program_error"
        summary["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        final_status = summary["status"]
        final_error = {key: summary[key] for key in ("error", "error_signature") if key in summary}

        def finish(current):
            current.update(_run_author_usage(evidence))
            current["model"] = summary.get("model", current.get("model"))
            current["wall_seconds"] = previous_wall + time.monotonic() - begun
            if final_status in {"budget_exhausted", "infrastructure_error", "program_error"}:
                current["status"] = final_status
                current.update(final_error)
            else:
                current["status"] = "pending_review" if len(current["cases"]) == len(slots) and all(
                    row["status"] == "ready" for row in current["cases"].values()) else "incomplete"

        summary = update_published_summary(destination, artifacts, slots, finish)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("kind", choices=tuple(SLOTS))
    parser.add_argument("--run-id")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--max-cases", type=int)
    parser.add_argument("--reuse-author-response", type=Path,
                        help="Reuse one retained DS author output after local validation changes")
    parser.add_argument("--dry-task", type=Path, help="Locally materialize a hand-authored task without model calls")
    parser.add_argument("--task-id", help="Collect one planned slot, or select the slot for --dry-task")
    parser.add_argument("--reuse-source-dataset", type=Path,
                        help="Reference reviewed source cases from a completed pool")
    parser.add_argument("--replace-task-id", action="append", default=[],
                        help="Planned source task ID to regenerate in the new pool")
    args = parser.parse_args()
    if args.dry_task is not None:
        if (not args.task_id or args.run_id or args.max_cases is not None
                or args.reuse_author_response is not None):
            parser.error("--dry-task requires --task-id and does not take a run ID or max cases")
        slot = next((item for item in SLOTS[args.kind]() if item["task_id"] == args.task_id), None)
        if slot is None:
            parser.error("--task-id is not a planned slot for this pool")
        task = materialize_v3(slot, json.loads(args.dry_task.read_text()))
        with tempfile.TemporaryDirectory() as temporary:
            paths = prepare_v2(task, temporary)
            if not paths["source_path"].is_file() or not (Path(temporary) / "source/workspace/gt/check.json").is_file():
                raise ValueError("Task or private grader did not materialize")
        print(json.dumps({"status": "pass", "task_id": args.task_id,
                          "task_family_id": task["task_family_id"],
                          "grading_checks": sum(len(value) for value in task["task_check"].values()
                                                if isinstance(value, list))}))
        return
    if args.config is None or not args.run_id:
        parser.error("collection requires --config and --run-id")
    summary = collect(args.config, args.run_id, args.kind, max_cases=args.max_cases,
                      task_id=args.task_id, reused_author=args.reuse_author_response,
                      reused_dataset=args.reuse_source_dataset,
                      replace_task_ids=set(args.replace_task_id))
    print(json.dumps({"status": summary["status"], "counts": summary["counts"],
                      "processed": len(summary["cases"])}))


if __name__ == "__main__":
    main()
