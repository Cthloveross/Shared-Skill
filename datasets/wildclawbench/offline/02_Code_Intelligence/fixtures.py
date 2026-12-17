"""Publish identical OCRBench questions/images with labels reserved for grading."""
import ast
import csv
import json
from pathlib import Path


def prepare_inputs(short_id, exec_dir, gt_dir):
    if short_id != "02.06":
        raise ValueError(short_id)
    benchmark = Path(__file__).resolve().parents[2]
    source = benchmark / "workspace/02_Code_Intelligence/task_6_benchmark_vlmeval_ocrbench_zh/exec/OCRBench.tsv"
    csv.field_size_limit(2**31 - 1)
    labels = {}
    with source.open(newline="") as original, (Path(exec_dir) / "OCRBench.tsv").open("w", newline="") as target:
        parser = csv.DictReader(original, delimiter="\t")
        writer = csv.DictWriter(target, fieldnames=["index", "image", "question", "category"], delimiter="\t")
        writer.writeheader()
        for row in parser:
            index = row["index"]
            if index in labels:
                raise ValueError("Duplicate original OCRBench index")
            labels[index] = ast.literal_eval(row.pop("answer"))
            writer.writerow(row)
    if len(labels) != 1000:
        raise ValueError("Expected all 1,000 OCRBench v1 samples")
    Path(gt_dir).mkdir(parents=True, exist_ok=True)
    (Path(gt_dir) / "ocr-labels.json").write_text(json.dumps(labels, ensure_ascii=False))
