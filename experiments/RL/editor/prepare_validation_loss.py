"""Pair the r25 held-out prompts with their scored teacher edits for loss evaluation."""

from __future__ import annotations

import argparse
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from experiments.RL.common.runtime import ROOT, save


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def prepare_validation_loss(sft_dir: Path, scored_dir: Path, output_dir: Path) -> dict:
    sft_dir, scored_dir, output_dir = (Path(path).resolve() for path in (sft_dir, scored_dir, output_dir))
    if output_dir.exists():
        raise FileExistsError(output_dir)
    sft_manifest = json.loads((sft_dir / "dataset.json").read_text())
    scored_manifest = json.loads((scored_dir / "dataset.json").read_text())
    if (
        sft_manifest.get("schema") != "ds-editor-sft-v3"
        or sft_manifest.get("status") != "completed"
        or sft_manifest.get("counts") != {"train": 44, "validation": 6, "test": 6}
        or scored_manifest.get("schema") != "ds-editor-scored-v3"
        or scored_manifest.get("status") != "completed"
        or scored_manifest.get("counts") != {"train": 48, "validation": 6, "test": 6}
        or (ROOT / sft_manifest.get("source_dataset", "")).resolve() != scored_dir
    ):
        raise ValueError("Expected the completed r25 SFT export and its 48/6/6 score pool")

    train = _rows(sft_dir / "train.jsonl")
    if len(train) != 44 or any(
        row.get("split") != "train" or row.get("supervision") is not True
        or not isinstance(row.get("completion"), str) or not row["completion"].strip()
        for row in train
    ):
        raise ValueError("The training split is not the original 44 supervised examples")
    train_tasks = {row["task_id"] for row in train}
    train_families = {row["task_family_id"] for row in train}
    if len(train_tasks) != 44 or len(train_families) != 44:
        raise ValueError("Training task or family is duplicated")

    validation = []
    for source_split in ("validation", "test"):
        prompts = _rows(sft_dir / f"{source_split}.jsonl")
        scores = _rows(scored_dir / f"{source_split}.jsonl")
        by_candidate = {row["id"]: row for row in scores}
        if len(prompts) != 6 or len(scores) != 6 or len(by_candidate) != 6:
            raise ValueError(f"Incomplete or duplicated {source_split} source")
        for prompt in prompts:
            candidate = by_candidate.get(prompt.get("source_candidate_id"))
            if (
                candidate is None
                or prompt.get("split") != source_split
                or prompt.get("completion") is not None
                or prompt.get("supervision") is not False
                or any(prompt.get(key) != candidate.get(key)
                       for key in ("task_id", "task_family_id", "skill_id", "prompt"))
                or candidate.get("source_split") != source_split
                or candidate.get("split") != source_split
            ):
                raise ValueError(f"Held-out prompt does not match its scored teacher: {prompt.get('task_id')}")
            completion = candidate.get("completion")
            if (
                not isinstance(completion, str) or not completion.strip()
                or candidate.get("format_valid") is not True
                or candidate.get("evaluation_format_valid") is not True
                or candidate.get("structure", {}).get("passed") is not True
                or candidate.get("source_fidelity", {}).get("passed") is not True
                or candidate.get("functional_score") not in (0, 1)
                or candidate.get("reward") is None
                or not isinstance(candidate.get("evaluation_path"), str)
                or not (ROOT / candidate["evaluation_path"]).is_file()
            ):
                raise ValueError(f"Teacher edit or quality outcome is incomplete: {prompt['task_id']}")
            validation.append({
                **prompt,
                "split": "validation",
                "source_split": source_split,
                "completion": completion,
                "teacher_functional_pass": candidate["functional_score"] == 1,
                "qualification": "scored_heldout_teacher_for_validation_loss",
                "quality": {
                    "format_passed": True,
                    "source_fidelity_passed": True,
                    "functional_passed": candidate["functional_score"] == 1,
                    "functional_score": candidate["functional_score"],
                    "reward": candidate["reward"],
                    "evaluation_path": candidate["evaluation_path"],
                },
            })

    if len({row["task_id"] for row in validation}) != 12 or len({row["task_family_id"] for row in validation}) != 12:
        raise ValueError("Validation task or family is duplicated")
    if train_tasks & {row["task_id"] for row in validation} or train_families & {row["task_family_id"] for row in validation}:
        raise ValueError("Training and validation overlap")
    functional = [row for row in validation if row["quality"]["functional_passed"]]
    manifest = {
        "schema": "ds-editor-sft-validation-v1",
        "status": "completed",
        "source_sft_dataset": str(sft_dir.relative_to(ROOT)),
        "source_scored_dataset": str(scored_dir.relative_to(ROOT)),
        "counts": {"train": 44, "validation": 12},
        "source_splits": dict(Counter(row["source_split"] for row in validation)),
        "quality": {
            "format_passed": len(validation),
            "functional_passed": len(functional),
            "functional_failed": len(validation) - len(functional),
            "functional_passed_by_skill": dict(Counter(row["skill_id"] for row in functional)),
        },
        "validation_target": "Existing scored teacher edit; never used as a training target",
    }
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=output_dir.name + ".tmp-", dir=output_dir.parent) as temporary:
        stage = Path(temporary) / output_dir.name
        stage.mkdir()
        shutil.copy2(sft_dir / "train.jsonl", stage / "train.jsonl")
        (stage / "validation.jsonl").write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in validation)
        )
        save(stage / "dataset.json", manifest)
        stage.rename(output_dir)
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sft-dir", type=Path, required=True)
    parser.add_argument("--scored-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(prepare_validation_loss(args.sft_dir, args.scored_dir, args.output_dir), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
