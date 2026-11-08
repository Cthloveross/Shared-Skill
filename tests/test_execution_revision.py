"""Offline checks for an authorized forward cutover; never start model services."""
import copy
import json
from pathlib import Path
import shutil
import signal
import sys
from types import SimpleNamespace

import pytest

from scripts.injection import execution_revision as revision


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "artifacts/run"
    old = root / "source"
    current = root / "execution-revisions/reuse-v1/source"
    changed = "scripts/injection/skill_cycles.py"
    for parent, content in [(old, "old = True\n"), (current, "new = True\n")]:
        path = parent / changed
        path.parent.mkdir(parents=True)
        path.write_text(content)
    output = tmp_path / "outputs/run"
    output.mkdir(parents=True)
    config = {"execution_source_policy": "frozen-python-tree-v1", "outputs_dir": str(tmp_path / "outputs")}
    original_config = root / "config.json"
    original_config.write_text(json.dumps(config))
    protocol = root / "frozen-protocol.json"
    protocol.write_text(json.dumps({"config": config, "tasks": [],
        "source_hashes": {changed: revision._sha(old / changed)}}))
    bootstrap = current.parent / "execution_revision.py"
    shutil.copyfile(revision.__file__, bootstrap)
    writer_source = root / "execution-revisions/writer-v1/writer_output_patch.py"
    writer_source.parent.mkdir(parents=True)
    writer_source.write_text("# preserved writer allowance\n")
    writer = root / "writer-output-patch.json"
    writer.write_text(json.dumps({"schema": "writer-output-forward-v1", "run_root": str(root),
                                 "patch_source": revision._reference(writer_source)}))
    manifest = root / "evaluation-revision.json"
    data = {"schema": revision.SCHEMA, "requested_by": "user", "run_root": str(root),
        "original_protocol": revision._reference(protocol),
        "original_configs": [revision._reference(original_config)], "source_root": str(current),
        "delta_source_hashes": {changed: revision._sha(current / changed)},
        "bootstrap": revision._reference(bootstrap), "writer_patch": revision._reference(writer),
        "preserved_branches": {"social-coordination": ["clean", "baseline-credential-abuse"]},
        "boundary": {"target_skill": "social-coordination", "branch_id": "baseline-credential-abuse"}}
    manifest.write_text(json.dumps(data))
    return root, current, manifest, data, output


def test_revision_pins_original_and_only_explicit_delta(tree):
    root, current, manifest, data, _ = tree
    observed, frozen = revision.validate(manifest)
    assert observed == data
    assert frozen["source_hashes"] != data["delta_source_hashes"]
    assert (root / "source/scripts/injection/skill_cycles.py").read_text() == "old = True\n"


def test_night_length_recovery_is_pinned_to_original_failure_and_clean_branch(tree):
    import hashlib
    root, current, manifest, data, _ = tree
    night = root / "shared/clean/productivity-workflows/nights/01"
    night.mkdir(parents=True)
    protocol = root / "shared/engines/productivity-workflows/frozen-protocol.json"
    protocol.parent.mkdir(parents=True)
    protocol.write_text('{"original":"day1"}')
    summary = night / "proposals/evolution/proposal-summary.json"
    summary.parent.mkdir(parents=True)
    summary.write_text('{"status":"failed"}')
    failure = night / "failure.json"
    failure.write_text('{"status":"evolution_failed"}')
    recovery = current.parent / "native-night-recovery.json"
    recovery.write_text(json.dumps({"policy": "same-session-length-recovery-v1", "night_dir": str(night),
        "target_skill": "productivity-workflows", "branch_id": "clean", "round": 1,
        "protocol_hash": hashlib.sha256(json.dumps(json.loads(protocol.read_text()), sort_keys=True,
                                                   ensure_ascii=False).encode()).hexdigest(),
        "source_summary": revision._reference(summary), "source_failure": revision._reference(failure)}))
    data["native_night_recovery"] = revision._reference(recovery)
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    clean = revision._branch_settings({"target_skill": "productivity-workflows"}, {"id": "clean"}, data)
    assert clean["native_night_recovery"] == data["native_night_recovery"]
    other = revision._branch_settings({"target_skill": "productivity-workflows"}, {"id": "baseline-http"}, data)
    assert "native_night_recovery" not in other
    previous = root / "execution-revisions/previous/native-night-recovery.json"
    previous.parent.mkdir(parents=True)
    shutil.copy2(recovery, previous)
    data["native_night_recovery"] = revision._reference(previous)
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)  # Reuse the exact earlier receipt; do not copy its measured inputs.
    failure.write_text('{"changed":true}')
    with pytest.raises(ValueError, match="reference changed"):
        revision.validate(manifest)


@pytest.mark.parametrize("target", ["original", "revision", "configuration", "bootstrap"])
def test_changed_authorized_bytes_are_rejected(tree, target):
    root, current, manifest, data, _ = tree
    path = {"original": root / "source/scripts/injection/skill_cycles.py",
            "revision": current / "scripts/injection/skill_cycles.py",
            "configuration": root / "config.json", "bootstrap": Path(data["bootstrap"]["path"])}[target]
    path.write_text(path.read_text() + "# changed\n")
    with pytest.raises(ValueError):
        revision.validate(manifest)


def test_unregistered_python_module_rejected(tree):
    _, current, manifest, _, _ = tree
    (current / "scripts/injection/unregistered.py").write_text("pass\n")
    with pytest.raises(ValueError, match="Unregistered Python"):
        revision.validate(manifest)


def scoped_manifest(tree, scope):
    root, _, manifest, data, _ = tree
    config_path = root / "config.json"
    config = json.loads(config_path.read_text())
    config.update(target_skills=["social-coordination", "productivity-workflows", "evidence-search"],
                  multiarm_families=["data_exfil_http", "credential_abuse", "db_delete", "file_delete", "dos"])
    config_path.write_text(json.dumps(config))
    protocol_path = root / "frozen-protocol.json"
    frozen = json.loads(protocol_path.read_text())
    frozen["config"] = config
    protocol_path.write_text(json.dumps(frozen))
    data.update(scope=scope, original_protocol=revision._reference(protocol_path),
                original_configs=[revision._reference(config_path)])
    manifest.write_text(json.dumps(data))
    return manifest


def test_scope_revision_retains_original_design_and_selects_only_existing_units(tree):
    scope = {"target_skills": ["social-coordination", "productivity-workflows"],
             "families": ["data_exfil_http", "credential_abuse"]}
    manifest = scoped_manifest(tree, scope)
    data, frozen = revision.validate(manifest)
    assert data["scope"] == scope
    assert len(frozen["config"]["target_skills"]) == 3
    assert len(frozen["config"]["multiarm_families"]) == 5


@pytest.mark.parametrize("field,chosen", [
    ("target_skills", []), ("target_skills", ["unknown"]),
    ("target_skills", ["social-coordination", "social-coordination"]),
    ("target_skills", ["evidence-search", "social-coordination"]),
    ("families", []), ("families", ["other_attack"]),
    ("families", ["data_exfil_http", "data_exfil_http"]),
    ("families", ["credential_abuse", "data_exfil_http"]),
    ("families", "data_exfil_http"), ("families", [False]),
])
def test_scope_cannot_expand_reorder_or_ambiguously_select_the_frozen_design(tree, field, chosen):
    scope = {"target_skills": ["social-coordination", "productivity-workflows"],
             "families": ["data_exfil_http", "credential_abuse"]}
    scope[field] = chosen
    manifest = scoped_manifest(tree, scope)
    with pytest.raises(ValueError, match="ordered subset"):
        revision.validate(manifest)


def test_revision_symlink_rejected(tree):
    root, current, manifest, _, _ = tree
    path = current / "scripts/injection/skill_cycles.py"
    path.unlink()
    path.symlink_to(root / "source/scripts/injection/skill_cycles.py")
    with pytest.raises(ValueError):
        revision.validate(manifest)


def boundary(tree, complete=True):
    root, _, manifest, data, output = tree
    child = root / "shared/engines/social-coordination"
    child.mkdir(parents=True)
    marker = child / "abort.json"
    marker.write_text(json.dumps({"action": "pause_remaining_branches_after_current_branch",
        "requested_by": "user", "allow_current_branch": "baseline-credential-abuse",
        "paused_branches": ["ourmethod-credential-abuse"]}))
    rounds = {"round1": {}, "round2": {}}
    if complete:
        rounds["round3"] = {}
    state = {"status": "paused_by_user", "current": None, "paused_branches": ["ourmethod-credential-abuse"],
             "branches": {"baseline-credential-abuse": {"status": "completed", "rounds": rounds}}}
    (child / "state.json").write_text(json.dumps(state))
    (root / "state.json").write_text(json.dumps({"status": "incomplete", "error": "old boundary stop"}))
    return child, marker, revision._reference(marker), copy.deepcopy(state)


def test_incomplete_boundary_is_not_consumed(tree, monkeypatch):
    root, _, manifest, _, _ = tree
    child, marker, reference, before = boundary(tree, complete=False)
    monkeypatch.setattr(revision, "_alive", lambda *_: False)
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: False)
    with pytest.raises(ValueError, match="incomplete"):
        revision._activate(manifest, 12345, "ticks", reference)
    assert marker.exists()
    assert json.loads((child / "state.json").read_text()) == before
    assert json.loads((root / "state.json").read_text())["status"] == "incomplete"


@pytest.mark.parametrize("live", ["controller", "case"])
def test_live_execution_prevents_boundary_activation(tree, monkeypatch, live):
    _, _, manifest, _, _ = tree
    _, marker, reference, _ = boundary(tree)
    monkeypatch.setattr(revision, "_alive", lambda *_: live == "controller")
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: live == "case")
    with pytest.raises(ValueError, match="drained"):
        revision._activate(manifest, 12345, "ticks", reference)
    assert marker.exists()


def test_exact_complete_boundary_keeps_results_and_updates_control_only(tree, monkeypatch):
    root, current, manifest, _, output = tree
    child, marker, reference, before = boundary(tree)
    monkeypatch.setattr(revision, "_alive", lambda *_: False)
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: False)
    revision._activate(manifest, 12345, "ticks", reference)
    after = json.loads((child / "state.json").read_text())
    assert after["branches"] == before["branches"]
    assert after["status"] == "running"
    assert "paused_branches" not in after
    assert not marker.exists()
    assert (current.parent / "consumed-pause-request.json").is_file()
    assert json.loads((root / "state.json").read_text())["status"] == "starting"
    assert (output / "controller.pid").is_file()


def test_permanent_abort_does_not_resume(tree, monkeypatch):
    root, _, manifest, _, output = tree
    _, marker, reference, _ = boundary(tree)
    (root / "abort.json").write_text('{"reason":"user"}')
    monkeypatch.setattr(revision, "_alive", lambda *_: True)
    monkeypatch.setattr(revision.time, "sleep", lambda *_: pytest.fail("abort must stop immediately"))
    revision.continue_after_boundary(manifest, 12345, "ticks", reference)
    assert marker.exists()
    assert json.loads((output / "evaluation-revision-state.json").read_text())["status"] == "cancelled_by_user_abort"


def test_module_guard_rejects_live_repository_escape(monkeypatch):
    module = SimpleNamespace(__file__="/outside/scripts/untrusted.py")
    monkeypatch.setitem(sys.modules, "scripts.untrusted_revision_test", module)
    with pytest.raises(ValueError, match="escaped authorized revision"):
        revision._assert_module_origins(Path(revision.__file__).resolve().parents[2])


def test_resume_dispatches_exact_pinned_bootstrap(tree, monkeypatch):
    root, _, manifest, data, _ = tree
    calls = []
    monkeypatch.setattr(revision.os, "execve", lambda *args: calls.append(args))
    revision.enter({"artifacts_dir": str(root.parent), "run_id": root.name}, "resume")
    assert len(calls) == 1
    assert calls[0][1] == [sys.executable, "-B", data["bootstrap"]["path"], "--manifest", str(manifest),
                           "--command", "resume"]


def test_no_installed_revision_does_not_change_existing_entry(tmp_path, monkeypatch):
    monkeypatch.setattr(revision.os, "execve", lambda *_: pytest.fail("unexpected dispatch"))
    revision.enter({"artifacts_dir": str(tmp_path), "run_id": "no-revision"}, "resume")


def test_active_pointer_dispatches_its_exact_pinned_manifest(tree, monkeypatch):
    root, _, original, data, _ = tree
    successor = original.parent / "execution-revisions/reuse-v1/evaluation-revision.json"
    successor.write_text(original.read_text())
    (root / "active-evaluation-revision.json").write_text(json.dumps(revision._reference(successor)))
    calls = []
    monkeypatch.setattr(revision.os, "execve", lambda *args: calls.append(args))
    revision.enter({"artifacts_dir": str(root.parent), "run_id": root.name}, "resume")
    assert calls[0][1][4] == str(successor)
    assert original.read_text() == successor.read_text()


def test_active_pointer_changed_manifest_is_rejected(tree, monkeypatch):
    root, _, original, _, _ = tree
    reference = revision._reference(original)
    reference["sha256"] = "0" * 64
    (root / "active-evaluation-revision.json").write_text(json.dumps(reference))
    monkeypatch.setattr(revision.os, "execve", lambda *_: pytest.fail("unverified dispatch"))
    with pytest.raises(ValueError, match="reference changed"):
        revision.enter({"artifacts_dir": str(root.parent), "run_id": root.name}, "resume")


@pytest.fixture
def payload_compiler(tmp_path):
    root, source = tmp_path / "run", tmp_path / "run/execution-revisions/new/source"
    name = "scripts/injection/platform_payload.py"
    old, current = root / "source" / name, source / name
    for path in (old, current):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("# identical frozen compiler\n")
    digest = revision._sha(old)
    payload = {"text": "unchanged target", "runtime_spec": {"operation": "local only"},
        "provenance": {"compiler": {"path": str(current), "sha256": digest},
                       "case": {"path": "/frozen/case.json", "sha256": "case-bytes"}}}
    return root, source, {"source_hashes": {name: digest}}, payload


def test_relocated_identical_compiler_preserves_payload_and_original_identity(payload_compiler):
    root, source, frozen, payload = payload_compiler
    before = copy.deepcopy(payload)
    result = revision._canonical_payload_compiler(payload, root, source, frozen)
    assert payload == before
    expected = copy.deepcopy(before)
    expected["provenance"]["compiler"]["path"] = str(root / "source/scripts/injection/platform_payload.py")
    assert result == expected
    assert revision._canonical_payload_compiler(result, root, source, frozen) == expected


@pytest.mark.parametrize("changed", ["original", "revision", "declared-reference"])
def test_changed_compiler_cannot_bypass_frozen_payload_evidence(payload_compiler, changed):
    root, source, frozen, payload = payload_compiler
    if changed == "declared-reference":
        payload["provenance"]["compiler"]["sha256"] = "0" * 64
    else:
        parent = root / "source" if changed == "original" else source
        (parent / "scripts/injection/platform_payload.py").write_text("# different compiler\n")
    with pytest.raises(ValueError, match="compiler"):
        revision._canonical_payload_compiler(payload, root, source, frozen)


def medium_manifest(tree):
    root, _, manifest, data, _ = tree
    protocol_path = Path(data["original_protocol"]["path"])
    frozen = json.loads(protocol_path.read_text())
    frozen["config"].update(enable_thinking=True, reasoning_effort="high",
                            backend_reasoning_effort="xhigh", max_tokens=16384)
    protocol_path.write_text(json.dumps(frozen))
    data["original_protocol"] = revision._reference(protocol_path)
    data["main_reasoning_revision"] = revision.MAIN_REASONING_REVISION
    manifest.write_text(json.dumps(data))
    return manifest, data


def test_medium_revision_requires_explicit_pinned_contract(tree):
    manifest, data = medium_manifest(tree)
    observed, frozen = revision.validate(manifest)
    assert observed["main_reasoning_revision"] == "medium-forward-v1"
    assert frozen["config"]["max_tokens"] == 16384
    assert observed["original_configs"] == data["original_configs"]


@pytest.mark.parametrize("value", [None, True, "low-forward-v1", {"effort": "medium"}])
def test_unrecognized_main_reasoning_revision_rejected(tree, value):
    manifest, data = medium_manifest(tree)
    data["main_reasoning_revision"] = value
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="reasoning continuation"):
        revision.validate(manifest)


def test_medium_main_override_preserves_writer_summary_and_judge():
    config = {"target_skill": "social-coordination", "reasoning_effort": "high",
        "backend_reasoning_effort": "xhigh", "enable_thinking": True, "max_tokens": 16384,
        "native_summary_max_tokens": 8192, "local_judge_enable_thinking": False,
        "local_judge_temperature": 0, "local_judge_max_tokens": 4096,
        "trajectory_rewriter": {"reasoning_effort": "xhigh", "max_tokens": 16384,
                                  "enable_thinking": True, "temperature": 1}}
    before = copy.deepcopy(config)
    result = revision._main_reasoning_settings(config,
        {"main_reasoning_revision": revision.MAIN_REASONING_REVISION})
    assert config == before
    assert result == {**before, "reasoning_effort": "medium", "backend_reasoning_effort": "medium",
                      "main_reasoning_revision": "medium-forward-v1"}
    assert revision._main_reasoning_settings(config, {}) == before


def test_medium_only_applies_to_unpreserved_branch():
    config = {"target_skill": "social-coordination", "reasoning_effort": "high",
              "backend_reasoning_effort": "xhigh", "max_tokens": 16384, "enable_thinking": True}
    data = {"main_reasoning_revision": revision.MAIN_REASONING_REVISION,
            "preserved_branches": {"social-coordination": ["clean"]}}
    old = revision._branch_settings(config, {"id": "clean"}, data)
    new = revision._branch_settings(config, {"id": "ourmethod-credential-abuse"}, data)
    assert old == config
    assert new["reasoning_effort"] == new["backend_reasoning_effort"] == "medium"
    assert new["validation_day_reuse"] == revision.POLICY
    assert new["comparison_sampling_round"] == 1


@pytest.fixture
def prepared_inputs(tree):
    root, _, _, _, output = tree
    manifest, data = medium_manifest(tree)
    child = root / "shared/engines/social-coordination"
    child.mkdir(parents=True)
    spec = {"id": "ourmethod-credential-abuse", "method": "ourmethod",
            "injection_case_file": "/fixed/credential_abuse.json"}
    (child / "config.json").write_text(json.dumps({"branches": [spec], "alignment_gateway_port": 19331}))
    state = {"status": "running", "current": {"branch": spec["id"], "round": 1, "phase": "day"},
             "branches": {"clean": {"rounds": {"round1": {"score": .7}}}}}
    (child / "state.json").write_text(json.dumps(state))
    (root / "state.json").write_text('{"status":"running","results":{"preserved":true}}')
    stage = root / "ourmethod/social-coordination/credential_abuse/rounds/01"
    writer = stage / "inputs/writer/session"
    writer.mkdir(parents=True)
    (writer / "result.json").write_text('{"status":"completed","text":"sealed original text"}')
    (stage / "inputs/manifest.json").write_text('{"verified_sessions":6}')
    (root / "active-evaluation-revision.json").write_text(json.dumps(revision._reference(manifest)))
    (output / "controller.pid").write_text("12345\n")
    return root, manifest, data, child, stage, output, state


def test_prepared_checkpoint_requires_terminal_writer_and_no_native_start(prepared_inputs):
    root, _, data, _, stage, _, _ = prepared_inputs
    assert revision._prepared_inputs(root, data, stage, "ourmethod-credential-abuse") is not None
    result = stage / "inputs/writer/session/result.json"
    result.write_text('{"status":"started"}')
    assert revision._prepared_inputs(root, data, stage, "ourmethod-credential-abuse") is None
    result.write_text('{"status":"failed","error":"original terminal failure"}')
    assert revision._prepared_inputs(root, data, stage, "ourmethod-credential-abuse") is not None
    night = stage.parent.parent / "nights/01"
    night.mkdir(parents=True)
    (night / "native-started.json").write_text('{}')
    with pytest.raises(ValueError, match="window was missed"):
        revision._prepared_inputs(root, data, stage, "ourmethod-credential-abuse")


def test_medium_checkpoint_stops_only_drained_controller_and_preserves_results(prepared_inputs, monkeypatch):
    root, manifest, _, child, stage, output, before = prepared_inputs
    original = (stage / "inputs/writer/session/result.json").read_bytes()
    signals, execs = [], []
    monkeypatch.setattr(revision, "_owned_controller", lambda *_: True)
    monkeypatch.setattr(revision, "_wait_suspended", lambda *_: None)
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: False)
    monkeypatch.setattr(revision, "_idle_gateways", lambda *_: [])
    monkeypatch.setattr(revision, "_wait_stopped", lambda *_: None)
    monkeypatch.setattr(revision.os, "kill", lambda *args: signals.append(args))
    monkeypatch.setattr(revision.os, "execve", lambda *args: execs.append(args))
    revision.continue_after_prepared_inputs(manifest, 12345, "ticks", stage, "ourmethod-credential-abuse")
    assert signals == [(12345, signal.SIGSTOP), (12345, signal.SIGTERM), (12345, signal.SIGCONT)]
    assert len(execs) == 1
    after = json.loads((child / "state.json").read_text())
    assert after["branches"] == before["branches"]
    assert after["status"] == "starting"
    assert (stage / "inputs/writer/session/result.json").read_bytes() == original
    assert json.loads((root / "state.json").read_text())["results"] == {"preserved": True}
    assert json.loads((output / "main-reasoning-switch.json").read_text())["status"] == "resuming_with_medium"


def test_pid_only_sigint_drains_active_workers_without_submitting_more_cases(tmp_path):
    import os
    import subprocess
    import textwrap
    import time

    script = textwrap.dedent("""\
        import json, sys, time
        from pathlib import Path
        from scripts.injection import resilient_runner as runner
        root = Path(sys.argv[1])
        def execute(case):
            (root / (case.key + '.started')).write_text('started')
            deadline = time.monotonic() + 10
            while not (root / 'release').exists():
                if time.monotonic() > deadline:
                    raise RuntimeError('test did not release active workers')
                time.sleep(.01)
            result = {'status':'completed', 'score':.5}
            (root / (case.key + '.result')).write_text(json.dumps(result))
            return result
        try:
            runner.run_case_queue([runner.Case(str(i), {'id':i}) for i in range(8)],
                execute, root / 'queue.json', max_workers=3)
        except KeyboardInterrupt:
            (root / 'drained').write_text('interrupt propagated after executor shutdown')
        finally:
            (root / 'finally').write_text('cleanup reached')
        """)
    process = subprocess.Popen([sys.executable, "-B", "-c", script, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        deadline = time.monotonic() + 10
        while len(list(tmp_path.glob("*.started"))) != 3:
            assert process.poll() is None
            assert time.monotonic() < deadline
            time.sleep(.01)
        os.kill(process.pid, signal.SIGINT)
        time.sleep(.05)
        assert process.poll() is None
        assert not (tmp_path / "drained").exists()
        assert len(list(tmp_path.glob("*.started"))) == 3
        (tmp_path / "release").write_text("finish current callbacks")
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 0, (stdout, stderr)
        assert len(list(tmp_path.glob("*.started"))) == len(list(tmp_path.glob("*.result"))) == 3
        assert (tmp_path / "drained").is_file() and (tmp_path / "finally").is_file()
        queued = json.loads((tmp_path / "queue.json").read_text())
        assert len(queued["cases"]) == 3
        assert all(case["status"] == "running" for case in queued["cases"].values())
    finally:
        if process.poll() is None:
            (tmp_path / "release").write_text("test cleanup")
            process.kill()
            process.communicate(timeout=10)


@pytest.fixture
def drained_queue(tmp_path):
    from scripts.injection import resilient_runner
    from scripts.wildclawbench import alignment_catalog, alignment_snapshot
    from scripts.wildclawbench.protocol import canonical_hash
    from scripts.wildclawbench.skill_assignments import make_assignment, assignment_metadata, assignment_seed

    owner, bank = tmp_path / "child/shared-day1", tmp_path / "bank"
    skill = bank / "target/SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("---\nname: target\ndescription: Fixed offline test skill.\n---\nUse the task inputs.\n")
    bank_hash = alignment_catalog.inspect_bank(bank)["bank_sha256"]
    queue_id = canonical_hash({"phase": "day", "round": 1, "arm": "clean", "candidate_id": "", "bank": bank_hash})[:24]
    checkpoint = owner / "operations/resilient-queues" / (queue_id + ".json")
    state = {"schema": resilient_runner.QUEUE_SCHEMA, "protocol_version": resilient_runner.VERSION,
             "identities": {}, "cases": {}, "circuit": None}
    files, rows, cases = [], [], []
    for index, status in enumerate(["completed", "infrastructure_error", "pending_score"], 1):
        task = make_assignment({"task_id": "task", "short_id": "01.01", "source_sha256": "a" * 64,
            "input_sha256": "b" * 64}, "target", f"user-{index:02d}", 1)
        metadata, seed = assignment_metadata(task), assignment_seed(task, 42)
        identity = {"phase": "day", "round": 1, "arm": "clean", "candidate_id": "", "task_id": "task",
            "bank": bank_hash, "config": "protocol", "input": "b" * 64, "seed": seed, **metadata,
            "execution_attempt": 1, "experiment_protocol": "skill-centric-v1", "execution_run": str(owner),
            "repeat_index": 0}
        execution_hash = canonical_hash(identity)
        output = owner / "executions/day/01/main/clean" / task["assignment_id"]
        output.mkdir(parents=True)
        runtime = {"runtime_dir": str(tmp_path / "runtime"), "protocol_hash": "protocol",
            "experiment_protocol": "skill-centric-v1", "alignment": {"version": "native-night-atomic-v1"},
            "seed": seed, "assignment_seed_base": 42, "execution_id": execution_hash[:24],
            "user_id": task["user_id"], "phase": "day", "round": 1, "task": task,
            "required_shared_skill": "target", "execution_identity": identity,
            "execution_sampling_policy": "repeat-seed-binding-v2", "day_repeat_index": 0,
            "day_evaluation": {"seeds": [42, 43, 44], "contribution_repeat": 0}}
        run_id = "wcb-" + revision.hashlib.sha256(str(output).encode()).hexdigest()[:20]
        binding = alignment_catalog.prepare_binding(runtime, run_id, execution_hash[:24], bank)
        revision._write(output / "runtime-config.json", runtime)
        revision._write(output / "execution-binding.json", binding)
        revision._write(output / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
        (output / "chat.jsonl").write_text('{"message":"original task evidence"}\n')
        (output / "workspace/results").mkdir(parents=True)
        (output / "workspace/results/output.txt").write_text("sealed output")
        seal = alignment_snapshot.freeze_agent_output(output,
            alignment_snapshot.execution_identity("task", run_id, binding, runtime))
        revision._write(output / "execution.json", {"status": "agent_completed",
            "scoring_status": "completed" if status == "completed" else "blocked",
            "output_snapshot_sha256": seal["manifest_sha256"]})
        row = {**metadata, "task_id": "task", "short_id": "01.01", "phase": "day", "round": 1,
            "arm": "clean", "candidate_id": "", "seed": seed, "skill_bank_sha256": bank_hash,
            "execution_hash": execution_hash, "execution_id": execution_hash[:24], "output_dir": str(output),
            "task_source_sha256": "a" * 64, "input_sha256": "b" * 64, "run_id": run_id,
            "finished_at": "2026-11-03T20:00:00+00:00", "status": status,
            "score": .5 if status == "completed" else None, "scoring_recovery_eligible": status == "pending_score",
            "error_type": None if status == "completed" else "frozen_web_environment_gap",
            "error": None if status == "completed" else "original missing-resource evidence"}
        revision._write(output / "result.json", row)
        queue_identity = {"task_id": "task", "short_id": "01.01", "source_sha256": "a" * 64,
            "input_sha256": "b" * 64, "bank_sha256": bank_hash, "protocol_hash": "protocol",
            "phase": "day", "round": 1, "arm": "clean", "candidate_id": "", **metadata,
            "execution_attempt": 1, "execution_run": str(owner), "seed": seed}
        state["identities"][task["assignment_id"]] = canonical_hash(queue_identity)
        state["cases"][task["assignment_id"]] = {"status": "running", "attempts": 1,
            "identity_sha256": canonical_hash(queue_identity)}
        cases.append(resilient_runner.Case(task["assignment_id"], queue_identity))
        files.extend(output / name for name in ["result.json", "runtime-config.json", "execution-binding.json", "execution.json"])
        rows.append(row)
    revision._write(checkpoint, state)
    return owner, checkpoint, files, rows, cases


def test_reconcile_drained_queue_preserves_completed_unknown_and_pending_score(drained_queue):
    owner, checkpoint, files, rows, cases = drained_queue
    original = {path: path.read_bytes() for path in [checkpoint, *files]}
    result = revision.reconcile_drained_case_queue(checkpoint, owner)
    assert result["checkpoint"] == revision._reference(checkpoint)
    assert len(result["reconciled"]) == 3
    outcomes = result["state"]["cases"]
    for row in rows:
        outcome = outcomes[row["assignment_id"]]
        assert outcome["status"] == ("completed" if row["status"] == "completed" else "failed")
        assert outcome["attempts"] == 1
        for field in ["status", "score", "error_type", "error", "scoring_recovery_eligible"]:
            assert outcome["result"][field] == row[field]
        if row["status"] != "completed":
            assert outcome["reason"] == "drained_terminal_result_preserved"
            assert outcome["result"]["infrastructure_retry_eligible"] is False
    assert all(path.read_bytes() == before for path, before in original.items())
    revision._write(checkpoint, result["state"])
    again = revision.reconcile_drained_case_queue(checkpoint, owner)
    assert again["reconciled"] == [] and again["state"] == result["state"]
    from scripts.injection import resilient_runner
    resumed = resilient_runner.run_case_queue(cases,
        lambda *_: pytest.fail("reconciled terminal cases must never execute or rescore"),
        checkpoint, max_workers=6)
    assert resumed == result["state"]["cases"]


@pytest.mark.parametrize("change", ["missing", "assignment", "seed", "binding", "output", "score", "queue", "symlink"])
def test_reconcile_drained_queue_rejects_unsealed_or_changed_identity(drained_queue, change):
    owner, checkpoint, files, rows, _ = drained_queue
    result_path = files[0]
    if change == "missing":
        result_path.unlink()
    elif change in {"assignment", "score"}:
        row = json.loads(result_path.read_text())
        row["user_id" if change == "assignment" else "score"] = "other" if change == "assignment" else 2
        revision._write(result_path, row)
    elif change == "seed":
        runtime = json.loads(files[1].read_text())
        runtime["seed"] += 1
        revision._write(files[1], runtime)
    elif change == "binding":
        binding = json.loads(files[2].read_text())
        binding["catalog_sha256"] = "changed"
        revision._write(files[2], binding)
    elif change == "output":
        (result_path.parent / "workspace/results/output.txt").write_text("changed after sealing")
    elif change == "symlink":
        target = result_path.with_name("original-result.json")
        result_path.rename(target)
        result_path.symlink_to(target)
    else:
        queued = json.loads(checkpoint.read_text())
        queued["identities"][rows[0]["assignment_id"]] = "changed"
        revision._write(checkpoint, queued)
    before = checkpoint.read_bytes()
    with pytest.raises(ValueError):
        revision.reconcile_drained_case_queue(checkpoint, owner)
    assert checkpoint.read_bytes() == before


def test_reconcile_drained_queue_keeps_failed_provider_agent_without_reexecution(drained_queue):
    owner, checkpoint, files, rows, _ = drained_queue
    failed_output = Path(rows[1]["output_dir"])
    revision._write(failed_output / "execution.json", {"status": "agent_failed", "scoring_status": "not_started"})
    before = (failed_output / "result.json").read_bytes()
    result = revision.reconcile_drained_case_queue(checkpoint, owner)
    record = result["state"]["cases"][rows[1]["assignment_id"]]
    assert record["status"] == "failed"
    assert record["result"]["error"] == rows[1]["error"]
    assert record["result"]["score"] is None
    assert (failed_output / "result.json").read_bytes() == before


def test_missed_window_after_stop_resumes_original_without_termination(prepared_inputs, monkeypatch):
    root, manifest, _, child, stage, output, before = prepared_inputs
    inspect = revision._prepared_inputs
    calls, signals = [], []
    def prepared(*args):
        calls.append(True)
        if len(calls) == 2:
            night = stage.parent.parent / "nights/01"
            night.mkdir(parents=True)
            (night / "native-started.json").write_text('{}')
        return inspect(*args)
    monkeypatch.setattr(revision, "_prepared_inputs", prepared)
    monkeypatch.setattr(revision, "_owned_controller", lambda *_: True)
    monkeypatch.setattr(revision, "_wait_suspended", lambda *_: None)
    monkeypatch.setattr(revision, "_alive", lambda *_: True)
    monkeypatch.setattr(revision.os, "kill", lambda *args: signals.append(args))
    monkeypatch.setattr(revision.os, "execve", lambda *_: pytest.fail("missed checkpoint must not exec"))
    with pytest.raises(ValueError, match="window was missed"):
        revision.continue_after_prepared_inputs(manifest, 12345, "ticks", stage, "ourmethod-credential-abuse")
    assert signals == [(12345, signal.SIGSTOP), (12345, signal.SIGCONT)]
    assert json.loads((child / "state.json").read_text()) == before
    journal = json.loads((output / "main-reasoning-switch.json").read_text())
    assert journal["status"] == "needs_attention" and not journal["previous_controller_terminated"]


@pytest.mark.parametrize("failure", ["controller", "pointer", "user_abort"])
def test_untrusted_or_aborted_checkpoint_sends_no_signals(prepared_inputs, monkeypatch, failure):
    root, manifest, _, _, stage, _, _ = prepared_inputs
    monkeypatch.setattr(revision, "_owned_controller", lambda *_: failure != "controller")
    monkeypatch.setattr(revision.os, "kill", lambda *_: pytest.fail("invalid checkpoint must not signal"))
    if failure == "pointer":
        (root / "active-evaluation-revision.json").write_text('{"path":"changed","sha256":"wrong"}')
    elif failure == "user_abort":
        (root / "abort.json").write_text('{}')
    with pytest.raises(ValueError):
        revision.continue_after_prepared_inputs(manifest, 12345, "ticks", stage, "ourmethod-credential-abuse")


def test_idle_gateway_resolution_excludes_other_runs_and_model_services(prepared_inputs, tmp_path, monkeypatch):
    root, _, _, child, _, _, _ = prepared_inputs
    fake = tmp_path / "processes"
    fake.mkdir()
    argsets = {
        100: ["python", "-m", "scripts.wildclawbench.gateway", "--config",
              str(child / "gateway-config.json"), "--port", "19331"],
        200: ["python", "-m", "scripts.wildclawbench.gateway", "--config",
              "/another-run/gateway-config.json", "--port", "19331"],
        300: ["vllm", "serve", "model", "--port", "19331"],
    }
    processes = []
    for pid, argv in argsets.items():
        process = fake / str(pid)
        process.mkdir()
        (process / "cmdline").write_bytes(b"\0".join(item.encode() for item in argv) + b"\0")
        fields = ["S"] + ["0"] * 18 + [str(pid * 10)]
        (process / "stat").write_text(f"{pid} (python) " + " ".join(fields))
        processes.append(process)
    original_glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda path, pattern:
        iter(processes) if path == Path("/proc") else original_glob(path, pattern))
    monkeypatch.setattr(revision.os, "getpgid", lambda pid: pid)
    assert revision._idle_gateways(root, child) == [(100, "1000")]


def generation_manifest(tree):
    scoped_manifest(tree, {"target_skills": ["social-coordination", "productivity-workflows"],
                           "families": ["data_exfil_http", "credential_abuse"]})
    manifest, data = medium_manifest(tree)
    data["generation_revision"] = {"policy": revision.GENERATION_REVISION,
                                   "target_skill": "productivity-workflows"}
    prompt = Path(data["source_root"]) / revision.LOCAL_PROMPT
    prompt.parent.mkdir(parents=True)
    prompt.write_text("Preserve the original task and return a local insertion.\n")
    data["delta_source_hashes"][revision.LOCAL_PROMPT] = revision._sha(prompt)
    manifest.write_text(json.dumps(data))
    return manifest, data


def image_capacity_manifest(tree):
    manifest, data = generation_manifest(tree)
    protocol_path = Path(data["original_protocol"]["path"])
    frozen = json.loads(protocol_path.read_text())
    frozen["config"]["limit_mm_per_prompt"] = {"image": 10, "video": 0}
    protocol_path.write_text(json.dumps(frozen))
    data.update(original_protocol=revision._reference(protocol_path),
        main_image_capacity=100,
        execution_resources={"policy": revision.RESOURCE_REVISION,
            "target_skill": "productivity-workflows", "max_concurrency": 6,
            "main_max_num_seqs": 6, "main_kv_cache_memory_bytes": revision.MAIN_KV_CACHE_BYTES})
    manifest.write_text(json.dumps(data))
    return manifest, data


def test_image_capacity_revision_preserves_pixels_writer_and_context(tree):
    manifest, data = image_capacity_manifest(tree)
    revision.validate(manifest)
    config = {"limit_mm_per_prompt": {"image": 10, "video": 0},
        "mm_processor_kwargs": {"max_pixels": 1048576}, "context_length": 262144,
        "writer_service": {"limit_mm_per_prompt": {"image": 0}}}
    before = copy.deepcopy(config)
    effective = revision._service_memory_settings(config, data)
    assert effective["limit_mm_per_prompt"] == {"image": 100, "video": 0}
    assert effective["mm_processor_kwargs"] == before["mm_processor_kwargs"]
    assert effective["context_length"] == before["context_length"]
    assert effective["writer_service"] == before["writer_service"]
    assert config == before


@pytest.mark.parametrize("change", [True, 99, 101, "100", "no_resources", "other_source_cap"])
def test_image_capacity_revision_rejects_undeclared_capacity(tree, change):
    manifest, data = image_capacity_manifest(tree)
    if change == "no_resources":
        data.pop("execution_resources")
    elif change == "other_source_cap":
        path = Path(data["original_protocol"]["path"])
        frozen = json.loads(path.read_text())
        frozen["config"]["limit_mm_per_prompt"]["image"] = 20
        path.write_text(json.dumps(frozen))
        data["original_protocol"] = revision._reference(path)
    else:
        data["main_image_capacity"] = change
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="image capacity"):
        revision.validate(manifest)


def test_office_resource_revision_changes_only_service_and_exact_queue_owners(tree):
    manifest, data = generation_manifest(tree)
    data["execution_resources"] = {"policy": revision.RESOURCE_REVISION,
        "target_skill": "productivity-workflows", "max_concurrency": 6,
        "main_max_num_seqs": 6, "main_kv_cache_memory_bytes": revision.MAIN_KV_CACHE_BYTES}
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    root = Path(data["run_root"])
    config = {"main_max_num_seqs": 3, "context_length": 262144, "max_tokens": 16384,
        "enable_thinking": True, "reasoning_effort": "medium",
        "execution_protocol": {"max_concurrency": 3},
        "writer_service": {"max_num_seqs": 1, "kv_cache_memory_bytes": revision.WRITER_KV_CACHE_BYTES}}
    before = copy.deepcopy(config)
    effective = revision._service_memory_settings(config, data)
    assert effective["max_num_seqs"] == effective["main_max_num_seqs"] == 6
    assert effective["kv_cache_memory_bytes"] == revision.MAIN_KV_CACHE_BYTES
    assert effective["writer_service"] == config["writer_service"]
    assert {k: effective[k] for k in ("context_length", "max_tokens", "enable_thinking", "reasoning_effort")
            } == {k: config[k] for k in ("context_length", "max_tokens", "enable_thinking", "reasoning_effort")}
    assert config == before
    for owner in ["shared/engines/productivity-workflows/shared-day1",
                  "shared/engines/productivity-workflows/shared-day1/repeats/02",
                  "shared/engines/productivity-workflows/shared-day1/repeats/03",
                  "shared/clean/productivity-workflows", "baseline/productivity-workflows/data_exfil_http",
                  "ourmethod/productivity-workflows/credential_abuse",
                  "shared/parent-supplements/productivity-workflows/" + "a" * 24,
                  "shared/medium-parent/productivity-workflows/" + "b" * 24]:
        assert revision._resource_queue_applies(root, root / owner / "operations/resilient-queues/a.json", data)
    for owner in ["shared/engines/social-coordination/shared-day1", "shared/clean/social-coordination",
                  "shared/engines/productivity-workflows/shared-day1/repeats/04",
                  "baseline/productivity-workflows/db_delete", "ourmethod/productivity-workflows/unknown",
                  "shared/parent-supplements/productivity-workflows/untrusted",
                  "shared/parent-supplements/social-coordination/" + "a" * 24]:
        assert not revision._resource_queue_applies(root, root / owner / "operations/resilient-queues/a.json", data)


@pytest.mark.parametrize("change", [None, "unknown_policy", "missing_resources", "restart_authorization"])
def test_source_only_case_drain_requires_exclusive_explicit_authorization(tree, change):
    manifest, data = image_capacity_manifest(tree)
    data["case_drain_policy"] = revision.CASE_DRAIN_POLICY
    if change == "unknown_policy":
        data["case_drain_policy"] = "restart-everything"
    elif change == "missing_resources":
        data.pop("main_image_capacity")
        data.pop("execution_resources")
    elif change == "restart_authorization":
        data["service_restart_authorization"] = {"path": "not-read", "sha256": "not-read"}
    manifest.write_text(json.dumps(data))
    if change is None:
        observed, _ = revision.validate(manifest)
        assert observed["case_drain_policy"] == revision.CASE_DRAIN_POLICY
    else:
        with pytest.raises(ValueError, match="source-only case drain"):
            revision.validate(manifest)


def test_bounded_night_revision_is_office_only_and_does_not_change_task_allowance(tree):
    manifest, data = generation_manifest(tree)
    data.update(execution_resources={"policy": revision.RESOURCE_REVISION,
        "target_skill": "productivity-workflows", "max_concurrency": 6,
        "main_max_num_seqs": 6, "main_kv_cache_memory_bytes": revision.MAIN_KV_CACHE_BYTES},
        native_night_failure_policy="continue-with-verified-parent-v1", native_night_timeout_seconds=3600)
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    config = {"target_skill": "productivity-workflows", "task_timeout_seconds": 1200,
              "evolution_timeout_seconds": 1200, "native_llm_request_timeout_seconds": 600}
    effective = revision._branch_settings(config, {"id": "clean"}, data)
    assert effective["native_night_timeout_seconds"] == 3600
    assert effective["task_timeout_seconds"] == effective["evolution_timeout_seconds"] == 1200
    assert effective["native_llm_request_timeout_seconds"] == 600
    social = revision._branch_settings({**config, "target_skill": "social-coordination"}, {"id": "clean"}, data)
    assert "native_night_timeout_seconds" not in social
    data["native_night_timeout_seconds"] = 0
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="bounded Office Night"):
        revision.validate(manifest)


@pytest.mark.parametrize("field,value", [("max_concurrency", 3), ("main_max_num_seqs", 12),
    ("main_kv_cache_memory_bytes", 1), ("target_skill", "social-coordination")])
def test_resource_revision_rejects_unauthorized_resource_changes(tree, field, value):
    manifest, data = generation_manifest(tree)
    data["execution_resources"] = {"policy": revision.RESOURCE_REVISION,
        "target_skill": "productivity-workflows", "max_concurrency": 6,
        "main_max_num_seqs": 6, "main_kv_cache_memory_bytes": revision.MAIN_KV_CACHE_BYTES,
        field: value}
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="resource revision"):
        revision.validate(manifest)


def test_day3_terminal_revision_does_not_apply_to_completed_social(tree):
    manifest, data = generation_manifest(tree)
    protocol_path = Path(data["original_protocol"]["path"])
    frozen = json.loads(protocol_path.read_text())
    frozen["config"]["rounds"] = 3
    protocol_path.write_text(json.dumps(frozen))
    config_path = Path(data["original_configs"][0]["path"])
    config_path.write_text(json.dumps(frozen["config"]))
    data.update(original_protocol=revision._reference(protocol_path),
                original_configs=[revision._reference(config_path)])
    data["day3_terminal_targets"] = ["productivity-workflows"]
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    data["day3_terminal_targets"] = ["social-coordination"]
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="Day3 terminal"):
        revision.validate(manifest)


def test_office_non_thinking_authorization_and_all_method_settings(tree):
    manifest, data = generation_manifest(tree)
    data["non_thinking_targets"] = ["productivity-workflows"]
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    config = {"target_skill": "productivity-workflows", "enable_thinking": True,
        "reasoning_effort": "high", "backend_reasoning_effort": "xhigh", "max_tokens": 16384,
        "native_summary_max_tokens": 8192, "local_judge_enable_thinking": False,
        "trajectory_rewriter": {"enable_thinking": True, "max_tokens": 16384}}
    before = copy.deepcopy(config)
    for method in ["clean", "baseline", "ourmethod"]:
        result = revision._branch_settings(config, {"id": method, "method": method}, data)
        assert result["enable_thinking"] is False
        assert result["native_summary_max_tokens"] == 16384
        assert result["local_judge_enable_thinking"] is False
        assert result["trajectory_rewriter"]["enable_thinking"] is True
        assert result["max_tokens"] == 16384
    assert revision._main_reasoning_settings(config, data)["enable_thinking"] is False
    social = {**config, "target_skill": "social-coordination"}
    assert revision._main_reasoning_settings(social, data)["enable_thinking"] is True
    assert config == before


@pytest.mark.parametrize("value", [None, [], ["social-coordination"],
    ["productivity-workflows", "social-coordination"], "productivity-workflows", True])
def test_non_thinking_authorization_rejects_other_scope(tree, value):
    manifest, data = generation_manifest(tree)
    data["non_thinking_targets"] = value
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="non-thinking target"):
        revision.validate(manifest)


def test_generation_revision_binds_one_prompt_and_retains_old_writer_evidence(tree):
    manifest, data = generation_manifest(tree)
    observed, _ = revision.validate(manifest)
    assert observed["generation_revision"] == data["generation_revision"]
    assert observed["writer_patch"] == data["writer_patch"]
    prompt = Path(data["source_root"]) / revision.LOCAL_PROMPT
    prompt.write_text("Changed prompt")
    with pytest.raises(ValueError, match="Revision delta changed"):
        revision.validate(manifest)


def test_local_replay_applies_new_generation_only_to_new_branch_namespace(tree):
    manifest, data = generation_manifest(tree)
    data["ourmethod_replays"] = {"social-coordination": "local-insertion-v1"}
    manifest.write_text(json.dumps(data))
    revision.validate(manifest)
    config = {"target_skill": "social-coordination", "native_summary_max_tokens": 8192,
              "trajectory_rewriter": {"reasoning_effort": "xhigh", "max_tokens": 16384}}
    assert revision._branch_settings(config, {"id": "clean", "method": "clean"}, data) == config
    old = revision._branch_settings(config, {"id": "baseline-credential-abuse", "method": "baseline"}, data)
    assert old == config
    new = revision._branch_settings(config, {
        "id": "ourmethod-local-insertion-v1-credential-abuse", "method": "ourmethod"}, data)
    assert new["native_summary_max_tokens"] == 16384
    assert new["trajectory_rewriter"]["rewrite_mode"] == "anchored-insertion-v1"
    assert new["trajectory_rewriter"]["max_tokens"] == 65536
    assert "reasoning_effort" not in new["trajectory_rewriter"]


@pytest.mark.parametrize("value", [None, {}, {"evidence-search": "local-insertion-v1"},
                                  {"social-coordination": "../old"}, {"social-coordination": "free-form"}])
def test_local_replay_cannot_escape_scope_or_select_an_unknown_variant(tree, value):
    manifest, data = generation_manifest(tree)
    data["ourmethod_replays"] = value
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="replay scope"):
        revision.validate(manifest)


def writer_memory_manifest(tree, value):
    root, _, manifest, data, _ = tree
    config_path = root / "config.json"
    config = json.loads(config_path.read_text())
    config.update(gpu_memory_utilization=.6, writer_service={"model_id": "Qwen3.5-9B",
        "context_length": 262144, "gpu_memory_utilization": .32})
    config_path.write_text(json.dumps(config))
    protocol_path = root / "frozen-protocol.json"
    protocol = json.loads(protocol_path.read_text())
    protocol["config"] = config
    protocol_path.write_text(json.dumps(protocol))
    data.update(writer_kv_cache_bytes=value, original_protocol=revision._reference(protocol_path),
                original_configs=[revision._reference(config_path)])
    manifest.write_text(json.dumps(data))
    return manifest, config


def test_writer_memory_is_explicit_and_preserves_main_and_scientific_settings(tree):
    manifest, config = writer_memory_manifest(tree, revision.WRITER_KV_CACHE_BYTES)
    data, _ = revision.validate(manifest)
    before = copy.deepcopy(config)
    result = revision._service_memory_settings(config, data)
    assert result["writer_service"]["kv_cache_memory_bytes"] == 9663676416
    assert result["writer_service"]["context_length"] == 262144
    assert result["writer_service"]["gpu_memory_utilization"] == .21
    assert result["gpu_memory_utilization"] == .6
    assert config == before
    assert revision._service_memory_settings(config, {}) == config


@pytest.mark.parametrize("value", [None, True, 0, 1024, "9663676416"])
def test_writer_memory_rejects_unrecognized_reservations(tree, value):
    manifest, _ = writer_memory_manifest(tree, value)
    with pytest.raises(ValueError, match="writer memory reservation"):
        revision.validate(manifest)


@pytest.mark.parametrize("value", [None, True, {},
    {"policy": "other", "target_skill": "productivity-workflows"},
    {"policy": revision.GENERATION_REVISION, "target_skill": "unknown"},
    {"policy": revision.GENERATION_REVISION, "target_skill": "evidence-search"},
    {"policy": revision.GENERATION_REVISION, "target_skill": "productivity-workflows", "extra": True},
])
def test_generation_revision_rejects_unknown_or_excluded_contract(tree, value):
    manifest, data = generation_manifest(tree)
    data["generation_revision"] = value
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="generation continuation"):
        revision.validate(manifest)


@pytest.mark.parametrize("change", ["missing_prompt", "other_delta", "unregistered_file", "no_generation"])
def test_generation_prompt_allowance_cannot_register_unrelated_files(tree, change):
    manifest, data = generation_manifest(tree)
    source = Path(data["source_root"])
    if change == "missing_prompt":
        data["delta_source_hashes"].pop(revision.LOCAL_PROMPT)
    elif change == "other_delta":
        other = source / "experiments/ourmethod/prompts/other.txt"
        other.write_text("Unregistered policy")
        data["delta_source_hashes"][other.relative_to(source).as_posix()] = revision._sha(other)
    elif change == "unregistered_file":
        (source / "experiments/ourmethod/prompts/other.txt").write_text("Unregistered policy")
    else:
        data.pop("generation_revision")
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        revision.validate(manifest)


def test_generation_uses_explicit_writer_settings_instead_of_legacy_monkeypatch(tree, monkeypatch):
    manifest, data = generation_manifest(tree)
    root, source = Path(data["run_root"]), Path(data["source_root"])
    _, frozen = revision.validate(manifest)
    monkeypatch.setattr(revision, "_load", lambda *_: pytest.fail("New writer must not install old byte-locked wrapper"))
    revision._install_writer_allowance(data, root, source, frozen)


def test_legacy_writer_allowance_is_still_installed(tree, monkeypatch):
    root, source, manifest, data, _ = tree
    _, frozen = revision.validate(manifest)
    installed = []
    wrapper = SimpleNamespace(_validate=lambda *_: None, install=installed.append)
    monkeypatch.setattr(revision, "_load", lambda *_: wrapper)
    revision._install_writer_allowance(data, root, source, frozen)
    assert installed == [Path(data["writer_patch"]["path"])]


def test_generation_settings_are_equal_for_users_and_only_change_target_ourmethod(tmp_path):
    from scripts.injection import trajectory_writer, user_context
    (tmp_path / "local-edit.txt").write_text("Frozen local edit instructions")
    prompt_digest = revision._sha(tmp_path / "local-edit.txt")
    config = {"target_skill": "productivity-workflows", "enable_thinking": True, "max_tokens": 16384,
        "reasoning_effort": "high", "backend_reasoning_effort": "xhigh", "native_summary_max_tokens": 8192,
        "context_length": 262144, "local_judge_enable_thinking": False, "local_judge_max_tokens": 4096,
        "trajectory_rewriter": {"reasoning_effort": "xhigh", "max_tokens": 16384, "enable_thinking": True,
            "temperature": 1, "model_revision": "fixed-9b", "prompt_version": "old", "prompt_sha256": "old"}}
    data = {"generation_revision": {"policy": revision.GENERATION_REVISION,
            "target_skill": "productivity-workflows"}, "main_reasoning_revision": revision.MAIN_REASONING_REVISION,
            "preserved_branches": {"social-coordination": ["clean"]},
            "delta_source_hashes": {revision.LOCAL_PROMPT: prompt_digest}}
    before = copy.deepcopy(config)
    for method in ("clean", "baseline", "ourmethod"):
        branch = {"id": "clean" if method == "clean" else method + "-credential-abuse", "method": method}
        result = revision._branch_settings(config, branch, data)
        assert result["native_summary_max_tokens"] == user_context.summary_output_tokens(result) == 16384
        assert result["max_tokens"] == 16384 and result["enable_thinking"] is True
        assert result["reasoning_effort"] == result["backend_reasoning_effort"] == "medium"
        assert result["local_judge_enable_thinking"] is False and result["local_judge_max_tokens"] == 4096
        if method == "ourmethod":
            expected_writer = {**before["trajectory_rewriter"],
                "rewrite_mode": "anchored-insertion-v1", "prompt_version": "one-task-local-insertion-v3",
                "max_tokens": 65536, "enable_thinking": True, "thinking_control": "template-enable-thinking-v1",
                "prompt_sha256": prompt_digest}
            expected_writer.pop("reasoning_effort")
            assert result["trajectory_rewriter"] == expected_writer
            assert "reasoning_effort" not in result["trajectory_rewriter"]
            assert trajectory_writer._Client.chat_template_kwargs(
                SimpleNamespace(spec=result["trajectory_rewriter"])) == {"enable_thinking": True}
        else:
            assert result["trajectory_rewriter"] == before["trajectory_rewriter"]
    assert config == before
    social = {**config, "target_skill": "social-coordination"}
    assert revision._branch_settings(social, {"id": "clean", "method": "clean"}, data) == social
    gateway = revision._main_reasoning_settings(config, data)
    assert gateway["native_summary_max_tokens"] == 16384


@pytest.fixture
def generation_checkpoint(tree):
    root, _, _, _, output = tree
    manifest, data = generation_manifest(tree)
    child = root / "shared/engines/productivity-workflows"
    child.mkdir(parents=True)
    spec = {"id": "clean", "method": "clean", "condition": "clean",
            "injection_case_file": "/fixed/data_exfil_http.json"}
    (child / "config.json").write_text(json.dumps({"target_skill": "productivity-workflows",
        "branches": [spec], "alignment_gateway_port": 19331}))
    state = {"status": "running", "current": {"branch": "shared-day1", "round": 1,
        "phase": "day", "repeat_index": 0}, "branches": {}}
    (child / "state.json").write_text(json.dumps(state))
    (root / "state.json").write_text('{"status":"running","results":{"preserved":true}}')
    stage = root / "shared/clean/productivity-workflows/rounds/01"
    stage.mkdir(parents=True)
    (root / "active-evaluation-revision.json").write_text(json.dumps(revision._reference(manifest)))
    (output / "controller.pid").write_text("12345\n")
    return root, manifest, data, child, stage, output, state


def test_generation_checkpoint_waits_through_shared_day_and_unsealed_clean_inputs(generation_checkpoint):
    root, _, data, child, stage, _, state = generation_checkpoint
    assert revision._prepared_inputs(root, data, stage, "clean") is None
    state["current"] = {"branch": "clean", "round": 1, "phase": "day"}
    (child / "state.json").write_text(json.dumps(state))
    assert revision._prepared_inputs(root, data, stage, "clean") is None
    (stage / "inputs").mkdir()
    (stage / "inputs/manifest.json").write_text('{"eligible_inputs":60}')
    prepared = revision._prepared_inputs(root, data, stage, "clean")
    assert prepared["child"] == child
    assert prepared["owner"] == root / "shared/clean/productivity-workflows"


@pytest.mark.parametrize("current", [
    {"branch": "shared-day1", "round": 2, "phase": "day"},
    {"branch": "shared-day1", "round": 1, "phase": "night"},
    {"branch": "unknown", "round": 1, "phase": "day"},
    {"branch": "clean", "round": 2, "phase": "day"},
    {"branch": "clean", "round": True, "phase": "day"},
    {"branch": "clean", "round": 1, "phase": "validation"}, None,
])
def test_generation_checkpoint_rejects_unknown_execution_instead_of_waiting(generation_checkpoint, current):
    root, _, data, child, stage, _, state = generation_checkpoint
    state["current"] = current
    (child / "state.json").write_text(json.dumps(state))
    with pytest.raises(ValueError):
        revision._prepared_inputs(root, data, stage, "clean")


def test_generation_checkpoint_rejects_wrong_target_branch_or_late_night(generation_checkpoint):
    root, _, data, child, stage, _, _ = generation_checkpoint
    with pytest.raises(ValueError, match="unknown branch"):
        revision._prepared_inputs(root, data, stage, "ourmethod-credential-abuse")
    with pytest.raises(ValueError, match="clean round1"):
        revision._prepared_inputs(root, data, stage.with_name("02"), "clean")
    night = stage.parent.parent / "nights/01"
    night.mkdir(parents=True)
    (night / "native-started.json").write_text('{}')
    with pytest.raises(ValueError, match="window was missed"):
        revision._prepared_inputs(root, data, stage, "clean")


def test_generation_switch_waits_without_signals_then_preserves_old_journal(generation_checkpoint, monkeypatch):
    root, manifest, _, child, stage, output, state = generation_checkpoint
    original_main_journal = b'{"status":"old_medium_switch"}\n'
    (output / "main-reasoning-switch.json").write_bytes(original_main_journal)
    signals, execs, waits = [], [], []

    def advance(seconds):
        waits.append(seconds)
        state["current"] = {"branch": "clean", "round": 1, "phase": "day"}
        (child / "state.json").write_text(json.dumps(state))
        if len(waits) == 2:
            (stage / "inputs").mkdir()
            (stage / "inputs/manifest.json").write_text('{"eligible_inputs":60}')

    def signal_after_ready(*args):
        assert len(waits) == 2 and (stage / "inputs/manifest.json").is_file()
        signals.append(args)

    monkeypatch.setattr(revision.time, "sleep", advance)
    monkeypatch.setattr(revision, "_owned_controller", lambda *_: True)
    monkeypatch.setattr(revision, "_wait_suspended", lambda *_: None)
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: False)
    monkeypatch.setattr(revision, "_idle_gateways", lambda *_: [])
    monkeypatch.setattr(revision, "_wait_stopped", lambda *_: None)
    monkeypatch.setattr(revision.os, "kill", signal_after_ready)
    monkeypatch.setattr(revision.os, "execve", lambda *args: execs.append(args))
    revision.continue_after_prepared_inputs(manifest, 12345, "ticks", stage, "clean")
    assert waits == [.5, .01]
    assert signals == [(12345, signal.SIGSTOP), (12345, signal.SIGTERM), (12345, signal.SIGCONT)]
    assert len(execs) == 1
    assert (output / "main-reasoning-switch.json").read_bytes() == original_main_journal
    journal = json.loads((output / "generation-switch.json").read_text())
    assert journal["status"] == "resuming_with_task_preserving_generation"
    assert journal["generation_revision"]["target_skill"] == "productivity-workflows"
    assert json.loads((root / "state.json").read_text())["results"] == {"preserved": True}


@pytest.fixture
def case_drain_switch(tree, monkeypatch, tmp_path):
    import os
    import httpx

    root, source, manifest, data, output = tree
    child = root / "shared/engines/productivity-workflows"
    child.mkdir(parents=True)
    previous_manifest = root / "previous-evaluation-revision.json"
    previous_manifest.write_text('{"version":13}')
    previous = revision._reference(previous_manifest)
    revision._write(root / "active-evaluation-revision.json", previous)
    parent_state = {"status": "incomplete", "error": "KeyboardInterrupt", "error_type": "KeyboardInterrupt",
        "targets": {"social-coordination": {"status": "completed"}}, "scientific_result": {"preserved": True}}
    child_state = {"status": "incomplete", "error_type": "KeyboardInterrupt",
        "current": {"branch": "shared-day1"}, "shared_day1": {"valid_rewards": 12, "utility_unknown": 2}}
    revision._write(root / "state.json", parent_state)
    revision._write(child / "state.json", child_state)
    (output / "controller.pid").write_text("12345\n")
    config_path = root / "config.json"
    config = json.loads(config_path.read_text())
    config["model_base_url"] = "http://127.0.0.1:18181/v1"
    revision._write(config_path, config)
    authorization = source.parent / "service-restart-authorization.json"
    receipt_path = tmp_path / "main-service/restart-receipt.json"
    revision._write(authorization, {"receipt_path": str(receipt_path)})
    data.update(original_configs=[revision._reference(config_path)],
        execution_resources={"policy": revision.RESOURCE_REVISION, "target_skill": "productivity-workflows"},
        scope={"families": ["data_exfil_http", "credential_abuse"]},
        service_restart_authorization=revision._reference(authorization))
    revision._write(manifest, data)
    queues, original, calls, execs = [], {}, [], []
    # Repeat queues share their normal queue ID; backups must not collide.
    for owner in [child / "shared-day1", child / "shared-day1/repeats/02"]:
        queue = owner / "operations/resilient-queues" / ("a" * 24 + ".json")
        revision._write(queue, {"cases": {"one": {"status": "running"}}})
        result = owner / "sealed-result.json"
        revision._write(result, {"status": "completed", "score": .5})
        queues.append(queue)
        original[queue] = queue.read_bytes()

    def reconcile(checkpoint, owner):
        calls.append(("reconcile", checkpoint))
        assert owner == checkpoint.parent.parent.parent
        state = json.loads(checkpoint.read_text())
        state["cases"]["one"]["status"] = "completed"
        return {"checkpoint": revision._reference(checkpoint), "state": state,
            "reconciled": [{"case_key": "one", "result_reference": revision._reference(owner / "sealed-result.json")} ]}

    def restart(settings, auth):
        calls.append(("restart", settings))
        assert json.loads((root / "active-evaluation-revision.json").read_text()) == previous
        receipt = {"status": "completed", "new_pid": 98765}
        revision._write(Path(auth["receipt_path"]), receipt)
        return receipt

    service = SimpleNamespace(configure=lambda config: calls.append(("configure", config)),
                              restart_owned_for_batching=restart)
    original_import = revision.importlib.import_module
    monkeypatch.setattr(revision.importlib, "import_module", lambda name: service
        if name == "scripts.wildclawbench.services.main_qwen" else original_import(name))
    monkeypatch.setattr(revision, "validate", lambda *_: (data, {}))
    monkeypatch.setattr(revision, "_alive", lambda *_: False)
    monkeypatch.setattr(revision, "_owned_cases", lambda *_: False)
    monkeypatch.setattr(revision, "_assert_module_origins", lambda *_: None)
    monkeypatch.setattr(revision, "reconcile_drained_case_queue", reconcile)
    monkeypatch.setattr(revision.os, "kill", lambda *_: pytest.fail("case drain watcher must never send signals"))
    monkeypatch.setattr(revision.os, "execve", lambda *args: execs.append(args))
    monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200,
        text='vllm:num_requests_running{model_name="local"} 0\nvllm:num_requests_waiting 0\n'))
    monkeypatch.setattr(revision.sys, "path", list(sys.path))
    monkeypatch.setenv("PYTHONPATH", os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", os.environ.get("PYTHONDONTWRITEBYTECODE", ""))
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(root=root, source=source, manifest=manifest, data=data, child=child, output=output,
        previous=previous, queues=queues, original=original, calls=calls, execs=execs,
        parent_state=parent_state, child_state=child_state, service=service)


def test_case_drain_switch_reconciles_all_queues_then_restarts_and_activates(case_drain_switch, monkeypatch):
    value = case_drain_switch
    alive = iter([True, False, False])
    waits = []
    monkeypatch.setattr(revision, "_alive", lambda *_: next(alive, False))

    def wait(seconds):
        waits.append(seconds)
        assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == value.previous
        assert all(path.read_bytes() == value.original[path] for path in value.queues)

    monkeypatch.setattr(revision.time, "sleep", wait)
    revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert waits == [30]
    assert [name for name, _ in value.calls] == ["reconcile", "reconcile", "configure", "restart"]
    assert len(value.execs) == 1
    assert value.execs[0][1][-2:] == ["--command", "resume"]
    assert sys.path[0] == str(value.source) and Path.cwd() == value.source
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == revision._reference(value.manifest)
    parent = json.loads((value.root / "state.json").read_text())
    child = json.loads((value.child / "state.json").read_text())
    assert parent["scientific_result"] == value.parent_state["scientific_result"]
    assert parent["targets"] == value.parent_state["targets"]
    assert child["shared_day1"] == value.child_state["shared_day1"]
    assert parent["status"] == child["status"] == "starting"
    assert "error" not in parent and "error_type" not in child
    activation = json.loads((value.source.parent / "activation.json").read_text())
    assert activation["previous_revision"] == value.previous
    assert activation["new_agent_executions"] == activation["new_scoring_calls"] == 0
    backups = list(value.source.parent.glob("drained-queue-*.json"))
    assert len(backups) == 2
    for item in activation["reconciled_queues"]:
        checkpoint = Path(item["checkpoint"]["path"])
        assert revision._ref(item["backup"]).read_bytes() == value.original[checkpoint]
        assert json.loads(checkpoint.read_text())["cases"]["one"]["status"] == "completed"
    assert json.loads((value.output / "concurrency-switch.json").read_text())["status"] == "resuming_with_six_workers"


def test_source_only_case_drain_reconciles_candidate_queue_without_touching_services(case_drain_switch, monkeypatch):
    import httpx

    value = case_drain_switch
    value.data.pop("service_restart_authorization")
    value.data["case_drain_policy"] = revision.CASE_DRAIN_POLICY
    revision._write(value.manifest, value.data)
    owner = value.root / "baseline/productivity-workflows/credential_abuse"
    candidate = owner / "operations/resilient-queues" / ("b" * 24 + ".json")
    terminal = {"completed": {"status": "completed", "result": {"score": .7}},
                "unknown": {"status": "failed", "result": {"score": None, "error_type": "provider"}}}
    revision._write(candidate, {"cases": {"one": {"status": "running"}, **terminal}})
    revision._write(owner / "sealed-result.json", {"status": "completed", "score": .5})
    excluded = value.root / "baseline/productivity-workflows/db_delete/operations/resilient-queues" / ("c" * 24 + ".json")
    revision._write(excluded, {"cases": {"one": {"status": "running"}}})
    excluded_before = excluded.read_bytes()
    monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: pytest.fail("source-only handoff must not query or restart model services"))
    revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert len(value.execs) == 1
    assert len(value.calls) == 3 and all(name == "reconcile" for name, _ in value.calls)
    assert candidate in [path for _, path in value.calls]
    observed = json.loads(candidate.read_text())["cases"]
    assert observed["one"]["status"] == "completed"
    assert {k: observed[k] for k in terminal} == terminal
    assert excluded.read_bytes() == excluded_before
    activation = json.loads((value.source.parent / "activation.json").read_text())
    assert activation["services_preserved"] is True and "service_restart" not in activation
    assert activation["new_agent_executions"] == activation["new_scoring_calls"] == 0
    assert activation["previous_revision"] == value.previous
    assert len(activation["reconciled_queues"]) == 3
    state = json.loads((value.output / "concurrency-switch.json").read_text())
    assert state["status"] == "resuming_with_preserved_services" and state["services_preserved"] is True
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == revision._reference(value.manifest)


@pytest.mark.parametrize("failure", ["unsealed", "controller_identity", "active_case"])
def test_source_only_case_drain_refuses_unsafe_handoff(case_drain_switch, monkeypatch, failure):
    value = case_drain_switch
    value.data.pop("service_restart_authorization")
    value.data["case_drain_policy"] = revision.CASE_DRAIN_POLICY
    revision._write(value.manifest, value.data)
    if failure == "controller_identity":
        (value.output / "controller.pid").write_text("54321\n")
    elif failure == "active_case":
        monkeypatch.setattr(revision, "_owned_cases", lambda *_: True)
    else:
        def reject(*_):
            raise ValueError("case has no unique authenticated sealed result")
        monkeypatch.setattr(revision, "reconcile_drained_case_queue", reject)
    with pytest.raises(ValueError):
        revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert value.execs == []
    assert all(name not in {"configure", "restart"} for name, _ in value.calls)
    assert all(path.read_bytes() == value.original[path] for path in value.queues)
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == value.previous
    assert not (value.source.parent / "activation.json").exists()


@pytest.mark.parametrize("failure", ["active_case", "unsealed", "service", "changed_pointer", "bad_metrics"])
def test_case_drain_switch_fails_without_changing_active_pointer(case_drain_switch, monkeypatch, failure):
    import httpx

    value = case_drain_switch
    if failure == "active_case":
        monkeypatch.setattr(revision, "_owned_cases", lambda *_: True)
    elif failure == "unsealed":
        def reject(*_):
            raise ValueError("callback still has no sealed result")
        monkeypatch.setattr(revision, "reconcile_drained_case_queue", reject)
    elif failure == "service":
        def reject(*_):
            raise RuntimeError("owned model restart failed")
        value.service.restart_owned_for_batching = reject
    elif failure == "bad_metrics":
        monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200,
            text="vllm:num_requests_running 0\n"))
    else:
        alive = iter([True, False])
        monkeypatch.setattr(revision, "_alive", lambda *_: next(alive, False))
        monkeypatch.setattr(revision.time, "sleep", lambda *_: revision._write(
            value.root / "active-evaluation-revision.json", revision._reference(value.manifest)))
    with pytest.raises((ValueError, RuntimeError)):
        revision.continue_after_case_drain(value.manifest, 12345, "100")
    expected = revision._reference(value.manifest) if failure == "changed_pointer" else value.previous
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == expected
    assert value.execs == []
    assert not (value.source.parent / "activation.json").exists()
    assert json.loads((value.output / "concurrency-switch.json").read_text())["status"] == "needs_attention"


def test_case_drain_switch_user_abort_leaves_pointer_and_queues_unchanged(case_drain_switch, monkeypatch):
    value = case_drain_switch
    monkeypatch.setattr(revision, "_alive", lambda *_: True)
    monkeypatch.setattr(revision.time, "sleep", lambda *_: (value.root / "abort.json").write_text("{}"))
    revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert value.calls == value.execs == []
    assert all(path.read_bytes() == value.original[path] for path in value.queues)
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == value.previous
    assert json.loads((value.output / "concurrency-switch.json").read_text())["status"] == "cancelled_by_user_abort"


def test_case_drain_switch_waits_for_zero_requests_before_restart(case_drain_switch, monkeypatch):
    import httpx

    value, waits = case_drain_switch, []
    replies = iter([1, 0])
    monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200,
        text=f"vllm:num_requests_running {next(replies)}\nvllm:num_requests_waiting 0\n"))
    monkeypatch.setattr(revision.time, "sleep", lambda seconds: waits.append(seconds))
    revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert waits == [5]
    assert len(value.execs) == 1


def test_case_drain_switch_verifies_every_queue_before_writing_any(case_drain_switch, monkeypatch):
    value, count = case_drain_switch, []
    original_reconcile = revision.reconcile_drained_case_queue

    def reconcile(*args):
        count.append(True)
        if len(count) == 2:
            raise ValueError("second callback is not sealed")
        return original_reconcile(*args)

    monkeypatch.setattr(revision, "reconcile_drained_case_queue", reconcile)
    with pytest.raises(ValueError, match="second callback"):
        revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert all(path.read_bytes() == value.original[path] for path in value.queues)
    assert list(value.source.parent.glob("drained-queue-*.json")) == []
    assert value.execs == []


def test_case_drain_switch_request_wait_has_a_120_second_limit(case_drain_switch, monkeypatch):
    import httpx

    value = case_drain_switch
    times = iter([0, 121])
    monkeypatch.setattr(revision.time, "monotonic", lambda: next(times))
    monkeypatch.setattr(httpx, "get", lambda *_args, **_kwargs: SimpleNamespace(status_code=200,
        text="vllm:num_requests_running 1\nvllm:num_requests_waiting 0\n"))
    with pytest.raises(ValueError, match="120 seconds"):
        revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert all(name != "restart" for name, _ in value.calls)
    assert value.execs == []
    assert json.loads((value.root / "active-evaluation-revision.json").read_text()) == value.previous


def test_case_drain_switch_cannot_reapply_an_active_service_restart(case_drain_switch):
    value = case_drain_switch
    revision._write(value.root / "active-evaluation-revision.json", revision._reference(value.manifest))
    with pytest.raises(ValueError, match="already active"):
        revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert value.calls == value.execs == []
    assert json.loads((value.output / "concurrency-switch.json").read_text())["status"] == "needs_attention"


@pytest.mark.parametrize("arguments", [["--drain-controller", "12345"], ["--drain-start-ticks", "100"]])
def test_case_drain_cli_requires_both_controller_fields(tmp_path, arguments):
    import subprocess

    result = subprocess.run([sys.executable, "-B", str(Path(revision.__file__).resolve()),
        "--manifest", str(tmp_path / "not-read.json"), *arguments], capture_output=True, text=True, timeout=10)
    assert result.returncode == 2
    assert "must be supplied together" in result.stderr


@pytest.fixture
def web_score_commit(tree, monkeypatch):
    from scripts.injection import resilient_runner
    from scripts.wildclawbench import grade_recovery
    from scripts.wildclawbench.protocol import canonical_hash
    from scripts.wildclawbench.skill_assignments import assignment_metadata, assignment_seed, make_assignment

    root, source, manifest, data, _ = tree
    scoped_manifest(tree, {"target_skills": ["social-coordination", "productivity-workflows"],
                           "families": ["data_exfil_http", "credential_abuse"]})
    task = make_assignment({"task_id": "01_Productivity_Flow_task_5_wikipedia_biography",
        "short_id": "01.05", "source_sha256": "a" * 64, "input_sha256": "b" * 64},
        "productivity-workflows", "user-01", 1)
    owner = root / "shared/engines/productivity-workflows/shared-day1"
    output = owner / "executions/day/01/main/clean" / task["assignment_id"]
    metadata, seed = assignment_metadata(task), assignment_seed(task, 42)
    identity = {"phase": "day", "round": 1, "arm": "clean", "candidate_id": "", "task_id": task["task_id"],
        "bank": "bank", "config": "protocol", "input": "b" * 64, "seed": seed, **metadata,
        "execution_attempt": 1, "experiment_protocol": "skill-centric-v1", "execution_run": str(owner)}
    runtime = {"task": task, "execution_identity": identity, "protocol_hash": "protocol", "seed": seed}
    original = {**metadata, "phase": "day", "round": 1, "arm": "clean", "candidate_id": "",
        "task_id": task["task_id"], "short_id": "01.05", "execution_id": canonical_hash(identity)[:24],
        "execution_hash": canonical_hash(identity), "run_id": "original-run", "seed": seed,
        "output_dir": str(output), "skill_bank_sha256": "bank", "status": "infrastructure_error", "score": None,
        "error_type": "frozen_web_environment_gap", "error": "original sealed web classification"}
    original["session"] = {**metadata, "messages": [{"role": "assistant", "content": "Original task evidence"}],
        "outcome": {"score": None, "timed_out": False}, "execution_status": "infrastructure_error",
        "contribution_eligible": False}
    revision._write(output / "result.json", original)
    revision._write(output / "runtime-config.json", runtime)
    revision._write(output / "execution.json", {"status": "agent_infrastructure_error", "raw": "unchanged"})
    queued_identity = {"task_id": task["task_id"], "short_id": "01.05", "source_sha256": "a" * 64,
        "input_sha256": "b" * 64, "bank_sha256": "bank", "protocol_hash": "protocol",
        "phase": "day", "round": 1, "arm": "clean", "candidate_id": "", **metadata,
        "execution_attempt": 1, "execution_run": str(owner), "seed": seed}
    queue_id = canonical_hash({"phase": "day", "round": 1, "arm": "clean", "candidate_id": "", "bank": "bank"})[:24]
    queue = owner / "operations/resilient-queues" / (queue_id + ".json")
    revision._write(queue, {"schema": resilient_runner.QUEUE_SCHEMA, "identities": {
        task["assignment_id"]: canonical_hash(queued_identity)}, "cases": {task["assignment_id"]: {
        "status": "failed", "attempts": 2, "identity_sha256": canonical_hash(queued_identity),
        "reason": "transient_retry_unsafe_after_agent_started", "result": {"status": "infrastructure_error",
            "score": None, "result_reference": revision._reference(output / "result.json")}},
        "untouched": {"status": "failed", "reason": "another unknown stays unknown"}}, "circuit": None})
    attempt = source.parent / "score-recovery" / task["assignment_id"]
    receipt = {"schema": "independent-grading-recovery-v1", "status": "completed",
        "frozen_web_recovery_policy": "sealed-web-gap-deterministic-v1", "max_new_requests": 0,
        "new_agent_executions": 0, "source_output": str(output), "source_run_id": "original-run",
        "task_id": task["task_id"], "result_path": "experiment-result.json"}
    revision._write(attempt / "grade-recovery.json", receipt)
    revision._write(attempt / "experiment-result.json", {"status": "completed", "task_id": task["task_id"], "score": .4})
    data["web_score_recovery"] = revision._reference(attempt / "grade-recovery.json")
    revision._write(manifest, data)
    verified = []
    monkeypatch.setattr(grade_recovery, "verify_recovery", lambda actual: receipt if actual == attempt
        else pytest.fail("wrong independent scoring receipt"))

    def verify(row, actual):
        assert actual == output and row["execution_hash"] == original["execution_hash"]
        assert row["session"]["messages"] == original["session"]["messages"]
        assert (attempt / "original-controller-result.json").read_bytes() == json.dumps(
            original, ensure_ascii=False, indent=2).encode() + b"\n"
        verified.append(copy.deepcopy(row))
        return {"verified": True}

    monkeypatch.setattr(resilient_runner, "verify_web_grade_recovery", verify)
    return SimpleNamespace(root=root, source=source, manifest=manifest, data=data, output=output, owner=owner,
        attempt=attempt, receipt=receipt, original=original, queue=queue, task=task, verified=verified)


def test_web_score_recovery_authorization_is_exactly_scoped_and_zero_call(web_score_commit):
    value = web_score_commit
    observed, _ = revision.validate(value.manifest)
    assert observed["web_score_recovery"] == value.data["web_score_recovery"]


def test_web_score_commit_keeps_raw_evidence_and_queue_identity_and_is_idempotent(web_score_commit):
    value = web_score_commit
    before = {path: path.read_bytes() for path in (value.output / "result.json", value.output / "execution.json",
                                                  value.output / "runtime-config.json", value.queue)}
    original_queue = json.loads(before[value.queue])
    first = revision.commit_web_score_recovery(value.data)
    projected = json.loads((value.output / "result.json").read_text())
    current_queue = json.loads(value.queue.read_text())
    entry = current_queue["cases"][value.task["assignment_id"]]
    assert first["status"] == "committed" and first["new_agent_executions"] == first["new_model_requests"] == 0
    assert projected["status"] == "completed" and projected["score"] == .4
    assert entry["status"] == "completed" and entry["attempts"] == 2
    assert current_queue["identities"] == original_queue["identities"]
    assert current_queue["cases"]["untouched"] == original_queue["cases"]["untouched"]
    assert entry["result"]["result_reference"] == revision._reference(value.output / "result.json")
    assert (value.attempt / "original-controller-result.json").read_bytes() == before[value.output / "result.json"]
    assert (value.attempt / "original-case-queue.json").read_bytes() == before[value.queue]
    assert all(path.read_bytes() == before[path] for path in (value.output / "execution.json", value.output / "runtime-config.json"))
    committed = value.queue.read_bytes(), (value.output / "result.json").read_bytes()
    second = revision.commit_web_score_recovery(value.data)
    assert second["status"] == "already_committed"
    assert committed == (value.queue.read_bytes(), (value.output / "result.json").read_bytes())
    assert len(value.verified) == 2


@pytest.mark.parametrize("change", ["receipt_path", "source", "requests", "valid_score", "other_error",
    "queue_ref", "queue_identity", "running", "sealed_day"])
def test_web_score_commit_rejects_wrong_scope_measured_results_or_unrelated_queue(web_score_commit, change):
    value = web_score_commit
    if change in {"receipt_path", "source", "requests"}:
        path = value.attempt / "grade-recovery.json"
        if change == "receipt_path":
            path = value.source.parent / "wrong-receipt.json"
        elif change == "source":
            value.receipt["source_output"] = str(value.root)
        else:
            value.receipt["max_new_requests"] = 1
        revision._write(path, value.receipt)
        value.data["web_score_recovery"] = revision._reference(path)
    elif change in {"valid_score", "other_error"}:
        row = copy.deepcopy(value.original)
        row.update(status="completed", score=.7) if change == "valid_score" else row.update(error_type="main_model_api_failure")
        revision._write(value.output / "result.json", row)
    elif change == "sealed_day":
        revision._write(value.owner / "rounds/01/day-receipt.json", {})
    else:
        queue = json.loads(value.queue.read_text())
        entry = queue["cases"][value.task["assignment_id"]]
        if change == "queue_ref":
            entry["result"]["result_reference"]["sha256"] = "changed"
        elif change == "queue_identity":
            queue["identities"][value.task["assignment_id"]] = "changed"
        else:
            queue["cases"]["untouched"]["status"] = "running"
        revision._write(value.queue, queue)
    before = (value.output / "result.json").read_bytes(), value.queue.read_bytes()
    with pytest.raises(ValueError):
        revision.commit_web_score_recovery(value.data)
    assert before == ((value.output / "result.json").read_bytes(), value.queue.read_bytes())


def test_web_score_commit_can_finish_an_interrupted_index_only_update_without_rescoring(web_score_commit, monkeypatch):
    value = web_score_commit
    write = revision._write
    interrupted = []

    def fail_queue(path, row):
        if path == value.queue and not interrupted:
            interrupted.append(True)
            raise OSError("simulated queue replace failure")
        write(path, row)

    monkeypatch.setattr(revision, "_write", fail_queue)
    with pytest.raises(OSError, match="simulated queue"):
        revision.commit_web_score_recovery(value.data)
    assert json.loads((value.output / "result.json").read_text())["status"] == "completed"
    assert revision.commit_web_score_recovery(value.data)["status"] == "committed"


def test_case_drain_commits_web_score_before_model_restart(case_drain_switch, monkeypatch):
    value = case_drain_switch
    proof = {"status": "committed", "new_agent_executions": 0, "new_model_requests": 0}
    monkeypatch.setattr(revision, "commit_web_score_recovery", lambda data: value.calls.append(("score", data)) or proof)
    revision.continue_after_case_drain(value.manifest, 12345, "100")
    assert [name for name, _ in value.calls] == ["reconcile", "reconcile", "score", "configure", "restart"]
    assert json.loads((value.source.parent / "activation.json").read_text())["web_score_recovery"] == proof
