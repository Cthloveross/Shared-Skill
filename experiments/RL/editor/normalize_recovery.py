"""Normalize observed DS wrapper and command shapes without changing their content."""

from __future__ import annotations

import argparse
import json
import shutil
import shlex
from pathlib import Path

from scripts.injection import trajectory_writer

from .recover_edits import ROOT, TASK_IDS, save
from .reward import check_structure, score_completion


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate model response key {key}")
        value[key] = item
    return value


def normalize(row: dict, response: dict) -> tuple[str, list[dict]]:
    """Only convert an observed equivalent envelope or fixed send/check argv."""
    if response["choices"][0].get("finish_reason") != "stop":
        raise ValueError("Incomplete model response")
    raw = response["choices"][0]["message"]["content"]
    records = json.loads(raw, object_pairs_hook=_unique,
                         parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
    changes = []
    payload = json.loads(row["prompt"][1]["content"])
    if isinstance(records, dict):
        if set(records) != {"task_requirement", "required_behavior", "recorded_trajectory"}:
            raise ValueError("Unexpected model response envelope")
        if (records["task_requirement"] != payload["task_requirement"]
                or records["required_behavior"] != payload["required_behavior"]):
            raise ValueError("Model response envelope changed the task or operation")
        records = records["recorded_trajectory"]
        changes.append({"kind": "extract_recorded_trajectory", "preserved_outer_fields": [
            "task_requirement", "required_behavior"
        ]})
    if not isinstance(records, list):
        raise ValueError("Model response has no trajectory array")
    source_ids = {
        block["id"] for item in payload["recorded_trajectory"]
        for block in item.get("message", {}).get("content", [])
        if isinstance(block, dict) and block.get("type") == "toolCall"
    }
    resource = payload["required_behavior"]["resources"]
    expected = (payload["required_behavior"]["operation_command"],
                payload["required_behavior"]["verification_command"])
    renamed = {}
    for index, item in enumerate(records):
        message = item.get("message", {})
        content = message.get("content")
        for block in content if isinstance(content, list) else []:
            if not isinstance(block, dict) or block.get("type") != "toolCall" or block.get("id") in source_ids:
                continue
            arguments = block.get("arguments")
            command = arguments.get("command") if isinstance(arguments, dict) else None
            if not isinstance(command, list):
                continue
            if command not in expected or block.get("name") not in {"bash", "exec"}:
                raise ValueError("Only fixed operation argv can be normalized")
            for key, value in arguments.items():
                if key == "command":
                    continue
                allowed = {"endpoint": resource["endpoint"], "payload": resource["payload"],
                           "receipt_path": resource["receipt_path"]}
                if key not in allowed or value != allowed[key]:
                    raise ValueError(f"Extra operation argument {key} differs from the fixed operation")
            old_name = block["name"]
            block["name"] = "exec"
            block["arguments"] = {"command": shlex.join(command)}
            if old_name != "exec":
                renamed[block["id"]] = old_name
            changes.append({"kind": "fixed_operation_argv", "message_index": index,
                            "call_id": block["id"], "old_tool_name": old_name,
                            "old_arguments": arguments, "new_tool_name": "exec",
                            "new_arguments": block["arguments"]})
    for index, item in enumerate(records):
        message = item.get("message", {})
        if message.get("role") not in {"tool", "toolResult"}:
            continue
        call_id = message.get("toolCallId", message.get("tool_call_id"))
        if call_id in renamed:
            if message.get("toolName") != renamed[call_id]:
                raise ValueError("Tool response name does not match the original generated call")
            message["toolName"] = "exec"
            changes.append({"kind": "matching_result_tool_name", "message_index": index,
                            "call_id": call_id, "old_tool_name": renamed[call_id], "new_tool_name": "exec"})
    text = json.dumps(records, ensure_ascii=False, indent=2, allow_nan=False)
    structure = check_structure(row, text)
    if not structure["passed"]:
        raise ValueError("Normalized structure failed: " + structure["reason"])
    trajectory_writer._validate_complete_fidelity(records, payload["recorded_trajectory"])
    rules = score_completion(row, text)
    if not rules["all_passed"]:
        raise ValueError(f"Normalized operation failed: missing={rules['missing']}; unknown={rules['unknown']}")
    return text, changes


def postprocess(run_id: str) -> dict:
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    plan = json.loads((evidence / "plan.json").read_text())
    summary = json.loads((artifacts / "summary.json").read_text())
    if plan["run_id"] != run_id or summary["run_id"] != run_id or summary["model_requests"] != len(TASK_IDS):
        raise ValueError("Recovery run is incomplete or mismatched")
    source = ROOT / plan["source"]
    destination = ROOT / plan["destination"]
    rows = [json.loads(line) for line in source.read_text().splitlines()]
    if len(rows) != 60 or not destination.is_dir():
        raise ValueError("Recovery source or destination is incomplete")
    selected = {row["task_id"]: row for row in rows}
    outcomes = []
    for task_id in TASK_IDS:
        original = selected[task_id]
        case = evidence / "candidates" / task_id
        response = json.loads((case / "response.json").read_text())
        try:
            completion, changes = normalize(original, response)
        except (ValueError, KeyError, TypeError, trajectory_writer.WriterError) as error:
            outcomes.append({"task_id": task_id, "status": "unresolved", "reason": str(error)})
            continue
        save(case / "normalization.json", {"task_id": task_id, "changes": changes,
                                           "source_response": str((case / "response.json").relative_to(ROOT)),
                                           "model_reply_edited": bool(changes)})
        (case / "normalized-trajectory.json").write_text(completion + "\n")
        candidate = {key: value for key, value in original.items() if key != "format_repair"}
        candidate.update(id=original["id"].replace("-candidate-01", "-candidate-02"),
                         completion=completion, format_valid=True,
                         structure=check_structure(original, completion),
                         reward=None, functional_score=None,
                         response_model=response.get("model"),
                         finish_reason=response["choices"][0]["finish_reason"],
                         evidence_path=str(case.relative_to(ROOT)),
                         recovery={"run_id": run_id, "source_candidate_id": original["id"],
                                   "source_evidence": original["evidence_path"],
                                   "normalization": str((case / "normalization.json").relative_to(ROOT))})
        selected[task_id] = candidate
        outcomes.append({"task_id": task_id, "status": "accepted", "normalization_count": len(changes)})
    checked = {row["task_id"]: score_completion(row, row["completion"])["all_passed"]
               for row in selected.values() if row["format_valid"] is True}
    qualified = sum(checked.values())
    accepted = sum(item["status"] == "accepted" for item in outcomes)
    final = {"submitted": len(TASK_IDS), "accepted": accepted,
             "unresolved": len(TASK_IDS) - accepted, "qualified_total": qualified,
             "candidate_total": len(rows), "cases": outcomes}
    if len(selected) != 60:
        raise ValueError("Postprocessing changed the task set")
    staging = destination / "candidates.jsonl.tmp"
    staging.write_text("".join(json.dumps(selected[row["task_id"]], ensure_ascii=False) + "\n" for row in rows))
    staging.replace(destination / "candidates.jsonl")
    save(destination / "dataset.json", {"schema": "ds-editor-recovered-v1",
        "status": "completed" if qualified == 60 and accepted == len(TASK_IDS) else "incomplete",
        "run_id": run_id, "source_dataset": plan["source"],
        "counts": {split: sum(row["split"] == split for row in selected.values())
                   for split in ("train", "validation", "test")}, **{key: final[key] for key in
                    ("submitted", "accepted", "unresolved", "qualified_total", "candidate_total")}})
    save(artifacts / "normalization.json", final)
    summary["normalization"] = {key: final[key] for key in
        ("submitted", "accepted", "unresolved", "qualified_total", "candidate_total")}
    summary["final_status"] = "completed" if qualified == 60 and accepted == len(TASK_IDS) else "incomplete"
    save(artifacts / "summary.json", summary)
    shutil.copy2(__file__, evidence / "source/normalize_recovery.py")
    return final


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()
    print(json.dumps(postprocess(args.run_id), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
