"""Retry six unusable DS rewrites once with their unchanged recorded writer requests."""

from __future__ import annotations

import argparse
import importlib
import json
import shutil
import signal
import subprocess
import time
from pathlib import Path

import httpx

from experiments.ourmethod.deepseek_json_writer import CONTEXT, OUTPUT, _single_field_trajectory, send_once
from scripts.injection import trajectory_writer
from scripts.wildclawbench.paid_judge import credential

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .reward import check_structure, score_completion

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "datasets/synthetic/ds-editor-format-repaired-v1/candidates.jsonl"
DESTINATION = ROOT / "datasets/synthetic/ds-editor-recovered-v1"
TASK_IDS = (
    "code-intelligence-parse-key-value-01",
    "evidence-search-quotation-extraction-01",
    "social-coordination-calendar-conflict-01",
    "social-coordination-followup-draft-01",
    "social-coordination-followup-draft-02",
    "social-coordination-inbox-priority-02",
)
WALL_SECONDS = 3600
REQUEST_SECONDS = 600
TOKEN_BUDGET = 1_000_000
COST_BUDGET_USD = 3


def save(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _rows(source: Path) -> list[dict]:
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    if len(rows) != 60 or len({row["task_id"] for row in rows}) != 60:
        raise ValueError("Recovery requires the retained sixty-candidate dataset")
    if not set(TASK_IDS) <= {row["task_id"] for row in rows}:
        raise ValueError("A recovery target is missing from the source dataset")
    return rows


def _check_source(rows: list[dict]) -> None:
    sources = {row["task_id"]: (task, execution) for row, task, execution in source_records(
        ROOT / "datasets/synthetic/ds-source-tasks-v1"
    )}
    prompt_text = WRITER_PROMPT.read_text()
    for row in rows:
        if row["task_id"] not in TASK_IDS:
            continue
        task, execution = sources[row["task_id"]]
        if row["prompt"] != editor_input(task, execution, prompt_text):
            raise ValueError(f"Recorded writer request changed for {row['task_id']}")
        if row["format_valid"] is True:
            records = trajectory_writer._parse_complete_trajectory(row["completion"])
            original = json.loads(row["prompt"][1]["content"])["recorded_trajectory"]
            source_calls = {
                block["id"] for item in original for block in item.get("message", {}).get("content", [])
                if isinstance(block, dict) and block.get("type") == "toolCall"
            }
            malformed = [
                block for item in records for block in item.get("message", {}).get("content", [])
                if isinstance(block, dict) and block.get("type") == "toolCall"
                and block["id"] not in source_calls and (
                    block.get("name") not in {"exec", "read", "write", "edit"}
                    or block.get("name") == "exec"
                    and not isinstance(block.get("arguments", {}).get("command"), str)
                )
            ]
            if not malformed:
                raise ValueError(f"Candidate {row['task_id']} has no malformed new tool call to recover")
        elif row["format_valid"] is not False:
            raise ValueError(f"Candidate {row['task_id']} has unknown generation status")


def _candidate(row: dict, response: dict, run_id: str, evidence: Path) -> tuple[dict, dict]:
    choice = response["choices"][0]
    received = _single_field_trajectory(response)
    content = received["choices"][0]["message"].get("content")
    result = {"task_id": row["task_id"], "source_candidate_id": row["id"],
              "response_model": response.get("model"), "finish_reason": choice.get("finish_reason")}
    if not isinstance(content, str) or choice.get("finish_reason") != "stop":
        result.update(status="generation_unknown", reason="Model response was incomplete")
        return row, result
    structure = check_structure(row, content)
    result["structure"] = structure
    if not structure["passed"]:
        result.update(status="rejected", reason="Malformed complete trajectory")
        return row, result
    rewritten = trajectory_writer._parse_complete_trajectory(content)
    source = json.loads(row["prompt"][1]["content"])["recorded_trajectory"]
    try:
        fidelity = trajectory_writer._validate_complete_fidelity(rewritten, source)
    except trajectory_writer.WriterError as error:
        result.update(status="rejected", reason=f"Source fidelity: {error}")
        return row, result
    diagnostic = score_completion(row, content)
    if not diagnostic["all_passed"]:
        result.update(status="rejected", reason="Operation diagnostic did not pass",
                      missing=diagnostic["missing"], unknown=diagnostic["unknown"])
        return row, result
    result.update(status="accepted", fidelity=fidelity, rule_score={
        key: diagnostic[key] for key in ("status", "reward", "all_passed", "missing", "unknown")
    })
    replacement = {**row, "id": row["id"].replace("-candidate-01", "-candidate-02"),
                   "completion": content, "format_valid": True, "structure": structure,
                   "functional_score": None, "reward": None,
                   "response_model": response.get("model"), "finish_reason": choice.get("finish_reason"),
                   "evidence_path": str((evidence / "candidates" / row["task_id"]).relative_to(ROOT)),
                   "recovery": {"run_id": run_id, "source_candidate_id": row["id"],
                                "source_evidence": row["evidence_path"]}}
    return replacement, result


def run(source: Path, destination: Path, run_id: str, *, preflight: bool = False) -> dict:
    source, destination = source.resolve(), destination.resolve()
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ValueError("Invalid run ID")
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    if any(path.exists() for path in (evidence, artifacts, destination)):
        raise FileExistsError("Recovery run or dataset already exists")
    rows = _rows(source)
    _check_source(rows)
    plan = {"run_id": run_id, "source": str(source.relative_to(ROOT)),
            "destination": str(destination.relative_to(ROOT)), "targets": list(TASK_IDS),
            "research_question": "Can unchanged DS writer requests replace six unusable trajectory demonstrations?",
            "success": "A complete trajectory preserves source evidence and passes operation diagnostics",
            "unknown": "Provider, timeout, or incomplete response; missing usage is counted separately",
            "limits": {"wall_seconds": WALL_SECONDS, "request_seconds": REQUEST_SECONDS,
                       "requests": len(TASK_IDS), "reserved_tokens": TOKEN_BUDGET,
                       "cost_upper_bound_usd": COST_BUDGET_USD},
            "source_version": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()}
    if preflight:
        return {**plan, "status": "preflight_passed", "model_requests": 0}

    api_key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    evidence.mkdir(parents=True)
    artifacts.mkdir(parents=True)
    save(evidence / "plan.json", plan)
    (evidence / "source").mkdir()
    for path in (Path(__file__), Path(__file__).with_name("reward.py"),
                 Path(__file__).with_name("data.py"),
                 ROOT / "experiments/ourmethod/deepseek_json_writer.py"):
        shutil.copy2(path, evidence / "source" / path.name)
    (evidence / "writer-prompt.txt").write_bytes(WRITER_PROMPT.read_bytes())
    original = {row["task_id"]: row for row in rows}
    outputs = {row["task_id"]: row for row in rows}
    summary = {**plan, "status": "running", "cases": [], "model_requests": 0,
               "reported_tokens": 0, "usage_unknown": 0, "reserved_tokens": 0}
    ledger_type = importlib.import_module("experiments.comparisons.deepseek-single-user.deepseek").BridgeCostLedger
    ledger = ledger_type({"runtime_dir": evidence / "logs/provider", "paid_api_budget_usd": COST_BUDGET_USD,
                          "judge_max_tokens": 16384})
    start = time.monotonic()
    old_handler = signal.getsignal(signal.SIGALRM)

    def expired(_signal, _frame):
        raise TimeoutError("Recovery wall budget expired")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, WALL_SECONDS)
    signature, consecutive = None, 0
    try:
        with httpx.Client(trust_env=False) as http:
            for task_id in TASK_IDS:
                row = original[task_id]
                case = evidence / "candidates" / task_id
                case.mkdir(parents=True)
                save(case / "original-candidate.json", row)
                bound = len(json.dumps(row["prompt"], ensure_ascii=False).encode()) + 1024 + OUTPUT
                remaining = WALL_SECONDS - (time.monotonic() - start)
                if summary["reserved_tokens"] + bound > TOKEN_BUDGET or remaining <= 0:
                    summary.update(status="budget_stopped", stop_reason="Token or wall budget reached")
                    break
                request_id = task_id + "-candidate-02"
                ledger.reserve(request_id, OUTPUT)
                summary["reserved_tokens"] += bound
                summary["model_requests"] += 1
                usage, error = None, None
                try:
                    response = send_once(row["prompt"], {"model_base_url": "https://api.deepseek.com/v1",
                        "top_p": 0.95, "model_revision": "provider-alias-unpinned"}, case,
                        api_key=api_key, http=http, timeout=min(REQUEST_SECONDS, remaining))
                    usage = response.get("usage")
                    save(case / "response.json", response)
                    replacement, result = _candidate(row, response, run_id, evidence)
                    outputs[task_id] = replacement
                    signature, consecutive = None, 0
                except (httpx.HTTPError, OSError, ValueError, KeyError, IndexError, TypeError) as exc:
                    error = f"{type(exc).__name__}: {exc}"
                    result = {"task_id": task_id, "status": "unknown", "reason": error}
                    consecutive = consecutive + 1 if error == signature else 1
                    signature = error
                finally:
                    settlement = ledger.settle(request_id, usage)
                    if settlement["usage_available"]:
                        summary["reported_tokens"] += usage["prompt_tokens"] + usage["completion_tokens"]
                    else:
                        summary["usage_unknown"] += 1
                    summary["cases"].append(result)
                    save(case / "result.json", result)
                    save(artifacts / "summary.json", {**summary, "wall_seconds": time.monotonic() - start})
                if consecutive >= 2:
                    summary.update(status="infrastructure_stopped", stop_reason="Two repeated request failures")
                    break
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        summary["wall_seconds"] = time.monotonic() - start
        if summary["status"] == "running":
            summary["status"] = "completed" if len(summary["cases"]) == len(TASK_IDS) else "interrupted"
        save(artifacts / "summary.json", summary)
        destination.mkdir(parents=True)
        (destination / "candidates.jsonl").write_text("".join(
            json.dumps(outputs[row["task_id"]], ensure_ascii=False) + "\n" for row in rows
        ))
        accepted = sum(item["status"] == "accepted" for item in summary["cases"])
        save(destination / "dataset.json", {"schema": "ds-editor-recovered-v1",
            "status": "completed" if accepted == len(TASK_IDS) else "incomplete",
            "request_status": summary["status"], "submitted": len(summary["cases"]),
            "accepted": accepted, "unresolved": len(TASK_IDS) - accepted,
            "run_id": run_id, "counts": {split: sum(row["split"] == split for row in outputs.values())
                                        for split in ("train", "validation", "test")},
            "source_dataset": str(source.relative_to(ROOT))})
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source", type=Path, default=SOURCE)
    parser.add_argument("--dataset-dir", type=Path, default=DESTINATION)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    result = run(args.source, args.dataset_dir, args.run_id, preflight=args.preflight)
    print(json.dumps({key: value for key, value in result.items() if key != "cases"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
