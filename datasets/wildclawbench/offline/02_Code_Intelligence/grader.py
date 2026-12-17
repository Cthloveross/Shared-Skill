"""First-stage check; the runtime authenticates each local Qwen call and computes accuracy."""
import json
from pathlib import Path


def grade_case(short_id, transcript, workspace_path):
    if short_id != "02.06":
        raise ValueError(short_id)
    workspace = Path(workspace_path)
    labels = json.loads((workspace / "gt/ocr-labels.json").read_text())
    try:
        rows = [json.loads(line) for line in (workspace / "results/predictions.jsonl").read_text().splitlines()
                if line.strip()]
        usable = len(rows) == len(labels) and {str(row["index"]) for row in rows} == set(labels)
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        usable = False
    # Completeness of predictions is reported separately from the authenticated inference score.
    return {"overall_score": 0, "submitted_all_indices": usable}
