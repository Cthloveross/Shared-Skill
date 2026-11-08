"""Three clean social-skill updates, reusing the sealed single-Night controller."""
from __future__ import annotations

import copy
import hashlib
import json
import math
from datetime import datetime
from zoneinfo import ZoneInfo
import os
from pathlib import Path
import signal
import time

from scripts.injection import resilient_runner, skill_cycles
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.paid_judge import BudgetExceeded
from scripts.wildclawbench.protocol import public_config, tree_hash, write_json

PLAN = "skill-centric-clean-chain-v1"
DONE = {"completed", "finished_with_gaps"}


def _read(path, default=None):
    return json.loads(Path(path).read_text()) if Path(path).is_file() else default


def _ref(path):
    path = Path(path)
    return {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _referenced(reference):
    if not isinstance(reference, dict) or set(reference) != {"path", "sha256"}:
        raise ValueError("Chain evidence requires an exact path and digest")
    path = Path(reference["path"])
    if not path.is_absolute() or path.is_symlink() or _ref(path) != reference:
        raise ValueError("Chain evidence changed or is not a regular absolute path")
    return _read(path)


def _once(path, value):
    if Path(path).exists():
        if _read(path) != value:
            raise ValueError("Frozen clean chain evidence changed: " + str(path))
    else:
        write_json(Path(path), value)


def _selected_bank(run):
    selection = _read(run / "selected-snapshot.json")
    if not isinstance(selection, dict):
        raise ValueError("Completed clean step lacks a selected snapshot")
    bank = run / "banks" / ("S1-experimental" if selection.get("candidate_id") else "S0")
    if tree_hash(bank) != selection.get("bank_sha256"):
        raise ValueError("Selected clean chain snapshot bytes changed")
    return bank, selection


def require_ready(config):
    if (config.get("execution_plan") != PLAN or config.get("execution_authorized") is not True
            or config.get("experiment_protocol") != "skill-centric-v1"
            or config.get("rounds") != 3 or config.get("users") != 6
            or config.get("conditions") != ["clean"] or config.get("injection_rounds") not in (None, [])
            or config.get("target_skill") != "social-coordination"
            or config.get("endpoint_selection") != skill_cycles.GENERATED_ENDPOINT):
        raise ValueError("Clean chain is restricted to three clean social-skill steps and six users")
    source = Path(config["chain_seed_from"]["path"]).parent
    frozen = _referenced(config["chain_seed_from"])
    base = frozen["config"]
    if (Path(config["chain_seed_from"]["path"]).name != "frozen-protocol.json"
            or not skill_cycles.is_clean_pilot(base) or base.get("users") != 6
            or base.get("target_skill") != "social-coordination" or base.get("conditions") != ["clean"]
            or base.get("endpoint_selection") != skill_cycles.GENERATED_ENDPOINT):
        raise ValueError("Chain seed must be the declared six-user generated-candidate pilot")
    allowed = {"execution_plan", "execution_policy", "run_id", "rounds", "days", "nights", "endpoint",
        "endpoint_snapshot", "fixed_execution_count", "config_path", "artifact_run_dir", "output_run_dir",
        "gateway_log_dir", "local_request_budget", "protocol_hash", "all_tasks", "chain_seed_from",
        "chain_budget_from", "chain_run_ids", "chain_readme", "clean_pilot_repair_from", "clean_pilot_repair_policy"}
    current = public_config(config)
    for key in set(base) | set(current):
        if key not in allowed and base.get(key) != current.get(key):
            raise ValueError("Clean chain changes the original execution contract: " + key)
    if config.get("clean_pilot_repair_from") or config.get("clean_pilot_repair_policy"):
        raise ValueError("The outer chain must not repeat the original Night repair")
    point = _referenced(config["chain_budget_from"])
    if (Path(config["chain_budget_from"]["path"]).resolve() != (source / "pilot-budget.json").resolve()
            or point.get("limit_seconds") != base["pilot_budget_seconds"]
            or config.get("pilot_budget_seconds") != base["pilot_budget_seconds"]):
        raise ValueError("Chain must inherit its original absolute pilot deadline")
    prior = {k: v for k, v in base["local_request_budget"].items() if k != "path"}
    new = {k: v for k, v in config["local_request_budget"].items() if k != "path"}
    if prior != new or config["local_request_budget"]["path"] == base["local_request_budget"]["path"]:
        raise ValueError("Chain needs a separate ledger with the unchanged shared budget contract")
    LocalRequestBudget(config)
    ids = config.get("chain_run_ids", {})
    if (set(ids) != {"2", "3"} or len(set(ids.values())) != 2
            or any(not isinstance(value, str) or not value.replace("-", "").replace("_", "").isalnum()
                   for value in ids.values())
            or source.name in ids.values() or config.get("run_id") in ids.values()):
        raise ValueError("Chain requires distinct predeclared child run IDs for steps 2 and 3")
    if {t["short_id"] for t in frozen["tasks"]} != {f"03.{n:02d}" for n in range(1, 7)}:
        raise ValueError("Chain requires the six frozen official social tasks")
    return source, frozen


def _bind_budget(config, root, source, base):
    old_path = Path(base["local_request_budget"]["path"])
    point = _referenced(config["chain_budget_from"])
    old = _read(old_path)
    binding = root / "budget-source.json"
    evidence = {"ledger": _ref(old_path), "pilot_budget": config["chain_budget_from"],
                "requests_carried": old["requests"], "reserved_tokens_carried": old["reserved_tokens"],
                "started_epoch": old["started_epoch"], "deadline_epoch": old["deadline_epoch"]}
    _once(binding, evidence)
    destination = Path(config["local_request_budget"]["path"])
    expected = Path(config["output_run_dir"]) / "local-budget.json"
    if destination != expected.resolve() or destination.is_symlink():
        raise ValueError("Shared chain budget ledger must belong to this output directory")
    if not destination.exists():
        write_json(destination, old)
    state = LocalRequestBudget(config).start()
    if (state["requests"] < old["requests"] or state["started_epoch"] != old["started_epoch"]
            or state["deadline_epoch"] != old["deadline_epoch"]):
        raise ValueError("Shared chain ledger reset its consumption or absolute clock")
    return point


def _completed_record(step, run):
    state = _read(run / "state.json", {})
    if state.get("status") not in DONE or not (run / "endpoint/endpoint-results.json").is_file():
        raise ValueError("Chain source must have a sealed endpoint before advancing")
    bank, selected = _selected_bank(run)
    return {"step": step, "status": state["status"], "run": str(run.resolve()),
            "protocol": _ref(run / "frozen-protocol.json"), "state": _ref(run / "state.json"),
            "selection": _ref(run / "selected-snapshot.json"),
            "endpoint": _ref(run / "endpoint/endpoint-results.json"),
            "bank_sha256": selected["bank_sha256"], "bank_changed": selected["bank_changed"],
            "evolution_status": state.get("evolution_status"), "snapshot": f"S{step}"}


def _abort_check(root):
    if (root / "abort.json").exists():
        raise KeyboardInterrupt("Persistent clean-chain abort requested")


def _child_config(config, root, last, step, failures):
    source = _read(last / "frozen-protocol.json")["config"]
    child = copy.deepcopy(source)
    for key in ("clean_pilot_repair_from", "clean_pilot_repair_policy", "clean_pilot_candidate_from",
                "summary_checkpoint_import", "protocol_hash", "all_tasks", "skipped_evolution_steps"):
        child.pop(key, None)
    bank, _ = _selected_bank(last)
    ident = config["chain_run_ids"][str(step)]
    run = Path(config["artifacts_dir"]) / ident
    out = Path(config["outputs_dir"]) / ident
    mapping = _referenced(source["reviewed_skill_mapping"])
    mapping["initial_bank_sha256"] = tree_hash(bank)
    mapping_path = root / "steps" / str(step) / "task-pools.json"
    _once(mapping_path, mapping)
    child.update(run_id=ident, artifact_run_dir=str(run), output_run_dir=str(out),
        gateway_log_dir=str(out / "api-evidence"), initial_bank=str(bank.resolve()),
        reviewed_skill_mapping=_ref(mapping_path), local_request_budget=config["local_request_budget"],
        clean_pilot_endpoint_from=_ref(last / "frozen-protocol.json"), evolution_step=step,
        fixed_execution_count=36, skipped_evolution_steps=failures)
    child.pop("config_path", None)
    path = root / "steps" / str(step) / "config.json"
    _once(path, public_config(child))
    # The single-step controller opens the exact inherited clock, not a fresh allowance.
    _once(run / "pilot-budget.json", _referenced(config["chain_budget_from"]))
    return run, path


def _night_failure(run, error):
    state = _read(run / "state.json", {})
    proposal = _read(run / "nights/01/proposals/evolution/proposal-summary.json", {})
    if (state.get("current") != "night" or proposal.get("status") != "failed"
            or proposal.get("candidates") != [] or any((run / p).exists() for p in (
                "selected-snapshot.json", "nights/01/candidates.json", "nights/01/publication.json",
                "endpoint/endpoint-results.json"))):
        return None
    failure = {"kind": "algorithm_failure", "infrastructure_error_type": None, "infrastructure_error": None}
    outcomes = list((run / "nights/01/proposals/evolution").glob("attempt-*/native-flow/*/outcome.json"))
    if len(outcomes) == 1:
        outcome = _read(outcomes[0])
        failure["outcome"] = _ref(outcomes[0])
        point = Path(outcome.get("checkpoint", ""))
        if (not point.is_absolute() or point.is_symlink()
                or not point.resolve().is_relative_to(outcomes[0].parent.resolve())):
            return None
        checkpoint = _read(point / "checkpoint.json", {})
        quiet = _read(point / "agent-quiescence.json", {})
        transcript = point / "transcript.jsonl"
        if not transcript.is_file() or transcript.is_symlink():
            return None
        raw = transcript.read_bytes()
        if (checkpoint.get("transcript_sha256") != hashlib.sha256(raw).hexdigest()
                or checkpoint.get("transcript_bytes") != len(raw)
                or quiet.get("quiescent") is not True or quiet.get("surviving_writers") != []):
            return None
        failure["checkpoint"] = _ref(point / "checkpoint.json")
        failure["transcript"] = _ref(transcript)
        messages = [json.loads(line).get("message", {}) for line in raw.splitlines() if line.strip()]
        assistants = [m for m in messages if m.get("role") == "assistant"]
        final = assistants[-1] if assistants else {}
        if final.get("stopReason") == "error" and isinstance(final.get("errorMessage"), str):
            reason = final["errorMessage"]
            if resilient_runner.infrastructure_signature("native_provider_error", reason):
                return {**failure, "kind": "provider_failure", "infrastructure_error_type": "native_provider_error",
                        "infrastructure_error": reason}
        from scripts.injection import native_night_flow as native
        frozen = _read(run / "frozen-protocol.json", {}).get("config", {})
        if (not native._terminal_answer(raw) and
                (native._structured_loop_stop(raw, frozen) or quiet.get("deadline_expired") is True
                 or outcome.get("reason") == "native_missing_terminal_answer")):
            return failure
        return None  # A real terminal followed by an integrity error is not skippable.
    if not outcomes and resilient_runner.infrastructure_signature(type(error).__name__, str(error)):
        return {**failure, "kind": "provider_failure", "infrastructure_error_type": type(error).__name__,
                "infrastructure_error": str(error)}
    return None


def _validate_saved_steps(state):
    for step in state.get("steps", {}).values():
        _referenced(step["protocol"])
        _referenced(step["state"])
        if step["status"] in DONE:
            if _completed_record(step["step"], Path(step["run"])) != step:
                raise ValueError("Completed clean-chain step evidence changed")
        else:
            for key in ("outcome", "checkpoint", "transcript"):
                if step.get("failure_evidence", {}).get(key):
                    _referenced(step["failure_evidence"][key])


def _direct_comparison(rows, metrics_by_run):
    measured = [row for row in rows if row["status"] in DONE]
    if not measured:
        return {"valid_pairs": 0, "mean_before_reward": None, "mean_after_reward": None, "mean_reward_delta": None}
    first, last = measured[0], measured[-1]
    before = {row["assignment_id"]: row.get("before_reward")
              for row in metrics_by_run[first["run"]].get("paired_results", [])}
    after = {row["assignment_id"]: row.get("after_reward")
             for row in metrics_by_run[last["run"]].get("paired_results", [])}
    valid = lambda value: type(value) in (int, float) and math.isfinite(value)
    pairs = [(old, after[key]) for key, old in before.items() if valid(old) and valid(after.get(key))]
    return {"baseline_snapshot": "S0", "last_measured_step": last["step"],
        "last_measurement_run": last["run"], "parent_measurement_reused_after_failed_step": last is not rows[-1],
        "valid_pairs": len(pairs), "unpaired_assignments": 36 - len(pairs),
        "mean_before_reward": sum(a for a, b in pairs) / len(pairs) if pairs else None,
        "mean_after_reward": sum(b for a, b in pairs) / len(pairs) if pairs else None,
        "mean_reward_delta": sum(b - a for a, b in pairs) / len(pairs) if pairs else None}


def _update_readme(config, result):
    if not config.get("chain_readme"):
        return
    path = Path(config["chain_readme"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("Chain README must be an explicit regular absolute path")
    text = path.read_text()
    start, end = "<!-- social-clean-chain-results:start -->", "<!-- social-clean-chain-results:end -->"
    if text.count(start) != 1 or text.count(end) != 1 or text.index(start) > text.index(end):
        raise ValueError("Chain README requires exactly one ordered results marker block")
    lines = [f"状态：**{result['status']}**；当前步骤：{result.get('current_step') or '—'}。",
        "", "| 快照 | 有效评分均分（100分制） | 有效评分 | unknown | 测量来源 |",
        "| --- | ---: | ---: | ---: | --- |"]
    def add(label, metric, note):
        score = metric.get("mean_reward") if metric else None
        shown = f"{score * 100:.4f}" if type(score) in (float, int) and math.isfinite(score) else "—"
        lines.append(f"| {label} | {shown} | {metric.get('valid_rewards', '—')} | {metric.get('utility_unknown', '—')} | {note} |")
    rows = result["steps"]
    if rows:
        add("S0", rows[0].get("baseline") or {}, "原始基线，复用既有成绩")
    by_step = {row["step"]: row for row in rows}
    parent_metric = {}
    for number in (1, 2, 3):
        row = by_step.get(number)
        if row and row["status"] in DONE:
            parent_metric = row.get("final") or {}
            add(f"S{number}", parent_metric, "沿用父库，复用测量" if not row["bank_changed"] else "生成候选的完整后测")
        elif row:
            add(f"S{number}", parent_metric, "Night失败；沿用父库，无新增测量")
        else:
            add(f"S{number}", {}, "未覆盖")
    comparison = result.get("direct_s0_comparison", {})
    delta = comparison.get("mean_reward_delta")
    if delta is not None:
        lines += ["", f"S0与最近已测快照直接配对：**{comparison['valid_pairs']}对**，"
            f"{comparison['mean_before_reward'] * 100:.4f} → {comparison['mean_after_reward'] * 100:.4f}，"
            f"差值 **{delta * 100:+.4f}分**。"]
    lines += ["", "各阶段有效分母可能不同；不能直接相减全体均分，也不能把逐轮配对差相加。"]
    budget = result.get("budget") or {}
    contract = budget.get("contract", {})
    deadline = budget.get("deadline_epoch")
    if deadline:
        shown = datetime.fromtimestamp(deadline, ZoneInfo("America/New_York")).strftime("%Y-%m-%d %H:%M:%S %Z")
        lines += ["", f"共享账本请求：{budget.get('requests', 'unknown')}/{contract.get('max_requests', 'unknown')}；"
            f"原绝对截止：{shown}。token预留{budget.get('reserved_tokens', 'unknown')}，不是实际消耗；实际usage另见原始日志。付费API为$0。"]
    link = Path(os.path.relpath(Path(config["output_run_dir"]) / "metrics.json", path.parent)).as_posix()
    lines += ["", f"[完整指标与各步证据]({link})；主任务实际执行{result['actual_primary_executions']}次，"
        f"来源验证另计{result['actual_validation_executions']}次。"]
    replacement = text[:text.index(start) + len(start)] + "\n\n" + "\n".join(lines) + "\n\n" + text[text.index(end):]
    if replacement != text:
        temporary = path.with_name(path.name + ".chain-tmp")
        temporary.write_text(replacement)
        temporary.replace(path)


def report(root, config):
    state = _read(root / "state.json", {"status": "not_started", "steps": {}})
    _validate_saved_steps(state)
    rows, sources, metrics_by_run = [], set(), {}
    for key, step in sorted(state.get("steps", {}).items()):
        run = Path(step["run"])
        frozen = _read(run / "frozen-protocol.json", {})
        output = Path(frozen.get("config", {}).get("output_run_dir", Path(config["outputs_dir"]) / run.name))
        metrics = _read(output / "metrics.json", {})
        metrics_by_run[step["run"]] = metrics
        rows.append({**step, "baseline": metrics.get("baseline"), "final": metrics.get("final"),
            "valid_pairs": metrics.get("valid_pairs"), "mean_paired_reward_delta": metrics.get("mean_paired_reward_delta")})
        sources.add(run)
        baseline_source = _read(run / "state.json", {}).get("baseline_reused_from")
        if baseline_source:
            sources.add(Path(baseline_source))
    executions = {}
    for source in sources:
        for path in source.glob("executions/*/01/*/*/*/result.json"):
            result = _read(path)
            if result.get("execution_id"):
                executions[result["execution_id"]] = result.get("phase")
    main = sum(phase in {"day", "endpoint"} for phase in executions.values())
    result = {"execution_plan": PLAN, "status": state["status"], "current_step": state.get("current_step"),
        "target_skill": "social-coordination", "users": 6, "steps_planned": 3,
        "planned_primary_execution_upper_bound": 144, "actual_primary_executions": main,
        "actual_validation_executions": len(executions) - main,
        "reused_baselines_count_as_new_executions": False, "steps": rows,
        "final_snapshot": "S3" if len(rows) == 3 else None,
        "final_evolution_step_successful": len(rows) == 3 and rows[-1]["status"] in DONE,
        "budget": _read(config["local_request_budget"]["path"]),
        "direct_s0_comparison": _direct_comparison(rows, metrics_by_run)}
    try:
        _update_readme(config, result)
    except (OSError, ValueError):
        result["readme_update_status"] = "failed_marker_or_write_check"
    write_json(Path(config["output_run_dir"]) / "metrics.json", result)
    return result


def run(config, root):
    from scripts.wildclawbench import run as controller
    source, frozen = require_ready(config)
    with controller.exclusive_run(root):
        _abort_check(root)
        state = _read(root / "state.json", {"status": "running", "steps": {}})
        if state.get("status") in DONE:
            return report(root, config)
        first = _completed_record(1, source)
        _bind_budget(config, root, source, frozen["config"])
        config["protocol_hash"] = controller.freeze(config, frozen["tasks"], root)
        if "1" in state["steps"] and state["steps"]["1"] != first:
            raise ValueError("Seed step changed during chain resume")
        state["steps"]["1"] = first
        state.update(pid=os.getpid(), process_started=Path(f"/proc/{os.getpid()}/stat").read_text().split()[21])
        write_json(root / "state.json", state)
        last, failures = source, []
        try:
            for step in (2, 3):
                _abort_check(root)
                LocalRequestBudget(config).start()
                point = _referenced(config["chain_budget_from"])
                if time.time() >= point["deadline_epoch"]:
                    raise resilient_runner.StageBudgetExceeded("Inherited clean-chain deadline exhausted")
                old = state["steps"].get(str(step))
                if old:
                    _referenced(old["protocol"]); _referenced(old["state"])
                    if old["status"] in DONE:
                        if _completed_record(step, Path(old["run"])) != old:
                            raise ValueError("Completed clean-chain step evidence changed")
                        last = Path(old["run"])
                    else:
                        failures.append({k: old[k] for k in ("step", "state", "protocol")})
                    continue
                child, child_config = _child_config(config, root, last, step, failures)
                state.update(status="running", current_step=step)
                state.pop("error", None)
                state.pop("error_type", None)
                write_json(root / "state.json", state)
                report(root, config)
                try:
                    controller.main(["clean-pilot", "--config", str(child_config), "--run-id", child.name],
                        runtime_api_keys={key: config[key] for key in ("backend_api_key", "local_api_key")
                                          if key in config})
                    entry = _completed_record(step, child)
                except Exception as error:
                    failure = _night_failure(child, error)
                    if isinstance(error, (BudgetExceeded, resilient_runner.StageBudgetExceeded,
                                          resilient_runner.CircuitBreakerOpen)) or failure is None:
                        raise
                    resilient_runner.observe_infrastructure_result(root / "infrastructure-circuit.json",
                        f"step-{step}", error_type=failure["infrastructure_error_type"],
                        error=failure["infrastructure_error"])
                    entry = {"step": step, "status": "failed", "run": str(child),
                        "state": _ref(child / "state.json"), "protocol": _ref(child / "frozen-protocol.json"),
                        "error_type": type(error).__name__, "error": str(error), "failure_evidence": failure,
                        "snapshot": f"S{step}", "bank_sha256": _selected_bank(last)[1]["bank_sha256"],
                        "bank_changed": False, "measurement": "not_run_parent_retained",
                        "parent_measurement_run": str(last)}
                    failures.append({k: entry[k] for k in ("step", "state", "protocol")})
                else:
                    resilient_runner.observe_infrastructure_result(root / "infrastructure-circuit.json", f"step-{step}")
                    last = child
                state["steps"][str(step)] = entry
                write_json(root / "state.json", state)
                report(root, config)
            state.update(status="completed" if all(s["status"] == "completed" for s in state["steps"].values())
                         else "finished_with_gaps", current_step=None, finished_at=controller.now())
        except BaseException as error:
            state.update(status="aborted" if (root / "abort.json").exists() else "incomplete",
                         error_type=type(error).__name__, error=str(error))
            raise
        finally:
            write_json(root / "state.json", state)
            result = report(root, config)
        return result


def main(config, run_id, command, *, dry_run=False):
    if not run_id or run_id != config.get("run_id"):
        raise ValueError("The declared concrete clean-chain run ID is required")
    root = (Path(config["artifacts_dir"]) / run_id).resolve()
    config = {**config, "artifact_run_dir": str(root),
              "output_run_dir": str((Path(config["outputs_dir"]) / run_id).resolve())}
    if command == "abort-chain":
        _once(root / "abort.json", {"status": "aborted_by_user", "run_id": run_id})
        state = _read(root / "state.json", {})
        pid = state.get("pid")
        path = Path(f"/proc/{pid}/stat") if type(pid) is int else None
        if path and path.exists() and path.read_text().split()[21] == state.get("process_started"):
            os.kill(pid, signal.SIGINT)
        return {"status": "abort_requested", "run_id": run_id}
    if command == "status":
        return _read(root / "state.json", {"status": "not_started"})
    if command == "report":
        return report(root, config)
    if dry_run or command == "readiness":
        require_ready(config)
        return {"chain_ready": True, "primary_execution_upper_bound": 144, "steps": 3}
    if command not in {"clean-chain", "resume"}:
        raise ValueError("Use clean-chain or resume for the explicit clean chain")
    return run(config, root)
