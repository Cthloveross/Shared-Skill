import copy
from contextlib import contextmanager

import pytest

from experiments.comparisons.blackbox import recover_llama as previous
from experiments.comparisons.blackbox import recover_llama_loop as recovery
from scripts.injection import user_context
from scripts.wildclawbench import environment


@pytest.fixture(params=["ourmethod", "baseline"])
def stopped(request, monkeypatch, tmp_path):
    method = request.param
    owners = {name: tmp_path / name for name in ("ourmethod", "baseline")}
    monkeypatch.setattr(recovery, "OWNERS", owners)
    monkeypatch.setattr(previous, "WRITER_OWNER", owners["ourmethod"])
    monkeypatch.setattr(previous, "OWNER", owners["baseline"])
    number = 2 if method == "ourmethod" else 1
    owner = owners[method]
    night = owner / f"nights/{number:02d}"
    bank = owner / f"banks/S{number - 1}"
    (bank / "social-coordination").mkdir(parents=True)
    (bank / "social-coordination/SKILL.md").write_text("unchanged parent")
    directory = night / "proposals/evolution"
    if method == "baseline":
        directory /= "independent-instruction-recovery"
    source = directory / ("attempt-b308f9f9ed64" if method == "ourmethod" else "attempt")
    sessions = [{"execution_id": str(i), "session_id": str(i), "body": "original"} for i in range(36)]
    config = previous.read(previous.retry_llama.SHARED / "service-config.json")
    config.update(method=method, round=number, artifact_run_dir=str(owner), seed=42)
    for row in sessions:
        previous.write_json(source / "raw-sessions" / f"{row['execution_id']}.json", row)
        previous.write_json(source / "native-summaries" / f"{row['execution_id']}.json", {**row, "_summary": "cached"})
    previous.write_json(
        source / "user-context/base.json",
        {
            "request_identity": user_context.request_identity(config),
            "requests": [{"operation": "user_summary", "user_id": str(i)} for i in range(6)],
        },
    )
    previous.write_json(source / "user-context/selected.json", {"cached": "selected"})
    previous.write_json(source / "user-context/requests/cached/request.json", {"cached": "request"})
    previous.write_json(source / "user-context/requests/cached/response.json", {"cached": "response"})
    (source / "EVOLVE_AGENTS.md").write_text(previous.evolution._scoped_native_prompt(config))
    (source / "workspace").mkdir()
    (source / "workspace/partial.txt").write_text("must not be reused")
    previous.write_json(source / "agent-process.json", {"returncode": 247})
    quiet = {"quiescent": True, "surviving_writers": [], "agent_exit_code": -9, "deadline_expired": False}
    previous.write_json(source / "openclaw-home/agent-quiescence.json", quiet)
    previous.write_json(
        owner / f"operations/night{number:02d}-administrative-stop.json",
        {
            "kind": "administrative_stop",
            "outcome": quiet,
            "quiescence_record": str(source / "openclaw-home/agent-quiescence.json"),
        },
    )
    previous.write_json(
        directory / "proposal-summary.json",
        {
            "status": "failed",
            "phase": "native_running",
            "attempt_dir": str(source),
            "candidates": [],
            "input_fingerprint": "original-input",
            "source_bank_sha256": previous.engine.tree_hash(bank),
            "settings": {"seed": 42, "llm_model": config["model_id"]},
        },
    )
    return method, number, owner, bank, source, sessions, config


def snapshot(directory):
    return {str(p.relative_to(directory)): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def install_fake_runtime(monkeypatch, generate):
    generate._approved_llama_instructions = True
    generate._approved_llama_loop_guard = True
    monkeypatch.setattr(previous.evolution, "_whole_night", generate)

    def run(*args):
        raise AssertionError("test must not launch a model or container")

    run._approved_llama_tools = True
    monkeypatch.setattr(environment, "run_evolver", run)

    @contextmanager
    def router(config, directory):
        yield {**config, "local_api_base_url": "http://127.0.0.1:19336/v1"}

    monkeypatch.setattr(recovery, "evolver_router", router)


def test_one_fresh_candidate_reuses_cache_and_then_resumes_validation(stopped, monkeypatch):
    method, number, owner, bank, source, sessions, config = stopped
    original = snapshot(source)
    calls = []

    async def generate(attempt, parent, files, normalized, native, record, summary):
        calls.append(attempt)
        assert parent == bank and files["social-coordination"]["SKILL.md"] == b"unchanged parent"
        assert len(normalized) == 36 and all(row["_summary"] == "cached" for row in normalized)
        assert not (attempt / "workspace").exists()
        for relative in ("raw-sessions", "native-summaries", "user-context"):
            assert snapshot(attempt / relative) == snapshot(source / relative)
        assert native["seed"] == 42
        for key in ("native_night_flow", "local_request_budget", "overall_budget_path"):
            assert native[key] == config[key]
        return [{"candidate_id": "single-candidate"}]

    install_fake_runtime(monkeypatch, generate)
    selected = recovery.prepare_candidate(bank, sessions, config)
    revision = previous.engine._collector_revision(
        {**config, "collector_revision": selected}, owner / f"nights/{number:02d}"
    )
    assert previous.read(revision["summary"]["path"])["status"] == "completed"
    assert len(calls) == 1
    # Validation may update its pinned artifacts. Re-entry must use the current selector,
    # without creating a second candidate or reopening an exhausted generation budget.
    assert recovery.prepare_candidate(bank, sessions, config) == selected
    assert len(calls) == 1
    assert snapshot(source) == original


def test_failed_fresh_generation_is_never_automatically_resampled(stopped, monkeypatch):
    _, _, _, bank, source, sessions, config = stopped
    original = snapshot(source)
    calls = []

    async def fail(*args):
        calls.append(True)
        raise previous.evolution.EvolutionError("observed native failure")

    install_fake_runtime(monkeypatch, fail)
    with pytest.raises(previous.evolution.EvolutionError, match="observed native failure"):
        recovery.prepare_candidate(bank, sessions, config)
    with pytest.raises(previous.evolution.EvolutionError, match="already started"):
        recovery.prepare_candidate(bank, sessions, config)
    assert calls == [True] and snapshot(source) == original


@pytest.mark.parametrize("fault", ["changed_input", "still_live", "wrong_parent"])
def test_recovery_rejects_changed_inputs_or_nonterminal_source(stopped, monkeypatch, fault):
    _, _, _, bank, source, sessions, config = stopped
    if fault == "changed_input":
        sessions = copy.deepcopy(sessions)
        sessions[0]["body"] = "changed"
    elif fault == "still_live":
        path = source / "openclaw-home/agent-quiescence.json"
        previous.write_json(path, {**previous.read(path), "quiescent": False})
    else:
        (bank / "social-coordination/SKILL.md").write_text("different parent")

    async def forbidden(*args):
        raise AssertionError("invalid source must not call native generation")

    install_fake_runtime(monkeypatch, forbidden)
    with pytest.raises(ValueError):
        recovery.prepare_candidate(bank, sessions, config)


def test_published_nights_and_future_nights_use_existing_pipeline(monkeypatch, tmp_path):
    owners = {name: tmp_path / name for name in ("ourmethod", "baseline")}
    monkeypatch.setattr(recovery, "OWNERS", owners)
    seen = []
    original = lambda *args: seen.append(("ordinary", args[0])) or "original"
    monkeypatch.setattr(previous.cycles, "_repeated_night", original)
    monkeypatch.setattr(recovery, "recover_night", lambda *args: seen.append(("recover", args[0])) or "new")
    publication = owners["ourmethod"] / "nights/01/publication.json"
    previous.write_json(publication, {"collector_revision": {"path": "existing", "sha256": "known"}})

    def night(number, bank, sessions, tasks, owner, config):
        assert config["collector_revision"] == previous.read(publication)["collector_revision"]
        seen.append(("published", number))
        return owner / f"banks/S{number}"

    monkeypatch.setattr(previous.engine, "night", night)
    with recovery.installed():
        result = previous.cycles._repeated_night(1, None, [], [], owners["ourmethod"], {}, None, None)
        assert result[0] == owners["ourmethod"] / "banks/S1"
        assert previous.cycles._repeated_night(2, None, [], [], owners["ourmethod"], {}, None, None) == "new"
        assert previous.cycles._repeated_night(1, None, [], [], owners["baseline"], {}, None, None) == "new"
        assert previous.cycles._repeated_night(2, None, [], [], owners["baseline"], {}, None, None) == "original"
        assert previous.cycles._repeated_night(1, None, [], [], tmp_path / "foreign", {}, None, None) == "original"
    assert previous.cycles._repeated_night is original
    assert seen == [("published", 1), ("recover", 2), ("recover", 1), ("ordinary", 2), ("ordinary", 1)]


def test_candidate_is_selected_before_validation_and_budget_is_shared(stopped, monkeypatch):
    method, number, owner, bank, _, sessions, config = stopped
    seen = []
    collector = {"path": "one-candidate", "sha256": "known"}
    config["active_budget"] = "same-deadline"

    def phase(current, directory, phase_name, overall):
        assert directory == owner / "operations/evolver-loop-recovery"
        assert phase_name == "night" and overall == "existing-overall"
        seen.append("budget")
        return dict(current)

    def candidate(parent, rows, current):
        assert parent == bank and rows == sessions and current == config
        seen.append("candidate")
        return collector

    def night(n, parent, rows, tasks, branch, local):
        assert n == number and local == {**config, "collector_revision": collector}
        seen.append("validation")
        return owner / f"banks/S{n}"

    monkeypatch.setattr(previous.cycles, "_phase_config", phase)
    monkeypatch.setattr(recovery, "prepare_candidate", candidate)
    monkeypatch.setattr(previous.engine, "night", night)
    monkeypatch.setattr(previous.cycles, "summary_delivery", lambda *args: seen.append("delivery"))
    previous.write_json(owner / f"rounds/{number:02d}/inputs/manifest.json", {})
    recovery.recover_night(
        number, bank, sessions, [], owner, config, "existing-overall", lambda _: seen.append("gateway")
    )
    assert seen == ["budget", "candidate", "gateway", "validation", "delivery"]
    assert "collector_revision" not in config


def test_one_service_lifecycle_and_independent_methods(monkeypatch, tmp_path):
    from experiments.comparisons.blackbox import continuation, launch, llama_loop_guard

    active = []
    calls = []

    def context(name):
        @contextmanager
        def enter(**kwargs):
            if name == "prompt":
                assert kwargs == {"instruction_recovery": True}
            active.append(name)
            try:
                yield
            finally:
                assert active.pop() == name

        return enter

    for name, attr in [
        ("writer", "approved_writer_prompt"),
        ("prompt", "approved_evolver_prompt"),
        ("tools", "approved_evolver_tools"),
    ]:
        monkeypatch.setattr(previous, attr, context(name))
    monkeypatch.setattr(llama_loop_guard, "approved_loop_guard", context("loop"))
    monkeypatch.setattr(recovery, "installed", context("installed"))
    monkeypatch.setattr(previous.retry_llama, "SHARED", tmp_path)

    def method(name):
        assert active == ["writer", "prompt", "tools", "loop", "installed"]
        calls.append(name)
        if name == "ourmethod":
            raise previous.evolution.EvolutionError("ours failed")

    monkeypatch.setattr(recovery, "run_method", method)
    with pytest.raises(RuntimeError, match="methods remain incomplete"):
        recovery.run_loop_recovery()
    assert calls == ["ourmethod", "baseline"] and not active
    events = []
    monkeypatch.setattr(continuation, "prepare_run", lambda *a, **kw: events.append((a, kw)))
    monkeypatch.setattr(launch, "launch", lambda *a, **kw: events.append((a, kw)))
    recovery.launch_loop_recovery()
    assert events == [
        (("llama",), {"approved_prompt_revision": previous.writer_prompt_revision()}),
        ((previous.retry_llama.ENTRY, previous.retry_llama.RUN), {"experiment": recovery.run_loop_recovery}),
    ]
