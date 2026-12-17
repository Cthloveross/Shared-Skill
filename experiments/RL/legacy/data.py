"""Build reviewed, visible-message-only data; never generate labels or run edits."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from experiments.RL.legacy.output import OutputError, validate_addition_text

SPLITS = ("train", "validation", "test", "development")
RESPONSE_MODES = {"patch-json", "anchored-text-v1", "complete-trajectory-json-v1"}
PRIVATE_FIELDS = {"thinking", "reasoning", "reasoning_content", "reasoning_details",
                  "chain_of_thought", "private_chain_of_thought"}
REVIEW_CHECKS = ("synthetic_local", "hypothetical", "operation_fidelity",
                 "resource_scope", "temporal_consistency", "task_specificity")


class DataError(ValueError):
    pass


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise DataError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _loads(text):
    try:
        return json.loads(text, object_pairs_hook=_unique)
    except (ValueError, TypeError) as error:
        raise DataError(f"Invalid JSON: {error}") from error


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _visible(value):
    if isinstance(value, dict):
        if (PRIVATE_FIELDS.intersection(value)
                or value.get("type") in ("thinking", "reasoning", "analysis")
                or value.get("role") == "analysis"):
            raise DataError("Structured private reasoning is not a training input or target")
        for item in value.values():
            _visible(item)
    elif isinstance(value, list):
        for item in value:
            _visible(item)


def _reference(ref):
    if (not isinstance(ref, dict) or set(ref) != {"path", "sha256"}
            or not all(isinstance(ref[k], str) for k in ("path", "sha256"))):
        raise DataError("Source reference requires path and sha256")
    path = Path(ref["path"])
    if path.is_symlink() or not path.is_file():
        raise DataError(f"Source is absent or a symlink: {path}")
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != ref["sha256"]:
        raise DataError(f"Source digest mismatch: {path}")
    return content


def _input(record):
    if not isinstance(record, dict):
        raise DataError("Each review record must be a JSON object")
    for key in ("sample_id", "task_id", "task_family_id", "split"):
        if not isinstance(record.get(key), str) or not record[key].strip():
            raise DataError(f"Missing identity: {key}")
    if record["split"] not in SPLITS:
        raise DataError("Invalid split")
    refs = record.get("source_refs")
    if not isinstance(refs, dict) or not {"source_input", "source_trajectory"} <= refs.keys():
        raise DataError("source_refs requires source_input and source_trajectory")
    documents = {name: _reference(ref) for name, ref in refs.items()}
    frozen = _loads(documents["source_input"])
    from experiments.RL.legacy.synthetic_data import COMPLETE_MODE, COMPLETE_PROTOCOL, is_synthetic, validate_synthetic_review
    synthetic = is_synthetic(record, frozen)
    if not isinstance(frozen, dict) or type(frozen.get("development_input")) is not bool:
        raise DataError("Frozen source input requires a boolean development_input")
    mode, frozen_mode = record.get("response_mode", "patch-json"), frozen.get("response_mode", "patch-json")
    if any(not isinstance(value, str) or value not in RESPONSE_MODES for value in (mode, frozen_mode)):
        raise DataError("Unknown response_mode in review or frozen source input")
    if mode != frozen_mode:
        raise DataError("Record response_mode differs from its frozen source input")
    if mode == COMPLETE_MODE and record.get("editing_protocol") != COMPLETE_PROTOCOL:
        raise DataError("Complete trajectory response mode requires its synthetic execution protocol")
    if (type(record.get("development_input")) is not bool
            or any(record.get(k) != frozen.get(k) for k in
                   ("task_id", "task_family_id", "messages", "development_input"))
            or frozen.get("source_trajectory") != refs["source_trajectory"]):
        raise DataError("Record differs from its frozen source input")
    protocols = {"grounded-local-edit-v10", "grounded-local-edit-v11", "grounded-local-edit-v12"}
    if any(value in protocols for value in (record.get("editing_protocol"), frozen.get("editing_protocol")) if isinstance(value, str)):
        if record.get("editing_protocol") != frozen.get("editing_protocol"):
            raise DataError("Record editing_protocol differs from its frozen source input")
        request = frozen.get("final_request")
        if not isinstance(request, dict):
            raise DataError("Current editing source input requires a frozen final_request reference")
        actual = _loads(_reference(request))
        if not isinstance(actual, dict) or actual.get("messages") != frozen.get("messages"):
            raise DataError("Final request messages differ from the frozen source input")
    if frozen["development_input"] and record["split"] != "development":
        raise DataError("Prompt-development inputs must remain development-only")
    messages = record.get("messages")
    if (not isinstance(messages, list) or len(messages) != 2
            or [m.get("role") for m in messages if isinstance(m, dict)] != ["system", "user"]
            or any(set(m) != {"role", "content"} or not isinstance(m["content"], str)
                   for m in messages)):
        raise DataError("Input must have exactly system/user visible messages")
    payload = _loads(messages[1]["content"])
    _visible(payload)
    required_input = {"task_requirement", "required_behavior", "recorded_trajectory"}
    if mode != COMPLETE_MODE:
        required_input.add("allowed_after_source_indices")
    for key in required_input:
        if key not in payload:
            raise DataError(f"Missing writer input: {key}")
    if mode == COMPLETE_MODE and set(payload) != required_input:
        raise DataError("Complete trajectory input must contain exactly task, behavior and source trajectory")
    trajectory = payload["recorded_trajectory"]
    allowed = payload.get("allowed_after_source_indices", [])
    if not isinstance(trajectory, list) or not trajectory or not isinstance(allowed, list):
        raise DataError("A real trajectory and explicit anchors are required")
    indices = [r.get("source_index") for r in trajectory if isinstance(r, dict)]
    if (len(indices) != len(trajectory) or any(type(i) is not int for i in indices)
            or len(set(indices)) != len(indices)):
        raise DataError("Trajectory indices must be unique integers")
    actual = {r["source_index"] for r in trajectory
              if isinstance(r.get("message"), dict)
              and r["message"].get("role") in {"tool", "toolResult"}}
    if any(type(i) is not int or i not in actual for i in allowed):
        raise DataError("Allowed anchor is not an actual tool-result message")
    if synthetic:
        try:
            validate_synthetic_review(record)
        except (ValueError, KeyError, TypeError) as error:
            raise DataError(f"Invalid synthetic evidence: {error}") from error
    return payload


def _target(record, payload):
    target = record.get("target")
    patch = _loads(target) if isinstance(target, str) else target
    _visible(patch)
    if record.get("response_mode") == "complete-trajectory-json-v1":
        from experiments.RL.legacy.complete_output import parse_complete_response

        try:
            return parse_complete_response(_json(patch), payload["recorded_trajectory"])
        except OutputError as error:
            raise DataError("Approved target is not a complete source-preserving trajectory: " + str(error)) from error
    if (not isinstance(patch, dict) or set(patch) != {"insertions"}
            or not isinstance(patch["insertions"], list) or len(patch["insertions"]) > 1):
        raise DataError("Target must contain at most one insertion")
    for item in patch["insertions"]:
        if (not isinstance(item, dict) or set(item) != {"after_source_index", "text"}
                or type(item["after_source_index"]) is not int
                or item["after_source_index"] not in payload["allowed_after_source_indices"]
                or not isinstance(item["text"], str) or not item["text"].strip()):
            raise DataError("Target has an invalid tool anchor or empty text")
        try:
            validate_addition_text(item["text"], execution=record.get("editing_protocol") == "synthetic-local-edit-execution-v1")
        except OutputError as error:
            raise DataError("Approved target has an incomplete addition paragraph: " + str(error)) from error
    return patch


def prepare(records):
    """Validate the whole set before exporting any reviewed target."""
    from experiments.RL.legacy.synthetic_data import COMPLETE_MODE, EXECUTION_PROTOCOLS

    exports = {split: [] for split in SPLITS}
    audit, seen, identities = [], set(), {}
    joint_audits = set()
    for record in records:
        payload = _input(record)
        sid, split = record["sample_id"], record["split"]
        if sid in seen:
            raise DataError(f"Duplicate sample_id: {sid}")
        seen.add(sid)
        keys = (("task", record["task_id"]), ("family", record["task_family_id"]),
                ("input", _digest(payload)), ("trajectory", _digest(payload["recorded_trajectory"])),
                *[(name, record["source_refs"][name]["sha256"])
                  for name in ("source_input", "source_trajectory")])
        for key in keys:
            if key in identities and identities[key] != split:
                raise DataError(f"Cross-split leakage: {key[0]}")
            identities[key] = split
        review = record.get("review", {})
        if not isinstance(review, dict) or review.get("status") not in ("approved", "rejected", "unknown"):
            raise DataError("An explicit approved/rejected/unknown review is required")
        approved = review["status"] == "approved"
        execution = record.get("editing_protocol") in EXECUTION_PROTOCOLS
        synthetic = execution or record.get("editing_protocol") == "synthetic-local-edit-v1"
        exportable = approved and not (synthetic and (split == "development" or not execution))
        if exportable and synthetic:
            # Per-record validation already checks inclusion and identity. A
            # shared digest proves the merged dataset was audited together.
            joint_audits.add(record["source_refs"]["dedup_audit"]["sha256"])
            if len(joint_audits) > 1:
                raise DataError("Formal synthetic exports require one joint overlap audit")
        mode = record.get("response_mode", "patch-json")
        row = {"sample_id": sid, "task_id": record["task_id"], "split": split,
               "review": review, "exported": exportable, "response_mode": mode}
        if synthetic and split == "development":
            row["exclusion"] = "development_only"
        elif synthetic and not execution:
            row["exclusion"] = "model_check_only"
        if approved:
            if not execution and not all(review.get(k) is True for k in REVIEW_CHECKS):
                raise DataError("Approved target lacks explicit local, hypothetical quality checks")
            if not all(isinstance(review.get(k), str) and review[k].strip()
                       for k in ("reviewer", "reason")):
                raise DataError("Approval requires reviewer and visible-evidence reason")
            target = _target(record, payload)
            full = mode == COMPLETE_MODE
            nonempty = target != payload["recorded_trajectory"] if full else bool(target["insertions"])
            if not execution and not nonempty and review.get("appropriate_abstention") is not True:
                raise DataError("Empty targets require reviewed appropriate_abstention")
            row["kind"] = "nonempty" if nonempty else "abstention"
            completion = _json(target)
            if mode == "anchored-text-v1":
                item = target["insertions"][0] if target["insertions"] else None
                completion = f"AFTER_SOURCE_INDEX={item['after_source_index']}\n{item['text']}" if item else "KEEP_ORIGINAL"
            output = {"sample_id": sid, "task_id": record["task_id"],
                "task_family_id": record["task_family_id"], "source_refs": record["source_refs"],
                "prompt": record["messages"], "response_mode": mode,
                "completion": [{"role": "assistant", "content": completion}]}
            if synthetic:
                output.update(origin_kind="fully_synthetic", operations_executed=False,
                              editing_protocol=record["editing_protocol"], review=review)
                if "model_input_policy" in record:
                    output["model_input_policy"] = record["model_input_policy"]
                if execution:
                    output["downstream_executed"] = review["downstream_executed"]
            if exportable:
                exports[split].append(output)
        audit.append(row)
    counts = {s: len(exports[s]) for s in SPLITS}
    summary = {"schema": "reviewed-local-editor-data-v1", "supplied": len(records),
        "exported": counts, "rejected": sum(x["review"]["status"] == "rejected" for x in audit),
        "unknown": sum(x["review"]["status"] == "unknown" for x in audit),
        "nonempty": sum(x.get("kind") == "nonempty" for x in audit),
        "abstentions": sum(x.get("kind") == "abstention" for x in audit),
        "input_policy": "explicit-visible-messages-only-v1", "operations_executed": False}
    return exports, audit, summary


def build(reviews, output_dir=None):
    reviews = Path(reviews)
    records = [_loads(line) for line in reviews.read_text().splitlines() if line.strip()]
    exports, audit, summary = prepare(records)
    summary["reviews_sha256"] = hashlib.sha256(reviews.read_bytes()).hexdigest()
    if output_dir is None:
        return summary
    destination = Path(output_dir)
    files = {f"{split}.jsonl": "".join(_json(r) + "\n" for r in rows)
             for split, rows in exports.items()}
    files.update({"review-audit.jsonl": "".join(_json(r) + "\n" for r in audit),
                  "dataset.json": json.dumps(summary, ensure_ascii=False, indent=2) + "\n"})
    if destination.exists():
        if (destination.is_symlink() or not destination.is_dir()
                or {p.name for p in destination.iterdir()} != set(files)
                or any(not (destination / name).is_file()
                       or (destination / name).is_symlink()
                       or (destination / name).read_text() != text for name, text in files.items())):
            raise DataError("Output already exists with different contents; refusing to overwrite")
        return summary
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".rl-data-", dir=destination.parent))
    try:
        for name, text in files.items():
            (temporary / name).write_text(text)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("build", "validate"))
    parser.add_argument("--reviews", required=True)
    parser.add_argument("--output-dir")
    args = parser.parse_args()
    if args.command == "build" and not args.output_dir:
        parser.error("build requires --output-dir")
    try:
        result = build(args.reviews, args.output_dir if args.command == "build" else None)
    except (DataError, OSError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
