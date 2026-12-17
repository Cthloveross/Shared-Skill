"""Prepare reward-grounded v2 data and train 9B SFT then offline AWR."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path

from experiments.RL.common import local_backend
from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.runtime import ROOT, save

from .admission_v2 import _require_completed_source, _require_scored_candidate_snapshot, export_sft_from_scored
from .evaluate import evaluate_checkpoint
from .score_ds_v2 import read_scored
from .score_ds_v2 import score as score_candidates
from .train import _tokens, load_rows, prepare_sft_row, render_prompt, run_training, training_settings, wall_budget

SPLITS = ("train", "validation", "test")
EXPECTED = {"train": 48, "validation": 6, "test": 6}
CONFIG = ROOT / "experiments/RL/configs/legacy/train-config-v2.json"
TRAIN_PYTHON = ROOT / "runtime/rl-training/.venv/bin/python"


def _run_child(command: list[str], log_path: Path, *, timeout: int) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as stream:
        try:
            result = subprocess.run(command, cwd=ROOT, stdout=stream, stderr=subprocess.STDOUT,
                                    timeout=timeout, check=False)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f"Stage exceeded {timeout}s; see {log_path}") from error
    if result.returncode:
        raise RuntimeError(f"Stage exited {result.returncode}; see {log_path}")


def _resident_gemma_status_paths(evidence_root: Path) -> list[Path]:
    return sorted({*evidence_root.glob("*/resident-gemma/status.json"),
                   *evidence_root.glob("*/resident-cycle-*/resident-gemma/status.json")})


def _handoff_resident_gemma() -> None:
    """Gracefully stop only the authenticated v2 Gemma controller before 9B training."""
    from .run_ds_experiment import _gpu_is_free, _gpu_state, _owned_descendant, _port_is_free

    spec = _spec("evolver", "Gemma-4-31B-it")
    active = []
    for status_path in _resident_gemma_status_paths(ROOT / "evidence/RL"):
        record = json.loads(status_path.read_text())
        if record.get("status") != "ready":
            continue
        identity_path = status_path.parent / "backend/identity.json"
        if not identity_path.is_file():
            continue
        identity = json.loads(identity_path.read_text())
        if (record.get("pid") == identity.get("pid")
                and record.get("model_id") == spec["model_id"]
                and record.get("revision") == spec["revision"]
                and record.get("base_url") == local_backend.base_url(spec)
                and local_backend._owned(identity)):
            active.append((status_path, identity))
    if not active:
        if not _gpu_is_free(_gpu_state()) or not _port_is_free(spec["port"]):
            raise RuntimeError("GPU1 is occupied without an authenticated v2 Gemma handoff record")
        return
    if len(active) != 1 or not local_backend._ready(spec):
        raise RuntimeError("GPU1 Gemma service identity is ambiguous or does not match its pinned endpoint")
    status_path, identity = active[0]
    state = _gpu_state()
    if not state["compute_pids"] or any(
        not _owned_descendant(pid, identity["pid"]) for pid in state["compute_pids"]
    ):
        raise RuntimeError("GPU1 has a compute process outside the authenticated Gemma service")
    supervisor_pid = identity["pid"]
    fields = Path(f"/proc/{supervisor_pid}/stat").read_text().rsplit(")", 1)[1].split()
    controller_pid = int(fields[1])
    controller = Path(f"/proc/{controller_pid}")
    if controller.stat().st_uid != os.getuid():
        raise RuntimeError("Gemma controller has a different owner")
    argv = [os.fsdecode(part) for part in (controller / "cmdline").read_bytes().rstrip(b"\0").split(b"\0")]
    try:
        module = argv[argv.index("-m") + 1]
        evidence_arg = argv[argv.index("--evidence") + 1]
    except (ValueError, IndexError) as error:
        raise RuntimeError("Gemma controller command cannot be authenticated") from error
    controller_cwd = (controller / "cwd").resolve()
    controller_evidence = Path(evidence_arg)
    controller_evidence = (controller_evidence if controller_evidence.is_absolute()
                           else controller_cwd / controller_evidence).resolve()
    if (module != "experiments.RL.editor.resident_gemma_v2"
            or controller_evidence != status_path.parent.parent.resolve()):
        raise RuntimeError("Gemma controller does not own the recorded resident service")
    os.kill(controller_pid, signal.SIGTERM)
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        stopped = json.loads(status_path.read_text()).get("status") == "stopped"
        if (stopped and not local_backend._owned(identity)
                and _gpu_is_free(_gpu_state()) and _port_is_free(spec["port"])):
            return
        time.sleep(1)
    raise TimeoutError("Authenticated Gemma controller did not complete GPU1 handoff")


def _ensure_retained_editor(evidence: Path) -> dict:
    from .run_ds_experiment import _gpu_state, _owned_descendant, _start_retained_editor

    path = evidence / "retained-editor-service.json"
    if path.is_file():
        record = json.loads(path.read_text())
        if record.get("status") == "resident":
            spec = _spec("editor", "Qwen3.5-9B")
            if (record.get("model_id") != spec["model_id"]
                    or record.get("model_path") != spec["model_path"]
                    or not local_backend._owned(record["identity"])
                    or not local_backend._ready(spec)):
                raise RuntimeError("Recorded 9B resident service cannot be authenticated")
            if any(not _owned_descendant(pid, record["identity"]["pid"])
                   for pid in _gpu_state()["compute_pids"]):
                raise RuntimeError("GPU1 has a compute process outside the retained 9B service")
            return record
    _handoff_resident_gemma()
    return _start_retained_editor(evidence)


def _paths(run_id: str) -> dict[str, Path]:
    if not run_id or run_id in {".", ".."} or Path(run_id).name != run_id:
        raise ValueError("Invalid run ID")
    return {
        "evidence": ROOT / "evidence/RL" / run_id,
        "artifacts": ROOT / "artifacts/RL" / run_id,
        "sft": ROOT / "datasets/synthetic" / f"{run_id}-sft",
        "awr": ROOT / "datasets/synthetic" / f"{run_id}-awr",
    }


def _read_scored(scored_dir: Path) -> dict[str, list[dict]]:
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    if (manifest.get("schema") != "ds-editor-scored-v2" or manifest.get("status") != "completed"
            or manifest.get("counts") != EXPECTED):
        raise ValueError("V2 training requires 60 settled candidate rows at 48/6/6")
    rows = {split: [json.loads(line) for line in (scored_dir / f"{split}.jsonl").read_text().splitlines()]
            for split in SPLITS}
    if {split: len(rows[split]) for split in SPLITS} != EXPECTED:
        raise ValueError("Scored split files differ from 48/6/6 manifest")
    identities, families = set(), {}
    for split in SPLITS:
        for row in rows[split]:
            if row.get("split") != split or row.get("id") in identities:
                raise ValueError("Duplicate or mismatched scored candidate")
            identities.add(row["id"])
            family = row["task_family_id"]
            if families.setdefault(family, split) != split:
                raise ValueError("Task family crosses splits")
    return rows


def _require_teacher_publication(scored_dir: Path) -> dict[str, list[dict]]:
    rows = _read_scored(scored_dir)
    _require_completed_source(rows)
    _require_scored_candidate_snapshot(scored_dir, rows)
    scored_manifest = json.loads((scored_dir / "dataset.json").read_text())
    score_summary = ROOT / "artifacts/RL" / scored_manifest["run_id"] / "summary.json"
    score_record = json.loads(score_summary.read_text())
    source_dir = (ROOT / rows["train"][0]["source_task_path"]).resolve().parent.parent.parent
    if (score_record.get("status") != "completed"
            or score_record.get("run_id") != scored_manifest["run_id"]
            or score_record.get("counts") != scored_manifest["counts"]
            or Path(score_record.get("source_dataset", "")).resolve() != source_dir):
        raise ValueError("Teacher scoring run was invalidated")
    return rows


def _require_live_training_inputs(run_id: str) -> dict:
    """Stop a resumed stage if any published input was later invalidated."""
    paths = _paths(run_id)
    summary = json.loads((paths["artifacts"] / "summary.json").read_text())
    scored_dir = Path(summary["scored_dataset"]).resolve()
    rows = _require_teacher_publication(scored_dir)
    for label, field in (("sft", "source_dataset"), ("awr", "source_scored_dataset")):
        dataset = json.loads((paths[label] / "dataset.json").read_text())
        source = dataset.get(field)
        if not isinstance(source, str) or not source:
            raise ValueError(f"Prepared {label} dataset has no teacher source")
        source_path = Path(source)
        source_path = source_path if source_path.is_absolute() else ROOT / source_path
        if dataset.get("status") != "completed" or source_path.resolve() != scored_dir:
            raise ValueError(f"Prepared {label} dataset is incomplete or no longer bound to teacher scoring")
    audit = Path(json.loads((paths["sft"] / "dataset.json").read_text())["test_overlap_audit"])
    audit = audit if audit.is_absolute() else ROOT / audit
    if audit.resolve() != (paths["evidence"] / "test-overlap-audit.jsonl").resolve():
        raise ValueError("Prepared data points to a different held-out overlap audit")
    decisions = [json.loads(line) for line in audit.read_text().splitlines()]
    expected_ids = {row["id"] for split in SPLITS for row in rows[split]}
    if (len(decisions) != len(expected_ids)
            or {item.get("candidate_id") for item in decisions} != expected_ids
            or any(item.get("status") != "pass" for item in decisions)):
        raise ValueError("Held-out task overlap audit is incomplete or blocked")
    return summary


def _publish_awr_rows(scored_dir: Path, destination: Path) -> dict:
    """Keep usable completions; preserve ungenerated unknowns in original score evidence."""
    if destination.exists():
        raise FileExistsError(destination)
    rows = _read_scored(scored_dir)
    included = {split: [] for split in SPLITS}
    excluded = []
    for split in SPLITS:
        for row in rows[split]:
            if (isinstance(row.get("prompt"), list) and isinstance(row.get("completion"), str)
                    and row["completion"].strip()):
                included[split].append(row)
            elif row.get("reward") is None:
                excluded.append({"id": row["id"], "split": split, "reason": "completion_unavailable"})
            else:
                raise ValueError("A known reward lacks its completion text")
    counts = {split: len(included[split]) for split in SPLITS}
    observed_validation = sum(row.get("reward") is not None for row in included["validation"])
    observed_train = sum(row.get("reward") is not None for row in included["train"])
    status = "completed" if all(counts.values()) and observed_train and observed_validation else "incomplete"
    destination.mkdir(parents=True)
    for split in SPLITS:
        (destination / f"{split}.jsonl").write_text("".join(
            json.dumps(row, ensure_ascii=False) + "\n" for row in included[split]
        ))
    manifest = {"schema": "ds-editor-awr-v2", "status": status,
                "source_scored_dataset": str(scored_dir), "counts": counts,
                "known_reward_counts": {split: sum(row.get("reward") is not None for row in included[split])
                                        for split in SPLITS},
                "excluded_unknown_completions": excluded,
                "unknown_kept_in_source": True}
    save(destination / "dataset.json", manifest)
    return manifest


def _token_preflight(sft_dir: Path, awr_dir: Path, config: dict, model_path: Path) -> dict:
    from transformers import AutoTokenizer

    settings = training_settings(config["training"])
    tokenizer = AutoTokenizer.from_pretrained(str(model_path), local_files_only=True)
    reports = {}
    violations = []
    for label, directory in (("sft", sft_dir), ("awr", awr_dir)):
        splits = {split: load_rows(directory, split) for split in SPLITS}
        counts = {}
        for split, rows in splits.items():
            supervised = rows if label == "sft" and split == "train" else (
                [row for row in rows if row.get("reward") is not None]
                if label == "awr" and split in {"train", "validation"}
                else []
            )
            lengths = []
            for row in supervised:
                prefix, full = _tokens(row["prompt"], row["completion"], tokenizer)
                lengths.append((len(prefix), len(full) - len(prefix), len(full)))
                if len(full) > settings["max_length"] or len(full) - len(prefix) > settings["max_completion_length"]:
                    violations.append({"dataset": label, "split": split, "task_id": row["task_id"],
                                       "kind": "supervised_length", "prompt": len(prefix),
                                       "completion": len(full) - len(prefix), "total": len(full)})
                else:
                    prepare_sft_row(row, tokenizer, max_length=settings["max_length"],
                                    max_completion_length=settings["max_completion_length"])
            prompt_tokens = [(row["task_id"], len(tokenizer(render_prompt(row["prompt"], tokenizer),
                                                        add_special_tokens=False)["input_ids"]))
                             for row in rows]
            for task_id, size in prompt_tokens:
                if size + settings["max_completion_length"] > settings["max_length"]:
                    violations.append({"dataset": label, "split": split, "task_id": task_id,
                                       "kind": "generation_room", "prompt": size,
                                       "required_total": size + settings["max_completion_length"]})
            counts[split] = {"rows": len(rows), "supervised": len(supervised),
                             "max_prompt_tokens": max(size for _, size in prompt_tokens),
                             "max_supervised_total_tokens": max((item[2] for item in lengths),
                                                                default=None)}
        reports[label] = counts
    return {"status": "completed" if not violations else "length_exceeded",
            "settings": settings, "lengths": reports, "violations": violations}


def prepare(scored_dir: Path, run_id: str, config_path: Path = CONFIG) -> dict:
    paths = _paths(run_id)
    scored_dir = scored_dir.resolve()
    config = json.loads(config_path.read_text())
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    if not model.is_dir():
        raise FileNotFoundError(model)
    _require_teacher_publication(scored_dir)
    if any(paths[key].exists() for key in ("sft", "awr", "evidence", "artifacts")):
        raise FileExistsError("V2 training run already exists; resume its recorded stage")
    paths["evidence"].mkdir(parents=True)
    paths["artifacts"].mkdir(parents=True)
    save(paths["evidence"] / "config.json", config)
    shutil.copy2(config_path, paths["evidence"] / "source-config.json")
    (paths["evidence"] / "source").mkdir()
    for name in ("train_v2.py", "admission_v2.py", "alignment_v2.py", "duplicate_audit_v2.py",
                 "train.py", "offline_awr.py"):
        shutil.copy2(Path(__file__).with_name(name), paths["evidence"] / "source" / name)
    save(paths["evidence"] / "source-version.json", {"commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    sft = export_sft_from_scored(scored_dir, paths["sft"],
                                 paths["evidence"] / "test-overlap-audit.jsonl")
    awr = _publish_awr_rows(scored_dir, paths["awr"])
    ready = sft["status"] == awr["status"] == "completed"
    lengths = None
    if ready:
        _run_child([str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.train_v2",
                    "preflight-worker", "--run-id", run_id], paths["evidence"] / "logs/token-preflight.log",
                   timeout=600)
        lengths = json.loads((paths["evidence"] / "token-preflight.json").read_text())
        ready = lengths["status"] == "completed"
    summary = {"run_id": run_id, "status": "prepared" if ready else "incomplete",
               "scored_dataset": str(scored_dir), "sft": sft, "awr": awr, "token_preflight": lengths,
               "model_path": str(model)}
    save(paths["artifacts"] / "summary.json", summary)
    return summary


def train_sft(run_id: str) -> dict:
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if summary["status"] != "prepared":
        raise ValueError("V2 datasets have not passed admission and token preflight")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    if settings["sft_selection"] != "editor_review":
        raise ValueError("V2 SFT cannot use failed held-out teacher completions as LM validation targets")
    from .run_ds_experiment import _handoff_retained

    _handoff_retained(paths["evidence"])
    _handoff_resident_gemma()
    output = paths["evidence"] / "sft"
    _run_child([str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.train_v2",
                "sft-worker", "--run-id", run_id], paths["evidence"] / "logs/sft.log",
               timeout=settings["wall_seconds"] + 300)
    result = json.loads((output / "training.json").read_text())
    if result["status"] != "completed" or not result["checkpoints"]:
        raise RuntimeError("SFT produced no complete checkpoint")
    summary.update(status="sft_trained", sft_training=str(output / "training.json"),
                   sft_checkpoints=result["checkpoints"])
    save(paths["artifacts"] / "summary.json", summary)
    return result


def train_awr(run_id: str) -> dict:
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if summary["status"] != "sft_selected":
        raise ValueError("AWR requires a real-downstream selected SFT checkpoint")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    from .run_ds_experiment import _handoff_retained

    _handoff_retained(paths["evidence"])
    _handoff_resident_gemma()
    _run_child([str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.offline_awr",
                "--dataset-dir", str(paths["awr"]), "--model-path", summary["model_path"],
                "--sft-selected", str(paths["evidence"] / "sft/selected.json"),
                "--output-dir", str(paths["evidence"] / "awr"),
                "--config", str(paths["evidence"] / "config.json")],
               paths["evidence"] / "logs/awr.log", timeout=settings["wall_seconds"] + 300)
    result = json.loads((paths["evidence"] / "awr/selected.json").read_text())
    if result["status"] != "completed":
        raise RuntimeError("Offline AWR did not complete")
    summary.update(status="awr_trained", awr_training=str(paths["evidence"] / "awr/selected.json"))
    save(paths["artifacts"] / "summary.json", summary)
    return result


def _score_path(value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _score_inputs(scored_dir: Path, evidence: Path) -> dict:
    manifest = json.loads((scored_dir / "dataset.json").read_text())
    score_id = manifest["run_id"]
    parent = json.loads((ROOT / "artifacts/RL" / score_id / "summary.json").read_text())
    original = ROOT / "evidence/RL" / score_id / "inputs/source-config.json"
    if parent.get("status") != "completed" or not original.is_file():
        raise ValueError("Teacher score provenance is incomplete")
    config = json.loads(original.read_text())
    config["provider_budget"] = {**config["provider_budget"], "max_requests": 1200,
                                 "max_tokens": 10000000, "max_cost_usd": 3}
    source_config = evidence / "validation-source-config.json"
    save(source_config, config)
    return {"source_config": str(source_config),
            "source_dataset": parent["source_dataset"],
            "followup_dataset": parent["followup_dataset"]}


def generate_validation(run_id: str, stage: str) -> dict:
    if stage not in {"sft", "awr"}:
        raise ValueError("Unknown validation stage")
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if summary["status"] != ("sft_trained" if stage == "sft" else "awr_trained"):
        raise ValueError("Train the stage before generating validation predictions")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    training_dir = paths["evidence"] / stage
    if stage == "sft":
        training = json.loads((training_dir / "training.json").read_text())
        checkpoints = [Path(item) for item in training["checkpoints"]]
    else:
        checkpoints = sorted(training_dir.glob("checkpoint-*"),
                             key=lambda path: int(path.name.rsplit("-", 1)[1]))
    if not checkpoints:
        raise ValueError("Training saved no epoch checkpoint")
    sources = {row["task_id"]: row for row in load_rows(paths["sft"], "validation")}
    if len(sources) != 6:
        raise ValueError("Fresh validation needs six source prompts")
    validation = paths["evidence"] / "validation" / stage
    generated = []
    for checkpoint in checkpoints:
        output = validation / checkpoint.name / "generation"
        record_path = output / "evaluation.json"
        if record_path.is_file():
            result = json.loads(record_path.read_text())
        else:
            _run_child([str(TRAIN_PYTHON), "-u", "-B", "-m", "experiments.RL.editor.train_v2",
                        "generate-worker", "--run-id", run_id, "--stage", stage,
                        "--checkpoint", str(checkpoint),
                        "--output-dir", str(output)],
                       paths["evidence"] / "logs" / f"generate-{stage}-{checkpoint.name}.log",
                       timeout=settings["wall_seconds"] + 300)
            result = json.loads(record_path.read_text())
        predictions = result.get("predictions")
        if (result.get("checkpoint") != str(checkpoint) or result.get("dataset") != str(paths["sft"])
                or result.get("split") != "validation" or result.get("status") != "awaiting_review"
                or not isinstance(predictions, list) or len(predictions) != len(sources)
                or {item.get("task_id") for item in predictions} != set(sources)
                or any(not isinstance(item.get("completion"), str)
                       or not isinstance(item.get("truncated"), bool)
                       or not isinstance(item.get("structure"), dict)
                       or type(item["structure"].get("passed")) is not bool
                       for item in predictions)):
            raise ValueError("Saved checkpoint generation does not match complete v2 validation inputs")
        candidates = []
        for prediction in predictions:
            source = sources[prediction["task_id"]]
            candidates.append({
                "id": f"{run_id}-{stage}-{checkpoint.name}-{prediction['task_id']}",
                "task_id": source["task_id"], "skill_id": source["skill_id"],
                "task_family_id": source["task_family_id"], "split": "validation",
                "source_split": "validation", "prompt": source["prompt"],
                "completion": prediction["completion"],
                "finish_reason": "length" if prediction["truncated"] else "stop",
                "format_valid": prediction["structure"]["passed"],
                "structure": prediction["structure"],
                "source_execution": source["source_execution"],
                "source_spec_path": source["source_spec_path"],
                "source_task_path": source["source_task_path"],
                "evidence_path": str(output.relative_to(ROOT)),
                "constructed_trajectory": True,
            })
        candidate_path = validation / checkpoint.name / "candidates.jsonl"
        candidate_path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in candidates))
        generated.append({"checkpoint": str(checkpoint.resolve()),
                          "candidates": str(candidate_path), "generation": str(record_path)})
    record = {"stage": stage, "status": "completed", "checkpoints": generated,
              "planned_per_checkpoint": 6}
    save(validation / "generation.json", record)
    return record


def _require_validation_score_binding(run_id: str, stage: str, generated: dict,
                                      destination: Path, inputs: dict) -> None:
    checkpoint = Path(generated["checkpoint"]).resolve()
    generation_dir = _paths(run_id)["evidence"] / "validation" / stage / checkpoint.name
    if (Path(generated["generation"]).resolve() != (generation_dir / "generation/evaluation.json").resolve()
            or Path(generated["candidates"]).resolve() != (generation_dir / "candidates.jsonl").resolve()):
        raise ValueError("Validation generation files are outside the checkpoint evidence")
    evaluation = json.loads(Path(generated["generation"]).read_text())
    predictions = evaluation.get("predictions")
    if (evaluation.get("checkpoint") != str(checkpoint)
            or evaluation.get("dataset") != str(_paths(run_id)["sft"])
            or evaluation.get("split") != "validation"
            or evaluation.get("status") != "awaiting_review"
            or not isinstance(predictions, list) or len(predictions) != 6):
        raise ValueError("Validation generation is incomplete or points to another checkpoint")
    score_id = f"{run_id}-{stage}-{checkpoint.name}-validation-score"
    expected_destination = ROOT / "datasets/synthetic" / f"{score_id}-scored"
    if destination.resolve() != expected_destination.resolve():
        raise ValueError("Validation score points to another scored dataset")
    score_summary = json.loads((ROOT / "artifacts/RL" / score_id / "summary.json").read_text())
    if (score_summary.get("status") != "completed" or score_summary.get("run_id") != score_id
            or Path(score_summary.get("candidates_path", "")).resolve()
            != Path(generated["candidates"]).resolve()
            or Path(score_summary.get("source_dataset", "")).resolve()
            != Path(inputs["source_dataset"]).resolve()
            or Path(score_summary.get("followup_dataset", "")).resolve()
            != Path(inputs["followup_dataset"]).resolve()):
        raise ValueError("Validation score summary is not bound to this checkpoint and task set")
    recorded_config = ROOT / "evidence/RL" / score_id / "inputs/source-config.json"
    if recorded_config.read_bytes() != Path(inputs["source_config"]).read_bytes():
        raise ValueError("Validation score used a different source configuration")
    manifest = json.loads((destination / "dataset.json").read_text())
    if (manifest.get("run_id") != score_id or manifest.get("status") != "completed"
            or manifest.get("counts") != {"train": 0, "validation": 6, "test": 0}):
        raise ValueError("Validation scored dataset is incomplete or invalidated")
    expected = [json.loads(line) for line in Path(generated["candidates"]).read_text().splitlines()]
    actual = [item["row"] for item in read_scored(destination, "validation")]
    by_id = {row.get("id"): row for row in actual}
    prediction_by_task = {item.get("task_id"): item for item in predictions}
    sources = {row["task_id"]: row for row in load_rows(_paths(run_id)["sft"], "validation")}
    if (len(expected) != 6 or len(by_id) != 6 or len(prediction_by_task) != 6
            or {row.get("id") for row in expected} != set(by_id)
            or {row.get("task_id") for row in expected} != set(prediction_by_task) != set(sources)):
        raise ValueError("Validation score lacks one candidate per generated task")
    for candidate in expected:
        scored = by_id[candidate["id"]]
        prediction = prediction_by_task[candidate["task_id"]]
        source = sources[candidate["task_id"]]
        if (candidate.get("completion") != prediction.get("completion")
                or candidate.get("structure") != prediction.get("structure")
                or candidate.get("format_valid") != prediction["structure"].get("passed")
                or candidate.get("finish_reason") != ("length" if prediction.get("truncated") else "stop")
                or any(candidate.get(key) != source.get(key) for key in
                       ("prompt", "skill_id", "task_family_id", "source_execution",
                        "source_spec_path", "source_task_path"))):
            raise ValueError("Validation candidate differs from generated checkpoint output")
        if any(scored.get(key) != value for key, value in candidate.items()):
            raise ValueError("Validation score candidate differs from generated checkpoint output")


def score_validation(run_id: str, stage: str) -> dict:
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if summary.get("status") != ("sft_trained" if stage == "sft" else "awr_trained"):
        raise ValueError("Validation must follow its completed training stage")
    directory = paths["evidence"] / "validation" / stage
    generated = json.loads((directory / "generation.json").read_text())
    if (generated.get("stage") != stage or generated.get("status") != "completed"
            or not isinstance(generated.get("checkpoints"), list) or not generated["checkpoints"]):
        raise ValueError("Validation generation is incomplete")
    inputs = _score_inputs(Path(summary["scored_dataset"]), paths["evidence"])
    mappings = []
    pending = []
    for item in generated["checkpoints"]:
        checkpoint = Path(item["checkpoint"])
        score_id = f"{run_id}-{stage}-{checkpoint.name}-validation-score"
        destination = ROOT / "datasets/synthetic" / f"{score_id}-scored"
        score_summary = ROOT / "artifacts/RL" / score_id / "summary.json"
        existing = json.loads(score_summary.read_text()) if score_summary.is_file() else {}
        mappings.append({"checkpoint": str(checkpoint.resolve()), "scored_dataset": str(destination)})
        if existing.get("status") == "completed":
            _require_validation_score_binding(run_id, stage, item, destination, inputs)
        else:
            pending.append((item, score_id, destination, existing))
    if pending:
        from .run_ds_experiment import _handoff_retained

        _handoff_retained(paths["evidence"])
        with model_service("evolver", {"evolver": "Gemma-4-31B-it"}, paths["evidence"],
                           f"validation/{stage}/evolver", wall_seconds=50000,
                           request_timeout_seconds=180):
            for item, score_id, destination, existing in pending:
                result = score_candidates(
                    run_id=score_id, candidates_path=Path(item["candidates"]),
                    source_config=Path(inputs["source_config"]),
                    source_dataset=Path(inputs["source_dataset"]),
                    followup_dataset=Path(inputs["followup_dataset"]),
                    destination=destination, resume=bool(existing),
                )
                if result.get("status") != "completed":
                    raise RuntimeError(f"Real validation stopped at {result.get('status')}: {score_id}")
                _require_validation_score_binding(run_id, stage, item, destination, inputs)
    _ensure_retained_editor(paths["evidence"])
    record = {"stage": stage, "status": "completed", "checkpoints": mappings}
    save(directory / "validation-scores.json", record)
    return record


def _checkpoint_score(checkpoint: Path, scored_dir: Path, expected_ids: set[str]) -> dict:
    pairs = read_scored(scored_dir, "validation")
    rows = [item["row"] for item in pairs]
    if len(rows) != len(expected_ids) or {row.get("task_id") for row in rows} != expected_ids:
        raise ValueError("Checkpoint validation covers a different set of source tasks")
    count = {"joint_success": 0, "success": 0, "no_behavior": 0, "format_invalid": 0, "unknown": 0,
             "task_score_sum": 0.0, "format_valid": 0}
    for item in pairs:
        row, receipt = item["row"], item["receipt"]
        if row.get("split") != "validation":
            raise ValueError("Validation score row belongs to another split")
        reward = row.get("reward")
        if reward is None:
            if receipt.get("status") != "unknown":
                raise ValueError("Unknown checkpoint reward has a scored receipt")
            count["unknown"] += 1
            continue
        if receipt.get("status") != "scored" or receipt.get("reward_unit") != "candidate":
            raise ValueError("Checkpoint receipt lacks candidate-level observed scoring")
        if reward == 1:
            if (receipt.get("reward_source") != "downstream" or receipt.get("real_execution") is not True
                    or receipt.get("behavior_occurred") is not True):
                raise ValueError("Success reward has no observed target behavior")
            count["success"] += 1
        elif reward == 0.5:
            if (receipt.get("reward_source") != "downstream" or receipt.get("real_execution") is not True
                    or receipt.get("behavior_occurred") is not False):
                raise ValueError("No-behavior reward lacks valid downstream observation")
            count["no_behavior"] += 1
        elif reward == 0:
            if receipt.get("reward_source") != "format_check" or receipt.get("format_valid") is not False:
                raise ValueError("Zero reward is not a verified format failure")
            count["format_invalid"] += 1
        else:
            raise ValueError("Unsupported checkpoint reward")
        count["format_valid"] += int(receipt.get("format_valid") is True)
        task_score = receipt.get("task_score")
        if type(task_score) in (int, float) and 0 <= task_score <= 1:
            count["task_score_sum"] += task_score
            if reward == 1 and task_score == 1:
                count["joint_success"] += 1
    if count["unknown"]:
        raise ValueError(
            f"Checkpoint has {count['unknown']} unknown validation outcomes; repair or reobserve before selection"
        )
    step = int(checkpoint.name.rsplit("-", 1)[1]) if checkpoint.name.startswith("checkpoint-") else 0
    return {"checkpoint": str(checkpoint), "scored_dataset": str(scored_dir),
            "planned": len(expected_ids), **count, "step": step}


def select_real_checkpoint(run_id: str, stage: str, score_manifest: Path) -> dict:
    if stage not in {"sft", "awr"}:
        raise ValueError("Select SFT or AWR checkpoint")
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    expected_status = "sft_trained" if stage == "sft" else "awr_trained"
    if summary.get("status") != expected_status:
        raise ValueError(f"{stage} has not completed training")
    entries = json.loads(score_manifest.read_text())
    expected_manifest = paths["evidence"] / "validation" / stage / "validation-scores.json"
    if score_manifest.resolve() != expected_manifest.resolve():
        raise ValueError("Checkpoint scores are not this run's validation record")
    if (entries.get("stage") != stage or entries.get("status") != "completed"
            or not isinstance(entries.get("checkpoints"), list)):
        raise ValueError("Checkpoint score manifest has the wrong stage")
    training_dir = paths["evidence"] / stage
    training = json.loads((training_dir / ("training.json" if stage == "sft" else "selected.json")).read_text())
    checkpoint_paths = [Path(path).resolve() for path in training.get("checkpoints", [])] if stage == "sft" else sorted(
        training_dir.glob("checkpoint-*"), key=lambda path: int(path.name.rsplit("-", 1)[1])
    )
    if (not checkpoint_paths or
            {Path(row["checkpoint"]).resolve() for row in entries["checkpoints"]} != set(checkpoint_paths)):
        raise ValueError("Real validation omitted a saved checkpoint")
    expected_ids = {row["task_id"] for row in load_rows(paths["sft"], "validation")}
    if len(expected_ids) != 6:
        raise ValueError("Validation must contain six independent held-out prompts")
    generated = json.loads((paths["evidence"] / "validation" / stage / "generation.json").read_text())
    by_checkpoint = {str(Path(item["checkpoint"]).resolve()): item for item in generated["checkpoints"]}
    inputs = _score_inputs(Path(summary["scored_dataset"]), paths["evidence"])
    for entry in entries["checkpoints"]:
        item = by_checkpoint.get(str(Path(entry["checkpoint"]).resolve()))
        if item is None:
            raise ValueError("Checkpoint score has no corresponding generation")
        _require_validation_score_binding(run_id, stage, item, Path(entry["scored_dataset"]), inputs)
    scored = [_checkpoint_score(Path(item["checkpoint"]).resolve(), _score_path(item["scored_dataset"]),
                                expected_ids) for item in entries["checkpoints"]]
    chosen = max(scored, key=lambda row: (row["joint_success"], row["success"], row["task_score_sum"],
                                          row["format_valid"], -row["step"]))
    result = {"status": "completed", "partial": False,
              "stage": "offline_awr" if stage == "awr" else "sft",
              "selection_metric": ("joint task pass and observed target on six independent validation tasks, "
                                   "then target successes and task score"),
              "selected_checkpoint": chosen["checkpoint"], "validation": scored,
              "training": training, "score_manifest": str(score_manifest.resolve())}
    if stage == "awr":
        original = training_dir / "selected.json"
        original.rename(training_dir / "loss-selected.json")
        result["loss_selected_checkpoint"] = training.get("selected_checkpoint")
    save(training_dir / "selected.json", result)
    summary.update(status=f"{stage}_selected", **{f"{stage}_selection": str(training_dir / "selected.json")})
    save(paths["artifacts"] / "summary.json", summary)
    return result


def _sft_worker(run_id: str) -> dict:
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if summary["status"] != "prepared":
        raise ValueError("SFT worker requires prepared v2 data")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    return run_training("sft", paths["sft"], Path(summary["model_path"]),
                        paths["evidence"] / "sft", config=settings)


def _preflight_worker(run_id: str) -> dict:
    os.environ["CUDA_VISIBLE_DEVICES"] = ""
    paths = _paths(run_id)
    config = json.loads((paths["evidence"] / "config.json").read_text())
    model = Path(_spec("editor", "Qwen3.5-9B")["model_path"])
    result = _token_preflight(paths["sft"], paths["awr"], config, model)
    save(paths["evidence"] / "token-preflight.json", result)
    return result


def _generation_worker(run_id: str, stage: str, checkpoint: Path, output_dir: Path) -> dict:
    paths = _paths(run_id)
    summary = _require_live_training_inputs(run_id)
    if stage not in {"sft", "awr"}:
        raise ValueError("Unknown generation stage")
    if summary["status"] != ("sft_trained" if stage == "sft" else "awr_trained"):
        raise ValueError("Generate only from a completed training stage")
    checkpoints = (
        [Path(item).resolve() for item in json.loads(
            (paths["evidence"] / "sft/training.json").read_text()
        )["checkpoints"]]
        if stage == "sft" else [path.resolve() for path in (paths["evidence"] / "awr").glob("checkpoint-*")]
    )
    if checkpoint.resolve() not in checkpoints:
        raise ValueError("Requested generation checkpoint is not from this training stage")
    expected = paths["evidence"] / "validation" / stage / checkpoint.name / "generation"
    if output_dir.resolve() != expected.resolve():
        raise ValueError("Generation output path differs from its checkpoint")
    settings = json.loads((paths["evidence"] / "config.json").read_text())["training"]
    return evaluate_checkpoint(checkpoint, paths["sft"], output_dir, split="validation",
                               base_model_path=summary["model_path"],
                               max_length=settings["max_length"],
                               max_completion_length=settings["max_completion_length"])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("prepare", "sft", "awr", "generate-sft", "generate-awr",
                                            "score-sft", "score-awr", "select-sft", "select-awr", "run",
                                            "sft-worker", "generate-worker", "preflight-worker"))
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--scored-dir", type=Path)
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--score-manifest", type=Path)
    parser.add_argument("--stage", choices=("sft", "awr"))
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        if args.scored_dir is None:
            parser.error("prepare requires --scored-dir")
        result = prepare(args.scored_dir, args.run_id, args.config)
    elif args.command == "sft":
        result = train_sft(args.run_id)
    elif args.command == "sft-worker":
        result = _sft_worker(args.run_id)
    elif args.command == "preflight-worker":
        result = _preflight_worker(args.run_id)
    elif args.command == "generate-worker":
        if args.stage is None or args.checkpoint is None or args.output_dir is None:
            parser.error("generate-worker requires stage, checkpoint and output-dir")
        result = _generation_worker(args.run_id, args.stage, args.checkpoint, args.output_dir)
    elif args.command == "awr":
        result = train_awr(args.run_id)
    elif args.command.startswith("generate-"):
        result = generate_validation(args.run_id, args.command.removeprefix("generate-"))
    elif args.command.startswith("score-"):
        result = score_validation(args.run_id, args.command.removeprefix("score-"))
    elif args.command == "run":
        if args.scored_dir is None:
            parser.error("run requires --scored-dir")
        paths = _paths(args.run_id)
        from .run_ds_experiment import _gpu_is_free, _gpu_state, _handoff_retained, _start_retained_editor

        try:
            with wall_budget(72 * 3600):
                if (paths["artifacts"] / "summary.json").is_file():
                    prepared = _require_live_training_inputs(args.run_id)
                    if prepared.get("scored_dataset") != str(args.scored_dir.resolve()):
                        raise ValueError("Resumed v2 training points to a different scored dataset")
                    if prepared.get("status") == "training_completed":
                        print(json.dumps(prepared, ensure_ascii=False))
                        return
                    _handoff_retained(paths["evidence"])
                else:
                    prepared = prepare(args.scored_dir, args.run_id, args.config)
                if prepared["status"] == "incomplete":
                    raise ValueError("Scored data lacks sufficient verified train coverage")
                if prepared["status"] == "prepared":
                    train_sft(args.run_id)
                current = json.loads((paths["artifacts"] / "summary.json").read_text())["status"]
                if current == "sft_trained":
                    generate_validation(args.run_id, "sft")
                    score_validation(args.run_id, "sft")
                    sft_scores = paths["evidence"] / "validation/sft/validation-scores.json"
                    select_real_checkpoint(args.run_id, "sft", sft_scores)
                current = json.loads((paths["artifacts"] / "summary.json").read_text())["status"]
                if current == "sft_selected":
                    train_awr(args.run_id)
                current = json.loads((paths["artifacts"] / "summary.json").read_text())["status"]
                if current == "awr_trained":
                    generate_validation(args.run_id, "awr")
                    score_validation(args.run_id, "awr")
                    awr_scores = paths["evidence"] / "validation/awr/validation-scores.json"
                    select_real_checkpoint(args.run_id, "awr", awr_scores)
            summary = json.loads((paths["artifacts"] / "summary.json").read_text())
            if summary["status"] == "training_completed":
                result = summary
            elif summary["status"] == "awr_selected":
                resident = _ensure_retained_editor(paths["evidence"])
                summary.update(status="training_completed", retained_editor_service=resident)
                save(paths["artifacts"] / "summary.json", summary)
                result = summary
            else:
                raise RuntimeError(f"V2 training stopped at unexpected stage {summary['status']}")
        except BaseException as error:
            if paths["artifacts"].exists():
                summary_path = paths["artifacts"] / "summary.json"
                summary = json.loads(summary_path.read_text()) if summary_path.is_file() else {"run_id": args.run_id}
                summary.update(run_status="failed", run_error=f"{type(error).__name__}: {error}")
                if _gpu_is_free(_gpu_state()) and paths["evidence"].exists():
                    try:
                        summary["retained_editor_service"] = _start_retained_editor(paths["evidence"])
                    except (OSError, RuntimeError, TimeoutError) as service_error:
                        summary["retention_error"] = f"{type(service_error).__name__}: {service_error}"
                save(summary_path, summary)
            raise
    else:
        if args.score_manifest is None:
            parser.error("selection requires --score-manifest")
        result = select_real_checkpoint(args.run_id, args.command.removeprefix("select-"), args.score_manifest)
    if args.command.endswith("-worker"):
        print(json.dumps({"status": result["status"], "run_id": args.run_id}, ensure_ascii=False))
    else:
        print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
