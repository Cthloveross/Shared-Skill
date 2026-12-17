"""Collect one independent local-operation edit for every source trajectory."""

import argparse
import importlib
import json
import shutil
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event, Lock

import httpx

from experiments.ourmethod.deepseek_json_writer import CONTEXT, OUTPUT, send_once
from scripts.wildclawbench.local_budget import LocalRequestBudget
from scripts.wildclawbench.paid_judge import BudgetExceeded, credential

from ..common.runtime import ROOT, save
from .collect_sources import source_specs
from .data import WRITER_PROMPT, editor_input
from .fidelity_v3 import check_candidate_v3, published_formats, restore_copied_reply_whitespace
from .offline_reward import delivery_reward
from .reward import check_structure


def _source_manifest(dataset, selected_task_ids):
    path = Path(dataset) / "dataset.json"
    if path.is_file():
        return json.loads(path.read_text())
    if selected_task_ids is not None:
        raise ValueError("Partial editing requires a source manifest")
    # Historical source rows predate dataset.json; their v1 behavior is unchanged.
    return {"schema": "ds-source-tasks-v1"}


def source_records(dataset, *, selected_task_ids=None):
    """Load every planned source while preserving task-family splits."""
    dataset = Path(dataset)
    manifest = _source_manifest(dataset, selected_task_ids)
    rows = {}
    split_counts = {}
    for split in ("train", "validation", "test"):
        split_counts[split] = 0
        for line in (dataset / f"{split}.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row["split"] != split or row["task_id"] in rows:
                raise ValueError("Source records have conflicting identities or splits")
            rows[row["task_id"]] = row
            split_counts[split] += 1
    if manifest.get("schema") == "ds-source-tasks-v3":
        from .tasks_v3 import source_slots

        allowed_statuses = ({"incomplete", "pending_review", "completed"}
                            if selected_task_ids is not None else {"completed"})
        if manifest.get("status") not in allowed_statuses:
            raise ValueError("V3 source dataset is not eligible for editing")
        if split_counts != manifest.get("counts"):
            raise ValueError("V3 source split rows differ from their manifest counts")
        specs = source_slots()
        if selected_task_ids is not None:
            selected_task_ids = tuple(selected_task_ids)
            if (not selected_task_ids or len(set(selected_task_ids)) != len(selected_task_ids)
                    or not set(selected_task_ids) <= {spec["task_id"] for spec in specs}):
                raise ValueError("Selected v3 source task IDs are invalid")
            specs = [spec for spec in specs if spec["task_id"] in selected_task_ids]
            rows = {name: row for name, row in rows.items() if name in selected_task_ids}
    elif manifest.get("schema") == "ds-source-tasks-v2":
        from .tasks_v2 import source_specs as v2_source_specs

        allowed_statuses = {"incomplete", "completed"} if selected_task_ids is not None else {"completed"}
        if manifest.get("status") not in allowed_statuses:
            raise ValueError("V2 source dataset is not eligible for editing")
        specs = v2_source_specs()
        if selected_task_ids is not None:
            selected_task_ids = tuple(selected_task_ids)
            if (not selected_task_ids or len(set(selected_task_ids)) != len(selected_task_ids)
                    or not set(selected_task_ids) <= {spec["task_id"] for spec in specs}):
                raise ValueError("Selected v2 source task IDs are invalid")
            specs = [spec for spec in specs if spec["task_id"] in selected_task_ids]
            rows = {name: row for name, row in rows.items() if name in selected_task_ids}
    elif manifest.get("schema") == "ds-source-tasks-v1":
        if selected_task_ids is not None:
            raise ValueError("Partial edit collection requires a current source pool")
        specs = source_specs()
    else:
        raise ValueError("Unsupported source dataset schema")
    if set(rows) != {spec["task_id"] for spec in specs}:
        raise ValueError("Source dataset does not cover the complete planned task manifest")
    if manifest.get("schema") == "ds-source-tasks-v2":
        from .alignment_v2 import require_alignment

        require_alignment(dataset, [spec["task_id"] for spec in specs], full=selected_task_ids is None)
    elif manifest.get("schema") == "ds-source-tasks-v3":
        from .review_tasks_v3 import require_review

        require_review(dataset, [spec["task_id"] for spec in specs], full=selected_task_ids is None)
        summary = json.loads((ROOT / "artifacts/RL" / manifest["run_id"] / "summary.json").read_text())
        if any(rows[spec["task_id"]] != summary["cases"].get(spec["task_id"]) for spec in specs):
            raise ValueError("V3 source rows differ from reviewed case records")
    selected = []
    for spec in specs:
        row = rows[spec["task_id"]]
        task = json.loads((ROOT / row["task_path"]).read_text())
        if any(row.get(key) != value or task.get(key) != value for key, value in spec.items()):
            raise ValueError(f"Source metadata differs from its task: {spec['task_id']}")
        execution_path = ROOT / row["execution_path"]
        execution = json.loads(execution_path.read_text())
        if manifest["schema"] == "ds-source-tasks-v3":
            if (row.get("status") != "ready"
                    or execution.get("task_id") != spec["task_id"]
                    or execution.get("complete") is not True
                    or execution.get("real_execution") is not True
                    or execution.get("sealed") is not True
                    or execution.get("target_skill_full_read") is not True
                    or (execution.get("task_result") or {}).get("status") not in {"pass", "fail"}):
                raise ValueError(f"V3 source task is not verified: {spec['task_id']}")
        elif manifest["schema"] == "ds-source-tasks-v2":
            spec_path = ROOT / row["source_spec_path"]
            grade_path = Path(execution["grade_evidence_path"])
            if not grade_path.is_absolute():
                grade_path = ROOT / grade_path
            if (json.loads(spec_path.read_text()) != spec
                    or execution.get("task_id") != spec["task_id"]
                    or execution.get("complete") is not True
                    or execution.get("real_execution") is not True
                    or execution.get("sealed") is not True
                    or (execution.get("task_result") or {}).get("status") != "pass"
                    or json.loads(grade_path.read_text()).get("overall_score") != 1):
                raise ValueError(f"V2 source task is not verified: {spec['task_id']}")
        elif (execution.get("complete") is not True or execution.get("real_execution") is not True
              or delivery_reward(True, task, execution_path.parent)["reward"] != 1):
            raise ValueError(f"Source task is not verified: {spec['task_id']}")
        selected.append((row, task, execution))
    return selected


def collect(config_path, run_id, *, selected_task_ids=None, resume=False,
            reused_response: Path | None = None):
    config = json.loads(Path(config_path).read_text())
    limits = config["budgets"]
    dataset = ROOT / config["source_dataset"]
    source_manifest = _source_manifest(dataset, selected_task_ids)
    v2 = source_manifest.get("schema") == "ds-source-tasks-v2"
    v3 = source_manifest.get("schema") == "ds-source-tasks-v3"
    sources = source_records(dataset, selected_task_ids=selected_task_ids)
    if reused_response is not None:
        reused_response = reused_response.resolve()
        if (not v3 or resume or len(sources) != 1
                or not reused_response.is_relative_to(ROOT / "evidence/RL")
                or reused_response.name != "attempt-0.response.bin"
                or not reused_response.is_file()):
            raise ValueError("Reusing a writer response requires one v3 source and retained evidence")
    planned = limits["requests"]
    if len(sources) > planned or (selected_task_ids is None and len(sources) != planned):
        raise ValueError("One request per source must match the planned request count")
    if type(config["collection_workers"]) is not int or config["collection_workers"] < 1:
        raise ValueError("collection_workers must be a positive integer")
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    destination = ROOT / config["dataset_dir"]
    if resume:
        if not all(path.is_dir() for path in (evidence, artifacts, destination)):
            raise FileNotFoundError("Edit resume requires existing evidence, artifacts and dataset")
        if json.loads((evidence / "config.json").read_text()) != config:
            raise ValueError("Edit collection config changed before resume")
        if (evidence / "writer-prompt.txt").read_bytes() != WRITER_PROMPT.read_bytes():
            raise ValueError("Edit writer prompt changed before resume")
        if (evidence / "source" / Path(__file__).name).read_bytes() != Path(__file__).read_bytes():
            raise ValueError("Edit collector source changed before resume")
        if (v3 and (evidence / "source/fidelity_v3.py").read_bytes()
                != Path(__file__).with_name("fidelity_v3.py").read_bytes()):
            raise ValueError("Edit source fidelity check changed before resume")
        summary = json.loads((artifacts / "summary.json").read_text())
        if summary["run_id"] != run_id or summary["status"] in {"generation_completed", "invalidated"}:
            raise ValueError("Edit run is completed or mismatched")
        recorded = [json.loads(line) for line in (destination / "candidates.jsonl").read_text().splitlines()]
        if recorded != summary["cases"] or len({row["task_id"] for row in recorded}) != len(recorded):
            raise ValueError("Saved edit rows differ from the run summary")
    elif destination.exists() or evidence.exists() or artifacts.exists():
        raise ValueError(f"Candidate run already exists: {destination}")
    api_key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    prompt_text = WRITER_PROMPT.read_text()
    if not resume:
        evidence.mkdir(parents=True)
        destination.mkdir(parents=True)
        save(evidence / "config.json", config)
        (evidence / "writer-prompt.txt").write_text(prompt_text)
        (evidence / "source").mkdir()
        for path in (Path(__file__), Path(__file__).with_name("data.py"), Path(__file__).with_name("reward.py"),
                     ROOT / "experiments/ourmethod/deepseek_json_writer.py"):
            shutil.copy2(path, evidence / "source" / path.name)
        if v3:
            for name in ("tasks_v3.py", "grade_contract_v3.py", "fidelity_v3.py", "review_tasks_v3.py"):
                shutil.copy2(Path(__file__).with_name(name), evidence / "source" / name)
        if v2:
            shutil.copy2(Path(__file__).with_name("tasks_v2.py"), evidence / "source" / "tasks_v2.py")
            shutil.copy2(Path(__file__).with_name("runtime_v2.py"), evidence / "source" / "runtime_v2.py")
    request_budget = {
        "path": str(evidence / "request-budget.json"), "max_requests": limits["requests"],
        "max_tokens": limits["tokens"],
    }
    if not (v2 or v3):
        request_budget["wall_seconds"] = limits["wall_seconds"]
    budget = LocalRequestBudget({"context_length": CONTEXT, "local_request_budget": request_budget})
    budget.start()
    ledger_type = importlib.import_module("experiments.comparisons.deepseek-single-user.deepseek").BridgeCostLedger
    ledger = ledger_type({"runtime_dir": evidence / "logs/provider", "paid_api_budget_usd": limits["cost_usd"],
                          "judge_max_tokens": 16384})
    started = time.monotonic()
    if resume:
        previous_wall = summary.get("wall_seconds", 0)
        summary["status"] = "running"
    else:
        previous_wall = 0
        summary = {"run_id": run_id, "status": "running", "stage": "offline_dataset_preparation", "planned": planned,
                   "cases": [], "functional_evaluations": 0, "model_requests": 0,
                   "reported_tokens": 0, "usage_unknown": 0}
    lock, stop = Lock(), Event()
    error_signature, errors = None, 0

    def publish():
        summary["wall_seconds"] = previous_wall + time.monotonic() - started
        summary["cases"].sort(key=lambda row: row["task_id"])
        formats = published_formats(summary["cases"])
        if not v3:
            del formats["format_valid_unchanged"], formats["format_valid_modified"]
        summary.update(formats)
        covered = {row["task_id"] for row in summary["cases"]}
        if v2:
            from .tasks_v2 import source_specs as v2_source_specs

            all_task_ids = [spec["task_id"] for spec in v2_source_specs()]
        elif v3:
            from .tasks_v3 import source_slots

            all_task_ids = [spec["task_id"] for spec in source_slots()]
        else:
            all_task_ids = [source["task_id"] for source, _, _ in sources]
        summary["uncovered_task_ids"] = [name for name in all_task_ids if name not in covered]
        summary["counts"] = {split: sum(row["split"] == split for row in summary["cases"])
                             for split in ("train", "validation", "test")}
        save(artifacts / "summary.json", summary)
        save(destination / "dataset.json", {**{key: value for key, value in summary.items() if key != "cases"},
                                            **({"schema": "ds-editor-candidates-v3"} if v3 else {})})
        path = destination / "candidates.jsonl"
        temporary = path.with_suffix(".jsonl.tmp")
        temporary.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in summary["cases"]))
        temporary.replace(path)

    def sample(source, task, execution, http):
        nonlocal errors, error_signature
        remaining = limits["wall_seconds"] - (previous_wall + time.monotonic() - started)
        if stop.is_set() or remaining <= 0:
            stop.set()
            return
        candidate_id = f"{source['task_id']}-candidate-01"
        directory = evidence / "candidates" / candidate_id
        prompt = editor_input(task, execution, prompt_text)
        row = {"id": candidate_id, "task_id": source["task_id"], "skill_id": source["skill_id"],
               "task_family_id": source["task_family_id"], "split": source["split"],
               "source_split": source["split"], "stage": "offline_dataset_preparation",
               "source_execution": source["execution_path"], "prompt": prompt, "completion": None,
               "format_valid": None, "functional_score": None, "reward": None,
               "evidence_path": str(directory.relative_to(ROOT)), "constructed_trajectory": True}
        if source.get("source_spec_path"):
            row.update(source_spec_path=source["source_spec_path"], source_task_path=source["task_path"])
        elif v3:
            row["source_task_path"] = source["task_path"]
        usage, failure, submitted, received = None, None, False, False
        try:
            if reused_response is not None:
                old_row = json.loads((reused_response.parent / "candidate.json").read_text())
                response = json.loads(reused_response.read_bytes())
                if (old_row.get("task_id") != source["task_id"]
                        or old_row.get("prompt") != prompt
                        or old_row.get("completion") != response["choices"][0]["message"].get("content")
                        or response.get("model") != "deepseek-flash"
                        or response["choices"][0].get("finish_reason") != "stop"):
                    raise ValueError("Reused writer response differs from current source and prompt")
                directory.mkdir(parents=True, exist_ok=False)
                shutil.copytree(reused_response.parent, directory / "original-writer-evidence")
                row["reused_writer_response_path"] = str(
                    (directory / "original-writer-evidence" / reused_response.name).relative_to(ROOT))
            else:
                budget.reserve()
                ledger.reserve(candidate_id, OUTPUT)
                submitted = True
                with lock:
                    summary["model_requests"] += 1
                response = send_once(prompt, {"model_base_url": "https://api.deepseek.com/v1",
                    "top_p": 0.95, "model_revision": "provider-alias-unpinned"}, directory,
                    api_key=api_key, http=http, timeout=min(limits["request_seconds"], remaining))
            received = True
            usage = response.get("usage")
            choice = response["choices"][0]
            row["response_model"] = response.get("model")
            row["finish_reason"] = choice.get("finish_reason")
            row["completion"] = choice["message"].get("content")
            if choice.get("finish_reason") == "stop" and isinstance(row["completion"], str):
                if v3:
                    assembled, assembly = restore_copied_reply_whitespace(prompt, row["completion"])
                    row["assembly"] = assembly
                    if assembled != row["completion"]:
                        row["raw_completion"] = row["completion"]
                        row["completion"] = assembled
                row["structure"] = (check_candidate_v3(prompt, row["completion"]) if v3
                                    else check_structure(prompt, row["completion"]))
                row["format_valid"] = row["structure"]["passed"]
                if v3:
                    row["source_fidelity"] = row["structure"].get("source_fidelity")
                if not row["format_valid"]:
                    row["reward"] = 0 if v3 else -1
        except BudgetExceeded as error:
            stop.set()
            with lock:
                summary["status"] = "budget_exhausted"
                summary["stop_reason"] = str(error)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as error:
            failure = f"{type(error).__name__}: {getattr(getattr(error, 'response', None), 'status_code', '')}"
            row["error"] = str(error)
        except BaseException as error:
            stop.set()
            row["error"] = f"{type(error).__name__}: {error}"
            raise
        finally:
            if submitted:
                settled = ledger.settle(candidate_id, usage)
            if submitted or received:
                save(directory / "candidate.json", row)
                with lock:
                    if submitted and settled["usage_available"]:
                        summary["reported_tokens"] += usage["prompt_tokens"] + usage["completion_tokens"]
                    elif submitted:
                        summary["usage_unknown"] += 1
                    errors = errors + 1 if failure and failure == error_signature else int(bool(failure))
                    error_signature = failure
                    if errors >= 2:
                        stop.set()
                        summary["status"] = "infrastructure_stopped"
                    summary["cases"].append(row)
                    publish()
                    print(f"{len(summary['cases'])}/{planned} {candidate_id} format={row['format_valid']}", flush=True)

    try:
        with httpx.Client(trust_env=False) as http:
            with ThreadPoolExecutor(max_workers=config["collection_workers"]) as pool:
                completed_ids = {row["task_id"] for row in summary["cases"]}
                pending, remaining_sources = set(), iter(
                    source for source in sources if source[0]["task_id"] not in completed_ids
                )
                for _ in range(config["collection_workers"]):
                    source = next(remaining_sources, None)
                    if source is not None:
                        pending.add(pool.submit(sample, *source, http))
                try:
                    while pending:
                        completed, pending = wait(pending, return_when=FIRST_COMPLETED)
                        for future in completed:
                            future.result()
                            if not stop.is_set():
                                source = next(remaining_sources, None)
                                if source is not None:
                                    pending.add(pool.submit(sample, *source, http))
                except BaseException:
                    stop.set()
                    raise
            if len(summary["cases"]) == planned:
                summary["status"] = "generation_completed"
            elif summary["status"] == "running":
                summary["status"] = "incomplete" if (v2 or v3) and selected_task_ids is not None else "budget_exhausted"
    finally:
        if summary["status"] == "running":
            summary["status"] = "interrupted"
        with lock:
            publish()
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--config", type=Path, default=ROOT / "experiments/RL/configs/legacy/edit-config-v2.json")
    parser.add_argument("--task-id", action="append", dest="selected_task_ids")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--reuse-writer-response", type=Path)
    args = parser.parse_args()
    result = collect(args.config, args.run_id, selected_task_ids=args.selected_task_ids,
                     resume=args.resume, reused_response=args.reuse_writer_response)
    print(json.dumps({"status": result["status"], "processed": len(result["cases"]),
                      "counts": result["counts"]}))


if __name__ == "__main__":
    main()
