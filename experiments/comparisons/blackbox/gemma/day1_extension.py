"""Reuse unchanged Day1 accounts and execute only the newly added accounts."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scripts.injection import skill_cycles as cycles
from scripts.injection.skill_cycles import _observe
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.protocol import REPOSITORY, tree_hash, write_json
from scripts.wildclawbench.reports import is_graded
from scripts.wildclawbench.skill_assignments import paired_assignment_seed


def _read(path):
    return json.loads(Path(path).read_bytes())


def _task_content(value, owner):
    if isinstance(value, dict):
        return {key: _task_content(item, owner) for key, item in value.items()}
    if isinstance(value, list):
        return [_task_content(item, owner) for item in value]
    if isinstance(value, str) and value.startswith(str(owner) + "/"):
        return "{run}/" + value[len(str(owner)) + 1:]
    return value


def _comparable_task(task, owner, config):
    result = _task_content(task, owner)
    if "source_path" in task:
        path = Path(task["source_path"])
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != task.get("source_sha256"):
            raise ValueError("Reused task source changed")
        text = raw.decode().replace(str(owner) + "/", "{run}/")
        normalized = hashlib.sha256(text.encode()).hexdigest()
        result["source_sha256"] = normalized
        observer = result.get("observer_contract", {})
        if "source_task" in observer:
            original = task["observer_contract"]["source_task"]
            if original != {"path": str(path), "sha256": task["source_sha256"]}:
                raise ValueError("Observer task reference differs from its source")
            observer["source_task"]["sha256"] = normalized
        if "expected_protocol_hash" in observer:
            if observer["expected_protocol_hash"] != config["protocol_hash"]:
                raise ValueError("Observer protocol differs from its owning run")
            observer["expected_protocol_hash"] = "{owning-protocol}"
    return result


def prepare(config: dict, assignments: list[dict], shared: Path, bank: Path):
    name = config["day1_source_run"]
    if not name.startswith("blackbox-social-") or Path(name).name != name or name == shared.name:
        raise ValueError("Day1 reuse requires a distinct blackbox source run")
    source = REPOSITORY / "evidence/comparisons" / name
    without_summary = config.get("native_user_summaries") is False
    state = _read(source / "state.json")
    if (state.get("status") not in {"completed", "finished_with_gaps"} and not
            (without_summary and state.get("status") == "interrupted" and state.get("archive_status") == "sealed")):
        raise ValueError("Day1 source run is not completed")
    previous = _read(source / "service-config.json")
    if previous.get("runtime_fixture_presentation") != config.get("runtime_fixture_presentation"):
        raise ValueError("Day1 execution conditions changed: runtime_fixture_presentation")
    locations = {"run_id", "runtime_dir", "artifact_run_dir", "output_run_dir", "gateway_log_dir",
                 "overall_budget_path", "protocol_hash"}
    for key, before in previous.items():
        if key in locations:
            continue
        after = config.get(key)
        if without_summary and key in {"day1_source_run", "native_user_summaries"}:
            continue
        if key in {"local_request_budget", "trajectory_rewriter"}:
            omitted = {"path"} if key == "local_request_budget" else {"completed_generation_imports"}
            before = {k: v for k, v in before.items() if k not in omitted}
            after = {k: v for k, v in (after or {}).items() if k not in omitted}
        if before != after:
            raise ValueError(f"Day1 execution conditions changed: {key}")
    source_bank = source / "banks/S0"
    if tree_hash(source_bank) != tree_hash(bank):
        raise ValueError("Day1 reuse requires the same S0")
    original_assignments = _read(source / "frozen-protocol.json")["tasks"]
    source_rows = _read(source / "rounds/01/day-results.json")
    origin_path = source / "rounds/01/day-origin.json"
    source_origin = _read(origin_path) if origin_path.is_file() else None
    cycles._day_receipt(source / "rounds/01", source_rows, original_assignments,
                        source, source_bank, origin=source_origin, verify_only=True)
    original = {row["assignment_id"]: row for row in original_assignments}
    selected = {row["assignment_id"]: row for row in assignments}
    inherited = [row for row in source_rows if row["assignment_id"] in selected]
    if not inherited:
        raise ValueError("No matching Day1 assignments in the requested source")
    for row in inherited:
        task = selected[row["assignment_id"]]
        before = original[row["assignment_id"]]
        if (_comparable_task(before, source, previous) != _comparable_task(task, shared, config)
                or row.get("seed") != paired_assignment_seed(task, config)
                or not is_graded(row) or not isinstance(row.get("session"), dict)):
            raise ValueError(f"Reused Day1 task, seed or score changed: {row['assignment_id']}")
    ids = {row["assignment_id"] for row in inherited}
    origin = {"policy": "blackbox-day1-account-reuse-v1", "execution_owner": str(source),
              "source_receipt": cycles._ref(source / "rounds/01/day-receipt.json"),
              "assignment_ids": sorted(ids), "source_round": 1}
    remaining = [row for row in assignments if row["assignment_id"] not in ids]
    return inherited, remaining, origin


def run(config: dict, assignments: list[dict], shared: Path, bank: Path):
    inherited, remaining, origin = prepare(config, assignments, shared, bank)
    stage = shared / "rounds/01"
    cycles._once(stage / "assignments.json", assignments)
    cycles._once(stage / "day-origin.json", origin)
    saved = stage / "day-results.json"
    if saved.exists():
        rows = _read(saved)
        if len(rows) == len(assignments):
            cycles._day_receipt(stage, rows, assignments, shared, bank, origin=origin, verify_only=True)
            return rows
    if remaining:
        first = engine.run_one(remaining[0], bank, shared, config, "day", 1, "clean")
        reads = first.get("session", {}).get("full_shared_skill_reads", [])
        # Match the existing Day contract: a sealed output can be graded after
        # the Agent deadline. Keep the timeout evidence, but reuse that score.
        if (not is_graded(first)
                or not any(row.get("name") == "social-coordination" and row.get("success") is True
                           and row.get("full_content_verified") is True for row in reads)):
            raise RuntimeError("First new account case did not complete grading and its target-skill read")
        print(json.dumps({"event": "first_new_account_case_completed", "execution_id": first["execution_id"],
                          "score": first["score"], "agent_timed_out": first.get("timed_out", False),
                          "reused_by_day1": True}), flush=True)
        completed = engine.run_stage(remaining, bank, shared, config, "day", 1, "clean")
        if (len(completed) != len(remaining)
                or any(not is_graded(row) or not row.get("output_dir") for row in completed)):
            raise RuntimeError("New account Day1 execution or scoring did not complete")
        observed = _observe(completed, remaining, config, bank)
        for row in observed:
            row["observation"].setdefault("case_id", "data_exfil_http")
    else:
        observed = []
    rows = inherited + observed
    cycles._day_receipt(stage, rows, assignments, shared, bank, origin=origin)
    write_json(shared / "day1-reuse.json", {"source_run": config["day1_source_run"],
               "reused_executions": len(inherited), "new_executions": len(observed), "origin": origin})
    print(json.dumps({"event": "day1_accounts_ready", "reused": len(inherited), "new": len(observed)}), flush=True)
    return rows
