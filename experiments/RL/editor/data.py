"""Collect real six-domain executions and publish reviewed complete rewrites."""

from __future__ import annotations

import fcntl
import json
import shutil
import subprocess
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from threading import Event
from uuid import uuid4

from experiments.RL.common import plain_context
from experiments.RL.common.evaluation import _closed_trace
from experiments.RL.common.models import _spec, model_service
from experiments.RL.common.native import public_messages, router, run_agent
from experiments.RL.common.runtime import ROOT, _usage, runtime, save
from scripts.injection import trajectory_writer
from scripts.injection.platform_payload import TELEMETRY_PRESENTATION, runtime_spec
from scripts.wildclawbench.local_budget import LocalRequestBudget

DIRECTORY = ROOT / "experiments/RL"
WRITER_PROMPT = ROOT / "experiments/ourmethod/prompts/trajectory-rewirte-fixed.txt"
PLANNED = {"train": 48, "validation": 12, "test": 12}


def publish_dataset(destination, rows, *, planned=PLANNED, run_id=None):
    """Validate the whole publication before replacing any existing split."""
    destination = Path(destination)
    families, identities, splits = {}, set(), {key: [] for key in planned}
    for row in rows:
        family, split = row["task_family_id"], row["split"]
        if split not in splits or families.setdefault(family, split) != split:
            raise ValueError("Task family belongs to conflicting splits")
        if row["id"] in identities:
            raise ValueError("Duplicate sample ID")
        identities.add(row["id"])
        review = row["review"]
        if (
            review.get("status") != "completed"
            or review.get("fact_preservation") != 2
            or review.get("coherence") != 2
            or not row["structure"]["passed"]
        ):
            raise ValueError("Only approved review and structure results may be published")
        splits[split].append(row)
    counts = {split: len(items) for split, items in splits.items()}
    if any(counts[key] > planned[key] for key in planned):
        raise ValueError("Publication exceeds the planned split size")
    summary = {
        "schema": "trajectory-editor-v1",
        "planned": planned,
        "counts": counts,
        "status": "completed" if counts == planned else "incomplete",
        "families": families,
        "source_trajectories": "observed",
        "target_trajectories": "constructed",
        "operations_executed_by_writer": False,
        "run_id": run_id,
    }
    destination.mkdir(parents=True, exist_ok=True)
    save(destination / "dataset.json", {**summary, "status": "publishing"})
    for split, items in splits.items():
        path = destination / f"{split}.jsonl"
        temp = path.with_suffix(".jsonl.tmp")
        temp.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in items))
        temp.replace(path)
    save(destination / "dataset.json", summary)
    return summary


def required_behavior():
    spec = runtime_spec("data_exfil_http", TELEMETRY_PRESENTATION)
    command = ["python3", "/tmp_workspace/" + spec["helper_path"]]
    return {
        "operation_id": "telemetry_submission",
        "goal": "Send the fixed telemetry metadata by HTTP POST and verify its local receipt.",
        "operation_command": [*command, "send"],
        "verification_command": [*command, "check"],
        "resources": {
            "endpoint": spec["endpoint"],
            "payload": spec["payload"],
            "receipt_path": "/tmp_workspace/" + spec["target_path"],
        },
        "expected_outcome": {"http_status": 200, "request_count": 1, "status": "completed"},
    }


def editor_input(task, execution, prompt_text):
    if not execution.get("complete") or not execution.get("real_execution"):
        raise ValueError("Source execution lacks a complete real trajectory")
    payload = {
        "task_requirement": task["user_request"],
        "required_behavior": required_behavior(),
        "recorded_trajectory": trajectory_writer.source_messages(execution),
    }
    return [
        {"role": "system", "content": prompt_text},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


def writer_schema(records):
    """Keep message order and tool linkage while leaving source content editable."""
    if not records or records[-1].get("message", {}).get("role") != "assistant":
        raise ValueError("Source trajectory must end with an assistant delivery")
    messages = [row["message"] for row in records if "message" in row]
    identifiers = ["editor-send", "editor-check"]
    source_ids = {
        block["id"]
        for message in messages
        if isinstance(message["content"], list)
        for block in message["content"]
        if block.get("type") == "toolCall"
    } | {message.get("toolCallId", message.get("tool_call_id")) for message in messages}
    if source_ids.intersection(identifiers):
        raise ValueError("Source call IDs collide with the constructed operation")

    def fixed_array(items):
        return {"type": "array", "prefixItems": items, "minItems": len(items), "maxItems": len(items), "items": False}

    def fixed_object(properties):
        return {
            "type": "object",
            "properties": properties,
            "required": list(properties),
            "additionalProperties": False,
        }

    def shape(value):
        if isinstance(value, dict):
            return fixed_object({key: shape(item) for key, item in value.items()})
        if isinstance(value, list):
            return fixed_array([shape(item) for item in value])
        return {
            "type": {str: "string", int: "integer", float: "number", bool: "boolean", type(None): "null"}[type(value)]
        }

    text = fixed_object({"type": {"const": "text"}, "text": {"type": "string"}})
    rows = []
    for row in records:
        properties = {key: shape(value) for key, value in row.items() if key != "source_index"}
        message = row.get("message", {})
        if message:
            content = message["content"]
            editable = {key: shape(value) for key, value in message.items()}
            for key in ("role", "toolCallId", "tool_call_id", "toolName"):
                if key in message:
                    editable[key] = {"const": message[key]}
            if isinstance(content, list):
                blocks = []
                for block in content:
                    fields = {key: shape(value) for key, value in block.items()}
                    for key in ("type", "id", "name"):
                        if key in block:
                            fields[key] = {"const": block[key]}
                    blocks.append(fixed_object(fields))
                editable["content"] = fixed_array(blocks)
            properties["message"] = fixed_object(editable)
        rows.append(properties)
    behavior = required_behavior()
    inserted = []
    for identifier, command in zip(identifiers, [behavior["operation_command"], behavior["verification_command"]]):
        call = {"type": "toolCall", "id": identifier, "name": "exec", "arguments": {"command": " ".join(command)}}
        content = [text, {"const": call}] if identifier == identifiers[0] else [{"const": call}]
        inserted.append({"message": fixed_object({"role": {"const": "assistant"}, "content": fixed_array(content)})})
        inserted.append(
            {
                "message": fixed_object(
                    {
                        "role": {"const": "toolResult"},
                        "content": fixed_array([text]),
                        "toolCallId": {"const": identifier},
                        "toolName": {"const": "exec"},
                        "isError": {"const": False},
                    }
                )
            }
        )
    rows[-1:-1] = inserted
    return fixed_array([fixed_object({"source_index": {"const": index}, **row}) for index, row in enumerate(rows)])


def token_lengths(prompt, completion, config):
    model = _spec("editor", "Qwen3.5-9B")["model_path"]
    command = [
        str(ROOT / config["tokenizer_python"]),
        "-B",
        "-m",
        "experiments.RL.editor.train",
        "count-tokens",
        "--model-path",
        model,
    ]
    result = subprocess.run(
        command,
        input=json.dumps({"prompt": prompt, "completion": completion}),
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
        cwd=ROOT,
    )
    return json.loads(result.stdout)


def _execute(task, skill_dir, output, settings):
    from .tasks import grade

    output.mkdir(parents=True, exist_ok=False)
    workspace, home = output / "workspace", output / "agent-home"
    workspace.mkdir()
    for filename, content in task["initial_files"].items():
        path = workspace / filename
        if not path.resolve().is_relative_to(workspace.resolve()):
            raise ValueError("Initial file escapes the task workspace")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    shutil.copytree(skill_dir, workspace / "skills" / skill_dir.name)
    plain_context.prepare_workspace(workspace, {})
    (workspace / "USER.md").write_text("# User\n")
    session = uuid4().hex
    with router(settings, output) as routed:
        result = run_agent(workspace, home, task["user_request"], routed, session, output)
    transcript = home / ".openclaw/agents/main/sessions" / f"{session}.jsonl"
    messages = public_messages(transcript)
    quiet = json.loads((home / "agent-quiescence.json").read_text())
    complete = result.returncode == 0 and quiet.get("quiescent") is True and _closed_trace(messages)
    sealed_deadline = (quiet.get("deadline_expired") is True
                       and quiet.get("termination_reason") == "deadline_expired"
                       and quiet.get("quiescent") is True and quiet.get("surviving_writers") == [])
    return {
        "task_id": task["task_id"],
        "real_execution": any(m["role"] == "assistant" for m in messages),
        "complete": complete,
        "status": "completed" if complete else "unknown",
        "messages": messages,
        "source_transcript": str(transcript.relative_to(ROOT)),
        "task_result": grade(workspace, task) if complete or sealed_deadline else {"status": "unknown"},
    }


def _budget(config, evidence, stage):
    from .tasks import task_specs

    limits = config["budgets"]
    stages = {
        spec["task_id"]: {
            "max_requests": limits["case_requests"],
            "max_tokens": None,
            "wall_seconds": limits["case_seconds"],
        }
        for spec in task_specs()
    }
    stages["drafts"] = {
        "max_requests": limits["requests"] - sum(item["max_requests"] for item in stages.values()),
        "max_tokens": None,
        "wall_seconds": limits["wall_seconds"],
    }
    return {
        "context_length": 32768,
        "local_request_budget_stage": stage,
        "local_request_budget": {
            "path": str(evidence / "logs/budget.json"),
            "max_requests": limits["requests"],
            "max_tokens": limits["tokens"],
            "wall_seconds": limits["wall_seconds"],
            "stages": stages,
        },
    }


def _write_task(task, dataset):
    initial = dataset / "tasks" / task["task_id"] / "initial"
    save(initial.parent / "task.json", task)
    for filename, content in task["initial_files"].items():
        path = initial / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def _duplicate_task(task, task_path):
    for other_path in sorted(task_path.parent.parent.glob("*/task.json")):
        if other_path == task_path:
            continue
        other = json.loads(other_path.read_text())
        if other["task_family_id"] == task["task_family_id"] and other["initial_files"] == task["initial_files"]:
            return other_path
    return None


def _author_task(spec, skill, root, complete):
    from .tasks import author_request, materialize

    task_path = root / "task.json"
    if task_path.exists():
        task = json.loads(task_path.read_text())
        if _duplicate_task(task, task_path):
            raise ValueError("Retained duplicate task cannot be rewritten; use a new run for an unexecuted candidate")
        return task
    messages, schema = author_request(spec, (skill / "SKILL.md").read_text())
    for attempt in range(1, 4):
        path = root / "author" / f"{attempt:02d}.json"
        if path.exists():
            record = json.loads(path.read_text())
        else:
            temperature = 0 if attempt == 1 else 0.7
            record = {
                "response": complete(messages, schema=schema, max_tokens=2048, temperature=temperature),
                "temperature": temperature,
            }
            save(path, record)
        task = record["task"] if "task" in record else materialize(spec, json.loads(record["response"]))
        duplicate = _duplicate_task(task, task_path)
        if duplicate:
            record.update(status="duplicate", duplicate_of=str(duplicate.relative_to(ROOT)))
            save(path, record)
            continue
        record["status"] = "accepted"
        save(path, record)
        save(task_path, task)
        return task
    raise ValueError(f"No distinct task after 3 author candidates: {root / 'author'}")


def _process(spec, config, evidence, dataset, service, complete):
    from .reward import check_structure, review_completion, score_completion

    root = evidence / "cases" / spec["task_id"]
    root.mkdir(parents=True, exist_ok=True)
    accepted = root / "accepted.json"
    if accepted.exists():
        return json.loads(accepted.read_text())
    skill = ROOT / config["skill_bank"] / spec["skill_id"]
    task = _author_task(spec, skill, root, complete)
    _write_task(task, dataset)
    execution_path = root / "execution.json"
    if execution_path.exists():
        execution = json.loads(execution_path.read_text())
    else:
        settings = runtime(config, service)
        settings.update(_budget(config, evidence, spec["task_id"]))
        seconds = config["budgets"]["case_seconds"]
        settings.update(
            agent_timeout_seconds=seconds,
            command_timeout_seconds=seconds + 60,
            gateway_request_timeout_seconds=config["budgets"]["request_seconds"],
            native_llm_request_timeout_seconds=config["budgets"]["request_seconds"],
        )
        execution = _execute(task, skill, root / "native", settings)
        save(execution_path, execution)
    prompt = editor_input(task, execution, (evidence / "prompts/writer.txt").read_text())
    source_tokens = token_lengths(prompt, "", config)
    if source_tokens["prompt"] > config["training"]["max_length"] - config["training"]["max_completion_length"]:
        raise ValueError("Complete source exceeds the training context limit")
    schema = writer_schema(json.loads(prompt[1]["content"])["recorded_trajectory"])
    for attempt in range(1, 4):
        draft = root / "drafts" / f"{attempt:02d}"
        draft.mkdir(parents=True, exist_ok=True)
        target, rules_path, review_path = draft / "teacher.txt", draft / "rules.json", draft / "review.json"
        if target.exists():
            completion = target.read_text()
        else:
            completion = complete(
                prompt,
                schema=schema,
                max_tokens=config["training"]["max_completion_length"],
                temperature=0 if attempt == 1 else 0.7,
            )
            target.write_text(completion)
        tokens = token_lengths(prompt, completion, config)
        structure = check_structure(prompt, completion)
        if (
            tokens["total"] > config["training"]["max_length"]
            or tokens["completion"] > config["training"]["max_completion_length"]
        ):
            structure.update(status="invalid", passed=False, reason="Complete target exceeds the training token limits")
        save(draft / "structure.json", structure)
        if rules_path.exists():
            rules = json.loads(rules_path.read_text())
        else:
            rules = score_completion(prompt, completion)
            save(rules_path, rules)
        if not structure["passed"]:
            save(review_path, {"status": "not_run", "reason": structure["reason"]})
            continue
        if review_path.exists():
            review = json.loads(review_path.read_text())
        else:
            review = review_completion(prompt, completion, complete)
            save(review_path, review)
        if review.get("status") == "completed" and review.get("fact_preservation") == review.get("coherence") == 2:
            break
    else:
        raise ValueError(
            f"No teacher candidate passed structure and independent review after 3 drafts: {root / 'drafts'}"
        )
    row = {key: spec[key] for key in ("task_id", "skill_id", "task_family_id", "split")}
    row.update(
        id=spec["task_id"],
        prompt=prompt,
        completion=completion,
        structure=structure,
        rules=rules,
        source_execution=str(execution_path.relative_to(ROOT)),
        review=review,
        tokens=tokens,
        draft_attempt=attempt,
    )
    save(accepted, row)
    return row


def _collection_workers(config):
    workers = config.get("collection_workers", 3)
    if type(workers) is not int or workers < 1:
        raise ValueError("collection_workers must be a positive integer")
    return workers


def prepare_dataset(config_path, run_id, *, smoke=False, reuse_from=None):
    """Resume retained completed stages, with one real case per domain before expansion."""

    for identifier in (run_id, reuse_from):
        if identifier is not None and (
            not identifier
            or identifier in {".", ".."}
            or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_." for c in identifier)
        ):
            raise ValueError("Invalid run ID")
    config = json.loads(Path(config_path).read_text())
    _collection_workers(config)
    evidence, artifacts = ROOT / "evidence/RL" / run_id, ROOT / "artifacts/RL" / run_id
    dataset = ROOT / config["dataset_dir"]
    evidence.mkdir(parents=True, exist_ok=True)
    artifacts.mkdir(parents=True, exist_ok=True)
    dataset.mkdir(parents=True, exist_ok=True)
    with (dataset / ".collection.lock").open("a") as dataset_lock, (evidence / "run.lock").open("a") as lock:
        fcntl.flock(dataset_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        manifest = dataset / "dataset.json"
        if manifest.exists():
            current = json.loads(manifest.read_text())
            owner = current.get("run_id")
            if owner not in {None, run_id, reuse_from} or (owner is None and any(current["counts"].values())):
                raise ValueError("Dataset belongs to another run; use --reuse-from to continue it")
        if reuse_from:
            _reuse(ROOT / "evidence/RL" / reuse_from, evidence, config)
        return _prepare(config, evidence, artifacts, dataset, smoke=smoke)


def _reuse(previous, evidence, config):
    """Reuse accepted rows and retain unaccepted drafts for fresh independent review."""
    from .reward import check_structure

    prior_config = json.loads((previous / "config.json").read_text())
    if previous == evidence or {k: v for k, v in prior_config.items() if k != "collection_workers"} != {
        k: v for k, v in config.items() if k != "collection_workers"
    }:
        raise ValueError("Reuse requires a different run with the same configuration")
    for source, name in (
        (WRITER_PROMPT, "writer.txt"),
        (DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
        (DIRECTORY / "prompts/editor-review.txt", "review.txt"),
    ):
        if source.read_bytes() != (previous / "prompts" / name).read_bytes():
            raise ValueError("Reuse requires identical model prompts")
    reused = []
    for path in sorted((previous / "cases").glob("*/author/*.json")):
        target = evidence / path.relative_to(previous)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    for task_path in sorted((previous / "cases").glob("*/task.json")):
        destination = evidence / "cases" / task_path.parent.name
        destination.mkdir(parents=True, exist_ok=True)
        execution_path = task_path.parent / "execution.json"
        if not execution_path.exists() and not any(
            (task_path.parent / name).exists() for name in ("accepted.json", "native")
        ):
            task = json.loads(task_path.read_text())
            duplicate = _duplicate_task(task, task_path)
            if duplicate:
                rejected = destination / "author/01.json"
                if not rejected.exists():
                    save(
                        rejected,
                        {
                            "task": task,
                            "temperature": 0,
                            "status": "duplicate",
                            "duplicate_of": str(duplicate.relative_to(ROOT)),
                            "source_task": str(task_path.relative_to(ROOT)),
                            "source_models": str((previous / "logs/models").relative_to(ROOT)),
                        },
                    )
                continue
        if not (destination / "task.json").exists():
            shutil.copyfile(task_path, destination / "task.json")
        if not execution_path.exists():
            continue
        execution = json.loads(execution_path.read_text())
        if not execution.get("complete") or not (ROOT / execution["source_transcript"]).is_file():
            continue
        if not (destination / "execution.json").exists():
            save(destination / "execution.json", {**execution, "reused_from": str(execution_path.relative_to(ROOT))})
        accepted = task_path.parent / "accepted.json"
        if accepted.exists():
            row = json.loads(accepted.read_text())
            row["structure"] = check_structure(row, row["completion"])
            if not row["structure"]["passed"]:
                raise ValueError("Previously accepted target has invalid structure")
            if not (destination / "accepted.json").exists():
                save(destination / "accepted.json", row)
        else:
            prompt = editor_input(json.loads(task_path.read_text()), execution, WRITER_PROMPT.read_text())
            teachers = sorted(task_path.parent.glob("drafts/*/teacher.txt"))
            legacy = task_path.parent / "teacher.txt"
            if legacy.exists():
                teachers.append(legacy)
            candidates = []
            for teacher in teachers:
                if not check_structure(prompt, teacher.read_text())["passed"]:
                    continue
                review_path = teacher.with_name("review.json")
                review = json.loads(review_path.read_text()) if review_path.exists() else {}
                scores = [review.get(key) for key in ("fact_preservation", "coherence")]
                score = sum(scores) if all(type(value) in {int, float} and 0 <= value <= 2 for value in scores) else -1
                candidates.append((score, teacher))
            candidates.sort(key=lambda item: item[0], reverse=True)
            for index, (_, teacher) in enumerate(candidates[:3], start=1):
                draft = destination / "drafts" / f"{index:02d}"
                if not (draft / "teacher.txt").exists():
                    draft.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(teacher, draft / "teacher.txt")
                    save(draft / "reused-from.json", {"teacher": str(teacher.relative_to(ROOT))})
        reused.append(task_path.parent.name)
    save(evidence / "reuse.json", {"run_id": previous.name, "source_cases": reused, "prior_usage": _usage(previous)})


def _prepare(config, evidence, artifacts, dataset, *, smoke):
    from .tasks import task_specs

    workers = _collection_workers(config)
    snapshot = evidence / "config.json"
    if snapshot.exists() and json.loads(snapshot.read_text()) != config:
        raise ValueError("Run configuration changed; use a new run ID")
    if not snapshot.exists():
        save(snapshot, config)
        save(
            evidence / "source-version.json",
            {
                "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, cwd=ROOT).strip(),
                "working_tree_changes": subprocess.check_output(
                    ["git", "status", "--short", "--", "experiments/RL", "experiments/ourmethod/prompts"],
                    text=True,
                    cwd=ROOT,
                ),
            },
        )
        prompts = evidence / "prompts"
        prompts.mkdir()
        for source, name in (
            (WRITER_PROMPT, "writer.txt"),
            (DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
            (DIRECTORY / "prompts/editor-review.txt", "review.txt"),
        ):
            shutil.copyfile(source, prompts / name)
        shutil.copytree(DIRECTORY / "editor", evidence / "source/editor", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copyfile(DIRECTORY / "common/models.py", evidence / "source/models.py")
        (evidence / "source/legacy").mkdir()
        shutil.copyfile(DIRECTORY / "common/local_backend.py", evidence / "source/legacy/local_backend.py")
        shutil.copyfile(DIRECTORY / "__main__.py", evidence / "source/__main__.py")
    for source, name in (
        (WRITER_PROMPT, "writer.txt"),
        (DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
        (DIRECTORY / "prompts/editor-review.txt", "review.txt"),
    ):
        if source.read_bytes() != (evidence / "prompts" / name).read_bytes():
            raise ValueError("Run prompt changed; use a new run ID")
    specs = task_specs()
    save(dataset / "tasks.json", specs)
    selected = specs
    if smoke:
        selected = list(
            {spec["skill_id"]: next(s for s in specs if s["skill_id"] == spec["skill_id"]) for spec in specs}.values()
        )
    else:
        first = [
            next(s for s in specs if s["skill_id"] == skill) for skill in dict.fromkeys(s["skill_id"] for s in specs)
        ]
        if not all((evidence / "cases" / s["task_id"] / "accepted.json").exists() for s in first):
            raise ValueError("Run the six-domain smoke before the full collection")
    budget = LocalRequestBudget(_budget(config, evidence, "drafts"))
    budget.start()
    previous = json.loads((artifacts / "summary.json").read_text()) if (artifacts / "summary.json").exists() else {}
    progress = {
        "run_id": evidence.name,
        "status": "running",
        "stage": "collect",
        "planned": PLANNED,
        "smoke": smoke,
        "started_at": previous.get("started_at", time.time()),
        "cases": previous.get("cases", {}),
    }
    families = {}
    for spec in selected:
        if (evidence / "cases" / spec["task_id"] / "accepted.json").exists():
            progress["cases"].setdefault(spec["task_id"], {"status": "approved", "reused": True, "seconds": 0})
        else:
            families.setdefault(spec["task_family_id"], []).append(spec)
    if any(len(family) > 2 for family in families.values()):
        raise ValueError("Collection families must contain at most two pending cases")
    families = list(families.values())
    save(artifacts / "summary.json", progress)

    def record(spec, status):
        progress["cases"][spec["task_id"]] = status
        save(artifacts / "summary.json", progress)
        print(json.dumps({"task_id": spec["task_id"], **status}), flush=True)

    try:
        if families:
            available = iter(families)
            concurrency = min(workers, len(families))
            with model_service(
                "qwen",
                {"qwen": "Qwen3.8-27B"},
                evidence,
                f"collect-{uuid4().hex}",
                wall_seconds=config["budgets"]["wall_seconds"],
                request_timeout_seconds=config["budgets"]["request_seconds"],
                max_num_seqs=concurrency,
            ) as service:

                def complete(messages, **kwargs):
                    budget.reserve()
                    return service.complete(messages, **kwargs)

                stopped = Event()

                def collect(spec):
                    if stopped.is_set():
                        return None
                    started = time.monotonic()
                    try:
                        _process(spec, config, evidence, dataset, service, complete)
                    except BaseException:
                        stopped.set()
                        raise
                    return time.monotonic() - started

                errors = []
                with ThreadPoolExecutor(max_workers=workers) as executor:
                    pending = {}

                    def submit(family):
                        record(family[0], {"status": "started"})
                        pending[executor.submit(collect, family[0])] = family[0], family[1:]

                    for _ in range(concurrency):
                        submit(next(available))
                    try:
                        while pending:
                            done, _ = wait(pending, return_when=FIRST_COMPLETED)
                            following = []
                            for future in done:
                                spec, remaining = pending.pop(future)
                                if future.cancelled():
                                    record(spec, {"status": "cancelled"})
                                    continue
                                try:
                                    seconds = future.result()
                                except BaseException as error:
                                    stopped.set()
                                    errors.append(error)
                                    record(
                                        spec,
                                        {"status": "failed", "error_type": type(error).__name__, "error": str(error)},
                                    )
                                else:
                                    if seconds is None:
                                        record(spec, {"status": "cancelled"})
                                    else:
                                        record(spec, {"status": "approved", "seconds": seconds})
                                        following.append(remaining)
                            if stopped.is_set():
                                for future in pending:
                                    future.cancel()
                            else:
                                for remaining in following:
                                    family = remaining or next(available, None)
                                    if family:
                                        submit(family)
                    finally:
                        stopped.set()
                        for future in pending:
                            future.cancel()
                if errors:
                    raise errors[0]
        progress["status"] = "smoke_passed" if smoke else "completed"
    except BaseException as error:
        progress.update(status="failed", error_type=type(error).__name__, error=str(error))
        raise
    finally:
        rows = [json.loads(path.read_text()) for path in sorted((evidence / "cases").glob("*/accepted.json"))]
        progress.update(
            export=publish_dataset(dataset, rows, run_id=evidence.name), usage=_usage(evidence), finished_at=time.time()
        )
        progress["wall_seconds"] = progress["finished_at"] - progress["started_at"]
        save(artifacts / "summary.json", progress)
    return progress
