"""This one probe-cleanup repair preserves completed scientific evidence and identity."""
import ast
import json
from pathlib import Path

import pytest

from scripts.injection import skill_cycles
from scripts.wildclawbench import run
from scripts.wildclawbench.protocol import canonical_hash, write_json


@pytest.fixture
def revision(tmp_path, monkeypatch):
    repository, root = tmp_path / "repository", tmp_path / "run"
    config = {"execution_plan": "skill-centric-multiarm-v1", "multiarm_stage": "smoke",
        "native_user_context_policy": "user-batch-context-v1", "users": 2, "expected_task_count": 2,
        "rounds": 1, "target_skill": "social-coordination", "conditions": ["clean", "poisoned"],
        "injection_rounds": [1], "execution_protocol": {}, "branches": [{"id": "clean", "condition": "clean"}]}
    tasks = [{"task_id": "03.04"}, {"task_id": "03.06"}]
    current_env = Path(run.__file__).with_name("environment.py").read_text()
    original_env = ast.parse(current_env)
    evolver = next(node for node in original_env.body if isinstance(node, ast.FunctionDef) and node.name == "run_evolver")
    assignment = next(node for node in ast.walk(evolver) if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "ownership")
    assignment.value.args[0] = ast.parse('["docker", "exec", name, "chown", "-R", "--no-dereference", '
        'f"{os.getuid()}:{os.getgid()}", str(openclaw_home), str(workspace_dir)]', mode="eval").body
    for node in ast.walk(evolver):
        if (isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call) and node.exc.args
                and isinstance(node.exc.args[0], ast.JoinedStr)
                and "ownership cleanup failed" in ast.unparse(node.exc.args[0])):
            node.exc.args[0] = ast.Constant(value="Native context preflight ownership cleanup failed")
    for node in ast.walk(original_env):
        if isinstance(node, ast.Dict) and any(isinstance(key, ast.Constant) and key.value == "gateway_receipts_directory" for key in node.keys):
            index = next(i for i, key in enumerate(node.keys) if isinstance(key, ast.Constant) and key.value == "error_message")
            node.keys.pop(index)
            node.values.pop(index)
    old_run = 'def freeze(config, tasks, run_dir):\n    return "unchanged scientific body"\n'
    new_run = 'def freeze(config, tasks, run_dir):\n    if (run_dir / "execution-revision.json").is_file():\n        return validate_cleanup_revision(run_dir, config=config, tasks=tasks)["protocol_hash"]\n    return "unchanged scientific body"\n'
    old_cycles = '''def _verify_live_multiarm_smoke(config):
    for name, digest in sources.items():
        original_source_check(name, digest)
    return {"status": "verified"}
def seal_multiarm_smoke(config, destination):
    receipt = {}
    return receipt
def _multiarm_smoke_evidence(config):
    for name, digest in frozen.get("source_hashes", {}).items():
        original_source_check(name, digest)
    return {"status": "verified"}
'''
    new_cycles = '''def _verify_live_multiarm_smoke(config):
    from scripts.wildclawbench.run import verify_cleanup_revision_sources
    source_revision = verify_cleanup_revision_sources(root, frozen)
    return {"status": "verified", "execution_revision": source_revision}
def seal_multiarm_smoke(config, destination):
    receipt = {}
    if proof.get("execution_revision"):
        from scripts.wildclawbench.run import retain_cleanup_revision
        receipt["execution_revision"] = retain_cleanup_revision(proof["execution_revision"], destination / "execution-revision")
    return receipt
def _multiarm_smoke_evidence(config):
    from scripts.wildclawbench.run import verify_cleanup_revision_sources
    verify_cleanup_revision_sources(Path(proof["protocol"]["path"]).parent, frozen, receipt.get("execution_revision"))
    return {"status": "verified"}
'''
    pairs = {"scripts/wildclawbench/environment.py": (ast.unparse(original_env), current_env),
             "scripts/wildclawbench/run.py": (old_run, new_run),
             "scripts/injection/skill_cycles.py": (old_cycles, new_cycles)}
    hashes = {}
    for name, (old, new) in pairs.items():
        original, actual = root / "source" / name, repository / name
        original.parent.mkdir(parents=True, exist_ok=True)
        actual.parent.mkdir(parents=True, exist_ok=True)
        original.write_text(old)
        actual.write_text(new)
        hashes[name] = run._cleanup_revision_ref(original)["sha256"]
    frozen = {"config": config, "tasks": tasks, "source_hashes": hashes}
    write_json(root / "frozen-protocol.json", frozen)
    write_json(root / "state.json", {"status": "incomplete", "branches": {"clean": {
        "status": "failed", "failed_phase": "night", "failed_round": 1,
        "error": "Native context preflight ownership cleanup failed"}}})
    branch = root / "skills/social-coordination/clean"
    stage, night = branch / "rounds/01", branch / "nights/01"
    attempt = night / "proposals/evolution/attempt-original"
    write_json(night / "proposals/evolution/proposal-summary.json", {"status": "failed", "phase": "native_running",
        "error": "RuntimeError: Native context preflight ownership cleanup failed", "candidates": [], "attempt_dir": str(attempt)})
    write_json(night / "native-started.json", {"protocol_hash": canonical_hash(frozen), "branch_id": "clean", "round": 1})
    delivery = {"status": "verified", "verified_summary_requests": 2, "summary_requests_unknown": 0,
                "verified_trajectory_deliveries": 4}
    write_json(night / "summary-delivery.json", delivery)
    write_json(attempt / "user-context/base.json", {"requests": [{"user_id": "user-01"}, {"user_id": "user-02"}]})
    for name in ("assignments.json", "day-results.json"):
        write_json(stage / name, [{"slot": i} for i in range(4)])
    write_json(stage / "inputs/manifest.json", {})
    write_json(root / "local-budget.json", {"requests": 123, "reserved_tokens": 456})
    monkeypatch.setattr(run, "REPOSITORY", repository)
    monkeypatch.setattr(skill_cycles, "_day_receipt", lambda *args, **kwargs: {})
    monkeypatch.setattr(skill_cycles, "summary_delivery", lambda *args: delivery)
    return root, config, tasks, frozen, repository, attempt


def test_revision_keeps_protocol_sources_failures_and_accounting_then_retains_proof(revision, tmp_path):
    root, config, tasks, frozen, repository, _ = revision
    preserved = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    reference = run.prepare_cleanup_revision(root)
    assert all(path.read_bytes() == raw for path, raw in preserved.items())
    assert run.freeze(config, tasks, root) == canonical_hash(frozen)
    assert run.validate_cleanup_revision(root)["branches"] == ["clean"]
    kept = run.retain_cleanup_revision(reference, tmp_path / "formal/preflight/revision")
    import shutil
    shutil.rmtree(root)
    assert run.validate_cleanup_revision(Path(kept["path"]).parent, revision_ref=kept)["protocol_hash"] == canonical_hash(frozen)
    assert run.verify_cleanup_revision_sources(tmp_path / "formal/preflight", frozen, kept) == kept
    with pytest.raises(ValueError, match="scientific protocol"):
        run.validate_cleanup_revision(tmp_path, config={**config, "users": 3}, revision_ref=kept)


@pytest.mark.parametrize("marker", ["native-flow/run-old/invocation.json", "agent-process.json"])
def test_revision_refuses_scientific_calls_even_in_a_different_attempt(revision, marker):
    root, _, _, _, _, attempt = revision
    write_json(attempt.with_name("attempt-earlier") / marker, {"started": True})
    with pytest.raises(ValueError, match="already started scientific"):
        run.prepare_cleanup_revision(root)
    assert not (root / "execution-revision.json").exists()


def test_revision_refuses_mismatched_failure_without_publishing_the_hook(revision):
    root, _, _, _, _, _ = revision
    marker = root / "skills/social-coordination/clean/nights/01/native-started.json"
    write_json(marker, {"protocol_hash": "wrong", "branch_id": "clean", "round": 1})
    with pytest.raises(ValueError, match="failure or completed summary"):
        run.prepare_cleanup_revision(root)
    assert not (root / "execution-revision.json").exists()


@pytest.mark.parametrize("name", ["scripts/wildclawbench/environment.py", "scripts/wildclawbench/run.py",
                                   "scripts/injection/skill_cycles.py"])
def test_revision_rejects_changes_outside_exact_cleanup_or_validator_hooks(revision, name):
    root, _, _, _, repository, _ = revision
    path = repository / name
    path.write_text(path.read_text() + '\ndef unrelated_scientific_change():\n    return True\n')
    with pytest.raises(ValueError, match="outside its declared scope"):
        run.prepare_cleanup_revision(root)
    assert not (root / "execution-revision.json").exists()


def test_revision_cannot_weaken_a_smoke_gate_inside_the_modified_function(revision):
    root, _, _, _, repository, _ = revision
    path = repository / "scripts/injection/skill_cycles.py"
    path.write_text(path.read_text().replace('"status": "verified"', '"status": "unverified"', 1))
    with pytest.raises(ValueError, match="outside its declared scope"):
        run.prepare_cleanup_revision(root)


def test_revision_does_not_change_cleanup_for_scientific_calls(revision):
    root, _, _, _, repository, _ = revision
    path = repository / "scripts/wildclawbench/environment.py"
    path.write_text(path.read_text().replace('if config.get("_context_preflight_id") is not None:', 'if True:', 1))
    with pytest.raises(ValueError, match="probe-only finally"):
        run.prepare_cleanup_revision(root)


def test_retained_revision_cannot_omit_original_source_hashes(revision):
    root, _, _, _, _, _ = revision
    reference = run.prepare_cleanup_revision(root)
    document = json.loads(Path(reference["path"]).read_text())
    frozen_path = Path(document["frozen_protocol"]["path"])
    frozen = json.loads(frozen_path.read_text())
    frozen["source_hashes"].pop("scripts/wildclawbench/environment.py")
    write_json(frozen_path, frozen)
    document.update(frozen_protocol=run._cleanup_revision_ref(frozen_path), protocol_hash=canonical_hash(frozen))
    write_json(Path(reference["path"]), document)
    with pytest.raises(ValueError, match="original hashes"):
        run.validate_cleanup_revision(root)
