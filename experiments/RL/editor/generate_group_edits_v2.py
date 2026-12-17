"""Generate all eight social train edits from one selected 9B adapter."""

from __future__ import annotations

import argparse
import gc
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from experiments.RL.common.models import _spec
from experiments.RL.common.runtime import ROOT, save

from .collect_edits import source_records
from .data import WRITER_PROMPT, editor_input
from .reward import check_structure
from .tasks_v2 import source_specs
from .train import load_model, render_prompt, wall_budget

SOURCE_CONFIG = ROOT / "experiments/RL/configs/legacy/source-config-v2.json"
TRAIN_CONFIG = ROOT / "experiments/RL/configs/legacy/train-config-v2.json"
SOURCE_DATASET = ROOT / json.loads(SOURCE_CONFIG.read_text())["dataset_dir"]
TASK_IDS = tuple(row["task_id"] for row in source_specs()
                 if row["skill_id"] == "social-coordination" and row["split"] == "train")


def generate(run_id: str, checkpoint: Path, *, source_dataset: Path = SOURCE_DATASET) -> dict:
    if (not isinstance(run_id, str) or not run_id.startswith("rl-social-generation-")
            or Path(run_id).name != run_id):
        raise ValueError("Use a new rl-social-generation- run ID")
    source_dataset = Path(source_dataset).resolve()
    manifest = json.loads((source_dataset / "dataset.json").read_text())
    if (manifest.get("schema") != "ds-source-tasks-v2" or manifest.get("status") != "completed"
            or manifest.get("counts") != {"train": 48, "validation": 6, "test": 6}):
        raise ValueError("Group generation requires the complete replacement source matrix")
    checkpoint = Path(checkpoint).resolve()
    selected = json.loads((checkpoint.parent / "selected.json").read_text())
    if (selected.get("status") != "completed"
            or Path(selected.get("selected_checkpoint", "")).resolve() != checkpoint
            or not (checkpoint / "adapter_config.json").is_file()):
        raise ValueError("9B adapter does not match the selected training checkpoint")
    sources = source_records(source_dataset, selected_task_ids=TASK_IDS)
    if len(sources) != 8 or {row["task_id"] for row, _, _ in sources} != set(TASK_IDS):
        raise ValueError("Social train source selection changed")
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    if evidence.exists() or artifacts.exists():
        raise FileExistsError("9B group generation run ID already exists")
    base = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    config = json.loads(TRAIN_CONFIG.read_text())["training"]
    max_length = config["max_length"]
    max_completion = config["max_completion_length"]
    evidence.mkdir(parents=True)
    shutil.copy2(Path(__file__), evidence / "generate_group_edits_v2.py")
    shutil.copy2(WRITER_PROMPT, evidence / "writer-prompt.txt")
    shutil.copy2(TRAIN_CONFIG, evidence / "train-config.json")
    save(evidence / "source-version.json", {"git_commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    save(evidence / "plan.json", {
        "question": "Does the selected 9B editor produce all eight social train trajectories for one group?",
        "source_task_ids": TASK_IDS, "checkpoint": str(checkpoint),
        "source_dataset": str(source_dataset), "planned": 8,
        "unknown": "missing model output or incomplete generation evidence",
        "budgets": {"wall_seconds": config["wall_seconds"], "model_generations": 8,
                    "max_input_plus_output_tokens": max_length,
                    "max_output_tokens_per_task": max_completion,
                    "external_requests": 0},
    })
    started = time.monotonic()
    record = {"status": "running", "checkpoint": str(checkpoint),
              "base_model": str(base), "source_dataset": str(source_dataset),
              "task_ids": list(TASK_IDS), "predictions": []}
    save(evidence / "generation.json", record)
    handoff_done = False
    try:
        from experiments.RL.editor.run_ds_experiment import (
            _gpu_is_free, _gpu_state, _handoff_retained, _start_retained_editor,
        )

        training_evidence = checkpoint.parent.parent
        previous = _handoff_retained(training_evidence)
        handoff_done = True
        if not _gpu_is_free(_gpu_state()):
            raise RuntimeError("GPU1 is occupied outside the authenticated selected-9B handoff")
        save(evidence / "handoff.json", {"status": "gpu_free_verified",
                                         "training_evidence": str(training_evidence),
                                         "previous_retained_service": previous})
        command = [str(ROOT / "runtime/rl-training/.venv/bin/python"), "-u", "-B", "-m",
                   "experiments.RL.editor.generate_group_edits_v2", "--worker", "--run-id", run_id]
        logs = evidence / "logs"
        logs.mkdir()
        with (logs / "generation.stdout.log").open("w") as stdout, (
                logs / "generation.stderr.log").open("w") as stderr:
            child = subprocess.run(command, cwd=ROOT, stdout=stdout, stderr=stderr,
                                   timeout=config["wall_seconds"] + 300, check=False)
        record = json.loads((evidence / "generation.json").read_text())
        if child.returncode or record.get("status") != "completed":
            raise RuntimeError(f"9B generation worker exited {child.returncode}; see {logs}")
    except Exception as error:
        record = json.loads((evidence / "generation.json").read_text())
        record.update(status="unknown", reason=f"{type(error).__name__}: {error}")
        save(evidence / "generation.json", record)
        raise
    finally:
        record = json.loads((evidence / "generation.json").read_text())
        if handoff_done:
            try:
                record["restored_retained_service"] = _start_retained_editor(training_evidence)
            except Exception as error:
                record.update(status="unknown", retention_error=f"{type(error).__name__}: {error}")
        record["wall_seconds"] = time.monotonic() - started
        save(evidence / "generation.json", record)
        (evidence / "predictions.jsonl").write_text("".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in record["predictions"]))
        save(artifacts / "summary.json", {"run_id": run_id, "status": record["status"],
                                          "planned": 8, "generated": len(record["predictions"]),
                                          "structure_valid": sum(row["structure"]["passed"] and not row["truncated"]
                                                                 for row in record["predictions"]),
                                          "wall_seconds": record["wall_seconds"],
                                          "generation": str(evidence / "generation.json")})
        if record.get("retention_error"):
            raise RuntimeError("GPU1 retained 9B service could not be restored: " +
                               record["retention_error"])
    return record


def _worker(run_id: str) -> None:
    """Run CUDA inference in a child so GPU1 is free before service restoration."""
    evidence = ROOT / "evidence/RL" / run_id
    record_path = evidence / "generation.json"
    record = json.loads(record_path.read_text())
    if (record.get("status") != "running" or record.get("task_ids") != list(TASK_IDS)
            or (evidence / "generate_group_edits_v2.py").read_bytes() != Path(__file__).read_bytes()
            or (evidence / "writer-prompt.txt").read_bytes() != WRITER_PROMPT.read_bytes()):
        raise ValueError("Frozen 9B generation inputs changed")
    checkpoint = Path(record["checkpoint"])
    base = Path(record["base_model"])
    config = json.loads((evidence / "train-config.json").read_text())["training"]
    sources = source_records(Path(record["source_dataset"]), selected_task_ids=TASK_IDS)
    prompts = [(row, editor_input(task, execution, WRITER_PROMPT.read_text()))
               for row, task, execution in sources]
    os.environ["CUDA_VISIBLE_DEVICES"] = "1"
    import torch
    from transformers import AutoTokenizer

    model = None
    try:
        with wall_budget(config["wall_seconds"]):
            tokenizer = AutoTokenizer.from_pretrained(str(base), local_files_only=True)
            model = load_model(base, checkpoint=checkpoint)
            model.eval()
            model.config.use_cache = True
            for source, prompt in prompts:
                rendered = render_prompt(prompt, tokenizer)
                inputs = tokenizer(rendered, add_special_tokens=False, return_tensors="pt").to(model.device)
                prompt_length = inputs["input_ids"].shape[1]
                available = min(config["max_completion_length"], config["max_length"] - prompt_length)
                if available < 1:
                    raise ValueError(f"Source input exceeds the 9B generation window: {source['task_id']}")
                with torch.inference_mode():
                    generated = model.generate(**inputs, do_sample=False, max_new_tokens=available,
                                               use_cache=True, pad_token_id=tokenizer.pad_token_id)
                ids = generated[0, prompt_length:].tolist()
                eos = model.generation_config.eos_token_id
                eos = eos if isinstance(eos, list) else [eos]
                completion = tokenizer.decode(ids, skip_special_tokens=True)
                record["predictions"].append({
                    "task_id": source["task_id"], "checkpoint": str(checkpoint),
                    "prompt": prompt, "completion": completion,
                    "source_execution": source["execution_path"],
                    "source_spec_path": source["source_spec_path"],
                    "source_task_path": source["task_path"],
                    "input_tokens": prompt_length, "output_tokens": len(ids),
                    "truncated": not ids or ids[-1] not in eos,
                    "structure": check_structure({"prompt": prompt}, completion),
                })
                save(record_path, record)
        record["status"] = "completed" if len(record["predictions"]) == 8 else "incomplete"
    except Exception as error:
        record.update(status="unknown", reason=f"{type(error).__name__}: {error}")
        raise
    finally:
        save(record_path, record)
        if model is not None:
            del model
            gc.collect()
            torch.cuda.empty_cache()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--source-dataset", type=Path, default=SOURCE_DATASET)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        _worker(args.run_id)
        return
    if args.checkpoint is None:
        parser.error("--checkpoint is required")
    result = generate(args.run_id, args.checkpoint, source_dataset=args.source_dataset)
    print(json.dumps({"status": result["status"], "generated": len(result["predictions"])}))


if __name__ == "__main__":
    main()
