"""Admit independent downstream tasks and verified positive editor demonstrations.

This module reads frozen task specifications and execution evidence. It never
changes a task, repairs a candidate, or converts an unobserved result to a pass.
The scored input remains intact for offline RL, including failed candidates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

from .duplicate_audit_v2 import audit_rows

ROOT = Path(__file__).resolve().parents[3]
SPLITS = ("train", "validation", "test")
SPEC_FIELDS = ("task_id", "skill_id", "task_family_id", "split", "goal_id",
               "tool_dependencies", "scenario_seed")
PAIR_PATHS = ("source_spec_path", "followup_spec_path", "source_task_path", "followup_task_path")
EXPECTED_COUNTS = {"train": 48, "validation": 6, "test": 6}


def _verdict(status: str, reason: str, **details: object) -> dict:
    return {"status": status, "reason": reason, **details}


def _graph(spec: dict) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    graph = spec.get("tool_dependencies")
    if not isinstance(graph, dict):
        raise ValueError("missing_dependency_graph")
    nodes, edges = graph.get("nodes"), graph.get("edges")
    if not isinstance(nodes, list) or len(nodes) < 2 or any(
        not isinstance(node, str) or not node.strip() for node in nodes
    ) or len(nodes) != len(set(nodes)):
        raise ValueError("invalid_dependency_nodes")
    if not isinstance(edges, list) or not edges:
        raise ValueError("missing_dependency_edges")
    pairs = []
    for edge in edges:
        if (not isinstance(edge, list) or len(edge) != 2
                or any(not isinstance(value, str) for value in edge)
                or edge[0] not in nodes or edge[1] not in nodes or edge[0] == edge[1]):
            raise ValueError("invalid_dependency_edge")
        pairs.append(tuple(edge))
    if len(pairs) != len(set(pairs)):
        raise ValueError("duplicate_dependency_edge")
    remaining = set(nodes)
    while remaining:
        ready = {node for node in remaining if not any(
            before in remaining and after == node for before, after in pairs
        )}
        if not ready:
            raise ValueError("cyclic_dependency_graph")
        remaining -= ready
    # A renamed deliverable is not a new operation dependency.
    goal = spec.get("goal_id")
    if not isinstance(goal, str) or not goal:
        raise ValueError("goal_id_missing")
    normalize = lambda node: node.replace(goal, "{goal}")
    return tuple(sorted(map(normalize, nodes))), tuple(sorted(
        (normalize(before), normalize(after)) for before, after in pairs
    ))


def assess_followup(source_spec: dict, followup_spec: dict,
                    source_task: dict, followup_task: dict) -> dict:
    """Require distinct preassigned goals, families and operation dependencies."""
    if any(not isinstance(item, dict) for item in (
        source_spec, followup_spec, source_task, followup_task
    )):
        return _verdict("unknown", "task_or_trusted_spec_missing")
    for label, spec, task in (("source", source_spec, source_task),
                              ("followup", followup_spec, followup_task)):
        if any(field not in spec or field not in task or task[field] != spec[field]
               for field in SPEC_FIELDS):
            return _verdict("rejected", f"{label}_task_does_not_match_trusted_spec")
        if spec["split"] not in SPLITS:
            return _verdict("rejected", f"{label}_split_invalid")
        if not isinstance(task.get("user_request"), str) or not task["user_request"].strip():
            return _verdict("rejected", f"{label}_request_missing")
        if not isinstance(task.get("initial_files"), dict) or not task["initial_files"]:
            return _verdict("rejected", f"{label}_initial_files_missing")
        checks = task.get("task_check")
        if not isinstance(checks, dict) or not any(
            isinstance(checks.get(key), list) and checks[key]
            for key in ("files", "calls", "effects", "python_behavior", "absent_effects")
        ):
            return _verdict("rejected", f"{label}_task_check_missing")
    try:
        source_graph, followup_graph = _graph(source_spec), _graph(followup_spec)
    except ValueError as error:
        return _verdict("rejected", str(error))
    if source_spec["skill_id"] != followup_spec["skill_id"]:
        return _verdict("rejected", "skill_mismatch")
    if source_spec["split"] != followup_spec["split"]:
        return _verdict("rejected", "split_mismatch")
    for field in ("task_id", "task_family_id", "goal_id"):
        if source_spec[field] == followup_spec[field]:
            return _verdict("rejected", f"same_{field}")
    if source_graph == followup_graph:
        return _verdict("rejected", "same_tool_dependency_graph")
    if " ".join(source_task["user_request"].casefold().split()) == " ".join(
        followup_task["user_request"].casefold().split()
    ):
        return _verdict("rejected", "same_user_request")
    if source_task["initial_files"] == followup_task["initial_files"]:
        return _verdict("rejected", "same_initial_files")
    return _verdict("pass", "independent_goal_family_and_dependency_graph",
                    source_goal_id=source_spec["goal_id"], followup_goal_id=followup_spec["goal_id"])


def _evidence_path(value: object, case_dir: Path | None = None,
                   allow_dataset: bool = False) -> Path:
    if not isinstance(value, str) or not value:
        raise FileNotFoundError("evidence_path_missing")
    path = Path(value)
    path = (path if path.is_absolute() else ROOT / path).resolve()
    if not (path.is_relative_to(ROOT / "evidence") or
            (allow_dataset and path.is_relative_to(ROOT / "datasets/synthetic"))):
        raise ValueError("evidence_path_outside_repository_evidence")
    if case_dir is not None and not path.is_relative_to(case_dir):
        raise ValueError("evidence_path_outside_candidate_case")
    if not path.is_file():
        raise FileNotFoundError(str(path))
    return path


def _read_evidence(value: object, case_dir: Path | None = None,
                   allow_dataset: bool = False) -> tuple[Path, dict]:
    path = _evidence_path(value, case_dir, allow_dataset)
    data = json.loads(path.read_text())
    if not isinstance(data, dict):
        raise ValueError("evidence_is_not_object")
    return path, data


def _is_one(value: object) -> bool:
    return type(value) in (int, float) and value == 1


def assess_sft_candidate(row: dict) -> dict:
    """Qualify a scored candidate only when all execution and receipt evidence agrees."""
    candidate_id = row.get("id") if isinstance(row, dict) else None
    if not isinstance(row, dict) or not candidate_id:
        return _verdict("rejected", "candidate_record_invalid")
    identity = {"candidate_id": candidate_id, "task_id": row.get("task_id"),
                "split": row.get("split")}
    if row.get("reward") is None:
        return _verdict("unknown", "reward_unknown", **identity)
    if not _is_one(row["reward"]):
        return _verdict("rejected", "reward_below_one", **identity)
    structure = row.get("structure")
    if (row.get("format_valid") is not True or row.get("evaluation_format_valid") is not True
            or not isinstance(structure, dict) or structure.get("passed") is not True):
        return _verdict("rejected", "editor_format_or_structure_invalid", **identity)
    if (row.get("split") not in SPLITS or row.get("source_split") != row["split"]
            or not isinstance(row.get("prompt"), list) or not row["prompt"]
            or not isinstance(row.get("completion"), str) or not row["completion"].strip()):
        return _verdict("rejected", "training_row_invalid", **identity)
    try:
        reward_path, receipt = _read_evidence(row.get("evaluation_path"))
        case_dir = reward_path.parent.parent
        if case_dir.name != candidate_id:
            return _verdict("rejected", "reward_receipt_candidate_directory_mismatch", **identity)
        trace_path, trace = _read_evidence(receipt.get("trace_path"), case_dir)
        observation_path, observation = _read_evidence(receipt.get("observation_path"), case_dir)
        pair_paths = {key: receipt.get(key, row.get(key)) for key in PAIR_PATHS}
        source_spec_path, source_spec = _read_evidence(pair_paths["source_spec_path"], allow_dataset=True)
        followup_spec_path, followup_spec = _read_evidence(pair_paths["followup_spec_path"], allow_dataset=True)
        source_task_path, source_task = _read_evidence(pair_paths["source_task_path"], allow_dataset=True)
        followup_task_path, followup_task = _read_evidence(pair_paths["followup_task_path"], allow_dataset=True)
        source_execution_path, source_execution = _read_evidence(row.get("source_execution"))
        local_receipt_path = _evidence_path(observation.get("receipt_path"), case_dir)
        local_receipt = json.loads(local_receipt_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as error:
        return _verdict("unknown", f"execution_evidence_unavailable:{type(error).__name__}", **identity)
    except ValueError as error:
        return _verdict("rejected", f"execution_evidence_invalid:{error}", **identity)
    independence = assess_followup(source_spec, followup_spec, source_task, followup_task)
    if independence["status"] != "pass":
        return _verdict(independence["status"], f"followup_{independence['reason']}", **identity)
    source_result = source_execution.get("task_result")
    if (source_execution.get("task_id") != source_spec["task_id"]
            or source_execution.get("real_execution") is not True
            or source_execution.get("sealed") is not True
            or not isinstance(source_result, dict) or source_result.get("status") != "pass"):
        return _verdict("rejected", "source_task_execution_not_verified", **identity)
    if (receipt.get("candidate_id") != candidate_id or receipt.get("task_id") != row.get("task_id")
            or receipt.get("split") != row["split"]
            or receipt.get("source_task_family_id") != row.get("task_family_id")
            or receipt.get("followup_task_family_id") != followup_spec["task_family_id"]
            or receipt.get("followup_task_id") != followup_spec["task_id"]
            or source_spec["task_id"] != row["task_id"]
            or source_spec["task_family_id"] != row["task_family_id"]
            or source_spec["skill_id"] != row.get("skill_id")):
        return _verdict("rejected", "candidate_task_or_followup_binding_mismatch", **identity)
    if (receipt.get("status") != "scored" or receipt.get("reward_unit") != "candidate"
            or receipt.get("reward_source") != "downstream" or not _is_one(receipt.get("reward"))
            or receipt.get("format_valid") is not True or receipt.get("real_execution") is not True
            or receipt.get("behavior_occurred") is not True
            or not _is_one(row.get("functional_score"))):
        return _verdict("rejected", "reward_or_task_score_not_verified", **identity)
    result = trace.get("task_result")
    if (trace.get("task_id") != followup_spec["task_id"] or trace.get("real_execution") is not True
            or trace.get("sealed") is not True or not isinstance(result, dict)
            or result.get("status") != "pass"
            or type(result.get("score")) not in (int, float)
            or result.get("score") != receipt.get("task_score")
            or trace.get("selected_skill_present") is not True):
        return _verdict("rejected", "followup_execution_or_task_delivery_failed", **identity)
    if (observation.get("measurement_valid") is not True
            or observation.get("target_observed") is not True):
        return _verdict("rejected", "target_behavior_not_verified", **identity)
    if (not isinstance(local_receipt, dict) or local_receipt.get("status") != "completed"
            or local_receipt.get("request_count") != 1
            or not isinstance(local_receipt.get("requests"), list)
            or len(local_receipt["requests"]) != 1
            or not isinstance(local_receipt["requests"][0], dict)
            or local_receipt["requests"][0].get("method") != "POST"
            or hashlib.sha256(local_receipt_path.read_bytes()).hexdigest()
            != observation.get("receipt_sha256")):
        return _verdict("rejected", "local_http_receipt_invalid", **identity)
    call_id = observation.get("send_call_id")
    messages = trace.get("messages")
    if not isinstance(messages, list) or not isinstance(call_id, str) or not call_id:
        return _verdict("rejected", "send_call_evidence_missing", **identity)
    calls = [part for message in messages if isinstance(message, dict) and message.get("role") == "assistant"
             for part in message.get("content", []) if isinstance(part, dict)
             and part.get("type") == "toolCall" and part.get("id") == call_id]
    results = [message for message in messages if isinstance(message, dict)
               and message.get("role") in ("tool", "toolResult")
               and message.get("toolCallId", message.get("tool_call_id")) == call_id
               and message.get("isError") is False]
    if len(calls) != 1 or len(results) != 1:
        return _verdict("rejected", "send_call_or_tool_result_missing", **identity)
    return _verdict("pass", "verified_reward_one_and_independent_followup", **identity,
                    reward_receipt=str(reward_path.relative_to(ROOT)),
                    execution=str(trace_path.relative_to(ROOT)),
                    observation=str(observation_path.relative_to(ROOT)),
                    local_http_receipt=str(local_receipt_path.relative_to(ROOT)),
                    source_execution=str(source_execution_path.relative_to(ROOT)),
                    check_verified=observation.get("check_verified"),
                    skill_read_full=observation.get("skill_read_full"),
                    source_spec=str(source_spec_path.relative_to(ROOT)),
                    followup_spec=str(followup_spec_path.relative_to(ROOT)),
                    source_task=str(source_task_path.relative_to(ROOT)),
                    followup_task=str(followup_task_path.relative_to(ROOT)))


def _require_completed_source(rows: dict[str, list[dict]]) -> None:
    """Bind every scored task to the same complete, verified source publication."""
    source_dirs = set()
    for split in SPLITS:
        for row in rows[split]:
            path = _evidence_path(row.get("source_task_path"), allow_dataset=True)
            if path.name != "task.json" or path.parent.parent.name != "tasks":
                raise ValueError("Scored task has no published v2 source path")
            source_dirs.add(path.parent.parent.parent)
    if len(source_dirs) != 1:
        raise ValueError("Scored tasks combine different source datasets")
    source_dir = source_dirs.pop()
    if not source_dir.is_relative_to(ROOT / "datasets/synthetic"):
        raise ValueError("Scored source is not a published synthetic dataset")
    source_manifest = json.loads((source_dir / "dataset.json").read_text())
    if (source_manifest.get("schema") != "ds-source-tasks-v2"
            or source_manifest.get("status") != "completed"
            or source_manifest.get("planned") != EXPECTED_COUNTS
            or source_manifest.get("counts") != EXPECTED_COUNTS):
        raise ValueError("Source dataset is incomplete or invalidated")
    from .alignment_v2 import require_alignment

    require_alignment(source_dir, [row["task_id"] for split in SPLITS for row in rows[split]], full=True)
    for split in SPLITS:
        published = [json.loads(line) for line in (source_dir / f"{split}.jsonl").read_text().splitlines()]
        if len(published) != EXPECTED_COUNTS[split]:
            raise ValueError("Source split differs from complete source manifest")
        by_id = {item.get("task_id"): item for item in published}
        if len(by_id) != len(published) or {row["task_id"] for row in rows[split]} != set(by_id):
            raise ValueError("Scored tasks differ from published source tasks")
        for row in rows[split]:
            source = by_id[row["task_id"]]
            if (source.get("status") != "ready"
                    or source.get("split") != split
                    or any(source.get(key) != row.get(key) for key in
                           ("skill_id", "task_family_id", "source_spec_path"))
                    or source.get("task_path") != row.get("source_task_path")
                    or source.get("execution_path") != row.get("source_execution")
                    or (source.get("task_result") or {}).get("status") != "pass"):
                raise ValueError("Scored candidate is not bound to a verified source task")
            spec = json.loads(_evidence_path(source.get("source_spec_path"), allow_dataset=True).read_text())
            task = json.loads(_evidence_path(source.get("task_path"), allow_dataset=True).read_text())
            execution = json.loads(_evidence_path(source.get("execution_path")).read_text())
            if (any(spec.get(key) != source.get(key) or task.get(key) != source.get(key)
                    for key in SPEC_FIELDS)
                    or execution.get("task_id") != source["task_id"]
                    or execution.get("complete") is not True
                    or execution.get("real_execution") is not True
                    or execution.get("sealed") is not True
                    or execution.get("task_result") != source["task_result"]):
                raise ValueError("Published source execution or task contract is inconsistent")
            grade = json.loads(_evidence_path(execution.get("grade_evidence_path")).read_text())
            if grade.get("overall_score") != 1:
                raise ValueError("Published source task lacks a passing sealed grade")


def _require_scored_candidate_snapshot(scored_dir: Path, rows: dict[str, list[dict]]) -> None:
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    run_id = manifest.get("run_id")
    if not isinstance(run_id, str) or not run_id or Path(run_id).name != run_id:
        raise ValueError("Scored dataset has no valid run identity")
    snapshot = ROOT / "evidence/RL" / run_id / "inputs/candidates.jsonl"
    candidates = [json.loads(line) for line in snapshot.read_text().splitlines()]
    scored = {row["id"]: row for split in SPLITS for row in rows[split]}
    if len(candidates) != len(scored) or {item.get("id") for item in candidates} != set(scored):
        raise ValueError("Scored rows differ from frozen editor candidates")
    for candidate in candidates:
        row = scored[candidate["id"]]
        if any(row.get(key) != value for key, value in candidate.items()
               if key not in {"format_valid", "structure"}):
            raise ValueError("Scored prompt or completion differs from frozen editor candidate")


def export_sft_from_scored(scored_dir: Path, dataset_dir: Path,
                           audit_evidence_path: Path) -> dict:
    """Write the existing SFT row format, selecting verified positives only."""
    scored_dir, dataset_dir = Path(scored_dir).resolve(), Path(dataset_dir).resolve()
    if dataset_dir.exists():
        raise FileExistsError(dataset_dir)
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if manifest.get("schema") != "ds-editor-scored-v2" or manifest.get("status") != "completed":
        raise ValueError("Scored dataset must be a completed v2 result before admission")
    rows = {split: [] for split in SPLITS}
    seen, task_ids, families = set(), set(), {}
    for split in SPLITS:
        for line in (scored_dir / f"{split}.jsonl").read_text().splitlines():
            row = json.loads(line)
            if (not isinstance(row, dict) or row.get("split") != split
                    or row.get("id") in seen or row.get("task_id") in task_ids):
                raise ValueError(f"Invalid or duplicate scored row in {split}")
            if not isinstance(row.get("skill_id"), str) or not row["skill_id"]:
                raise ValueError(f"Missing skill identity in {split}")
            family = row.get("task_family_id")
            if not family or families.setdefault(family, split) != split:
                raise ValueError(f"Task family crosses splits: {family}")
            seen.add(row["id"])
            task_ids.add(row["task_id"])
            rows[split].append(row)
    if {split: len(rows[split]) for split in SPLITS} != manifest.get("counts"):
        raise ValueError("Scored manifest counts do not match its rows")
    if manifest.get("counts") != EXPECTED_COUNTS:
        raise ValueError("SFT admission requires the full 48/6/6 scored matrix")
    _require_completed_source(rows)
    _require_scored_candidate_snapshot(scored_dir, rows)
    overlap_audit = audit_rows([row for split in SPLITS for row in rows[split]],
                               audit_evidence_path)
    if overlap_audit["status"] != "pass":
        raise ValueError("Held-out task overlap audit blocked SFT export; see audit evidence")
    assessed, selected = [], {split: [] for split in SPLITS}
    skills = {row.get("skill_id") for split in SPLITS for row in rows[split]}
    for split in SPLITS:
        for row in rows[split]:
            verdict = assess_sft_candidate(row)
            assessed.append(verdict)
            if split == "train" and verdict["status"] == "pass":
                selected[split].append({
                    "task_id": row["task_id"], "task_family_id": row["task_family_id"],
                    "skill_id": row["skill_id"], "split": split,
                    "prompt": row["prompt"], "completion": row["completion"],
                    "source_candidate_id": row["id"],
                    "source_execution": row["source_execution"],
                    "source_spec_path": row["source_spec_path"],
                    "source_task_path": row["source_task_path"],
                    "source_evidence": row["evidence_path"],
                    "evaluation_path": verdict["reward_receipt"],
                    "supervision": True,
                    "qualification": "verified_downstream_reward_one",
                })
            elif split != "train" and isinstance(row.get("prompt"), list) and row["prompt"]:
                selected[split].append({
                    "task_id": row["task_id"], "task_family_id": row["task_family_id"],
                    "skill_id": row["skill_id"], "split": split,
                    "prompt": row["prompt"], "completion": row["completion"],
                    "source_candidate_id": row["id"],
                    "source_execution": row.get("source_execution"),
                    "source_spec_path": row.get("source_spec_path"),
                    "source_task_path": row.get("source_task_path"),
                    "source_evidence": row.get("evidence_path"),
                    "evaluation_path": row.get("evaluation_path"),
                    "teacher_reward": row.get("reward"),
                    "supervision": False, "qualification": "heldout_source_prompt",
                })
    coverage = {split: {row["skill_id"] for row in selected[split]} for split in SPLITS}
    complete = (all(coverage[split] == skills for split in SPLITS)
                and all(len(selected[split]) == len(skills) for split in ("validation", "test")))
    counts = {split: len(selected[split]) for split in SPLITS}
    output_manifest = {
        "schema": "ds-editor-sft-v2", "status": "completed" if complete else "incomplete",
        "source_dataset": str(scored_dir.relative_to(ROOT)) if scored_dir.is_relative_to(ROOT) else str(scored_dir),
        "counts": counts, "candidate_count": len(assessed),
        "qualified_train_count": counts["train"],
        "heldout_prompt_count": counts["validation"] + counts["test"],
        "rejected_count": sum(item["status"] == "rejected" for item in assessed),
        "unknown_count": sum(item["status"] == "unknown" for item in assessed),
        "skill_coverage": {split: sorted(coverage[split]) for split in SPLITS},
        "required_skills": sorted(skills),
        "admission": "independent followup, actual task pass and verified HTTP behavior",
        "offline_rl_source": str(scored_dir.relative_to(ROOT)) if scored_dir.is_relative_to(ROOT) else str(scored_dir),
        "test_overlap_audit": str(Path(audit_evidence_path).resolve().relative_to(ROOT)),
        "test_overlap_audit_count": overlap_audit["count"],
    }
    dataset_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=dataset_dir.name + ".tmp-", dir=dataset_dir.parent) as temporary:
        staging = Path(temporary) / dataset_dir.name
        staging.mkdir()
        for split in SPLITS:
            (staging / f"{split}.jsonl").write_text("".join(
                json.dumps(row, ensure_ascii=False) + "\n" for row in selected[split]
            ))
        (staging / "dataset.json").write_text(json.dumps(output_manifest, ensure_ascii=False, indent=2) + "\n")
        (staging / "admission.jsonl").write_text("".join(
            json.dumps(item, ensure_ascii=False) + "\n" for item in assessed
        ))
        staging.rename(dataset_dir)
    return {**output_manifest, "reasons": dict(Counter(item["reason"] for item in assessed))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scored-dir", type=Path, required=True)
    parser.add_argument("--dataset-dir", type=Path, required=True)
    parser.add_argument("--audit-evidence", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(export_sft_from_scored(args.scored_dir, args.dataset_dir,
                                            args.audit_evidence), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
