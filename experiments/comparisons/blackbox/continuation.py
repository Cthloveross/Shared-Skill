"""Continue the three unfinished blackbox branches without resetting measured usage."""

from __future__ import annotations

import hashlib
import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.injection import resilient_runner, skill_cycles
from scripts.wildclawbench import blackbox_longitudinal, blackbox_run
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.protocol import REPOSITORY, write_json

WINDOW = "continuation-20261119"


def read(path):
    return json.loads(Path(path).read_bytes())


def reference(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def prepare_window(shared, config):
    """Keep old clocks and cumulative counters; grant this continuation one wall window."""
    directory = shared / "operations" / WINDOW
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / "wall-window.json"
    if record.exists():
        return read(record)
    started = time.time()
    changes = {}
    for label, path in (
        ("matrix", Path(config["overall_budget_path"])),
        ("local", Path(config["local_request_budget"]["path"])),
    ):
        original = directory / f"previous-{label}-budget.json"
        if not original.exists():
            shutil.copy2(path, original)
        before = read(original)
        current = read(path)
        if current != before:
            raise ValueError("Unfinished wall-window preparation requires reconciliation")
        seconds = before["limit_seconds"] if label == "matrix" else before["contract"]["wall_seconds"]
        after = {**before, "started_epoch": started, "deadline_epoch": None if seconds is None else started + seconds}
        if "started_at" in after:
            after["started_at"] = datetime.fromtimestamp(started, timezone.utc).isoformat()
        changes[label] = {"path": str(path), "original": str(original), "before": before, "after": after}
    result = {
        "reason": "User resumed the unfinished four-group goal after stopped background jobs",
        "started_at": datetime.fromtimestamp(started, timezone.utc).isoformat(),
        "usage_counters_reset": False,
        "changes": changes,
    }
    write_json(record, result)
    for change in changes.values():
        write_json(Path(change["path"]), change["after"])
    return result


def prepare_run(model, *, approved_prompt_revision=None):
    from experiments.comparisons.blackbox.continue_four import RUNS

    if approved_prompt_revision is not None:
        from experiments.comparisons.blackbox.recover_llama import writer_prompt_revision

        if model != "llama" or approved_prompt_revision != writer_prompt_revision():
            raise ValueError("Continuation requires the exact user-approved Llama writer prompt revision")
    entry = REPOSITORY / "experiments/baseline/blackbox" / ("config.json" if model == "qwen" else "config-llama.json")
    _, shared, _, config = settings(entry, RUNS[model])
    directory = shared / "operations" / WINDOW
    directory.mkdir(parents=True, exist_ok=True)
    revision_path = shared / "operations/implementation-revision.json"
    original = directory / "previous-implementation-revision.json"
    if not original.exists():
        shutil.copy2(revision_path, original)
    revision = read(original)
    frozen = read(shared / "frozen-protocol.json")
    changed = {row["path"]: row for row in revision["source_changes"]}
    reviewed = {"scripts/wildclawbench/blackbox_longitudinal.py", "scripts/wildclawbench/blackbox_run.py"}
    for source, before in frozen["source_hashes"].items():
        after = reference(blackbox_run._frozen_source(source, before, repository=REPOSITORY))["sha256"]
        if source in reviewed and before != after:
            changed[source] = {"path": source, "before_sha256": before, "after_sha256": after}
        elif approved_prompt_revision is not None and source == approved_prompt_revision["path"]:
            if (before, after) != (approved_prompt_revision["before_sha256"], approved_prompt_revision["after_sha256"]):
                raise ValueError("The approved prompt revision differs from the frozen and current source bytes")
            changed[source] = dict(approved_prompt_revision)
        elif (
            approved_prompt_revision is not None
            and source == "experiments/ourmethod/prompts/README.md"
            and before != after
        ):
            changed[source] = {"path": source, "before_sha256": before, "after_sha256": after}
        elif after != changed.get(source, {}).get("after_sha256", before):
            raise ValueError("Unreviewed source changed: " + source)
    revision["source_changes"] = list(changed.values())
    revision["reason"] += " Continue methods independently; allow a longer whole-Night validation window."
    if approved_prompt_revision is not None:
        revision["approved_prompt_revision"] = dict(approved_prompt_revision)
        revision["reason"] += " Apply the user-approved writer tool-call clarification only to failed Llama rewrites."
    write_json(revision_path, revision)
    state = read(shared / "state.json")
    state["implementation_revision"] = reference(revision_path)
    write_json(shared / "state.json", state)
    blackbox_run._resume_assignments(shared, frozen)
    prepare_window(shared, config)
    return config


def run_method(model, method):
    from experiments.comparisons.blackbox.continue_four import RUNS

    entry = (
        REPOSITORY / "experiments" / method / "blackbox" / ("config.json" if model == "qwen" else "config-llama.json")
    )
    _, shared, _, config = settings(entry, RUNS[model])
    owners = {name: REPOSITORY / "evidence" / name / shared.name for name in blackbox_longitudinal.METHODS}
    frozen = read(shared / "frozen-protocol.json")
    with engine.exclusive_run(shared):
        assignments = blackbox_run._resume_assignments(shared, frozen)
        if assignments is None:
            raise ValueError("Continuation requires its reviewed implementation revision")
        try:
            return blackbox_longitudinal.execute(
                config, assignments, shared, owners, methods=(method,), night_budget_seconds=7200
            )
        except KeyboardInterrupt:
            engine.update_state(shared, "interrupted")
            raise
        except Exception as error:
            engine.update_state(shared, "failed", error_type=type(error).__name__, error=str(error))
            raise
        finally:
            for name, owner in owners.items():
                blackbox_run._publish(name, owner, shared, frozen)


def run_llama():
    from experiments.baseline import trajectory_injection as fixed
    from experiments.comparisons.blackbox import recover_llama, retry_llama
    from scripts.wildclawbench.evolution import EvolutionError

    state = read(retry_llama.DIRECTORY / "selection.json")
    if state["status"] != "ready" or len(state["selected"]) != 6:
        raise ValueError("Llama Night1 still requires six selected contributions")
    sessions = [row["session"] for row in fixed._read_reference(state["contribution_results"])[1]]
    fixed.install()
    original = skill_cycles.night_inputs
    skill_cycles.night_inputs = retry_llama.selected_inputs(
        original, sessions, state["contribution_receipt"], state["original_results"]
    )
    failures = {}
    try:
        for method in ("ourmethod", "baseline"):
            try:
                with recover_llama.installed():
                    run_method("llama", method)
            except engine.NightCompletionRequired as error:
                failures[method] = str(error)
            except resilient_runner.ProtocolError as error:
                if not isinstance(error.__cause__, EvolutionError):
                    raise
                failures[method] = str(error)
            except EvolutionError as error:
                failures[method] = str(error)
            except RuntimeError as error:
                if str(error) not in {
                    "Night1 ourmethod trajectory coverage is incomplete",
                    "Night1 ourmethod requires six completed generated trajectory rewrites",
                }:
                    raise
                failures[method] = str(error)
            write_json(retry_llama.SHARED / "operations" / WINDOW / "method-failures.json", failures)
            print(
                json.dumps(
                    {
                        "method": method,
                        "status": "failed" if method in failures else "completed",
                        "error": failures.get(method),
                    }
                ),
                flush=True,
            )
    finally:
        skill_cycles.night_inputs = original
    if failures:
        raise RuntimeError("Llama methods remain incomplete: " + json.dumps(failures))
