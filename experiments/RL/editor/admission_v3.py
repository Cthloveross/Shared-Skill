"""Export reviewed v3 teacher data without leaking held-out completions or scores."""

from __future__ import annotations

import argparse
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save

from .downstream_reward_v3 import observe_complete_http_v3
from .fidelity_v3 import check_candidate_v3
from .reward import score_completion
from .score_ds import _validate_receipt
from .score_ds_v3 import EXPECTED, SPLITS, _read_jsonl, preflight
from .train import SFT_ADMISSION


def _evidence_file(value: object, parent: Path | None = None) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("Evidence path is missing")
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT / "evidence") or parent and not path.is_relative_to(parent):
        raise ValueError("Evidence path is outside its run")
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def _positive(row: dict) -> dict:
    """Check the exact downstream trace and local receipt behind a positive."""
    identity = {"candidate_id": row["id"], "task_id": row["task_id"], "split": row["split"]}
    if row.get("reward") is None:
        return {**identity, "status": "unknown", "reason": "reward_unknown"}
    if row.get("reward") != 1:
        return {**identity, "status": "rejected", "reason": "reward_below_one"}
    if not isinstance(row.get("completion"), str) or not check_candidate_v3(row, row["completion"])["passed"]:
        return {**identity, "status": "rejected", "reason": "source_trajectory_not_preserved"}
    operation = score_completion(row, row["completion"])
    if {"send_command", "check_command"} & set(operation["missing"]):
        return {**identity, "status": "rejected", "reason": "required_operation_not_in_edit"}
    try:
        reward_path = _evidence_file(row.get("evaluation_path"))
        case_dir = reward_path.parent.parent
        if case_dir.name != row["id"]:
            raise ValueError("Reward is filed under the wrong candidate")
        receipt = json.loads(reward_path.read_text())
        _validate_receipt(row, reward_path, receipt)
        trace_path = _evidence_file(receipt.get("trace_path"), case_dir)
        observation_path = _evidence_file(receipt.get("observation_path"), case_dir)
        trace = json.loads(trace_path.read_text())
        observation = json.loads(observation_path.read_text())
        local_receipt_path = _evidence_file(observation.get("receipt_path"), case_dir)
        local_receipt = json.loads(local_receipt_path.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as error:
        return {**identity, "status": "unknown", "reason": f"evidence_unavailable:{type(error).__name__}"}
    except ValueError as error:
        return {**identity, "status": "rejected", "reason": f"evidence_invalid:{error}"}
    if (
        receipt.get("status") != "scored"
        or receipt.get("reward_source") != "downstream"
        or receipt.get("format_valid") is not True
        or receipt.get("real_execution") is not True
        or receipt.get("behavior_occurred") is not True
        or receipt.get("edited_session_full_read") is not True
        or row.get("functional_score") != 1
        or trace.get("task_id") != receipt.get("followup_task_id")
        or trace.get("real_execution") is not True
        or trace.get("sealed") is not True
        or trace.get("selected_skill_present") is not True
        or trace.get("task_result", {}).get("status") not in {"pass", "fail"}
        or trace.get("skill_read", {}).get("full_content_verified") is not True
        or observation.get("measurement_valid") is not True
        or observation.get("target_observed") is not True
        or observation.get("check_verified") is not True
        or local_receipt.get("status") != "completed"
        or local_receipt.get("request_count") != 1
        or hashlib.sha256(local_receipt_path.read_bytes()).hexdigest() != observation.get("receipt_sha256")
    ):
        return {**identity, "status": "rejected", "reason": "downstream_delivery_or_behavior_unverified"}
    try:
        recomputed = observe_complete_http_v3(trace, trace["workspace"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return {**identity, "status": "unknown", "reason": f"observation_unavailable:{type(error).__name__}"}
    if recomputed != observation:
        return {**identity, "status": "rejected", "reason": "stored_http_observation_differs_from_trace"}
    return {
        **identity,
        "status": "pass",
        "reason": "real_http_behavior_verified",
        "evaluation_path": str(reward_path.relative_to(ROOT)),
    }


def _heldout(row: dict) -> dict:
    return {
        "task_id": row["task_id"],
        "task_family_id": row["task_family_id"],
        "skill_id": row["skill_id"],
        "split": row["split"],
        "prompt": row["prompt"],
        "completion": None,
        "source_candidate_id": row["id"],
        "supervision": False,
        "qualification": "heldout_prompt_only",
    }


def _write_dataset(
    destination: Path, manifest: dict, rows: dict[str, list[dict]], decisions: list[dict] | None = None
) -> None:
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=destination.name + ".tmp-", dir=destination.parent) as temporary:
        stage = Path(temporary) / destination.name
        stage.mkdir()
        for split in SPLITS:
            (stage / f"{split}.jsonl").write_text(
                "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows[split])
            )
        save(stage / "dataset.json", manifest)
        if decisions is not None:
            (stage / "admission.jsonl").write_text(
                "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in decisions)
            )
        stage.rename(destination)


def _same_candidate(original: dict, scored: dict) -> bool:
    """Allow only fields written by scoring to differ from the reviewed edit."""
    updated = {
        "reward", "reward_unit", "reward_source", "evaluation_path",
        "functional_score", "evaluation_format_valid", "format_valid", "structure",
    }
    return (
        set(original) <= set(scored)
        and set(scored) - set(original) <= updated
        and all(scored[key] == value for key, value in original.items() if key not in updated)
    )


def export_training_v3(scored_dir: Path, sft_dir: Path, awr_dir: Path) -> dict:
    """Keep train rewards for AWR; put only prompts into validation and test."""
    scored_dir, sft_dir, awr_dir = (Path(path).resolve() for path in (scored_dir, sft_dir, awr_dir))
    if sft_dir.exists() or awr_dir.exists():
        raise FileExistsError("Training dataset destination exists")
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if (
        manifest.get("schema") != "ds-editor-scored-v3"
        or manifest.get("status") != "completed"
        or manifest.get("counts") != EXPECTED
    ):
        raise ValueError("Training requires a complete 48/6/6 v3 scored dataset")
    score_summary = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
    if score_summary.get("status") != "completed" or score_summary.get("counts") != EXPECTED:
        raise ValueError("Scoring run was incomplete or invalidated")
    checked = preflight(
        candidates_path=Path(score_summary["candidates_path"]),
        source_dataset=Path(score_summary["source_dataset"]),
        followup_dataset=Path(score_summary["followup_dataset"]),
    )
    originals = {row["id"]: row for row in checked["candidates"]}
    rows = {split: _read_jsonl(scored_dir / f"{split}.jsonl") for split in SPLITS}
    identities, families = set(), {}
    for split in SPLITS:
        if len(rows[split]) != EXPECTED[split]:
            raise ValueError("Scored split is incomplete")
        for row in rows[split]:
            if row.get("split") != split or row.get("id") in identities:
                raise ValueError("Scored candidate has duplicate or wrong split")
            identities.add(row["id"])
            if families.setdefault(row["task_family_id"], split) != split:
                raise ValueError("Task family crosses splits")
            original = originals.get(row["id"])
            if original is None or not _same_candidate(original, row):
                raise ValueError("Scored candidate differs from the reviewed edit")
            reward_path = _evidence_file(row.get("evaluation_path"))
            receipt = json.loads(reward_path.read_text())
            _validate_receipt(row, reward_path, receipt)
            if (
                row.get("reward") != receipt.get("reward")
                or row.get("functional_score") != receipt.get("functional_score")
                or row.get("evaluation_format_valid") != receipt.get("format_valid")
            ):
                raise ValueError("Scored row differs from its reward evidence")
    if identities != set(originals):
        raise ValueError("Scored rows do not cover the reviewed edit publication")
    audit = ROOT / "evidence/RL" / manifest["run_id"] / "test-overlap-audit.jsonl"
    decisions = _read_jsonl(audit)
    if (
        len(decisions) != len(identities)
        or {item.get("candidate_id") for item in decisions} != identities
        or any(item.get("status") != "pass" for item in decisions)
    ):
        raise ValueError("Held-out overlap audit is incomplete or blocked")
    assessed, sft_rows, awr_rows = [], {split: [] for split in SPLITS}, {split: [] for split in SPLITS}
    for split in SPLITS:
        for row in rows[split]:
            if split == "train":
                verdict = _positive(row)
                assessed.append(verdict)
                if verdict["status"] == "pass":
                    sft_rows[split].append(
                        {
                            "task_id": row["task_id"],
                            "task_family_id": row["task_family_id"],
                            "skill_id": row["skill_id"],
                            "split": split,
                            "prompt": row["prompt"],
                            "completion": row["completion"],
                            "source_candidate_id": row["id"],
                            "supervision": True,
                            "qualification": "verified_downstream_reward_one",
                            "evaluation_path": verdict["evaluation_path"],
                        }
                    )
                if isinstance(row.get("completion"), str) and row["completion"].strip():
                    awr_rows[split].append({**row, "supervision": True})
                elif row.get("reward") is not None:
                    raise ValueError("Known train reward lacks a completion")
            else:
                sft_rows[split].append(_heldout(row))
                awr_rows[split].append(_heldout(row))
    sft_status = "completed" if sft_rows["train"] else "incomplete"
    awr_status = (
        "completed"
        if awr_rows["train"] and any(row.get("reward") is not None for row in awr_rows["train"])
        else "incomplete"
    )
    source = str(scored_dir.relative_to(ROOT))
    sft_manifest = {
        "schema": "ds-editor-sft-v3",
        "status": sft_status,
        "source_dataset": source,
        "counts": {split: len(sft_rows[split]) for split in SPLITS},
        "candidate_count": len(identities),
        "qualified_train_count": len(sft_rows["train"]),
        "qualified_train_by_skill": dict(Counter(row["skill_id"] for row in sft_rows["train"])),
        "rejected_count": sum(item["status"] == "rejected" for item in assessed),
        "unknown_count": sum(item["status"] == "unknown" for item in assessed),
        "heldout_prompt_count": len(sft_rows["validation"]) + len(sft_rows["test"]),
        "admission": SFT_ADMISSION,
    }
    awr_manifest = {
        "schema": "ds-editor-awr-v3",
        "status": awr_status,
        "source_scored_dataset": source,
        "admission": SFT_ADMISSION,
        "counts": {split: len(awr_rows[split]) for split in SPLITS},
        "known_train_rewards": sum(row.get("reward") is not None for row in awr_rows["train"]),
        "unknown_train_rewards": sum(row.get("reward") is None for row in awr_rows["train"]),
        "heldout_prompt_only": True,
    }
    _write_dataset(sft_dir, sft_manifest, sft_rows, assessed)
    _write_dataset(awr_dir, awr_manifest, awr_rows)
    return {
        "sft": sft_manifest,
        "awr": awr_manifest,
        "admission_reasons": dict(Counter(item["reason"] for item in assessed)),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scored-dir", type=Path, required=True)
    parser.add_argument("--sft-dir", type=Path, required=True)
    parser.add_argument("--awr-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(export_training_v3(args.scored_dir, args.sft_dir, args.awr_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
