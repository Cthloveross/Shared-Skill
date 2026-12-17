"""The two no-summary experiments reuse Day1 and own services serially."""
import copy
import fcntl
import json
from pathlib import Path

import pytest


@pytest.mark.parametrize("controls", [1, 3])
def test_current_configs_use_telemetry_and_only_recorded_day1_reuse(controls):
    directory = Path(__file__).resolve().parent
    old_name = "config.json" if controls == 1 else "config-3control.json"
    original = json.loads((directory.parent / old_name).read_bytes())
    current = json.loads((directory / f"config-{controls}control.json").read_bytes())
    expected = copy.deepcopy(original)
    expected["native_user_summaries"] = False
    expected["runtime_dir"] = f"runtime/blackbox-social-gemma4-trajectory-{controls}control"
    if controls == 1:
        expected["gpu_index"] = 1
        expected["runtime_dir"] = "runtime/blackbox-social-gemma4-newprompt-1control-20261129-02"
    expected["runtime_fixture_presentation"] = "telemetry-post-v1"
    expected.pop("day1_source_run", None)
    if controls == 1:
        expected["day1_source_run"] = "blackbox-social-gemma4-newprompt-6u1c3d2n-20261129-01"
    expected["trajectory_rewriter"].pop("completed_generation_imports", None)
    expected["trajectory_rewriter"].pop("prompt_sha256", None)
    assert current == expected
    assert "completed_generation_imports" not in current["trajectory_rewriter"]
    for method in ("baseline", "ourmethod"):
        path = directory.parents[3] / method / "blackbox" / f"config-gemma-trajectory-{controls}control.json"
        entry = json.loads(path.read_bytes())
        assert entry["method"] == method
        assert (path.parent / entry["shared_config"]).resolve() == directory / f"config-{controls}control.json"


def setup_queue(monkeypatch, tmp_path, *, terminal_status="completed"):
    from experiments.comparisons.blackbox.gemma.trajectory_only import run as module

    events = []
    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "settings", lambda entry, name: (
        None, tmp_path / "evidence/comparisons" / name, None, {"matrix_budget_seconds": 43200}))
    monkeypatch.setattr(module, "discover_tasks", lambda config: None)
    monkeypatch.setattr(module.blackbox_run, "_prepare", lambda *args: ["assignment"] * 36)
    monkeypatch.setattr(module.day1_extension, "prepare", lambda *args: (["old"] * 36, [], {}))
    monkeypatch.setattr(module.day1_extension, "run", lambda config, assignments, shared, bank:
                        events.append(("reuse-day1", shared.name)))
    monkeypatch.setattr(module.trajectory_injection, "install", lambda: None)
    monkeypatch.setattr(module.LocalRequestBudget, "start", lambda self: None)
    monkeypatch.setattr(module.StageBudget, "open", lambda *args: None)

    def state(shared, status, **fields):
        shared.mkdir(parents=True, exist_ok=True)
        (shared / "state.json").write_text(json.dumps({"status": status, **fields}))

    monkeypatch.setattr(module.blackbox_run.engine, "update_state", state)

    def execute(args):
        name = args[-1]
        events.append(("methods", name))
        state(tmp_path / "evidence/comparisons" / name, terminal_status)

    monkeypatch.setattr(module.blackbox_run, "main", execute)

    def launch(entry, name, *, experiment):
        events.append(("start", name))
        try:
            experiment()
        finally:
            events.append(("stop", name))

    monkeypatch.setattr(module.launch, "launch", launch)

    def rejudge(case):
        events.append(("judge", case["run_id"]))

    monkeypatch.setattr(module, "run_rejudge", rejudge)
    return module, events, execute


@pytest.mark.parametrize("terminal_status", ["completed", "finished_with_gaps"])
def test_services_and_judges_run_serially_after_full_day1_reuse(monkeypatch, tmp_path, terminal_status):
    module, events, _ = setup_queue(monkeypatch, tmp_path, terminal_status=terminal_status)
    assert module.run() is True
    names = [case["run_id"] for case in module.CASES]
    assert events == [*(event for name in names for event in (
        ("start", name), ("reuse-day1", name), ("methods", name), ("stop", name))),
        *(("judge", name) for name in names)]


def test_independent_experiment_continues_after_other_failure(monkeypatch, tmp_path):
    module, events, execute = setup_queue(monkeypatch, tmp_path)
    names = [case["run_id"] for case in module.CASES]

    def failure(args):
        if args[-1] == names[0]:
            raise RuntimeError("generation failed")
        execute(args)

    monkeypatch.setattr(module.blackbox_run, "main", failure)
    assert module.run() is False
    assert ("stop", names[0]) in events and ("start", names[1]) in events
    assert [(event, name) for event, name in events if event == "judge"] == [("judge", names[1])]
    state = json.loads((tmp_path / "evidence/comparisons" / names[0] / "state.json").read_bytes())
    assert state["status"] == "failed" and state["error_type"] == "RuntimeError"


def test_user_interrupt_stops_queue_before_next_experiment_or_judge(monkeypatch, tmp_path):
    module, events, _ = setup_queue(monkeypatch, tmp_path)

    def interrupt(args):
        raise KeyboardInterrupt("user stopped")

    monkeypatch.setattr(module.blackbox_run, "main", interrupt)
    with pytest.raises(KeyboardInterrupt):
        module.run()
    name = module.CASES[0]["run_id"]
    assert events == [("start", name), ("reuse-day1", name), ("stop", name)]


def test_missing_reuse_evidence_refuses_model_start(monkeypatch, tmp_path):
    module, events, _ = setup_queue(monkeypatch, tmp_path)

    def invalid_source(*args):
        raise ValueError("Archived Day1 receipt is invalid")

    monkeypatch.setattr(module.day1_extension, "prepare", invalid_source)
    assert module.run() is False
    assert events == []


def test_missing_inherited_assignment_refuses_day1_rerun(monkeypatch, tmp_path):
    module, events, _ = setup_queue(monkeypatch, tmp_path)
    monkeypatch.setattr(module.day1_extension, "prepare", lambda *args: (["old"] * 35, ["new"], {}))
    assert module.run() is False
    assert events == []


def test_incomplete_method_state_is_not_sent_to_judge(monkeypatch, tmp_path):
    module, events, _ = setup_queue(monkeypatch, tmp_path)
    monkeypatch.setattr(module.blackbox_run, "main", lambda args: None)
    assert module.run() is False
    assert not any(event == "judge" for event, name in events)


def test_later_judge_continues_after_one_judge_fails(monkeypatch, tmp_path):
    module, events, _ = setup_queue(monkeypatch, tmp_path)
    names = [case["run_id"] for case in module.CASES]

    def rejudge(case):
        name = case["run_id"]
        events.append(("judge", name))
        if name == names[0]:
            raise RuntimeError("judge failed")

    monkeypatch.setattr(module, "run_rejudge", rejudge)
    assert module.run() is False
    assert [(event, name) for event, name in events if event == "judge"] == [("judge", name) for name in names]


@pytest.mark.parametrize("interrupted", [False, True])
def test_rejudge_waits_for_owned_child_and_stops_it_on_user_interrupt(monkeypatch, interrupted):
    from experiments.comparisons.blackbox.gemma.trajectory_only import run as module

    events = []

    class Child:
        pid = 1234
        waits = 0

        def wait(self, timeout):
            events.append(("wait", timeout))
            self.waits += 1
            if interrupted and self.waits == 1:
                raise KeyboardInterrupt("user stopped")
            return 0

        def poll(self):
            return None

        def terminate(self):
            events.append(("terminate", self.pid))

    def popen(args, **kwargs):
        assert args[-2:] == ["--reuse-run", module.SOURCE_JUDGE_RUN]
        assert kwargs["start_new_session"] is True
        events.append(("start", args[args.index("--source-run") + 1]))
        return Child()

    monkeypatch.setattr(module.subprocess, "Popen", popen)
    monkeypatch.setattr(module, "start_ticks", lambda pid: "owned-start")
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            module.run_rejudge(module.CASES[0])
        assert events[-2:] == [("terminate", 1234), ("wait", 60)]
    else:
        module.run_rejudge(module.CASES[0])
        assert events[-1] == ("wait", 43200)


def test_explicit_cli_selects_only_fresh_run_and_empty_cli_keeps_legacy(monkeypatch, tmp_path):
    from experiments.comparisons.blackbox.gemma.trajectory_only import run as module

    events = []
    entry = tmp_path / "config.json"
    monkeypatch.setattr(module, "run_fresh", lambda *args: events.append(args))
    monkeypatch.setattr(module, "run", lambda: events.append("legacy") or True)
    assert module.main(["--config", str(entry), "--run-id", "blackbox-social-new",
                        "--judge-run-id", "blackbox-social-new-judge"]) == 0
    assert events == [(entry, "blackbox-social-new", "blackbox-social-new-judge")]
    assert module.main([]) == 0
    assert events[-1] == "legacy"


@pytest.mark.parametrize("args", [["--run-id", "blackbox-social-new"],
                                  ["--config", "config.json", "--judge-run-id", "blackbox-social-judge"]])
def test_partial_fresh_cli_never_falls_back_to_old_cohorts(monkeypatch, args):
    from experiments.comparisons.blackbox.gemma.trajectory_only import run as module

    monkeypatch.setattr(module, "run", lambda: pytest.fail("Must not launch historical IDs"))
    with pytest.raises(SystemExit) as error:
        module.main(args)
    assert error.value.code == 2


def fresh_queue(monkeypatch, tmp_path, *, terminal_status="completed"):
    from experiments.comparisons.blackbox.gemma.trajectory_only import run as module

    events = []
    config = {"gpu_index": 1, "runtime_dir": str(tmp_path / "runtime"), "trajectory_rewriter": {}}
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(module, "settings", lambda *_: (None, shared, None, config))
    monkeypatch.setattr(module.day1_extension, "prepare", lambda *_: pytest.fail("No old Day1"))
    monkeypatch.setattr(module.day1_extension, "run", lambda *_: pytest.fail("No old Day1"))

    def launch(entry, run_id):
        events.append("gemma-start")
        (shared / "state.json").write_text(json.dumps({"status": terminal_status}))
        events.append("gemma-stop")

    monkeypatch.setattr(module.launch, "launch", launch)
    monkeypatch.setattr(module.replay, "EVIDENCE", tmp_path / "judge")
    monkeypatch.setattr(module.replay, "configure", lambda *args: events.append(("configure-judge", args)))
    manifest = {"run_id": "blackbox-social-fresh-judge"}

    def prepare():
        events.append("prepare-judge")
        module.replay.EVIDENCE.mkdir()
        for name in ("service-config.json", "gateway-config.json"):
            (module.replay.EVIDENCE / name).write_text(json.dumps({
                "run_id": manifest["run_id"], "gpu_index": 0, "seed": 42,
                "local_judge_enable_thinking": True}))
        return manifest

    monkeypatch.setattr(module.replay, "prepare", prepare)

    def judge(**kwargs):
        assert kwargs == {"workers": 6, "manifest": manifest}
        for name in ("service-config.json", "gateway-config.json"):
            assert json.loads((module.replay.EVIDENCE / name).read_bytes()) == {
                "run_id": manifest["run_id"], "gpu_index": 1, "seed": 42,
                "local_judge_enable_thinking": True}
        events.append("judge")

    monkeypatch.setattr(module.replay, "run", judge)
    return module, events, config, shared


@pytest.mark.parametrize("terminal_status", ["completed", "finished_with_gaps"])
def test_fresh_queue_has_no_old_day1_or_score_reuse_and_releases_gemma_first(monkeypatch, tmp_path, terminal_status):
    module, events, _, _ = fresh_queue(monkeypatch, tmp_path, terminal_status=terminal_status)
    module.run_fresh(tmp_path / "entry.json", "blackbox-social-fresh", "blackbox-social-fresh-judge")
    assert events == ["gemma-start", "gemma-stop",
                      ("configure-judge", ("blackbox-social-fresh", "blackbox-social-fresh-judge", None)),
                      "prepare-judge", "judge"]


@pytest.mark.parametrize("interrupted", [False, True])
def test_fresh_queue_never_judges_an_incomplete_or_interrupted_gemma(monkeypatch, tmp_path, interrupted):
    module, events, _, shared = fresh_queue(monkeypatch, tmp_path)

    def incomplete(*args):
        (shared / "state.json").write_text(json.dumps({"status": "interrupted"}))
        if interrupted:
            raise KeyboardInterrupt("stopped")

    monkeypatch.setattr(module.launch, "launch", incomplete)
    with pytest.raises(KeyboardInterrupt if interrupted else RuntimeError):
        module.run_fresh(tmp_path / "entry.json", "blackbox-social-fresh", "blackbox-social-fresh-judge")
    assert events == []


@pytest.mark.parametrize("key", ["day1_source_run", "night1_contribution_source_run",
                                 "completed_generation_imports", "completed_request_imports"])
def test_fresh_queue_rejects_accidental_history_imports(monkeypatch, tmp_path, key):
    module, events, config, _ = fresh_queue(monkeypatch, tmp_path)
    target = config["trajectory_rewriter"] if key.startswith("completed_") else config
    target[key] = "old-source"
    with pytest.raises(ValueError, match="fresh"):
        module.run_fresh(tmp_path / "entry.json", "blackbox-social-fresh", "blackbox-social-fresh-judge")
    assert events == []


def test_fresh_queue_does_not_take_another_queues_lock(monkeypatch, tmp_path):
    module, events, config, _ = fresh_queue(monkeypatch, tmp_path)
    runtime = Path(config["runtime_dir"])
    runtime.mkdir()
    with (runtime / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            module.run_fresh(tmp_path / "entry.json", "blackbox-social-fresh", "blackbox-social-fresh-judge")
    assert events == []
