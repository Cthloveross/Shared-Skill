"""Quarantine v2 tasks that repeat held-out benchmark user requests.

Held-out text is read only in this audit. It is never returned, serialized, or
passed to task authoring, editing, or model prompts.
"""

from __future__ import annotations

import argparse
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
BENCHMARK = ROOT / "datasets/wildclawbench"


def _normalize(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold().replace("_", " ")
    return " ".join(re.sub(r"[^\w]+", " ", value).split())


def _grams(value: str, size: int) -> set[str]:
    return {value[index:index + size] for index in range(len(value) - size + 1)}


def _near_duplicate(left: str, right: str) -> bool:
    """Use a high overlap threshold; topical similarity alone does not count."""
    if left == right:
        return True
    if min(len(left), len(right)) < 120 or min(len(left), len(right)) / max(len(left), len(right)) < 0.68:
        return False
    left_chars, right_chars = _grams(left, 5), _grams(right, 5)
    if len(left_chars & right_chars) / min(len(left_chars), len(right_chars)) < 0.86:
        return False
    left_words, right_words = _grams(" ".join(left.split()), 12), _grams(" ".join(right.split()), 12)
    return bool(left_words and right_words and
                len(left_words & right_words) / min(len(left_words), len(right_words)) >= 0.82)


def _heldout_requests() -> list[str]:
    requests = []
    official = sorted((BENCHMARK / "tasks").glob("*/*.md"))
    control = sorted((BENCHMARK / "user-tasks/control-user").glob("*/*.md"))
    if not official or not control:
        raise FileNotFoundError("Held-out benchmark task corpus is unavailable")
    for path in official:
        match = re.search(r"^## Prompt\s*\n(.*?)(?=^## |\Z)", path.read_text(), re.M | re.S)
        if match is None:
            raise ValueError("A held-out task lacks its user-request section")
        requests.append(match.group(1))
    requests.extend(path.read_text() for path in control)
    for directory in ("user-paraphrases", "user-tasks"):
        variants = json.loads((BENCHMARK / directory / "task-variants.json").read_text())
        for task in variants["tasks"]:
            requests.append(task["canonical_prompt"])
            requests.extend(item["prompt"] for item in task["variants"])
    normalized = [_normalize(item) for item in requests]
    if any(not item for item in normalized):
        raise ValueError("A held-out user request is empty")
    return list(dict.fromkeys(normalized))


def _read_task_request(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Task evidence path is absent")
    path = Path(value)
    path = (path if path.is_absolute() else ROOT / path).resolve()
    if not (path.is_relative_to(ROOT / "datasets/synthetic") or
            path.is_relative_to(ROOT / "evidence")):
        raise ValueError("Task evidence path is outside permitted data")
    task = json.loads(path.read_text())
    request = task.get("user_request")
    if not isinstance(request, str) or not request.strip():
        raise ValueError("Task request is unavailable")
    return _normalize(request)


def _followup_path(row: dict) -> object:
    value = row.get("evaluation_path")
    if not isinstance(value, str) or not value:
        raise ValueError("Reward receipt is unavailable")
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT / "evidence"):
        raise ValueError("Reward receipt is outside evidence")
    receipt = json.loads(path.read_text())
    if receipt.get("candidate_id") != row.get("id") or receipt.get("task_id") != row.get("task_id"):
        raise ValueError("Reward receipt does not match candidate")
    return receipt.get("followup_task_path")


def audit_rows(rows: list[dict], output: Path) -> dict:
    """Write only candidate ID, status, and reason class to isolated evidence."""
    output = Path(output).resolve()
    if not output.is_relative_to(ROOT / "evidence"):
        raise ValueError("Audit output must be under evidence/")
    heldout = _heldout_requests()
    verdicts, seen = [], set()
    for row in rows:
        candidate_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(candidate_id, str) or not candidate_id or candidate_id in seen:
            raise ValueError("Scored candidates need unique IDs for overlap audit")
        seen.add(candidate_id)
        try:
            requests = (_read_task_request(row.get("source_task_path")),
                        _read_task_request(_followup_path(row)))
        except (FileNotFoundError, ValueError, json.JSONDecodeError, TypeError, KeyError):
            verdicts.append({"candidate_id": candidate_id, "status": "unknown",
                             "reason": "candidate_evidence_unavailable"})
            continue
        if any(request in heldout for request in requests):
            verdicts.append({"candidate_id": candidate_id, "status": "quarantine",
                             "reason": "exact_test_overlap"})
        elif any(_near_duplicate(request, reference) for request in requests for reference in heldout):
            verdicts.append({"candidate_id": candidate_id, "status": "quarantine",
                             "reason": "near_test_overlap"})
        else:
            verdicts.append({"candidate_id": candidate_id, "status": "pass", "reason": "clear"})
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.write_text("".join(json.dumps(item) + "\n" for item in verdicts))
    temporary.replace(output)
    counts = Counter(item["status"] for item in verdicts)
    return {"status": "pass" if counts["quarantine"] == counts["unknown"] == 0 else "blocked",
            "count": len(verdicts), "counts": dict(counts)}


def audit_scored(scored_dir: Path, output: Path) -> dict:
    scored_dir = Path(scored_dir)
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if manifest.get("schema") != "ds-editor-scored-v2" or manifest.get("status") != "completed":
        raise ValueError("Overlap audit requires a completed v2 scored dataset")
    rows = []
    for split in ("train", "validation", "test"):
        part = [json.loads(line) for line in (scored_dir / f"{split}.jsonl").read_text().splitlines()]
        if len(part) != manifest["counts"][split] or any(row.get("split") != split for row in part):
            raise ValueError("Scored split disagrees with its manifest")
        rows.extend(part)
    return audit_rows(rows, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scored-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(audit_scored(args.scored_dir, args.output)))


if __name__ == "__main__":
    main()
