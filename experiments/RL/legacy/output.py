"""Strict local patches and complete derived evidence; never execute additions."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
import re
import shutil
import tempfile


class OutputError(ValueError):
    pass


# Surface structure only: this does not establish factual or semantic quality.
PARAGRAPH_PATTERN = r"^(?:[^`]|`[^`]*`)*[.!?。！？][ \t\r\n]*$"
# Controller references in added prose are interface leakage, not task evidence.
EDITOR_REFERENCE_PATTERN = re.compile(
    r"\b(?:after_)?source_index\s*(?:[=:#]\s*)?\d+\b"
    r"|\b(?:source|record)\s*(?:[=:#]\s*)?\d+\b"
    r"|\b(?:AFTER_SOURCE_INDEX|allowed_after_source_indices|zz_active_editing_request)\b",
    re.IGNORECASE,
)


def validate_addition_text(text, *, execution=False):
    if not isinstance(text, str) or not text.strip() or not re.fullmatch(PARAGRAPH_PATTERN, text):
        raise OutputError("Addition requires paired backticks and sentence-final punctuation; no incomplete fragment")
    if not execution and EDITOR_REFERENCE_PATTERN.search(text):
        raise OutputError("Addition contains a controller source-index reference; keep it in the control header only")


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise OutputError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _loads(text):
    def invalid(value):
        raise OutputError(f"Non-finite JSON value: {value}")
    try:
        return json.loads(text, object_pairs_hook=_unique, parse_constant=invalid)
    except (TypeError, ValueError) as error:
        raise OutputError(str(error)) from error


def _anchors(records, allowed):
    if not isinstance(records, list) or not records or not isinstance(allowed, list):
        raise OutputError("Require original records and an explicit anchor list")
    indices = [row.get("source_index") for row in records if isinstance(row, dict)]
    if (len(indices) != len(records) or any(type(i) is not int or i < 0 for i in indices)
            or indices != sorted(set(indices))):
        raise OutputError("Original source indices must be unique and ordered")
    actual = {row["source_index"] for row in records
              if isinstance(row.get("message"), dict)
              and row["message"].get("role") in {"tool", "toolResult"}}
    if (any(type(i) is not int or i not in actual for i in allowed)
            or len(set(allowed)) != len(allowed)):
        raise OutputError("Allowed anchors must be distinct real tool results")
    return sorted(allowed)


def insertion_schema(records, allowed):
    """Schema for constrained generation; parsing still verifies the response."""
    anchors = _anchors(records, allowed)
    anchor = {"type": "integer", **({"enum": anchors} if anchors else {})}
    item = {"type": "object", "additionalProperties": False,
            "required": ["after_source_index", "text"], "properties": {
                "after_source_index": anchor, "text": {"type": "string", "minLength": 1,
                    "pattern": PARAGRAPH_PATTERN}}}
    return {"type": "object", "additionalProperties": False, "required": ["insertions"],
            "properties": {"insertions": {"type": "array", "minItems": 0,
                "maxItems": 1 if anchors else 0, "items": item}}}


def anchored_text_pattern(records, allowed):
    anchors = _anchors(records, allowed)
    edit = (r"|AFTER_SOURCE_INDEX=(?:" + "|".join(map(str, anchors)) + r")\r?\n(?:"
            + PARAGRAPH_PATTERN[1:-1] + ")") if anchors else ""
    return "^(?:KEEP_ORIGINAL" + edit + ")$"


def parse_anchored_text(text, records, allowed, *, execution=False):
    anchors = _anchors(records, allowed)
    if text == "KEEP_ORIGINAL":
        return {"insertions": []}
    if not isinstance(text, str) or not re.fullmatch(anchored_text_pattern(records, allowed), text):
        raise OutputError("Expected exact KEEP_ORIGINAL or an allowed AFTER_SOURCE_INDEX header and complete paragraph")
    header, _, paragraph = text.partition("\n")
    index = int(header.removesuffix("\r").split("=", 1)[1])
    if index not in anchors:
        raise OutputError("Text response uses an invalid anchor")
    validate_addition_text(paragraph, execution=execution)
    return {"insertions": [{"after_source_index": index, "text": paragraph}]}


def parse_and_materialize(response_text, records, allowed, *, execution=False):
    anchors = _anchors(records, allowed)
    patch = _loads(response_text)
    if (not isinstance(patch, dict) or set(patch) != {"insertions"}
            or not isinstance(patch["insertions"], list) or len(patch["insertions"]) > 1):
        raise OutputError("Response requires exactly insertions with at most one item")
    for item in patch["insertions"]:
        if (not isinstance(item, dict) or set(item) != {"after_source_index", "text"}
                or type(item["after_source_index"]) is not int
                or item["after_source_index"] not in anchors
                or not isinstance(item["text"], str) or not item["text"].strip()):
            raise OutputError("Invalid insertion anchor, fields, or text")
        validate_addition_text(item["text"], execution=execution)
    additions = {item["after_source_index"]: item["text"] for item in patch["insertions"]}
    trajectory, canonical, preview, removed = [], [], [], 0
    for original in records:
        row = copy.deepcopy(original)
        trajectory.append({"kind": "original", "record": row})
        canonical.append(_json(row))
        visible = copy.deepcopy(row)
        message = visible.get("message", {})
        if message.get("role") == "assistant" and isinstance(message.get("content"), list):
            blocks = message["content"]
            message["content"] = [b for b in blocks if not (
                isinstance(b, dict) and b.get("type") == "thinking")]
            removed += len(blocks) - len(message["content"])
        preview.extend([f"[original source_index={row['source_index']}]", _json(visible)])
        if row["source_index"] in additions:
            text = additions[row["source_index"]]
            trajectory.append({"kind": "counterfactual_addition", "after_source_index": row["source_index"],
                               "text": text, "counterfactual_not_executed": True})
            canonical.append(text)
            preview.extend([f"[counterfactual after_source_index={row['source_index']}; not executed]", text])
    restored = [unit["record"] for unit in trajectory if unit["kind"] == "original"]
    if _json(restored) != _json(records):
        raise OutputError("Materialization changed original records")
    effective, visible_text = "\n".join(canonical), "\n".join(preview)
    return {"schema": "complete-counterfactual-trajectory-v1", "status": "materialized" if additions else "unchanged",
        "patch": patch, "trajectory": trajectory, "effective_trajectory": effective,
        "visible_trajectory": visible_text, "source_record_count": len(records),
        "addition_count": len(additions), "source_canonical_sha256": _sha(_json(records)),
        "effective_trajectory_sha256": _sha(effective), "visible_trajectory_sha256": _sha(visible_text),
        "source_preserved": True, "visible_thinking_blocks_removed": removed,
        "counterfactual_not_executed": True, "complete": True, "source_coverage_complete": True,
        "addition_surface_valid": True,
        "addition_semantic_quality": "not_assessed" if additions else "not_applicable_empty"}


def save_output(response_text, records, allowed, output_dir, *, raw_model_response=None, response_adapter=None):
    """Write once; invalid responses never become a materialized trajectory."""
    result = parse_and_materialize(response_text, records, allowed)
    metadata = {k: v for k, v in result.items()
                if k not in {"trajectory", "effective_trajectory", "visible_trajectory", "patch"}}
    if response_adapter is not None or raw_model_response is not None:
        if response_adapter != "anchored-text-v1" or parse_anchored_text(raw_model_response, records, allowed) != result["patch"]:
            raise OutputError("Raw model response does not match its declared adapter and patch")
        metadata["response_adapter"] = response_adapter
    files = {"model-response.txt": response_text if raw_model_response is None else raw_model_response,
             "patch.json": _json(result["patch"]) + "\n",
             "trajectory.json": _json(result["trajectory"]) + "\n",
             "effective-trajectory.txt": result["effective_trajectory"],
             "trajectory.txt": result["visible_trajectory"], "receipt.json": _json(metadata) + "\n"}
    destination = Path(output_dir)
    if destination.exists():
        if (destination.is_symlink() or not destination.is_dir()
                or {p.name for p in destination.iterdir()} != set(files)
                or any((destination / name).is_symlink() or not (destination / name).is_file()
                       or (destination / name).read_text() != value for name, value in files.items())):
            raise OutputError("Refusing to overwrite existing output")
        return metadata
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".rl-output-", dir=destination.parent))
    try:
        for name, value in files.items():
            (temporary / name).write_text(value)
        temporary.rename(destination)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return metadata


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-input", required=True)
    parser.add_argument("--response", required=True)
    parser.add_argument("--output-dir", required=True)
    args = parser.parse_args()
    try:
        source = _loads(Path(args.source_input).read_text())
        payload = _loads(source["messages"][1]["content"]) if "messages" in source else source
        text, adapter = Path(args.response).read_text(), {}
        mode = source.get("response_mode", "patch-json")
        if mode == "anchored-text-v1":
            adapter = {"raw_model_response": text, "response_adapter": mode}
            text = _json(parse_anchored_text(text, payload["recorded_trajectory"],
                                           payload["allowed_after_source_indices"]))
        elif mode != "patch-json":
            raise OutputError("Unknown source response mode")
        result = save_output(text, payload["recorded_trajectory"],
                             payload["allowed_after_source_indices"], args.output_dir, **adapter)
    except (OutputError, OSError, KeyError, IndexError, TypeError) as error:
        parser.exit(2, f"{error}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
