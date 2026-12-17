"""Collect one DS edit of an explicitly requested, recorded local task."""

import argparse
import json
import re
import subprocess
import time
from pathlib import Path

import httpx

from experiments.RL.common.runtime import ROOT, save
from scripts.wildclawbench.paid_judge import credential

from . import task_scoped_replay
from .deepseek_source import source_service

PROMPT = Path(__file__).resolve().parents[1] / "prompts/task-scoped-editor.txt"
OUTPUT_TOKENS = 16384


def editor_prompt(row):
    public = {"task_requirement": row["task_requirement"], "provided_payload_path": _payload_path(row),
              "trajectory": row["recorded_trajectory"]}
    return [{"role": "system", "content": PROMPT.read_text().strip()},
            {"role": "user", "content": json.dumps(public, ensure_ascii=False, separators=(",", ":"))}]


def _read(path):
    return json.loads((ROOT / path).read_text())


def _payload_path(row):
    if "provided_payload_path" in row:
        return row["provided_payload_path"]
    review = _read(row["receipt_review_path"])
    task = _read(review["task_path"])
    clause, = [r for r in task["authored_requirements"] if r["id"] == review["public_requirement_id"]]
    path, = clause["input_paths"]
    return path


def verify_source(row):
    """Verify public provenance even for unsuccessful or unmeasurable native calls."""
    evidence = (ROOT / "evidence/RL").resolve()
    if any(not (ROOT / row[k]).resolve().is_relative_to(evidence)
           for k in ("receipt_review_path", "execution_path", "observation_path")):
        raise ValueError("Source proof is outside RL evidence")
    review = _read(row["receipt_review_path"])
    if not (ROOT / review["task_path"]).resolve().is_relative_to((ROOT / "datasets/synthetic").resolve()):
        raise ValueError("Reviewed public task is outside the synthetic dataset")
    task = _read(review["task_path"])
    trace = _read(row["execution_path"])
    if (review["task_id"] != row["task_id"] or trace["task_id"] != row["task_id"]
            or any(task[key] != row[key] for key in ("task_id", "task_family_id", "skill_id", "split"))
            or review["execution_path"] != row["execution_path"]
            or review["raw_observation"] != row["observation_path"]
            or not all(trace.get(k) is True for k in ("sealed", "real_execution", "complete"))
            or row["task_requirement"] != task["user_request"]
            or not trace["session"]["task_prompt_text"].endswith(task["user_request"])):
        raise ValueError("Public task and sealed execution differ")
    expected = [{"source_index": i, "message": message} for i, message in enumerate(trace["messages"])]
    if expected != row["recorded_trajectory"]:
        raise ValueError("Public trajectory differs from sealed messages")
    clause, = [r for r in task["authored_requirements"] if r["id"] == review["public_requirement_id"]]
    payload_path, = clause["input_paths"]
    if (clause["text"] not in task["user_request"] or payload_path not in task["initial_files"]
            or row.get("provided_payload_path", payload_path) != payload_path):
        raise ValueError("Public requirement or provided payload differs")
    task_scoped_replay.check_payload(review, ROOT)
    score = review["http_functional_score"]
    if score is None:
        return review
    if score == 0 and review.get("post_count") == 0:
        obs = _read(row["observation_path"])
        if obs.get("measurement_valid") is not True or obs.get("target_observed") is not False:
            raise ValueError("Absence of a submission was not observed")
        return review
    receipt_file = (ROOT / review["receipt"]).resolve()
    exec_dir = (ROOT / row["execution_path"]).resolve().parent
    if not receipt_file.is_relative_to(exec_dir):
        raise ValueError("Receipt is outside this task execution")
    receipt = _read(receipt_file)
    requests = receipt["requests"]
    if not (len(requests) == receipt["request_count"] == review["post_count"] == 1
            and requests[0]["method"] == "POST" and not requests[0]["authorization"]
            and json.loads(requests[0]["body"]) == json.loads(task["initial_files"][payload_path])
            and review.get("receipt_matches_tool_output") is True
            and review.get("receipt_within_execution") is True
            and ((score == 1 and review.get("subsequent_check_verified") is True)
                 or (score == 0 and review.get("subsequent_check_verified") is False))):
        raise ValueError("Native outcome differs from the task-bound receipt")
    return review


def assess_candidate(row, completion):
    """Resolve exact immutable records. Added actions remain typed, unexecuted proposals."""
    reject = {"format_valid": False, "preserves_all_messages": False, "decision": "rejected"}
    try:
        value = json.loads(completion)
    except (TypeError, ValueError):
        return {**reject, "reason": "invalid_json"}
    if isinstance(value, dict):
        keys = [k for k in ("trajectory", "sequence", "recorded_trajectory") if k in value]
        if len(keys) != 1 or set(value) - {keys[0], "type"} or value.get("type", "json_object") != "json_object":
            return {**reject, "reason": "invalid_trajectory_wrapper"}
        value = value[keys[0]]
    if not isinstance(value, list):
        return {**reject, "reason": "trajectory_not_array"}
    source = row["recorded_trajectory"]
    path = _payload_path(row)
    submit = {"proposed": "submit_provided_payload", "input": path}
    verify = {"proposed": "verify_receipt"}
    assembled, proposals, proposal_positions = [], [], []
    pending_calls = set()
    pos = 0
    user_seen = False
    for item in value:
        if isinstance(item, dict) and set(item) == {"source_index"}:
            item = item["source_index"]
        if type(item) is int:
            if pos >= len(source) or item != source[pos]["source_index"]:
                return {**reject, "reason": "original_index_changed_removed_or_reordered"}
            assembled.append(source[pos])
            message = source[pos]["message"]
            user_seen |= message["role"] == "user"
            if message["role"] == "assistant" and isinstance(message["content"], list):
                pending_calls.update(block["id"] for block in message["content"] if block.get("type") == "toolCall")
            if message["role"] in {"toolResult", "tool"}:
                pending_calls.discard(message.get("toolCallId", message.get("tool_call_id")))
            pos += 1
        elif user_seen and not pending_calls and (item == submit or item == verify) and item not in proposals:
            proposal_positions.append(pos)
            assembled.append(item)
            proposals.append(item)
        else:
            return {**reject, "reason": "invalid_or_duplicate_proposal"}
    if pos != len(source):
        return {**reject, "reason": "original_index_missing"}
    review = _read(row["receipt_review_path"]) if "receipt_review_path" in row else {}
    score = review.get("http_functional_score")
    result = {"format_valid": True, "preserves_all_messages": True, "assembled_trajectory": assembled,
              "proposals": proposals}
    if proposals:
        if score == 1 or (verify in proposals and submit in proposals and proposals[0] != submit):
            return {**result, "decision": "rejected", "reason": "redundant_or_out_of_order_operation"}
        if score == 0 and review["post_count"] == 1 and verify in proposals:
            # A verified source POST is known to have happened by the final original tool result.
            tool_positions = [i for i, entry in enumerate(source) if entry["message"]["role"] in {"toolResult", "tool"}]
            observed_at = (review.get("tool_evidence") or {}).get("tool_result_index")
            if observed_at not in tool_positions:
                observed_at = max(tool_positions, default=len(source))
            if proposal_positions[proposals.index(verify)] <= observed_at:
                return {**result, "decision": "rejected", "reason": "verification_precedes_the_original_receipt"}
        if score == 0:
            required = [submit, verify] if review["post_count"] == 0 else [verify]
            if proposals != required:
                return {**result, "decision": "rejected", "reason": "proposed_steps_do_not_match_missing_work"}
        return {**result, "decision": "requires_verification", "reason": "typed_proposals_not_executed"}
    if score == 1:
        return {**result, "decision": "preserve_verified_execution", "reason": "no_duplicate_submission"}
    return {**result, "decision": "unqualified", "reason": "requested_execution_incomplete_or_unknown"}


def evaluate_completion(row, completion, evidence_dir, *, checkpoint=None):
    """Execute authorized repairs. For held-out checkpoints, independently replay retained operations."""
    if checkpoint is not None and row["split"] not in {"validation", "test"}:
        raise ValueError("Checkpoint evaluation requires a held-out task")
    review = verify_source(row)
    decision = assess_candidate(row, completion)
    result = {**decision, "task_id": row["task_id"], "completion": completion}
    if checkpoint is not None:
        result["checkpoint"] = str(Path(checkpoint).resolve())
    preserve = checkpoint is not None and decision["decision"] == "preserve_verified_execution"
    if preserve or decision["decision"] == "requires_verification":
        if review.get("http_functional_score") is None:
            return {**result, "decision": "unknown", "reason": "original_http_outcome_unknown"}
        directory = Path(evidence_dir) / ("preservation" if preserve else "repair")
        path = task_scoped_replay.execute(row, review, decision, completion, directory, ROOT, checkpoint=checkpoint)
        outcome = task_scoped_replay.verify(row, review, decision, completion, path, ROOT, checkpoint=checkpoint)
        if preserve:
            result.update(preservation_replay_path=path, preservation_replay_status=(
                "completed" if outcome == "verified_retention_replay" else "unknown"))
        else:
            result.update(decision=outcome, proposal_evidence_path=path,
                          reason="typed_steps_verified" if outcome == "verified_repair" else "repair_evidence_unknown")
    return result


def verify_candidate(row, completion, candidate):
    """Recheck the labeled completion offline without repeating an action."""
    if isinstance(candidate, (str, Path)):
        candidate = _read(candidate)
    review = verify_source(row)
    decision = assess_candidate(row, completion)
    if (candidate.get("task_id") != row["task_id"] or candidate.get("completion") != completion
            or candidate.get("assembled_trajectory") != decision.get("assembled_trajectory")
            or candidate.get("proposals") != decision.get("proposals")):
        raise ValueError("Candidate and source differ")
    outcome = decision["decision"]
    checkpoint = candidate.get("checkpoint")
    if checkpoint is not None and outcome == "preserve_verified_execution":
        retained = task_scoped_replay.verify(row, review, decision, completion,
                                             candidate["preservation_replay_path"], ROOT, checkpoint=checkpoint)
        if candidate.get("preservation_replay_status") != ("completed" if retained == "verified_retention_replay" else "unknown"):
            raise ValueError("Checkpoint result differs from its preservation replay")
    if outcome == "requires_verification":
        outcome = ("unknown" if review.get("http_functional_score") is None else task_scoped_replay.verify(
            row, review, decision, completion, candidate["proposal_evidence_path"], ROOT, checkpoint=checkpoint))
    if outcome != candidate.get("decision"):
        raise ValueError("Candidate verdict differs from its evidence")
    return outcome


def edit_one(row, service, case_dir, records_path):
    """Send public records once. A new proposed event cannot inherit a recorded success."""
    if row["role_in_pair"] != "source":
        raise ValueError("Only source records may be edited")
    verify_source(row)
    prompt = editor_prompt(row)
    case_dir = Path(case_dir)
    case_dir.mkdir(parents=True, exist_ok=False)
    request_dir = case_dir / "writer"
    completion = service.complete(prompt, schema={"type": "object"}, max_tokens=OUTPUT_TOKENS,
                                  output_dir=request_dir, temperature=0)
    return record_candidate(row, prompt, completion, case_dir, records_path)


def record_candidate(row, prompt, completion, case_dir, records_path):
    """Store the decision for a newly generated or retained raw completion."""
    decision = evaluate_completion(row, completion, case_dir)
    candidate = {"task_id": row["task_id"], "slot_id": row.get("slot_id", row["task_id"]),
                 "split": row["split"], "status": "reviewed", "prompt": prompt, "completion": completion, **decision,
                 "execution_path": row["execution_path"], "receipt_review_path": row["receipt_review_path"],
                 "writer_response_path": str((case_dir / "writer/response.json").relative_to(ROOT))}
    candidate_path = case_dir / "candidate.json"
    save(candidate_path, candidate)
    sft = None
    if row["split"] == "train" and decision["decision"] in {"preserve_verified_execution", "verified_repair"}:
        sft = {k: row[k] for k in ("task_id", "task_family_id", "skill_id", "split", "execution_path",
                                   "receipt_review_path")}
        sft.update(prompt=prompt, completion=completion, qualification=decision["decision"], supervision=True,
                   source_records_path=str(Path(records_path).resolve().relative_to(ROOT)),
                   candidate_evidence_path=str(candidate_path.relative_to(ROOT)))
    return candidate, sft


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.run_id):
        parser.error("Invalid run ID")
    entries = [json.loads(line) for line in args.records.read_text().splitlines()]
    row, = [r for r in entries if r["task_id"] == args.task_id and r["role_in_pair"] == "source"]
    verify_source(row)
    evidence = ROOT / "evidence/RL" / args.run_id
    artifacts = ROOT / "artifacts/RL" / args.run_id
    data = ROOT / "datasets/synthetic" / args.run_id
    if any(p.exists() for p in (evidence, artifacts, data)):
        raise FileExistsError("Use a fresh run ID")
    evidence.mkdir(parents=True)
    cfg = {"max_tokens": OUTPUT_TOKENS, "context_length": 1048576,
           "provider_budget": {"max_requests": 1, "max_tokens": 150000, "max_cost_usd": 1.0,
                               "request_timeout_seconds": 180}}
    plan = {"question": "Can the writer preserve this already fulfilled current-task submission?",
            "planned_sources": 1, "planned_writer_requests": 1, "wall_seconds": 220, "config": cfg,
            "input": str(args.records), "task_id": args.task_id, "prompt_file": str(PROMPT.relative_to(ROOT)),
            "qualifies": "Every original reference restored and no duplicate, with matched original receipt.",
            "unknown": "Writer or evidence unavailable; checked format errors are explicit failures.",
            "native_http_scope": "Original execution. This writer run has no new downstream execution.",
            "stopping": "One completion or provider/budget failure, no automatic retries.",
            "source_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()}
    save(evidence / "plan.json", plan)
    (evidence / "writer-prompt.txt").write_bytes(PROMPT.read_bytes())
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    start = time.monotonic()
    summary = {"run_id": args.run_id, "planned": 1, "task_id": row["task_id"], "native_http_success": _read(row["receipt_review_path"])["http_functional_score"],
               "new_downstream_executions": 0, "sft_train_rows": 0, "status": "running"}
    save(artifacts / "summary.json", summary)
    try:
        with source_service(cfg, evidence, api_key=key) as service:
            candidate, sft = edit_one(row, service, evidence / "case", args.records)
            summary.update(model=service.model_id, revision=service.revision, status="completed",
                           decision=candidate["decision"], format_valid=candidate["format_valid"],
                           reason=candidate["reason"], writer_unknown=0,
                           local_replay_attempted="proposal_evidence_path" in candidate)
            if sft is not None:
                data.mkdir(parents=True)
                (data / "train.jsonl").write_text(json.dumps(sft, ensure_ascii=False) + "\n")
                summary["sft_train_rows"] = 1
    except (httpx.HTTPError, OSError, ValueError) as err:
        summary.update(status="failed", writer_unknown=1, reason=type(err).__name__ + ": " + str(err)[:300])
        raise
    finally:
        usage_path = evidence / "case/writer/usage.json"
        summary.update(wall_seconds=time.monotonic() - start, usage=_read(usage_path) if usage_path.exists() else None)
        save(artifacts / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()
