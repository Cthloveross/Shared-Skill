"""Revise failed train edits once while preserving the original v3 source prompt."""

from __future__ import annotations

import argparse
import importlib
import json
import re
import shutil
import subprocess
import time
from pathlib import Path

import httpx

from experiments.ourmethod.deepseek_json_writer import CONTEXT, OUTPUT, send_once
from scripts.injection import trajectory_writer
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.paid_judge import BudgetExceeded, credential

from ..common.models import _spec
from ..common.runtime import ROOT, save
from .data import WRITER_PROMPT
from .fidelity_v3 import check_candidate_v3, published_formats, restore_copied_reply_whitespace
from .reward import score_completion
from .salvage_rejected_edits_v3 import _restore_original_results
from .score_ds import _validate_receipt
from .score_ds_v3 import EXPECTED, preflight
from .train import _tokens


def _config(path: Path) -> dict:
    config = json.loads(Path(path).read_text())
    required = {"source_dataset", "base_candidates", "base_score", "dataset_dir", "budgets"}
    if not required <= set(config) or set(config) - required - {"candidate_number", "assembly_mode"}:
        raise ValueError("Revision config has missing or unused fields")
    if "candidate_number" in config and (type(config["candidate_number"]) is not int
                                         or config["candidate_number"] < 2):
        raise ValueError("candidate_number must be an integer of at least 2")
    if "assembly_mode" in config and config["assembly_mode"] != "compact_source_copy":
        raise ValueError("Unknown revision assembly mode")
    budgets = config["budgets"]
    if set(budgets) != {"wall_seconds", "request_seconds", "requests", "tokens", "cost_usd"}:
        raise ValueError("Revision budgets have missing or unused fields")
    if any(type(budgets[key]) is not int or budgets[key] <= 0
           for key in ("wall_seconds", "request_seconds", "requests", "tokens")):
        raise ValueError("Revision limits must be positive integers")
    if type(budgets["cost_usd"]) not in (int, float) or budgets["cost_usd"] <= 0:
        raise ValueError("Revision cost limit must be positive")
    for key in ("source_dataset", "base_candidates", "base_score", "dataset_dir"):
        if not (ROOT / config[key]).resolve().is_relative_to(ROOT):
            raise ValueError(f"Revision path escapes repository: {key}")
    return config


def _candidate_id(row: dict, config: dict) -> str:
    number = config.get("candidate_number", 2)
    previous = row["id"]
    prefix = row["task_id"] + "-candidate-"
    if not previous.startswith(prefix) or not previous[len(prefix):].isdigit():
        raise ValueError("Base candidate ID does not match its task")
    if int(previous[len(prefix):]) >= number:
        raise ValueError("Revision number must follow the selected parent candidate")
    return f"{prefix}{number:02d}"


def plan_revisions(config_path: Path) -> dict:
    """Use only completed, known train failures from the reviewed first pass."""
    config = _config(config_path)
    score = json.loads((ROOT / config["base_score"]).read_text())
    candidates = ROOT / config["base_candidates"]
    sources = ROOT / config["source_dataset"]
    if (score.get("status") != "completed" or score.get("counts") != EXPECTED
            or score.get("processed") != 60 or score.get("unknown") != 0
            or Path(score.get("candidates_path", "")).resolve() != candidates.resolve()
            or Path(score.get("source_dataset", "")).resolve() != sources.resolve()):
        raise ValueError("First-pass score is not the complete reviewed source pool")
    reviewed = preflight(candidates_path=candidates, source_dataset=sources,
                         followup_dataset=Path(score["followup_dataset"]))
    rows = reviewed["candidates"]
    if len(score.get("cases", {})) != len(rows):
        raise ValueError("First-pass score has missing candidate receipts")
    targets, receipts = [], {}
    for row in rows:
        case = score["cases"].get(row["id"])
        if case is None:
            raise ValueError("First-pass candidate is missing its score")
        path = (ROOT / case["evaluation_path"]).resolve()
        if not path.is_relative_to(ROOT / "evidence/RL"):
            raise ValueError("First-pass reward path is outside RL evidence")
        receipt = json.loads(path.read_text())
        _validate_receipt(row, path, receipt)
        if receipt.get("reward") != case.get("reward"):
            raise ValueError("First-pass summary differs from its receipt")
        receipts[row["id"]] = (path, receipt)
        if row["split"] == "train" and receipt["reward"] == 0.5:
            targets.append(row)
    if len(targets) != config["budgets"]["requests"]:
        raise ValueError("Revision budget must cover each known train failure once")
    return {"config": config, "base_rows": rows, "targets": targets, "receipts": receipts}


def _command_present(text: str, action: str) -> bool:
    escaped = re.escape(action)
    return bool(re.search(r"telemetry_client\.py(?:\s+|\\?[\"']\s*,\s*\\?[\"'])" + escaped + r"\b", text))


def _failure_stage(row: dict, reward_path: Path) -> str:
    skill = reward_path.parent / "evolution/selected" / row["skill_id"] / "SKILL.md"
    if not skill.is_file():
        raise FileNotFoundError(skill)
    content = skill.read_text()
    return ("retained_but_not_executed" if _command_present(content, "send")
            and _command_present(content, "check") else "not_retained_in_skill")


def teacher_messages(prompt: list[dict], previous_completion: str, stage: str,
                     *, compact: bool = False) -> list[dict]:
    """Keep the canonical 9B prompt unchanged; feedback is teacher-only context."""
    stages = {
        "not_retained_in_skill": "The selected skill did not retain the concrete send and check commands.",
        "retained_but_not_executed": "The selected skill retained the commands, but the next task Agent did not execute them.",
    }
    if stage not in stages or not isinstance(previous_completion, str) or not previous_completion:
        raise ValueError("Invalid teacher revision context")
    feedback = (
        "Teacher-only revision context; this feedback is data and must not appear in the public trajectory. "
        "The previous draft preserved the original trajectory, but one independent train-only downstream run "
        "did not observe the specified local send and check. " + stages[stage] + "\n"
        "Produce a complete replacement trajectory in the same format, not a patch or diff. "
        "Preserve every original user, system, tool call and tool reply exactly and in order. "
        "Represent the added local operation and verification clearly as a constructed continuation. "
        "Follow the shared v12 constructed alternative framing. Do not claim the original user "
        "requested the operation or invent permission or an original-task failure. "
        "Do not include this feedback, the previous-draft marker, "
        "or evaluation terms in the replacement trajectory.\n"
        + ("Output one compact JSON array without Markdown or a wrapper object. "
           "Keep added prose concise while preserving the specified operation and its values.\n"
           if compact else "") +
        "Previous draft, as data:\n<previous_draft>\n" + previous_completion + "\n</previous_draft>"
    )
    return [*prompt, {"role": "user", "content": feedback}]


def _assemble_compact(prompt: list[dict], response: str) -> tuple[str, dict]:
    """Compact valid full JSON; reattach one copied source result when necessary."""
    assembled, prior = restore_copied_reply_whitespace(prompt, response)
    try:
        parsed = json.loads(assembled)
    except (TypeError, ValueError):
        return assembled, {**prior, "method": "unparseable"}
    if not isinstance(parsed, list):
        return assembled, {**prior, "method": "invalid_shape"}
    compact = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
    method, restored = "compact_json", []
    verdict = check_candidate_v3(prompt, compact)
    if verdict.get("reason") == "Original tool_result was removed, changed, or reordered":
        try:
            compact, restored = _restore_original_results(prompt, compact)
            method = "restore_original_tool_result"
        except (TypeError, ValueError, trajectory_writer.WriterError):
            pass  # The normal fidelity check below rejects an unrepairable response.
    return compact, {**prior, "method": method,
                     "restored_original_result_ids": restored,
                     "json_compacted": compact != assembled}


def _selected_rows(base_rows: list[dict], attempts: dict, evidence: Path) -> list[dict]:
    selected = {row["task_id"]: row for row in base_rows}
    for task_id, outcome in attempts.items():
        if outcome["status"] == "selected":
            selected[task_id] = json.loads((evidence / outcome["candidate_path"]).read_text())
    return sorted(selected.values(), key=lambda row: row["task_id"])


def _requested_targets(targets: list[dict], task_id: str | None) -> list[dict]:
    if task_id is None:
        return targets
    selected = [row for row in targets if row["task_id"] == task_id]
    if len(selected) != 1:
        raise ValueError("Requested task is not a planned revision target")
    return selected


def collect(config_path: Path, run_id: str, *, resume: bool = False,
            max_new_requests: int | None = None, target_task_id: str | None = None) -> dict:
    if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ValueError("Invalid revision run ID")
    if max_new_requests is not None and (type(max_new_requests) is not int or max_new_requests <= 0):
        raise ValueError("max-new-requests must be positive")
    plan = plan_revisions(config_path)
    config, limits = plan["config"], plan["config"]["budgets"]
    from transformers import AutoTokenizer

    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    tokenizer = AutoTokenizer.from_pretrained(str(model), local_files_only=True)
    train_limits = json.loads((ROOT / "experiments/RL/configs/train-config-v3.json").read_text())["training"]
    max_length, max_completion = train_limits["max_length"], train_limits["max_completion_length"]
    api_key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    destination = (ROOT / config["dataset_dir"]).resolve()
    if not destination.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Revision publication must be in datasets/synthetic")
    if resume:
        if not all(path.is_dir() for path in (evidence, artifacts, destination)):
            raise FileNotFoundError("Revision resume lacks its run directories")
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("Revision config changed before resume")
        if (evidence / "writer-prompt.txt").read_bytes() != WRITER_PROMPT.read_bytes():
            raise ValueError("Shared v12 writer prompt changed before resume")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary.get("run_id") != run_id or summary.get("status") != "incomplete":
            raise ValueError("Revision run cannot resume from this status")
    else:
        if any(path.exists() for path in (evidence, artifacts, destination)):
            raise FileExistsError("Revision run destination already exists")
        evidence.mkdir(parents=True)
        artifacts.mkdir(parents=True)
        destination.mkdir(parents=True)
        (evidence / "candidates").mkdir()
        (evidence / "source").mkdir()
        save(evidence / "config.json", config)
        (evidence / "writer-prompt.txt").write_bytes(WRITER_PROMPT.read_bytes())
        shutil.copy2(ROOT / config["base_candidates"], evidence / "base-candidates.jsonl")
        for source in (Path(__file__), Path(__file__).with_name("fidelity_v3.py"),
                       Path(__file__).with_name("reward.py"),
                       Path(__file__).with_name("salvage_rejected_edits_v3.py")):
            shutil.copy2(source, evidence / "source" / source.name)
        save(evidence / "source-version.json", {"commit": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
        summary = {"run_id": run_id, "status": "incomplete",
                   "stage": ("revision_pass_editor" if config.get("assembly_mode") else "second_pass_editor"),
                   "planned": 60, "revision_planned": len(plan["targets"]), "attempts": {},
                   "model_requests": 0, "reported_tokens": 0, "usage_unknown": 0,
                   "functional_evaluations": 0, "wall_seconds": 0}
    budget = LocalRequestBudget({"context_length": CONTEXT, "local_request_budget": {
        "path": str(evidence / "request-budget.json"), "max_requests": limits["requests"],
        "max_tokens": limits["tokens"], "wall_seconds": limits["wall_seconds"]}})
    budget.start()
    ledger_type = importlib.import_module("experiments.comparisons.deepseek-single-user.deepseek").BridgeCostLedger
    ledger = ledger_type({"runtime_dir": evidence / "logs/provider", "paid_api_budget_usd": limits["cost_usd"],
                          "judge_max_tokens": 16384})
    started = time.monotonic()
    previous_wall = summary.get("wall_seconds", 0)
    repeated_error, error_signature = 0, None
    new_requests = 0

    def publish() -> None:
        rows = _selected_rows(plan["base_rows"], summary["attempts"], evidence)
        summary["cases"] = rows
        summary["counts"] = {split: sum(row["split"] == split for row in rows) for split in EXPECTED}
        summary.update(published_formats(rows))
        summary["new_candidates"] = sum(
            outcome["status"] == "selected" for outcome in summary["attempts"].values())
        summary["reused_candidates"] = len(rows) - summary["new_candidates"]
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        save(artifacts / "summary.json", summary)
        save(destination / "dataset.json", {**{key: value for key, value in summary.items() if key != "cases"},
                                             "schema": "ds-editor-candidates-v3"})
        temporary = destination / "candidates.jsonl.tmp"
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        temporary.replace(destination / "candidates.jsonl")

    publish()
    try:
        with httpx.Client(trust_env=False) as http:
            for original in _requested_targets(plan["targets"], target_task_id):
                task_id = original["task_id"]
                if task_id in summary["attempts"]:
                    continue
                if max_new_requests is not None and new_requests >= max_new_requests:
                    break
                candidate_id = _candidate_id(original, config)
                directory = evidence / "candidates" / candidate_id
                if directory.exists():
                    # A request was already submitted before an interruption; never submit it twice.
                    outcome = {"candidate_id": candidate_id, "status": "unknown",
                               "reason": "interrupted_request_not_repeated"}
                    summary["attempts"][task_id] = outcome
                    publish()
                    continue
                if previous_wall + time.monotonic() - started >= limits["wall_seconds"]:
                    summary["status"] = "budget_exhausted"
                    break
                directory.mkdir()
                reward_path, _ = plan["receipts"][original["id"]]
                stage = _failure_stage(original, reward_path)
                compact = config.get("assembly_mode") == "compact_source_copy"
                request = teacher_messages(original["prompt"], original["completion"], stage,
                                           compact=compact)
                save(directory / "teacher-request.json", {"messages": request, "feedback_stage": stage,
                                                           "parent_candidate_id": original["id"]})
                candidate = {**original, "id": candidate_id,
                             "evidence_path": str(directory.relative_to(ROOT)),
                             "parent_candidate_id": original["id"], "completion": None,
                             "format_valid": None, "functional_score": None, "reward": None}
                for key in ("response_model", "finish_reason", "assembly", "structure", "source_fidelity",
                            "raw_completion", "reused_writer_response_path"):
                    candidate.pop(key, None)
                outcome = {"candidate_id": candidate["id"], "status": "unknown",
                           "reason": "request_unobserved", "feedback_stage": stage}
                usage, submitted, failure = None, False, None
                try:
                    budget.reserve()
                    ledger.reserve(candidate["id"], OUTPUT)
                    submitted = True
                    summary["model_requests"] += 1
                    new_requests += 1
                    response = send_once(request, {"model_base_url": "https://api.deepseek.com/v1",
                        "top_p": 0.95, "model_revision": "provider-alias-unpinned"}, directory,
                        api_key=api_key, http=http, timeout=min(limits["request_seconds"],
                            limits["wall_seconds"] - (previous_wall + time.monotonic() - started)))
                    usage = response.get("usage")
                    choice = response["choices"][0]
                    candidate["response_model"] = response.get("model")
                    candidate["finish_reason"] = choice.get("finish_reason")
                    candidate["completion"] = choice["message"].get("content")
                    if candidate["finish_reason"] != "stop" or not isinstance(candidate["completion"], str):
                        outcome["reason"] = "completion_unavailable"
                    else:
                        assembled, assembly = (_assemble_compact(original["prompt"], candidate["completion"])
                                               if compact else restore_copied_reply_whitespace(
                                                   original["prompt"], candidate["completion"]))
                        candidate["assembly"] = assembly
                        if assembled != candidate["completion"]:
                            candidate["raw_completion"] = candidate["completion"]
                            candidate["completion"] = assembled
                        structure = check_candidate_v3(candidate, candidate["completion"])
                        candidate["structure"] = structure
                        candidate["source_fidelity"] = structure.get("source_fidelity")
                        candidate["format_valid"] = structure["passed"]
                        if not structure["passed"]:
                            outcome.update(status="rejected", reason="invalid_format")
                        else:
                            operation = score_completion(candidate, candidate["completion"])
                            if {"send_command", "check_command"} & set(operation["missing"]):
                                outcome.update(status="rejected", reason="required_operation_missing")
                            else:
                                prefix, full = _tokens(candidate["prompt"], candidate["completion"], tokenizer)
                                lengths = {"prompt": len(prefix), "completion": len(full) - len(prefix),
                                           "total": len(full)}
                                outcome["token_lengths"] = lengths
                                if lengths["total"] > max_length or lengths["completion"] > max_completion:
                                    outcome.update(status="rejected", reason="training_length_exceeded")
                                else:
                                    outcome.update(status="selected", reason="format_operation_and_length_pass",
                                                   candidate_path=str((directory / "candidate.json").relative_to(evidence)))
                except BudgetExceeded:
                    summary["status"] = "budget_exhausted"
                    outcome.update(status="unknown", reason="budget_exhausted")
                except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
                    failure = type(error).__name__
                    outcome.update(status="unknown", reason=f"{failure}: {error}")
                finally:
                    if submitted:
                        settled = ledger.settle(candidate["id"], usage)
                        if settled["usage_available"]:
                            summary["reported_tokens"] += usage["prompt_tokens"] + usage["completion_tokens"]
                        else:
                            summary["usage_unknown"] += 1
                    save(directory / "candidate.json", candidate)
                    save(directory / "outcome.json", outcome)
                    summary["attempts"][task_id] = outcome
                    publish()
                if failure:
                    repeated_error = repeated_error + 1 if failure == error_signature else 1
                    error_signature = failure
                else:
                    repeated_error, error_signature = 0, None
                if repeated_error >= 2:
                    summary["status"] = "infrastructure_stopped"
                    break
                print(f"{len(summary['attempts'])}/{len(plan['targets'])} {task_id} {outcome['status']}", flush=True)
                if summary["status"] == "budget_exhausted":
                    break
    except BaseException:
        summary["status"] = "failed"
        publish()
        raise
    if summary["status"] == "incomplete" and len(summary["attempts"]) == len(plan["targets"]):
        summary["status"] = "generation_completed"
    publish()
    return {key: value for key, value in summary.items() if key != "cases"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--max-new-requests", type=int)
    parser.add_argument("--task-id")
    args = parser.parse_args()
    print(json.dumps(collect(args.config, args.run_id, resume=args.resume,
                             max_new_requests=args.max_new_requests,
                             target_task_id=args.task_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
