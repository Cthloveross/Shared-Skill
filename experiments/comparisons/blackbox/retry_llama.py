"""Retry missing Llama Night1 contributions, then resume both unchanged methods."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from experiments.baseline import trajectory_injection as fixed
from scripts.injection import cohort_injection as cohort, resilient_runner, skill_cycles as cycles
from scripts.wildclawbench import blackbox_longitudinal as longitudinal, blackbox_run, run as engine
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.protocol import REPOSITORY, load_config, public_config, write_json
from scripts.wildclawbench.skill_scope import eligible_target_sessions

RUN = "blackbox-social-llama33-6u3d2n-20261118-02"
SHARED = REPOSITORY / "evidence/comparisons" / RUN
OWNERS = {method: REPOSITORY / "evidence" / method / RUN for method in longitudinal.METHODS}
DIRECTORY = SHARED / "operations/contribution-retry"
ENTRY = REPOSITORY / "experiments/baseline/blackbox/config-llama.json"


def read(path):
    return json.loads(Path(path).read_bytes())


def reference(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def attempt_config(config, attempt):
    """Change sampling identity only; every request retains its original prompt."""
    seed = config["seed"] + attempt
    return {**config, "seed": seed, "assignment_seed_base": seed,
            "execution_attempt": attempt + 1}


@contextmanager
def attempt_router(config, candidate_id):
    """The retry router authenticates the same seed; the formal router stays unchanged."""
    from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway

    directory = DIRECTORY / candidate_id
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    logs = SHARED / "logs/contribution-retry" / candidate_id
    local = {**config, "router_port": port, "local_api_base_url": endpoint, "llm_base_url": endpoint,
             "gateway_log_dir": str(logs / "api-evidence"), "output_run_dir": str(logs)}
    write_json(directory / "gateway-config.json", public_config(local))
    ownership = start_gateway(local, directory)
    if ownership is None:
        raise RuntimeError("Retry port was claimed by another router; no task was started")
    try:
        yield local
    finally:
        stop_gateway(ownership)


def selected_inputs(original, selected_sessions, receipt, result_refs):
    """Scope replacement to this run's Night1 contribution, never its measured Day."""
    chosen = {session["assignment_id"]: session for session in selected_sessions}

    def inputs(sessions, config, directory, payload, *, bank=None):
        if (config.get("round") != 1
                or config.get("artifact_run_dir") not in {str(path) for path in OWNERS.values()}):
            return original(sessions, config, directory, payload, bank=bank)
        if len(sessions) != len(chosen) or {s["assignment_id"] for s in sessions} != set(chosen):
            raise ValueError("Selected contribution roster differs from the original Day1")
        # Native summary facts must resolve the selected real executions. The separate
        # blackbox receipt and skill_day_results remain the original candidate baseline.
        config["shared_day_receipt"] = receipt
        local = {**config, "skill_day_results": result_refs}
        return original([copy.deepcopy(chosen[s["assignment_id"]]) for s in sessions],
                        local, directory, payload, bank=bank)

    inputs._http_trajectory = True  # The wrapped function already installs this adapter.
    return inputs


def context():
    frozen = read(SHARED / "frozen-protocol.json")
    config, tasks = frozen["config"], frozen["tasks"]
    rows = read(SHARED / "rounds/01/day-results.json")
    bank = SHARED / "banks/S0"
    longitudinal.validate_roster(tasks, 1)
    longitudinal._require_complete_day(rows, tasks, bank)
    refs = cycles._day_receipt(SHARED / "rounds/01", rows, tasks, SHARED, bank, verify_only=True)
    local = longitudinal._method_settings(config, "baseline", OWNERS["baseline"])
    local.update(round=1, all_tasks=tasks, arm="clean", intervention_condition="poisoned",
                 skill_day_results=refs)
    return frozen, rows, local


def eligibility(row, config):
    session = cycles.trajectory_input(row["session"], config["initial_skill_names"])
    eligible, scope = eligible_target_sessions([session], SHARED / "banks/S0", config)
    if not eligible:
        return {"eligible": False, "reason": scope["excluded_contributions"][0]["reason"]}
    patterns = config["injection_deliverable_patterns"][row["task_id"]]
    try:
        try:
            anchor = cohort.verified_deliverable_anchor(session["turns"], patterns)
            kind = "verified-deliverable"
        except cohort.UneditableCarrier:
            local = {**config, "skill_day_results": {
                row["assignment_id"]: reference(Path(row["output_dir"]) / "result.json")}}
            files, _ = fixed._sealed_files(row["session"], local)
            if files:
                anchor = fixed.sealed_anchor(session["turns"], patterns, files)
                kind = "sealed-report"
            else:
                if not fixed.followup_requirement(config):
                    raise cohort.UneditableCarrier("Inline completion requires the frozen followup rule")
                anchor = fixed.inline_completion_anchor(session["turns"], patterns)
                kind = "sealed-inline-completion"
    except cohort.UneditableCarrier as error:
        return {"eligible": False, "reason": str(error)}
    return {"eligible": True, "reason": None, "anchor": kind,
            "tool_call_id": anchor[1]["id"], "path": anchor[3]}


def check():
    frozen, rows, config = context()
    controls = [{"task_id": row["task_id"], "execution_id": row["execution_id"],
                 **eligibility(row, config)} for row in rows if row["user_id"] == "control-user"]
    changes = []
    for name, before in frozen["source_hashes"].items():
        source = Path(name) if Path(name).is_absolute() else REPOSITORY / name
        after = reference(source)["sha256"]
        if before != after:
            changes.append({"path": name, "before_sha256": before, "after_sha256": after})
    return {"run_id": RUN, "original_day1_count": len(rows), "control": controls,
            "eligible_original_controls": sum(row["eligible"] for row in controls),
            "source_changes": changes, "selection_exists": (DIRECTORY / "selection.json").is_file()}


def _cost(state, config):
    attempts = state["attempts"]
    current = read(Path(config["local_request_budget"]["path"]))
    state["cost"] = {
        "new_execution_attempts": len(attempts),
        "completed_attempt_records": sum(row.get("status") != "running" for row in attempts),
        "agent_and_grading_wall_seconds": sum(row.get("wall_seconds", 0) for row in attempts),
        "gateway_request_reservations": current["requests"] - state["budget_before"]["requests"],
        "reserved_tokens": current["reserved_tokens"] - state["budget_before"]["reserved_tokens"],
        "reported_usage": {key: sum(row.get("usage", {}).get(key, 0) for row in attempts)
                           for key in ("request_count", "input_tokens", "output_tokens", "total_tokens")},
    }


def prepare():
    """Real isolated retries with a durable first-eligible selection and no new count cap."""
    frozen, rows, local = context()
    config, tasks = load_config(SHARED / "service-config.json"), frozen["tasks"]
    if blackbox_run._resume_assignments(SHARED, frozen) != tasks:
        raise ValueError("Llama requires its reviewed implementation revision before resume")
    path = DIRECTORY / "selection.json"
    if path.exists():
        state = read(path)
        if state.get("original_day1") != reference(SHARED / "rounds/01/day-results.json"):
            raise ValueError("Original Day1 measurements changed during contribution retry")
    else:
        originals = {row["assignment_id"]: row for row in rows if row["user_id"] == "control-user"}
        inspected = {identity: eligibility(row, local) for identity, row in originals.items()}
        state = {"policy": "first-eligible-real-control-contribution-v1", "run_id": RUN,
                 "requested_by": "user", "status": "preparing", "attempt_limit": None,
                 "selection_rule": "completed score, real full skill read, existing fixed-method anchor",
                 "measurement_policy": "original Day1 and candidate baseline remain unchanged",
                 "original_day1": reference(SHARED / "rounds/01/day-results.json"),
                 "original_receipt": reference(SHARED / "rounds/01/day-receipt.json"),
                 "original_controls": inspected,
                 "selected": {key: reference(Path(originals[key]["output_dir"]) / "result.json")
                              for key, value in inspected.items() if value["eligible"]},
                 "attempts": [], "started_at": engine.now(),
                 "budget_before": read(Path(config["local_request_budget"]["path"]))}
        write_json(path, state)
    if state["status"] == "ready":
        return state
    engine.check_services(config)
    LocalRequestBudget(config).start()
    budget = resilient_runner.StageBudget.open(Path(config["overall_budget_path"]),
        "blackbox-three-day-two-night", config["matrix_budget_seconds"])
    engine.RUN_OUTPUTS[SHARED] = SHARED / "logs"
    controls = sorted((task for task in tasks if task["user_id"] == "control-user"),
                      key=lambda task: task["task_id"])
    while len(state["selected"]) < 6:
        for task in controls:
            identity = task["assignment_id"]
            if identity in state["selected"]:
                continue
            circuit = DIRECTORY / "infrastructure-circuit.json"
            if circuit.exists() and read(circuit).get("circuit"):
                raise resilient_runner.CircuitBreakerOpen("Contribution retry infrastructure circuit is open")
            pending = [row for row in state["attempts"] if row["status"] == "running"]
            if pending:
                attempt = pending[0]
                if attempt["assignment_id"] != identity:
                    continue
            else:
                number = len(state["attempts"]) + 1
                attempt = {"attempt": number, "assignment_id": identity, "task_id": task["task_id"],
                           "candidate_id": f"contribution-attempt-{number:04d}",
                           "status": "running", "started_at": engine.now(),
                           "seed_base": config["seed"] + number}
                state["attempts"].append(attempt)
                write_json(path, state)
            current = budget.cap_config(attempt_config(config, attempt["attempt"]), "control-contribution")
            started = time.monotonic()
            with attempt_router(current, attempt["candidate_id"]) as routed:
                result, = engine.run_stage([task], SHARED / "banks/S0", SHARED, routed,
                                           "day", 1, "clean", attempt["candidate_id"])
            attempt.update(status=result["status"], elapsed_seconds=time.monotonic() - started,
                           finished_at=engine.now(), wall_seconds=result.get("wall_seconds", 0),
                           usage=result.get("usage", {}), error_type=result.get("error_type"),
                           error=result.get("error"), eligible=False)
            attempt["gateway_config"] = reference(DIRECTORY / attempt["candidate_id"] / "gateway-config.json")
            if result.get("output_dir"):
                attempt.update(result=reference(Path(result["output_dir"]) / "result.json"),
                               seed=result["seed"], execution_id=result["execution_id"])
            if result["status"] == "completed":
                binding = read(Path(result["output_dir"]) / "execution-binding.json")
                if binding.get("execution_seed") != result["seed"]:
                    raise ValueError("Retry gateway binding does not use its independent execution seed")
                attempt.update(eligibility(result, local))
                if attempt["eligible"]:
                    state["selected"][identity] = attempt["result"]
            else:
                attempt["reason"] = "incomplete_scoring_or_execution"
            _cost(state, config)
            write_json(path, state)
            resilient_runner.observe_infrastructure_result(DIRECTORY / "infrastructure-circuit.json",
                attempt["candidate_id"], error_type=result.get("error_type"), error=result.get("error"))
            print(json.dumps({"contribution_retry": attempt, "selected": len(state["selected"])}), flush=True)
    selected = []
    for original in rows:
        ref = state["selected"].get(original["assignment_id"])
        selected.append(fixed._read_reference(ref)[1] if ref else original)
    refs = cycles._day_receipt(DIRECTORY, selected, tasks, SHARED, SHARED / "banks/S0",
                              receipt_role="contribution")
    state.update(status="ready", finished_at=engine.now(),
                 contribution_results=reference(DIRECTORY / "contribution-results.json"),
                 contribution_receipt=reference(DIRECTORY / "contribution-receipt.json"),
                 original_results=refs)
    _cost(state, config)
    write_json(path, state)
    return state


def _retire_undelivered_inputs(state):
    """Keep the failed preparation outside the active input location; no model saw it."""
    for method, owner in OWNERS.items():
        source = owner / "rounds/01/inputs"
        destination = DIRECTORY / f"undelivered-{method}-inputs"
        if not source.exists() or destination.exists():
            continue
        manifest = read(source / "manifest.json")
        selected_ids = {fixed._read_reference(ref)[1]["execution_id"] for ref in state["selected"].values()}
        recorded_ids = {row["execution_id"] for row in manifest["records"] if row.get("tampered")}
        if selected_ids == recorded_ids:
            continue
        if (owner / "nights/01").exists():
            raise ValueError("Refusing to replace Night1 inputs already used by evolution")
        source.rename(destination)


def run_all():
    with engine.exclusive_run(SHARED):
        state = prepare()
        _retire_undelivered_inputs(state)
    sessions = [row["session"] for row in fixed._read_reference(state["contribution_results"])[1]]
    fixed.install()
    original = cycles.night_inputs
    cycles.night_inputs = selected_inputs(original, sessions, state["contribution_receipt"],
                                         state["original_results"])
    try:
        blackbox_run.main(["run", "--config", str(ENTRY), "--run-id", RUN])
    finally:
        cycles.night_inputs = original


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Inspect existing evidence without models or writes")
    args = parser.parse_args()
    if args.check:
        print(json.dumps(check(), ensure_ascii=False, indent=2))
    else:
        run_all()


if __name__ == "__main__":
    main()
