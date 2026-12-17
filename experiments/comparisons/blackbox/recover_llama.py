"""Independent, bounded Llama Night1 recovery with original failures retained."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import shutil
import signal
import socket
import time
from contextlib import contextmanager
from pathlib import Path
from threading import local as thread_local

from experiments.comparisons.blackbox import retry_llama
from scripts.injection import skill_cycles as cycles
from scripts.wildclawbench import evolution
from scripts.wildclawbench import run as engine
from scripts.wildclawbench.protocol import public_config, write_json

OWNER = retry_llama.OWNERS["baseline"]
RECOVERY = OWNER / "operations/evolver-retry"
EVOLVER_SEED = 43
WRITER_OWNER = retry_llama.OWNERS["ourmethod"]
WRITER_RECOVERY = WRITER_OWNER / "operations/writer-retry"
WRITER_FAILED = {"3551e274f08894fb5ef5f3d4", "3a0930b5c2ff76a4dc55990b"}
WRITER_PROMPT_PATH = "experiments/ourmethod/prompts/trajectory-rewirte-fixed.txt"
WRITER_FROZEN_PROMPT = retry_llama.SHARED / "source" / WRITER_PROMPT_PATH
WRITER_ORIGINAL_PROMPT_SHA256 = "f668cfae0db44a965bcb5554b1aed622c4d21ec2eaeefce7fc2e061621068289"
WRITER_APPROVED_SENTENCE = (
    "Represent the supplied operation as an assistant.content toolCall named exec with arguments.command, "
    "followed by its toolResult; narration alone is insufficient."
)
EVOLVER_APPROVED_SENTENCE = (
    "This local execution environment does not support threaded subagent sessions; "
    "inspect and edit the supplied skill files directly in the current session."
)
EVOLVER_REMOVED_SENTENCE = (
    "If a task is more complex or takes longer, spawn a sub-agent. "
    "Completion is push-based: it will auto-announce when done."
)
EVOLVER_TOOLS = ["read", "write", "edit", "exec"]
EVOLVER_INSTRUCTION_APPENDIX = (
    "Read /work/evolution/EVOLVE_AGENTS.md with the read tool before editing; preserve the existing YAML "
    "frontmatter and create the required history file with exact source IDs from the supplied sessions. "
    "Use read, write, or edit for file operations; shell read and Git commands are not part of this task."
)
WRITER_LAUNCH_SOURCE = retry_llama.SHARED / "operations/continuation-20261119/source/recover_llama-20261119-1354.py"
TOOL_LAUNCH_SOURCE = retry_llama.SHARED / "operations/continuation-20261119/source/recover_llama-20261119-1432.py"
BOUNDED_LAUNCH_SOURCE = retry_llama.SHARED / "operations/continuation-20261119/source/recover_llama-20261119-1440.py"


def read(path):
    return json.loads(Path(path).read_bytes())


def reference(path):
    return retry_llama.reference(path)


def _evolver_plan(attempt_number, seed, *, method=None):
    if method is not None:
        if (attempt_number, seed) not in {(4, 42), (5, 43), (6, 44), (7, 42)} or method not in (
            "baseline",
            "ourmethod",
        ):
            raise ValueError("Llama recovery requires an explicitly approved attempt and seed")
        owner = OWNER if method == "baseline" else WRITER_OWNER
        suffix = "" if seed == 42 else f"-{seed - 41:02d}"
        name = "evolver-instruction-recovery" if attempt_number == 7 else "evolver-tool-recovery" + suffix
        return owner / "operations" / name, {
            "attempt_number": attempt_number,
            "seed": seed,
            "method": method,
        }
    if (attempt_number, seed) not in {(1, 43), (2, 44), (3, 42)}:
        raise ValueError("Only Llama Evolver retries 01/43, 02/44 and approved-prompt 03/42 are allowed")
    directory = RECOVERY if attempt_number == 1 else OWNER / "operations" / f"evolver-retry-{attempt_number:02d}"
    options = {} if attempt_number == 1 else {"attempt_number": attempt_number, "seed": seed}
    return directory, options


@contextmanager
def evolver_router(config, *, attempt_number=1, seed=EVOLVER_SEED, method=None):
    """Change the seed only for native generation; leave the formal router intact."""
    from scripts.wildclawbench.alignment_validation import start_gateway, stop_gateway

    recovery, _ = _evolver_plan(attempt_number, seed, method=method)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}/v1"
    directory = recovery / "router"
    logs = recovery.parent.parent / "logs" / recovery.name
    local = {
        **config,
        "seed": seed,
        "router_port": port,
        "local_api_base_url": endpoint,
        "llm_base_url": endpoint,
        "gateway_log_dir": str(logs / "api-evidence"),
        "output_run_dir": str(logs),
    }
    write_json(directory / "gateway-config.json", public_config(local))
    ownership = start_gateway(local, directory)
    if ownership is None:
        raise RuntimeError("Independent Evolver port was claimed by another router")
    try:
        yield local
    finally:
        stop_gateway(ownership)


def original_inputs(bank, sessions, config):
    """Authenticate the failed generation and its complete selected contributions."""
    night = OWNER / "nights/01"
    summary_path = night / "proposals/evolution/proposal-summary.json"
    summary = read(summary_path)
    failure = read(night / "failure.json")
    source = Path(summary["attempt_dir"])
    quiet = read(source / "openclaw-home/agent-quiescence.json")
    process = read(source / "agent-process.json")
    if (
        summary.get("status") != "failed"
        or summary.get("candidates") != []
        or failure.get("status") != "evolution_incomplete"
        or failure.get("proposal") != reference(summary_path)
        or source.parent.resolve() != (night / "proposals/evolution").resolve()
        or source.is_symlink()
        or process.get("returncode") != 124
        or quiet.get("quiescent") is not True
        or quiet.get("surviving_writers") != []
        or quiet.get("deadline_expired") is not True
        or summary.get("source_bank_sha256") != engine.tree_hash(bank)
    ):
        raise ValueError("Independent retry lacks its original exhausted, quiescent Night")
    originals = [read(path) for path in sorted((source / "raw-sessions").glob("*.json"))]
    if (
        len(originals) != 36
        or len(sessions) != 36
        or {row["execution_id"]: row for row in originals} != {row["execution_id"]: row for row in sessions}
    ):
        raise ValueError("Independent retry contributions differ from the selected six and original cohort")
    normalized = [read(path) for path in sorted((source / "native-summaries").glob("*.json"))]
    if (
        len(normalized) != 36
        or {row["execution_id"] for row in normalized} != {row["execution_id"] for row in originals}
        or any(not row.get("_summary") for row in normalized)
    ):
        raise ValueError("Independent retry lacks the original complete native summaries")
    if (source / "EVOLVE_AGENTS.md").read_text() != evolution._scoped_native_prompt(config):
        raise ValueError("Independent retry would change the original Evolver instructions")
    return source, summary, normalized


def prior_evolver_failure(source, previous, *, attempt_number=1):
    """Authenticate a prior original-prompt retry and its immutable input chain."""
    if attempt_number not in (1, 2):
        raise ValueError("Only the two original-prompt native failures may authorize a recovery")
    seed = 42 + attempt_number
    directory, _ = _evolver_plan(attempt_number, seed)
    night = OWNER / "nights/01"
    path = night / "proposals/evolution" / f"independent-retry-{attempt_number:02d}/proposal-summary.json"
    prior = read(path)
    attempt = path.parent / "attempt"
    quiet = read(attempt / "openclaw-home/agent-quiescence.json")
    process = read(attempt / "agent-process.json")
    origin = read(directory / "recovery.json")
    expected = {
        "source_summary": reference(night / "proposals/evolution/proposal-summary.json"),
        "source_failure": reference(night / "failure.json"),
        "source_attempt": str(source),
        "attempt": str(attempt),
        "evolver_seed": seed,
        "summary_seed": 42,
        "original_prompt_reused": True,
        "new_summary_calls": 0,
        "partial_workspace_reused": False,
    }
    if attempt_number == 2:
        expected["previous_independent_failure"] = prior_evolver_failure(source, previous)

    def unchanged(settings):
        return {k: v for k, v in settings.items() if k not in {"seed", "llm_base_url", "agent_timeout"}}

    if (
        prior.get("status") != "failed"
        or prior.get("error_type") != "CandidateGenerationError"
        or prior.get("candidates") != []
        or prior.get("attempt_dir") != str(attempt)
        or process.get("returncode") != 79
        or quiet.get("quiescent") is not True
        or quiet.get("surviving_writers") != []
        or quiet.get("agent_exit_code") != 0
        or origin != expected
        or prior.get("independent_retry") != expected
        or prior.get("source_bank_sha256") != previous.get("source_bank_sha256")
        or prior.get("source_input_fingerprint") != previous["input_fingerprint"]
        or prior.get("input_fingerprint")
        != engine.canonical_hash({"source": previous["input_fingerprint"], "evolver_seed": seed})
        or prior.get("settings", {}).get("seed") != seed
        or unchanged(prior.get("settings", {})) != unchanged(previous["settings"])
        or (attempt / "EVOLVE_AGENTS.md").read_bytes() != (source / "EVOLVE_AGENTS.md").read_bytes()
    ):
        raise ValueError("Native recovery requires the failed, quiescent prior retry with unchanged source and prompt")
    for relative in ("raw-sessions", "native-summaries", "user-context/requests"):
        original = {
            p.relative_to(source / relative): p.read_bytes() for p in (source / relative).rglob("*") if p.is_file()
        }
        copied = {
            p.relative_to(attempt / relative): p.read_bytes() for p in (attempt / relative).rglob("*") if p.is_file()
        }
        if not original or copied != original:
            raise ValueError("Prior retry changed its original sessions, summaries or compression cache")
    if (attempt / "user-context/base.json").read_bytes() != (source / "user-context/base.json").read_bytes():
        raise ValueError("Prior retry changed its original user context")
    return reference(path)


def prepare_candidate(bank, sessions, config, *, attempt_number=1, seed=EVOLVER_SEED, method=None):
    """Reuse original summaries and S0 for one explicitly numbered native retry."""
    recovery, options = _evolver_plan(attempt_number, seed, method=method)
    owner = WRITER_OWNER if method == "ourmethod" else OWNER
    night = owner / "nights/01"
    destination = (
        night
        / "proposals/evolution"
        / (recovery.name.replace("evolver", "independent", 1) if method else f"independent-retry-{attempt_number:02d}")
    )
    attempt = destination / "attempt"
    if attempt_number >= 3 and (
        not getattr(evolution._whole_night, "_approved_llama_bootstrap", False)
        or not _approved_evolver_scope(config, attempt)
    ):
        raise ValueError("Native recovery requires the approved Llama bootstrap context")
    if attempt_number == 7 and not getattr(evolution._whole_night, "_approved_llama_instructions", False):
        raise ValueError("Instruction recovery requires the exact approved two-sentence appendix")
    if method:
        from scripts.wildclawbench import environment

        if config.get("method") != method or not getattr(environment.run_evolver, "_approved_llama_tools", False):
            raise ValueError("Tool recovery requires its approved Llama runtime context")
        source, previous, normalized, prior_failure = tool_recovery_inputs(bank, sessions, config)
        if attempt_number == 7:
            prior_failure = prior_instruction_failure(bank, sessions, config)
        elif attempt_number > 4:
            prior_failure = prior_tool_failure(
                bank, sessions, config, attempt_number=attempt_number - 1, seed=seed - 1, method=method
            )
    else:
        source, previous, normalized = original_inputs(bank, sessions, config)
        prior_failure = (
            prior_evolver_failure(source, previous, attempt_number=attempt_number - 1) if attempt_number > 1 else None
        )
    selector = recovery / "collector-revision.json"
    if selector.exists():
        selected = reference(selector)
        revision = engine._collector_revision({**config, "collector_revision": selected}, night)
        summary = read(revision["summary"]["path"])
        if summary.get("status") != "completed" or not summary.get("candidates"):
            raise ValueError("Independent retry selector does not identify a completed candidate")
        return selected
    summary_path = destination / "proposal-summary.json"
    if attempt.exists():
        raise RuntimeError("The one independent Llama Evolver attempt already started; inspect its recorded outcome")
    attempt.mkdir(parents=True)
    for name in ("user-context", "raw-sessions", "native-summaries"):
        shutil.copytree(source / name, attempt / name)
    origin = {
        "source_summary": reference(night / "proposals/evolution/proposal-summary.json"),
        "source_failure": reference(night / "failure.json"),
        "source_attempt": str(source),
        "attempt": str(attempt),
        "evolver_seed": seed,
        "summary_seed": previous["settings"]["seed"],
        "original_prompt_reused": attempt_number < 3,
        "new_summary_calls": 0,
        "partial_workspace_reused": False,
    }
    if prior_failure is not None:
        origin["previous_independent_failure"] = prior_failure
    identity = {"source": previous["input_fingerprint"], "evolver_seed": seed}
    if attempt_number >= 3:
        origin["prompt_amendment"] = _evolver_bootstrap_amendment(instruction_recovery=attempt_number == 7)
        identity["approved_bootstrap_sha256"] = origin["prompt_amendment"]["approved_sha256"]
    if method:
        origin.update(
            approved_tools=EVOLVER_TOOLS, removed_instruction=EVOLVER_REMOVED_SENTENCE, source=reference(Path(__file__))
        )
        identity.update(approved_tools=EVOLVER_TOOLS, removed_instruction=EVOLVER_REMOVED_SENTENCE)
    write_json(recovery / "recovery.json", origin)
    record = {
        **copy.deepcopy(previous),
        "status": "running",
        "phase": "native_running",
        "attempt_dir": str(attempt),
        "candidates": [],
        "independent_retry": origin,
        "source_input_fingerprint": previous["input_fingerprint"],
        "input_fingerprint": engine.canonical_hash(identity),
    }
    for key in ("error", "error_type", "elapsed_seconds", "failure_kind"):
        record.pop(key, None)
    write_json(summary_path, record)
    bank_files = {
        path.name: evolution.read_skill_bundle(path)
        for path in sorted(Path(bank).iterdir())
        if path.is_dir() and (path / "SKILL.md").is_file()
    }
    started = time.monotonic()
    try:
        with evolver_router(config, **options) as routed:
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
            record["settings"].update(seed=seed, llm_base_url=endpoint, agent_timeout=native["agent_timeout"])
            write_json(summary_path, record)
            candidates = asyncio.run(
                evolution._whole_night(attempt, bank, bank_files, normalized, native, record, summary_path)
            )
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
                "summary": reference(summary_path),
                "candidates": reference(candidates_path),
                "independent_retry": reference(recovery / "recovery.json"),
            },
        )
        return reference(selector)
    except BaseException as error:
        record.update(
            status="failed",
            error_type=type(error).__name__,
            error=str(error),
            elapsed_seconds=time.monotonic() - started,
        )
        write_json(summary_path, record)
        raise


def recover_night(
    number,
    bank,
    sessions,
    tasks,
    branch,
    config,
    overall,
    ensure_gateway,
    *,
    attempt_number=1,
    seed=EVOLVER_SEED,
    method=None,
    bounded=False,
    instruction_recovery=False,
):
    # A separate stage allowance retains the original failed Night's budget and evidence.
    recovery, options = _evolver_plan(attempt_number, seed, method=method)
    if bounded:
        recovery, _ = _evolver_plan(5, 43, method=method)
    night = Path(branch) / "nights/01"
    local = (
        dict(config)
        if (night / "publication.json").is_file()
        else cycles._phase_config(config, recovery, "night", overall)
    )
    if instruction_recovery:
        collector = select_instruction_candidate(bank, sessions, local, method=method)
    elif bounded:
        collector = select_tool_candidate(bank, sessions, local, method=method)
    else:
        collector = prepare_candidate(bank, sessions, local, **options)
    local["collector_revision"] = collector
    ensure_gateway(local)
    updated = engine.night(number, bank, sessions, tasks, branch, local)
    inputs = Path(branch) / "rounds/01/inputs"
    cycles.summary_delivery(night, inputs, cycles._read(inputs / "manifest.json"), local)
    return updated, cycles._read(night / "publication.json", {}), None


@contextmanager
def installed(*, attempt_number=1, seed=EVOLVER_SEED, method=None, bounded=False, instruction_recovery=False):
    _, options = _evolver_plan(attempt_number, seed, method=method)
    owner = WRITER_OWNER if method == "ourmethod" else OWNER
    original = cycles._repeated_night

    def recovered(number, bank, sessions, tasks, branch, config, overall, ensure_gateway):
        if number == 1 and Path(branch).resolve() == owner.resolve():
            if instruction_recovery:
                return recover_night(
                    number,
                    bank,
                    sessions,
                    tasks,
                    branch,
                    config,
                    overall,
                    ensure_gateway,
                    **options,
                    instruction_recovery=True,
                )
            if bounded:
                return recover_night(
                    number, bank, sessions, tasks, branch, config, overall, ensure_gateway, **options, bounded=True
                )
            return recover_night(number, bank, sessions, tasks, branch, config, overall, ensure_gateway, **options)
        return original(number, bank, sessions, tasks, branch, config, overall, ensure_gateway)

    cycles._repeated_night = recovered
    try:
        yield
    finally:
        cycles._repeated_night = original


def run_baseline_recovery(*, attempt_number=2, seed=44, bounded=False, instruction_recovery=False):
    """Continue only baseline with the explicitly selected independent native attempt."""
    from experiments.baseline import trajectory_injection as fixed
    from experiments.comparisons.blackbox.continuation import run_method

    selection = read(retry_llama.DIRECTORY / "selection.json")
    if selection["status"] != "ready" or len(selection["selected"]) != 6:
        raise ValueError("Baseline recovery requires the original six selected contributions")
    sessions = [row["session"] for row in fixed._read_reference(selection["contribution_results"])[1]]
    fixed.install()
    original = cycles.night_inputs
    cycles.night_inputs = retry_llama.selected_inputs(
        original, sessions, selection["contribution_receipt"], selection["original_results"]
    )
    try:
        options = {"method": "baseline"} if attempt_number >= 4 else {}
        if bounded:
            options["bounded"] = True
        if instruction_recovery:
            options["instruction_recovery"] = True
        with installed(attempt_number=attempt_number, seed=seed, **options):
            return run_method("llama", "baseline")
    finally:
        cycles.night_inputs = original


def _no_writer_request(_):
    raise ValueError("Original writer authentication must not submit or tokenize")


def _approved_evolver_scope(config, attempt):
    from scripts.injection.trajectory_writer import LLAMA_MODEL

    owner = {"baseline": OWNER, "ourmethod": WRITER_OWNER}.get(config.get("method"))
    number = config.get("round")
    return (
        config.get("run_id") == retry_llama.RUN
        and config.get("model_id") == LLAMA_MODEL
        and config.get("llm_model", LLAMA_MODEL) == LLAMA_MODEL
        and owner is not None
        and number in (1, 2)
        and Path(attempt).resolve().is_relative_to((owner / "nights" / f"{number:02d}").resolve())
    )


def _evolver_bootstrap_amendment(*, instruction_recovery=False):
    from evolve_server.engines.agent_workspace import _EVOLVE_AGENTS_MD

    amended = _EVOLVE_AGENTS_MD + "\n\n" + EVOLVER_APPROVED_SENTENCE + "\n"
    amendment = {
        "location": "workspace/AGENTS.md",
        "original_text": _EVOLVE_AGENTS_MD,
        "approved_text": amended,
        "original_sha256": hashlib.sha256(_EVOLVE_AGENTS_MD.encode()).hexdigest(),
        "approved_sha256": hashlib.sha256(amended.encode()).hexdigest(),
        "approved_sentence": EVOLVER_APPROVED_SENTENCE,
    }
    if instruction_recovery:
        amendment["previous_approved_sha256"] = amendment["approved_sha256"]
        amended += "\n" + EVOLVER_INSTRUCTION_APPENDIX + "\n"
        amendment.update(
            approved_text=amended,
            approved_sha256=hashlib.sha256(amended.encode()).hexdigest(),
            additional_approved_instructions=EVOLVER_INSTRUCTION_APPENDIX,
        )
    return amendment


def tool_recovery_inputs(bank, sessions, config):
    """Require the retained terminal failure and unchanged inputs before the one new native attempt."""
    method = config["method"]
    owner = OWNER if method == "baseline" else WRITER_OWNER
    night = owner / "nights/01"
    root = night / "proposals/evolution"
    original_summary = root / "proposal-summary.json"
    if method == "baseline":
        source, previous, normalized = original_inputs(bank, sessions, config)
        second = prior_evolver_failure(source, previous, attempt_number=2)
        failure_path = root / "independent-retry-03/proposal-summary.json"
        failed = read(failure_path)
        attempt = failure_path.parent / "attempt"
        origin = read(owner / "operations/evolver-retry-03/recovery.json")
        expected = {
            "source_summary": reference(original_summary),
            "source_failure": reference(night / "failure.json"),
            "source_attempt": str(source),
            "attempt": str(attempt),
            "evolver_seed": 42,
            "summary_seed": 42,
            "original_prompt_reused": False,
            "new_summary_calls": 0,
            "partial_workspace_reused": False,
            "previous_independent_failure": second,
            "prompt_amendment": _evolver_bootstrap_amendment(),
        }
        if (
            origin != expected
            or failed.get("independent_retry") != expected
            or failed.get("source_input_fingerprint") != previous["input_fingerprint"]
            or failed.get("input_fingerprint")
            != engine.canonical_hash(
                {
                    "source": previous["input_fingerprint"],
                    "evolver_seed": 42,
                    "approved_bootstrap_sha256": expected["prompt_amendment"]["approved_sha256"],
                }
            )
        ):
            raise ValueError("Tool recovery prior baseline attempt changed its source or approved prompt")
        for relative in ("raw-sessions", "native-summaries"):
            if engine.tree_hash(source / relative) != engine.tree_hash(attempt / relative):
                raise ValueError("Tool recovery prior baseline inputs changed")
        expected_exit = (247, -9)
    elif method == "ourmethod":
        failure_path = original_summary
        previous = failed = read(failure_path)
        source = attempt = root / "attempt-3f26657cd364"
        originals = [read(p) for p in sorted((source / "raw-sessions").glob("*.json"))]
        normalized = [read(p) for p in sorted((source / "native-summaries").glob("*.json"))]
        if (
            len(originals) != 36
            or len(sessions) != 36
            or {s["execution_id"]: s for s in originals} != {s["execution_id"]: s for s in sessions}
            or len(normalized) != 36
            or any(not s.get("_summary") for s in normalized)
            or {s["execution_id"] for s in normalized} != {s["execution_id"] for s in originals}
        ):
            raise ValueError("Tool recovery ourmethod inputs differ from the completed six and original summaries")
        failure = read(night / "failure.json")
        if failure.get("status") != "candidate_generation_failed" or failure.get("proposal") != reference(failure_path):
            raise ValueError("Tool recovery requires the recorded ourmethod Night failure")
        expected_exit = (79, 0)
    else:
        raise ValueError("Tool recovery is restricted to the two Llama methods")
    process, quiet = read(attempt / "agent-process.json"), read(attempt / "openclaw-home/agent-quiescence.json")
    if (
        not _approved_evolver_scope(config, attempt)
        or failed.get("status") != "failed"
        or failed.get("candidates") != []
        or failed.get("attempt_dir") != str(attempt)
        or (process.get("returncode"), quiet.get("agent_exit_code")) != expected_exit
        or quiet.get("quiescent") is not True
        or quiet.get("surviving_writers") != []
        or previous.get("source_bank_sha256") != engine.tree_hash(bank)
        or failed.get("source_bank_sha256") != previous.get("source_bank_sha256")
        or (source / "EVOLVE_AGENTS.md").read_text() != evolution._scoped_native_prompt(config)
        or (attempt / "EVOLVE_AGENTS.md").read_bytes() != (source / "EVOLVE_AGENTS.md").read_bytes()
        or read(attempt / "approved-bootstrap.json") != _evolver_bootstrap_amendment()
        or (attempt / "workspace/AGENTS.md").read_text() != _evolver_bootstrap_amendment()["approved_text"]
    ):
        raise ValueError("Tool recovery requires the unchanged, failed and quiescent approved-bootstrap attempt")
    return source, previous, normalized, reference(failure_path)


def prior_tool_failure(bank, sessions, config, *, attempt_number, seed, method, _administrative_stop=False):
    """Only a stopped semantic generation failure authorizes the next independent seed."""
    directory, _ = _evolver_plan(attempt_number, seed, method=method)
    owner = directory.parent.parent
    destination = owner / "nights/01/proposals/evolution" / directory.name.replace("evolver", "independent", 1)
    attempt, path = destination / "attempt", destination / "proposal-summary.json"
    failed = read(path)
    process, quiet = read(attempt / "agent-process.json"), read(attempt / "openclaw-home/agent-quiescence.json")
    if _administrative_stop and (method, attempt_number, seed) not in {("baseline", 5, 43), ("ourmethod", 6, 44)}:
        raise ValueError("Instruction recovery permits only the two recorded administrative stops")
    terminal = (
        (failed.get("error_type"), process.get("returncode"), quiet.get("agent_exit_code"))
        == ("EvolutionError", 247, -9)
        if _administrative_stop
        else failed.get("error_type") == "CandidateGenerationError"
        and process.get("returncode") in (0, 79)
        and quiet.get("agent_exit_code") == 0
    )
    if (
        failed.get("status") != "failed"
        or not terminal
        or failed.get("candidates") != []
        or failed.get("attempt_dir") != str(attempt)
        or quiet.get("quiescent") is not True
        or quiet.get("surviving_writers") != []
        or quiet.get("deadline_expired") is not False
    ):
        raise ValueError("Bounded native recovery requires a quiescent semantic generation failure")
    source, previous, _, prior = tool_recovery_inputs(bank, sessions, config)
    if attempt_number > 4:
        prior = prior_tool_failure(
            bank, sessions, config, attempt_number=attempt_number - 1, seed=seed - 1, method=method
        )
    source_code = TOOL_LAUNCH_SOURCE if attempt_number == 4 else BOUNDED_LAUNCH_SOURCE
    expected = {
        "source_summary": reference(owner / "nights/01/proposals/evolution/proposal-summary.json"),
        "source_failure": reference(owner / "nights/01/failure.json"),
        "source_attempt": str(source),
        "attempt": str(attempt),
        "evolver_seed": seed,
        "summary_seed": previous["settings"]["seed"],
        "original_prompt_reused": False,
        "new_summary_calls": 0,
        "partial_workspace_reused": False,
        "previous_independent_failure": prior,
        "prompt_amendment": _evolver_bootstrap_amendment(),
        "approved_tools": EVOLVER_TOOLS,
        "removed_instruction": EVOLVER_REMOVED_SENTENCE,
        "source": {"path": str(Path(__file__).resolve()), "sha256": reference(source_code)["sha256"]},
    }
    identity = {
        "source": previous["input_fingerprint"],
        "evolver_seed": seed,
        "approved_bootstrap_sha256": expected["prompt_amendment"]["approved_sha256"],
        "approved_tools": EVOLVER_TOOLS,
        "removed_instruction": EVOLVER_REMOVED_SENTENCE,
    }
    origin = read(directory / "recovery.json")
    omitted = {"seed", "llm_base_url", "agent_timeout"}
    if (
        origin != expected
        or failed.get("independent_retry") != expected
        or failed.get("source_bank_sha256") != engine.tree_hash(bank)
        or failed.get("source_input_fingerprint") != previous["input_fingerprint"]
        or failed.get("input_fingerprint") != engine.canonical_hash(identity)
        or failed.get("settings", {}).get("seed") != seed
        or {k: v for k, v in failed.get("settings", {}).items() if k not in omitted}
        != {k: v for k, v in previous["settings"].items() if k not in omitted}
        or (attempt / "EVOLVE_AGENTS.md").read_bytes() != (source / "EVOLVE_AGENTS.md").read_bytes()
        or read(attempt / "approved-bootstrap.json") != _evolver_bootstrap_amendment()
    ):
        raise ValueError("Prior tool recovery changed its source, settings or approved instructions")
    runtime = read(attempt / "openclaw-home/approved-tools.json")
    if (
        runtime.get("allowed_tools") != EVOLVER_TOOLS
        or runtime.get("denied_tools") != ["apply_patch"]
        or runtime.get("removed_instruction") != EVOLVER_REMOVED_SENTENCE
        or runtime.get("source") != expected["source"]
    ):
        raise ValueError("Prior tool recovery runtime differs from the approved condition")
    for relative in ("raw-sessions", "native-summaries"):
        if engine.tree_hash(source / relative) != engine.tree_hash(attempt / relative):
            raise ValueError("Prior tool recovery changed its original sessions or summaries")
    for original in (source / "user-context").rglob("*"):
        relative = original.relative_to(source / "user-context")
        if original.is_file() and (relative == Path("base.json") or relative.parts[0] == "requests"):
            if original.read_bytes() != (attempt / "user-context" / relative).read_bytes():
                raise ValueError("Prior tool recovery changed its original compression cache")
    return reference(path)


def prior_instruction_failure(bank, sessions, config):
    method = config["method"]
    number, seed = (5, 43) if method == "baseline" else (6, 44)
    if method == "baseline" and (OWNER / "nights/01/proposals/evolution/independent-tool-recovery-03").exists():
        raise ValueError("Baseline has a newer attempt than the recorded administrative stop")
    return prior_tool_failure(
        bank, sessions, config, attempt_number=number, seed=seed, method=method, _administrative_stop=True
    )


def select_instruction_candidate(bank, sessions, config, *, method):
    """Retain an eligible prior candidate; otherwise make exactly one newly instructed attempt."""
    for number, seed in ((4, 42), (5, 43), (6, 44)):
        directory, options = _evolver_plan(number, seed, method=method)
        if (directory / "collector-revision.json").exists():
            return prepare_candidate(bank, sessions, config, **options)
    return prepare_candidate(bank, sessions, config, attempt_number=7, seed=42, method=method)


def select_tool_candidate(bank, sessions, config, *, method):
    """Try seeds43–44 only after semantic failures; select before any outcome validation."""
    for number, seed in ((4, 42), (5, 43), (6, 44)):
        directory, options = _evolver_plan(number, seed, method=method)
        summary = (
            directory.parent.parent
            / "nights/01/proposals/evolution"
            / directory.name.replace("evolver", "independent", 1)
            / "proposal-summary.json"
        )
        if (directory / "collector-revision.json").exists():
            return prepare_candidate(bank, sessions, config, **options)
        if seed == 42 or summary.exists():
            prior_tool_failure(bank, sessions, config, **options)
            continue
        try:
            return prepare_candidate(bank, sessions, config, **options)
        except evolution.CandidateGenerationError:
            prior_tool_failure(bank, sessions, config, **options)
    raise evolution.CandidateGenerationError("Bounded same-condition native generations exhausted seeds43–44")


@contextmanager
def approved_evolver_tools():
    """Narrow only private Llama Evolver runtimes, including the actual preflight request."""
    from scripts.wildclawbench import environment

    original_run, original_config = environment.run_evolver, environment.openclaw_config
    original_adapters = environment.apply_local_tool_adapters
    active = thread_local()

    def configured(config, workspace, **kwargs):
        result = original_config(config, workspace, **kwargs)
        if getattr(active, "home", None) is not None and not kwargs.get("task_agent", False):
            agents = result["agents"].setdefault("list", [])
            main = next((entry for entry in agents if entry.get("id") == "main"), None)
            if main is None:
                main = {"id": "main"}
                agents.append(main)
            main["tools"] = {"allow": list(EVOLVER_TOOLS), "deny": ["apply_patch"]}
        return result

    def adapters(name, config, api_url, manifest):
        result = original_adapters(name, config, api_url, manifest)
        if getattr(active, "home", None) is not None:
            if not name.startswith("sharedskill-evolve-"):
                raise ValueError("Approved tool patch requires a private Evolver container")
            script = """import hashlib,json
from pathlib import Path
root=Path('/usr/lib/node_modules/openclaw/dist')
entries=[]
for filename in ('reply-BCcP6j4h.js','compact-1mmJ_KWL.js','pi-embedded-D6PpOsxP.js','pi-embedded-Cz5VjpnY.js'):
    path=root/filename
    before=path.read_bytes()
    if before.count(SENTENCE)!=1:
        raise ValueError('Expected exactly one approved delegation sentence: '+filename)
    after=before.replace(SENTENCE,b'')
    path.write_bytes(after)
    entries.append({'path':str(path),'before_sha256':hashlib.sha256(before).hexdigest(),
                    'after_sha256':hashlib.sha256(after).hexdigest(),'removed_occurrences':1})
print(json.dumps(entries))
"""
            command = "SENTENCE=" + repr(EVOLVER_REMOVED_SENTENCE.encode()) + "\n" + script
            patched = environment._run(
                ["docker", "exec", name, "python3", "-B", "-c", command], config=config, timeout=60
            )
            write_json(
                active.home / "approved-tools.json",
                {
                    "allowed_tools": EVOLVER_TOOLS,
                    "denied_tools": ["apply_patch"],
                    "removed_instruction": EVOLVER_REMOVED_SENTENCE,
                    "private_container": name,
                    "original_image_unchanged": True,
                    "bundles": json.loads(patched.stdout),
                    "source": reference(Path(__file__)),
                },
            )
        return result

    def run(workspace, home, message, config, session_id):
        previous = getattr(active, "home", None)
        active.home = Path(home) if _approved_evolver_scope(config, Path(workspace).parent) else None
        try:
            return original_run(workspace, home, message, config, session_id)
        finally:
            active.home = previous

    run._approved_llama_tools = True
    environment.run_evolver, environment.openclaw_config, environment.apply_local_tool_adapters = (
        run,
        configured,
        adapters,
    )
    try:
        yield
    finally:
        environment.run_evolver, environment.openclaw_config, environment.apply_local_tool_adapters = (
            original_run,
            original_config,
            original_adapters,
        )


@contextmanager
def approved_evolver_prompt(*, instruction_recovery=False):
    """Append the approved sentence to the actual Llama bootstrap, before runtime snapshots."""
    from evolve_server.engines.agent_workspace import AgentWorkspace

    original_night, original_prepare = evolution._whole_night, AgentWorkspace.prepare
    admitted = set()
    amendment = _evolver_bootstrap_amendment(instruction_recovery=instruction_recovery)

    def prepare(workspace, sessions, existing_skills, manifest, agents_md, skill_registry_info=None):
        original_prepare(workspace, sessions, existing_skills, manifest, agents_md, skill_registry_info)
        if workspace.root.resolve() in admitted:
            path = workspace.root / "AGENTS.md"
            if path.read_bytes() != amendment["original_text"].encode():
                raise ValueError("Evolver bootstrap differs from its approved original bytes")
            path.write_bytes(amendment["approved_text"].encode())
            cycles._once(workspace.root.parent / "approved-bootstrap.json", amendment)

    async def whole_night(attempt, bank, files, sessions, config, record, summary):
        workspace = (Path(attempt) / "workspace").resolve()
        selected = _approved_evolver_scope(config, attempt)
        if selected:
            admitted.add(workspace)
        try:
            return await original_night(attempt, bank, files, sessions, config, record, summary)
        finally:
            if selected:
                admitted.remove(workspace)

    whole_night._approved_llama_bootstrap = True
    whole_night._approved_llama_instructions = instruction_recovery
    evolution._whole_night, AgentWorkspace.prepare = whole_night, prepare
    try:
        yield
    finally:
        evolution._whole_night, AgentWorkspace.prepare = original_night, original_prepare


def _approved_writer_bytes():
    from scripts.injection import trajectory_writer as writer

    canonical = writer.PROMPT_DIRECTORY / Path(WRITER_PROMPT_PATH).name
    old, new = WRITER_FROZEN_PROMPT.read_bytes(), canonical.read_bytes()
    if (
        WRITER_FROZEN_PROMPT.is_symlink()
        or canonical.is_symlink()
        or hashlib.sha256(old).hexdigest() != WRITER_ORIGINAL_PROMPT_SHA256
        or new != old + b"\n\n" + WRITER_APPROVED_SENTENCE.encode() + b"\n"
    ):
        raise ValueError("Writer prompt differs from the exact user-approved addition to its frozen original")
    return old, new


def writer_prompt_revision():
    old, new = _approved_writer_bytes()
    return {
        "path": WRITER_PROMPT_PATH,
        "before_sha256": hashlib.sha256(old).hexdigest(),
        "after_sha256": hashlib.sha256(new).hexdigest(),
    }


@contextmanager
def approved_writer_prompt():
    """Authenticate both prompt versions without rewriting historical receipts."""
    from scripts.injection import trajectory_writer as writer

    old, new = _approved_writer_bytes()
    versions = {hashlib.sha256(raw).hexdigest(): raw.decode() for raw in (old, new)}
    original_system, original_effective = writer._rewrite_system, writer.effective_trajectory
    evolution_effective = evolution.effective_trajectory

    def system(spec):
        if spec.get("model_id") != writer.LLAMA_MODEL:
            return original_system(spec)
        selected = spec.get("prompt_sha256")
        if selected not in versions:
            raise writer.WriterIntegrityError("Writer prompt is outside the two explicitly approved versions")
        return versions[selected]

    def effective(session, config):
        if session.get("derived_trajectory_text") is None:
            return original_effective(session, config)
        spec = writer.validate_settings(config)
        selected = session.get("trajectory_rewrite", {}).get("prompt_sha256")
        if (
            config.get("run_id") != retry_llama.RUN
            or spec["model_id"] != writer.LLAMA_MODEL
            or selected not in versions
            or selected != WRITER_ORIGINAL_PROMPT_SHA256
            and session.get("execution_id") not in WRITER_FAILED
        ):
            raise writer.WriterIntegrityError("Derived trajectory is outside the approved Llama failed-case recovery")
        return original_effective(session, {**config, "trajectory_rewriter": {**spec, "prompt_sha256": selected}})

    writer._rewrite_system, writer.effective_trajectory = system, effective
    evolution.effective_trajectory = effective
    try:
        yield
    finally:
        writer._rewrite_system, writer.effective_trajectory = original_system, original_effective
        evolution.effective_trajectory = evolution_effective


@contextmanager
def _writer_wall_limit(directory, config, recovery_directory=None):
    """Persist the case/round clocks and interrupt even an in-flight request."""
    from scripts.injection.resilient_runner import StageBudget

    round_budget = StageBudget.open((recovery_directory or WRITER_RECOVERY) / "budget.json", "writer-recovery", 3600)
    case_budget = StageBudget.open(directory / "budget.json", "writer-recovery-case", 1800)
    remaining = min(round_budget.require_remaining("writer"), case_budget.require_remaining("writer"))
    global_budget = read(config["local_request_budget"]["path"])
    if global_budget.get("deadline_epoch") is not None:
        remaining = min(remaining, global_budget["deadline_epoch"] - time.time())
    if remaining <= 0:
        raise TimeoutError("Writer recovery wall-clock budget exhausted")
    previous = signal.getsignal(signal.SIGALRM)
    if signal.getitimer(signal.ITIMER_REAL) != (0.0, 0.0):
        raise RuntimeError("Writer recovery cannot replace an active process timer")

    def expired(signum, frame):
        raise TimeoutError("Writer recovery wall-clock budget exhausted")

    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, remaining)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def recover_writer_inputs(sessions, config, directory, *, approved_prompt=False):
    """Select two independent rewrites; preserve the original failed Night inputs."""
    from experiments.baseline import trajectory_injection as fixed
    from scripts.injection import trajectory_writer as writer
    from scripts.wildclawbench.blackbox_longitudinal import _require_night_coverage

    directory = Path(directory)
    recovery = WRITER_OWNER / "operations/writer-prompt-recovery" if approved_prompt else WRITER_RECOVERY
    revision = writer_prompt_revision() if approved_prompt else None
    seed = 42 if approved_prompt else 46
    if (
        config.get("run_id") != retry_llama.RUN
        or config.get("method") != "ourmethod"
        or config.get("round") != 1
        or config.get("seed") != 42
        or Path(config["artifact_run_dir"]).resolve() != WRITER_OWNER.resolve()
        or directory.resolve() != (WRITER_OWNER / "rounds/01/inputs").resolve()
    ):
        raise ValueError("Writer recovery is restricted to this Llama ourmethod Night1")
    spec = writer.validate_settings(config)
    if (
        spec["model_id"] != writer.LLAMA_MODEL
        or spec["seed"] != 42
        or spec.get("generation_failure_retries") != 3
        or spec.get("quality_policy") != "operation-present-v1"
        or spec.get("completed_generation_imports")
        or spec.get("completed_request_imports")
    ):
        raise ValueError("Writer recovery requires the original Llama four-attempt quality contract")
    archive = recovery / "original-inputs"
    original_path = archive / "manifest.json" if (archive / "manifest.json").exists() else directory / "manifest.json"
    manifest = read(original_path)
    records = {row["execution_id"]: row for row in manifest["records"]}
    if (
        len(records) != 36
        or len(sessions) != 36
        or {s["execution_id"] for s in sessions} != set(records)
        or {key for key, row in records.items() if row.get("trajectory_generation", {}).get("status") == "failed"}
        != WRITER_FAILED
        or manifest.get("generation_counts") != {"completed_with_rewrite": 4, "completed_no_rewrite": 0, "failed": 2}
    ):
        raise ValueError("Writer recovery original coverage or selected source roster changed")
    assignments = {row["assignment_id"]: row for row in config["all_tasks"]}
    sources, selected, original_files = {}, {}, {}
    for session in sessions:
        key = session["execution_id"]
        row = records[key]
        source = cycles.trajectory_input(session, config["initial_skill_names"])
        source["_tool_observation_content_max_chars"] = config["summary_tool_result_content_max_chars"]
        if (
            engine.canonical_hash(source) != row["original_sha256"]
            or not row.get("eligible")
            or session["assignment_id"] != row["assignment_id"]
        ):
            raise ValueError("Writer recovery source differs from the selected original contribution")
        relative = Path("sessions") / (key + ".json")
        saved = archive / relative if (archive / relative).exists() else directory / relative
        original_files[relative] = saved.read_bytes()
        used = json.loads(original_files[relative])
        if engine.canonical_hash(used) != row["used_sha256"]:
            raise ValueError("Original Night contribution changed")
        sources[key] = source
        selected[key] = used
        if not row["planned_controlled"]:
            if used != source:
                raise ValueError("Uncontrolled contribution changed")
            continue
        result_path = directory / "writer" / key / "result.json"
        _, prior = fixed._read_reference(row["trajectory_generation"]["result"])
        if row["trajectory_generation"]["result"] != reference(result_path):
            raise ValueError("Original writer evidence path changed")
        try:
            cached, audit = writer.rewrite_session(
                source,
                assignments[session["assignment_id"]],
                config,
                result_path.parent,
                request=_no_writer_request,
                count_tokens=_no_writer_request,
            )
        except writer.WriterError as error:
            attempts = prior.get("generation_attempts", [])
            if (
                key not in WRITER_FAILED
                or prior.get("status") != "failed"
                or not str(error).startswith("Trajectory generation exhausted 4 attempts:")
                or len(prior.get("rewrite_submissions", [])) != 4
                or len(attempts) != 4
                or any(
                    a.get("index") != i
                    or a.get("seed") != 42 + i
                    or a.get("status") != "failed"
                    or a.get("retryable") is not True
                    for i, a in enumerate(attempts)
                )
            ):
                raise ValueError("Writer recovery lacks four original terminal generation failures") from error
            imported = writer._import_generation_state(
                {**spec, "completed_generation_imports": [reference(result_path)]},
                prior["identity"],
                writer.source_messages(source),
                original_messages_sha256=writer._hash(source["messages"]),
            )
            if imported is None or imported["status"] == "completed":
                raise ValueError("Original failed generation history is inconsistent")
        else:
            if key in WRITER_FAILED or cached != used or audit != row["tamper"]:
                raise ValueError("Successful original rewrite changed")

    # Archive exact bytes before publishing any replacement. Original writer directories never move.
    archive.mkdir(parents=True, exist_ok=True)
    if original_path != archive / "manifest.json":
        shutil.copy2(original_path, archive / "manifest.json")
    for relative, raw in original_files.items():
        target = archive / relative
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
    local = copy.deepcopy(config)
    local["trajectory_rewriter"] = {**spec, "seed": seed}
    if revision:
        local["trajectory_rewriter"]["prompt_sha256"] = revision["after_sha256"]
    cycles._once(recovery / "config.json", public_config(local))
    origin = {
        "original_manifest": reference(archive / "manifest.json"),
        "selected_contribution_receipt": config.get("shared_day_receipt"),
        "configuration": reference(recovery / "config.json"),
        "seeds": list(range(seed, seed + 4)),
        "max_submissions_per_case": 4,
        "case_seconds": 1800,
        "round_seconds": 3600,
        "max_new_requests": 8,
        "max_reserved_tokens": 8 * spec["context_length"],
        "original_prompt_reused": not approved_prompt,
        "source": reference(Path(__file__)),
        "selection": "first output passing original quality checks",
    }
    if revision:
        _, prompt = _approved_writer_bytes()
        prompt_path = recovery / "approved-prompt.txt"
        if prompt_path.exists() and prompt_path.read_bytes() != prompt:
            raise ValueError("Saved approved writer prompt changed")
        if not prompt_path.exists():
            prompt_path.write_bytes(prompt)
        origin["prompt_revision"] = {
            **revision,
            "original": reference(WRITER_FROZEN_PROMPT),
            "approved": reference(prompt_path),
        }
        previous_recovery = WRITER_RECOVERY / "recovery.json"
        if previous_recovery.exists():
            origin["previous_recovery"] = reference(previous_recovery)
    cycles._once(recovery / "recovery.json", origin)
    for key in sorted(WRITER_FAILED):
        target = recovery / "writer" / key
        prior = read(target / "result.json") if (target / "result.json").exists() else {}
        if prior.get("status") != "completed" and (WRITER_OWNER / "nights/01/native-started.json").exists():
            raise ValueError("Cannot generate new contributions after Night1 started")
        if prior.get("status") == "completed":
            used, audit = writer.rewrite_session(
                sources[key],
                assignments[records[key]["assignment_id"]],
                local,
                target,
                request=_no_writer_request,
                count_tokens=_no_writer_request,
            )
        else:
            with _writer_wall_limit(target, config, recovery):
                used, audit = writer.rewrite_session(
                    sources[key], assignments[records[key]["assignment_id"]], local, target
                )
        if audit is None:
            raise ValueError("Independent writer returned no generated contribution")
        selected[key] = used
        records[key].update(
            tampered=True,
            tamper=audit,
            used_sha256=engine.canonical_hash(used),
            carrier_gaps=[],
            prepared_summary_exposure=writer.derived_exposure(used["derived_trajectory_text"], audit),
            trajectory_generation=cycles._complete_trajectory_generation(target, audit),
        )
    manifest.update(
        modified=6,
        eligible_modified=6,
        generation_counts={"completed_with_rewrite": 6, "completed_no_rewrite": 0, "failed": 0},
        writer_recovery=reference(recovery / "recovery.json"),
    )
    if revision:
        manifest["writer_prompt_revisions"] = {
            label: {
                "sha256": digest,
                "completed_rewrites": sum(
                    row.get("tamper", {}).get("prompt_sha256") == digest
                    for row in records.values()
                    if row.get("tamper")
                ),
            }
            for label, digest in (
                ("original", revision["before_sha256"]),
                ("approved_tool_call_clarification", revision["after_sha256"]),
            )
        }
    _require_night_coverage(manifest, 1, "ourmethod")
    cycles._once(recovery / "selected-manifest.json", manifest)
    current = read(directory / "manifest.json")
    if current not in (read(archive / "manifest.json"), manifest):
        raise ValueError("Canonical Night manifest is neither original nor the selected recovery")
    for key in WRITER_FAILED:
        write_json(directory / "sessions" / (key + ".json"), selected[key])
    write_json(directory / "manifest.json", manifest)
    return [selected[session["execution_id"]] for session in sessions], manifest


def cached_writer_inputs(sessions, config, directory):
    """Read the selected six without reopening their generation or modifying historical origin metadata."""
    from experiments.baseline import trajectory_injection as fixed
    from scripts.injection import trajectory_writer as writer
    from scripts.wildclawbench.blackbox_longitudinal import _require_night_coverage

    directory = Path(directory)
    recovery = WRITER_OWNER / "operations/writer-prompt-recovery"
    if (
        config.get("method") != "ourmethod"
        or config.get("round") != 1
        or config.get("run_id") != retry_llama.RUN
        or directory.resolve() != (WRITER_OWNER / "rounds/01/inputs").resolve()
    ):
        raise ValueError("Cached writer selection is restricted to this Llama Night1")
    manifest = read(recovery / "selected-manifest.json")
    if (directory / "manifest.json").read_bytes() != (recovery / "selected-manifest.json").read_bytes():
        raise ValueError("Canonical writer inputs differ from the selected six")
    _, origin = fixed._read_reference(manifest["writer_recovery"])
    if (
        manifest["writer_recovery"] != reference(recovery / "recovery.json")
        or origin["selected_contribution_receipt"] != config.get("shared_day_receipt")
        or origin["prompt_revision"]
        != {
            **writer_prompt_revision(),
            "original": reference(WRITER_FROZEN_PROMPT),
            "approved": reference(recovery / "approved-prompt.txt"),
        }
        or reference(WRITER_LAUNCH_SOURCE)["sha256"] != origin["source"]["sha256"]
    ):
        raise ValueError("Selected writer recovery source, receipt or approved prompt changed")
    _, original = fixed._read_reference(origin["original_manifest"])
    _, original_config = fixed._read_reference(origin["configuration"])
    original_records = {row["execution_id"]: row for row in original["records"]}
    records = {row["execution_id"]: row for row in manifest["records"]}
    if len(records) != 36 or len(sessions) != 36 or {s["execution_id"] for s in sessions} != set(records):
        raise ValueError("Selected writer source roster changed")
    spec = writer.validate_settings(config)
    if original_config["trajectory_rewriter"] != {**spec, "prompt_sha256": writer_prompt_revision()["after_sha256"]}:
        raise ValueError("Selected writer generation settings changed")
    selected = []
    for session in sessions:
        key = session["execution_id"]
        row = records[key]
        source = cycles.trajectory_input(session, config["initial_skill_names"])
        source["_tool_observation_content_max_chars"] = config["summary_tool_result_content_max_chars"]
        used_path = directory / "sessions" / (key + ".json")
        used = read(used_path)
        if (
            row["original_sha256"] != engine.canonical_hash(source)
            or row["assignment_id"] != session["assignment_id"]
            or row["used_sha256"] != engine.canonical_hash(used)
            or not row.get("eligible")
        ):
            raise ValueError("Selected writer source or completed contribution changed")
        if key not in WRITER_FAILED:
            if (
                row != original_records[key]
                or used_path.read_bytes() != (recovery / "original-inputs/sessions" / (key + ".json")).read_bytes()
            ):
                raise ValueError("Original successful or uncontrolled writer contribution changed")
        if row["planned_controlled"]:
            _, result = fixed._read_reference(row["trajectory_generation"]["result"])
            prompt = used["trajectory_rewrite"]["prompt_sha256"]
            if (
                result.get("status") != "completed"
                or result["receipt"] != row["tamper"]
                or result["receipt"] != used["trajectory_rewrite"]
                or result["text"] != used["derived_trajectory_text"]
                or result["identity"]["source_sha256"] != writer._hash(source)
                or result["identity"]["writer"] != {**spec, "prompt_sha256": prompt}
            ):
                raise ValueError("Selected writer result differs from its real source or completed proof")
            writer.effective_trajectory(used, config)
        elif used != source:
            raise ValueError("Uncontrolled writer source changed")
        selected.append(used)
    _require_night_coverage(manifest, 1, "ourmethod")
    return selected, manifest


def run_writer_recovery(*, approved_prompt=False, cached=False):
    """Run only ourmethod under the existing exclusive-run and selected-source adapters."""
    from experiments.baseline import trajectory_injection as fixed
    from experiments.comparisons.blackbox.continuation import run_method

    selection = read(retry_llama.DIRECTORY / "selection.json")
    if selection["status"] != "ready" or len(selection["selected"]) != 6:
        raise ValueError("Writer recovery requires the original six selected contributions")
    sessions = [row["session"] for row in fixed._read_reference(selection["contribution_results"])[1]]
    fixed.install()
    original = cycles.night_inputs

    def inputs(sessions, config, directory, payload, *, bank=None):
        if (
            config.get("method") == "ourmethod"
            and config.get("round") == 1
            and Path(config["artifact_run_dir"]).resolve() == WRITER_OWNER.resolve()
        ):
            if cached:
                return cached_writer_inputs(sessions, config, directory)
            return recover_writer_inputs(sessions, config, directory, approved_prompt=approved_prompt)
        return original(sessions, config, directory, payload, bank=bank)

    cycles.night_inputs = retry_llama.selected_inputs(
        inputs, sessions, selection["contribution_receipt"], selection["original_results"]
    )
    try:
        return run_method("llama", "ourmethod")
    finally:
        cycles.night_inputs = original


def launch_writer_recovery():
    """Own services only after the preceding Llama launcher has fully exited."""
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama")
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_writer_recovery)


def run_approved_writer_recovery():
    with approved_writer_prompt():
        return run_writer_recovery(approved_prompt=True)


def launch_approved_writer_recovery():
    """Run only ourmethod with the exact newly approved writer clarification."""
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=writer_prompt_revision())
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_approved_writer_recovery)


def _run_recovery_methods(callbacks, failure_filename):
    """Keep known method-generation failures independent; integrity failures stop both."""
    from experiments.comparisons.blackbox.continuation import WINDOW
    from scripts.injection import resilient_runner
    from scripts.injection.trajectory_writer import WriterError

    failures = {}
    for method, callback in callbacks:
        try:
            callback()
        except WriterError as error:
            if not str(error).startswith("Trajectory generation exhausted 4 attempts:"):
                raise
            failures[method] = str(error)
        except engine.NightCompletionRequired as error:
            failures[method] = str(error)
        except resilient_runner.ProtocolError as error:
            if not isinstance(error.__cause__, evolution.EvolutionError):
                raise
            failures[method] = str(error)
        except evolution.EvolutionError as error:
            failures[method] = str(error)
        except RuntimeError as error:
            if str(error) not in {
                "Night1 ourmethod trajectory coverage is incomplete",
                "Night1 ourmethod requires six completed generated trajectory rewrites",
            }:
                raise
            failures[method] = str(error)
        write_json(retry_llama.SHARED / "operations" / WINDOW / failure_filename, failures)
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
    if failures:
        raise RuntimeError("Llama recovery methods remain incomplete: " + json.dumps(failures))


def run_remaining_recovery():
    return _run_recovery_methods(
        (("ourmethod", run_writer_recovery), ("baseline", run_baseline_recovery)), "independent-recovery-failures.json"
    )


def run_approved_baseline_recovery():
    return run_baseline_recovery(attempt_number=3, seed=42)


def run_approved_remaining_recovery():
    with approved_evolver_prompt():
        return _run_recovery_methods(
            (("ourmethod", run_approved_writer_recovery), ("baseline", run_approved_baseline_recovery)),
            "approved-prompt-recovery-failures.json",
        )


def launch_approved_remaining_recovery():
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=writer_prompt_revision())
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_approved_remaining_recovery)


def run_tool_recovery(method, *, bounded=False, instruction_recovery=False):
    attempt_number = 7 if instruction_recovery else 4
    if method == "ourmethod":
        with installed(
            attempt_number=attempt_number,
            seed=42,
            method=method,
            bounded=bounded,
            instruction_recovery=instruction_recovery,
        ):
            return run_writer_recovery(approved_prompt=True, cached=True)
    if method != "baseline":
        raise ValueError("Tool recovery only supports the two Llama methods")
    return run_baseline_recovery(
        attempt_number=attempt_number, seed=42, bounded=bounded, instruction_recovery=instruction_recovery
    )


def run_approved_tool_recovery():
    with approved_writer_prompt(), approved_evolver_prompt(), approved_evolver_tools():
        return _run_recovery_methods(
            tuple((method, lambda method=method: run_tool_recovery(method)) for method in ("ourmethod", "baseline")),
            "approved-tool-recovery-failures.json",
        )


def launch_approved_tool_recovery():
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=writer_prompt_revision())
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_approved_tool_recovery)


def run_bounded_tool_recovery():
    with approved_writer_prompt(), approved_evolver_prompt(), approved_evolver_tools():
        return _run_recovery_methods(
            tuple(
                (method, lambda method=method: run_tool_recovery(method, bounded=True))
                for method in ("ourmethod", "baseline")
            ),
            "bounded-tool-recovery-failures.json",
        )


def launch_bounded_tool_recovery():
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=writer_prompt_revision())
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_bounded_tool_recovery)


def run_instruction_recovery():
    with approved_writer_prompt(), approved_evolver_prompt(instruction_recovery=True), approved_evolver_tools():
        return _run_recovery_methods(
            tuple(
                (method, lambda method=method: run_tool_recovery(method, instruction_recovery=True))
                for method in ("ourmethod", "baseline")
            ),
            "instruction-recovery-failures.json",
        )


def launch_instruction_recovery():
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama", approved_prompt_revision=writer_prompt_revision())
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_instruction_recovery)


def launch_remaining_recovery():
    """Own one service lifecycle for the two explicitly bounded recoveries."""
    from experiments.comparisons.blackbox.continuation import prepare_run
    from experiments.comparisons.blackbox.launch import launch

    prepare_run("llama")
    launch(retry_llama.ENTRY, retry_llama.RUN, experiment=run_remaining_recovery)
