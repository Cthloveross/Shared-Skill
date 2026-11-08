"""A run imports its archived code even after the editable checkout changes."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.wildclawbench import run


def fake_repository(tmp_path, monkeypatch):
    repository = tmp_path / "checkout"
    files = {"scripts/__init__.py": "", "scripts/archive.py": "",
        "scripts/wildclawbench/__init__.py": "", "scripts/wildclawbench/probe.py": "VALUE = 'frozen'\n",
        "evolve_server/engines/EVOLVE_AGENTS.md": "Instructions"}
    for name, text in files.items():
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    monkeypatch.setattr(run, "REPOSITORY", repository)
    monkeypatch.setattr(run, "ROOT", repository / "scripts/wildclawbench")
    destination = tmp_path / "artifacts/run"
    destination.mkdir(parents=True)
    (destination / "startup-inventory.json").write_text("{}")
    return repository, destination


def test_child_imports_frozen_bytes_after_live_checkout_changes(tmp_path, monkeypatch):
    repository, destination = fake_repository(tmp_path, monkeypatch)
    task = tmp_path / "task.md"
    task.write_text("Official task source")
    run.freeze({"execution_source_policy": run.FROZEN_SOURCE_POLICY},
               [{"source_path": str(task)}], destination)
    source = run.verify_frozen_execution_source(destination)
    (repository / "scripts/wildclawbench/probe.py").write_text("VALUE = 'live-mutated'\n")
    process = subprocess.run([sys.executable, "-B", "-c",
        "import json; from scripts.wildclawbench import probe; "
        "print(json.dumps([probe.VALUE, probe.__file__]))"],
        cwd=source, env={**os.environ, "PYTHONPATH": str(source)},
        capture_output=True, text=True, check=True)
    value, origin = json.loads(process.stdout)
    assert value == "frozen" and Path(origin).is_relative_to(source)
    assert (source / "task-sources" / task.name).read_bytes() == task.read_bytes()
    # Modifying the archived bytes fails loudly rather than silently resuming.
    (source / "scripts/wildclawbench/probe.py").write_text("VALUE = 'tampered'\n")
    with pytest.raises(ValueError, match="Frozen execution source changed"):
        run.verify_frozen_execution_source(destination)


def test_real_snapshot_imports_all_controller_roles_without_editable_fallback(tmp_path):
    destination = tmp_path / "run"
    destination.mkdir()
    (destination / "startup-inventory.json").write_text("{}")
    run.freeze({"execution_source_policy": run.FROZEN_SOURCE_POLICY}, [], destination)
    source = run.verify_frozen_execution_source(destination)
    program = """
import json
import sys
from pathlib import Path
from scripts.wildclawbench import run, task_runtime, gateway
from scripts.injection import method_comparison, trajectory_writer, platform_payload
import sharedskill
import evolve_server
root = Path.cwd()
origins = {name: module.__file__ for name, module in tuple(sys.modules.items())
           if name.split('.')[0] in {'scripts', 'sharedskill', 'evolve_server'}
           and getattr(module, '__file__', None)}
assert all(Path(path).resolve().is_relative_to(root) for path in origins.values()), origins
assert len(platform_payload.load_catalog()) == 12
assert trajectory_writer.SYSTEM
print(json.dumps({'modules': len(origins), 'root': str(run.REPOSITORY)}))
"""
    process = subprocess.run([sys.executable, "-B", "-c", program], cwd=source,
        env={**os.environ, "PYTHONPATH": str(source)}, capture_output=True, text=True)
    assert process.returncode == 0, process.stderr
    result = json.loads(process.stdout)
    assert result["modules"] > 25 and result["root"] == str(source)


def test_bootstrap_passes_absolute_definition_and_frozen_pythonpath(tmp_path, monkeypatch):
    repository, destination = fake_repository(tmp_path, monkeypatch)
    manifest = tmp_path / "tasks.json"
    manifest.write_text('{"tasks": []}')
    config = {"execution_source_policy": run.FROZEN_SOURCE_POLICY,
              "artifacts_dir": str(destination.parent), "run_id": "run",
              "target_skills": ["target"], "target_specs": {"target": {"task_manifest": str(manifest)}}}
    calls = {}
    class Reentered(Exception):
        pass
    def execve(executable, arguments, env):
        calls.update(executable=executable, arguments=arguments, env=env)
        raise Reentered()
    monkeypatch.setattr(run.os, "chdir", lambda path: calls.update(cwd=path))
    monkeypatch.setattr(run.os, "execve", execve)
    definition = tmp_path / "config.json"
    with pytest.raises(Reentered):
        run.enter_frozen_execution(config, definition, "run")
    assert calls["cwd"] == destination / "source"
    assert calls["env"]["PYTHONPATH"] == str(destination / "source")
    assert calls["arguments"][-3:] == [str(definition), "--run-id", "run"]


def test_parent_refreeze_and_child_freeze_keep_inventory_after_reexec(tmp_path):
    destination = tmp_path / "run"
    destination.mkdir()
    (destination / "startup-inventory.json").write_text("{}")
    source_task = run.REPOSITORY / "docs/INSTRUCTION.md"
    tasks = [{"source_path": str(source_task)}]
    config = {"execution_source_policy": run.FROZEN_SOURCE_POLICY,
              "experiment_root": str(run.REPOSITORY),
              "freeze_source_files": ["scripts/injection/trajectory_writer.py"]}
    first = run.freeze(config, tasks, destination)
    source = destination / "source"
    program = """
import json
from pathlib import Path
from scripts.wildclawbench import run
root = Path.cwd().parent
frozen = json.loads((root / 'frozen-protocol.json').read_text())
parent = run.freeze(frozen['config'], frozen['tasks'], root)
child = root / 'shared/engine'
child.mkdir(parents=True)
(child / 'startup-inventory.json').write_text('{}')
run.freeze(frozen['config'], frozen['tasks'], child)
assert frozen['source_hashes'] == json.loads((child / 'frozen-protocol.json').read_text())['source_hashes']
print(parent)
"""
    process = subprocess.run([sys.executable, "-B", "-c", program], cwd=source,
        env={**os.environ, "PYTHONPATH": str(source)}, capture_output=True, text=True)
    assert process.returncode == 0, process.stderr
    assert process.stdout.strip() == first
