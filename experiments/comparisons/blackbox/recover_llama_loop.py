"""One fresh Llama recovery per stopped Night, with the approved loop guard."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import shutil
import socket
import time
from contextlib import contextmanager
from pathlib import Path

from experiments.comparisons.blackbox import recover_llama as previous
from scripts.injection import skill_cycles as cycles
from scripts.injection import user_context
from scripts.wildclawbench import environment, evolution
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.protocol import REPOSITORY, public_config, write_json

OWNERS = dict(previous.retry_llama.OWNERS)
RECOVERY_NAME = "evolver-loop-recovery"
TARGET_NIGHTS = {"ourmethod": 2, "baseline": 1}


def source_inputs(bank, sessions, config):
    """Require the specified administrative stop and the same complete input set."""
    method = config["method"]
    number = TARGET_NIGHTS[method]
    owner = OWNERS[method]
    directory = owner / f"nights/{number:02d}/proposals/evolution"
    if method == "baseline":
        directory /= "independent-instruction-recovery"
    source = directory / ("attempt-b308f9f9ed64" if method == "ourmethod" else "attempt")
    summary_path = directory / "proposal-summary.json"
    summary = previous.read(summary_path)
    stop_path = owner / f"operations/night{number:02d}-administrative-stop.json"
    stop = previous.read(stop_path)
    quiet_path = source / "openclaw-home/agent-quiescence.json"
    quiet = previous.read(quiet_path)
    terminal = {"quiescent": True, "surviving_writers": [], "agent_exit_code": -9, "deadline_expired": False}
    if (
        config.get("round") != number
        or not previous._approved_evolver_scope(config, source)
        or Path(bank).resolve() != (owner / f"banks/S{number - 1}").resolve()
        or source.is_symlink()
        or summary.get("attempt_dir") != str(source)
        or summary.get("status") != "failed"
        or summary.get("phase") != "native_running"
        or summary.get("candidates") != []
        or summary.get("source_bank_sha256") != engine.tree_hash(bank)
        or previous.read(source / "agent-process.json").get("returncode") != 247
        or stop.get("kind") != "administrative_stop"
        or (REPOSITORY / stop.get("quiescence_record", "")).resolve() != quiet_path.resolve()
        or any(quiet.get(key) != value or stop.get("outcome", {}).get(key) != value for key, value in terminal.items())
    ):
        raise ValueError("Loop recovery requires its unchanged, administratively stopped and quiescent Night")
    original = [previous.read(path) for path in sorted((source / "raw-sessions").glob("*.json"))]
    normalized = [previous.read(path) for path in sorted((source / "native-summaries").glob("*.json"))]
    identities = {row["execution_id"] for row in original}
    if (
        len(original) != 36
        or len(sessions) != 36
        or len(identities) != 36
        or {row["execution_id"]: row for row in original} != {row["execution_id"]: row for row in sessions}
        or len(normalized) != 36
        or {row["execution_id"] for row in normalized} != identities
        or any(not row.get("_summary") for row in normalized)
        or previous.read(source / "user-context/base.json").get("request_identity")
        != user_context.request_identity(config)
        or (source / "EVOLVE_AGENTS.md").read_text() != evolution._scoped_native_prompt(config)
        or summary["settings"].get("seed") != config.get("seed")
        or config.get("seed") != 42
    ):
        raise ValueError("Loop recovery must reuse the original 36 inputs, summaries, sampling and prompt")
    return (
        source,
        summary,
        {"source_summary": previous.reference(summary_path), "administrative_stop": previous.reference(stop_path)},
        normalized,
    )


@contextmanager
def evolver_router(config, directory):
    """Keep fresh native requests separate while sharing the existing cumulative budget."""
    from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    logs = directory.parent.parent / "logs" / RECOVERY_NAME
    local = {
        **config,
        "router_port": port,
        "local_api_base_url": endpoint,
        "llm_base_url": endpoint,
        "gateway_log_dir": str(logs / "api-evidence"),
        "output_run_dir": str(logs),
    }
    router = directory / "router"
    write_json(router / "gateway-config.json", public_config(local))
    ownership = start_gateway(local, router)
    if ownership is None:
        raise RuntimeError("Independent Evolver port was claimed by another router")
    try:
        yield local
    finally:
        stop_gateway(ownership)


def prepare_candidate(bank, sessions, config):
    """Seal one new candidate before validation; never resample a started attempt."""
    from experiments.comparisons.blackbox import llama_loop_guard

    if (
        not getattr(evolution._whole_night, "_approved_llama_instructions", False)
        or not getattr(evolution._whole_night, "_approved_llama_loop_guard", False)
        or not getattr(environment.run_evolver, "_approved_llama_tools", False)
    ):
        raise ValueError("Loop recovery requires all approved Llama runtime contexts")
    source, previous_summary, source_refs, normalized = source_inputs(bank, sessions, config)
    owner = OWNERS[config["method"]]
    night = owner / f"nights/{config['round']:02d}"
    recovery = owner / "operations" / RECOVERY_NAME
    selector = recovery / "collector-revision.json"
    if selector.exists():
        selected = previous.reference(selector)
        revision = engine._collector_revision({**config, "collector_revision": selected}, night)
        summary = previous.read(revision["summary"]["path"])
        if summary.get("status") != "completed" or not summary.get("candidates"):
            raise ValueError("Loop recovery selector lacks its completed candidate")
        return selected
    destination = night / "proposals/evolution/independent-loop-recovery"
    attempt = destination / "attempt"
    summary_path = destination / "proposal-summary.json"
    if attempt.exists():
        raise evolution.EvolutionError("The one loop recovery attempt already started; inspect its recorded outcome")
    attempt.mkdir(parents=True)
    for name in ("raw-sessions", "native-summaries", "user-context"):
        shutil.copytree(source / name, attempt / name)
    origin = {
        **source_refs,
        "source_attempt": str(source),
        "attempt": str(attempt),
        "evolver_seed": 42,
        "new_summary_calls": 0,
        "partial_workspace_reused": False,
        "original_prompt_reused": True,
        "source": previous.reference(Path(__file__)),
        "loop_guard_source": previous.reference(Path(llama_loop_guard.__file__)),
    }
    write_json(recovery / "recovery.json", origin)
    record = {
        **copy.deepcopy(previous_summary),
        "status": "running",
        "phase": "native_running",
        "attempt_dir": str(attempt),
        "candidates": [],
        "independent_retry": origin,
        "source_input_fingerprint": previous_summary["input_fingerprint"],
        "input_fingerprint": engine.canonical_hash(origin),
    }
    for key in ("error", "error_type", "elapsed_seconds", "failure_kind"):
        record.pop(key, None)
    write_json(summary_path, record)
    files = {
        path.name: evolution.read_skill_bundle(path)
        for path in sorted(Path(bank).iterdir())
        if path.is_dir() and (path / "SKILL.md").is_file()
    }
    started = time.monotonic()
    try:
        with evolver_router(config, recovery) as routed:
            from scripts.wildclawbench.gateway import user_context_budget, user_summary_budget

            night_id = "night-" + hashlib.sha256(str(night).encode()).hexdigest()[:24]
            endpoint = routed["local_api_base_url"].removesuffix("/v1") + f"/runs/{night_id}/v1"
            native = evolution._configuration(
                {
                    **routed,
                    "llm_base_url": endpoint,
                    "local_api_base_url": endpoint,
                    "_user_context_token_count": user_context_budget,
                    "_user_summary_token_count": user_summary_budget,
                }
            )
            record["settings"].update(llm_base_url=endpoint, agent_timeout=native["agent_timeout"])
            write_json(summary_path, record)
            candidates = asyncio.run(
                evolution._whole_night(attempt, bank, files, normalized, native, record, summary_path)
            )
        if not candidates:
            raise evolution.CandidateGenerationError("Loop recovery produced no eligible candidate")
        record.update(status="completed", candidates=candidates, elapsed_seconds=time.monotonic() - started)
        write_json(summary_path, record)
        candidates_path = destination / "candidates.json"
        write_json(candidates_path, candidates)
        write_json(
            selector,
            {
                "policy": "native-collector-revision-v1",
                "protocol_hash": config["protocol_hash"],
                "night_dir": str(night.resolve()),
                "summary": previous.reference(summary_path),
                "candidates": previous.reference(candidates_path),
                "independent_retry": previous.reference(recovery / "recovery.json"),
            },
        )
        return previous.reference(selector)
    except BaseException as error:
        record.update(
            status="failed",
            error_type=type(error).__name__,
            error=str(error),
            elapsed_seconds=time.monotonic() - started,
        )
        write_json(summary_path, record)
        raise


def recover_night(number, bank, sessions, tasks, branch, config, overall, ensure_gateway):
    night = Path(branch) / f"nights/{number:02d}"
    local = cycles._phase_config(config, Path(branch) / "operations" / RECOVERY_NAME, "night", overall)
    local["collector_revision"] = prepare_candidate(bank, sessions, local)
    ensure_gateway(local)
    updated = engine.night(number, bank, sessions, tasks, branch, local)
    inputs = Path(branch) / f"rounds/{number:02d}/inputs"
    cycles.summary_delivery(night, inputs, previous.read(inputs / "manifest.json"), local)
    return updated, cycles._read(night / "publication.json", {}), None


@contextmanager
def installed():
    original = cycles._repeated_night

    def recovered(number, bank, sessions, tasks, branch, config, overall, ensure_gateway):
        method = next((name for name, owner in OWNERS.items() if Path(branch).resolve() == owner.resolve()), None)
        if method is not None:
            publication = Path(branch) / f"nights/{number:02d}/publication.json"
            if publication.is_file():
                published = previous.read(publication)
                local = dict(config)
                if published.get("collector_revision"):
                    local["collector_revision"] = published["collector_revision"]
                updated = engine.night(number, bank, sessions, tasks, branch, local)
                return updated, published, None
            if number == TARGET_NIGHTS[method]:
                return recover_night(number, bank, sessions, tasks, branch, config, overall, ensure_gateway)
        return original(number, bank, sessions, tasks, branch, config, overall, ensure_gateway)

    cycles._repeated_night = recovered
    try:
        yield
    finally:
        cycles._repeated_night = original


def run_method(method):
    if method == "ourmethod":
        return previous.run_writer_recovery(approved_prompt=True, cached=True)
    if method != "baseline":
        raise ValueError("Loop recovery only supports the two Llama methods")
    from experiments.baseline import trajectory_injection as fixed
    from experiments.comparisons.blackbox.continuation import run_method as continue_method

    selection = previous.read(previous.retry_llama.DIRECTORY / "selection.json")
    if selection["status"] != "ready" or len(selection["selected"]) != 6:
        raise ValueError("Baseline recovery requires the original six selected contributions")
    sessions = [row["session"] for row in fixed._read_reference(selection["contribution_results"])[1]]
    fixed.install()
    original = cycles.night_inputs
    cycles.night_inputs = previous.retry_llama.selected_inputs(
        original, sessions, selection["contribution_receipt"], selection["original_results"]
    )
    try:
        return continue_method("llama", method)
    finally:
        cycles.night_inputs = original


def run_loop_recovery():
    from experiments.comparisons.blackbox.llama_loop_guard import approved_loop_guard

    with (
        previous.approved_writer_prompt(),
        previous.approved_evolver_prompt(instruction_recovery=True),
        previous.approved_evolver_tools(),
        approved_loop_guard(),
        installed(),
    ):
        return previous._run_recovery_methods(
            tuple((method, lambda method=method: run_method(method)) for method in ("ourmethod", "baseline")),
            "loop-recovery-failures.json",
        )


def launch_loop_recovery():
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=previous.writer_prompt_revision())
    launch(previous.retry_llama.ENTRY, previous.retry_llama.RUN, experiment=run_loop_recovery)
