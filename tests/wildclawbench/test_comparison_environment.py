"""Only proven preinstalled steps can be omitted from comparison warmups."""

import hashlib
import json
from pathlib import Path

import pytest

from scripts.wildclawbench import environment


@pytest.fixture
def locked_pool(tmp_path):
    for name in ("requirements.lock", "Dockerfile"):
        (tmp_path / name).write_text("frozen " + name)
    manifest = {"policy": environment.LOCKED_POOL_TASK_ENVIRONMENT,
        "image_id": "sha256:" + "a" * 64,
        "preinstalled_warmup_steps": sorted(environment.POOL_WARMUP_STEPS),
        "python_packages": {"fastapi": "0.162.0", "uvicorn": "0.54.0", "ortools": "9.9.3963", "PyYAML": "6.0.2"},
        "apt_dependencies": ["poppler-utils=22.02.0-2ubuntu0.15"],
        "agent_browser_version": "agent-browser 0.21.4", "ortools_solver": "passed",
        "pip_check": "No broken requirements found."}
    for name in ("requirements.lock", "Dockerfile"):
        manifest[name + "_sha256"] = hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest))
    return {"comparison_protocol": "trajectory-rewrite-comparison-v1",
            "task_environment": {"policy": environment.LOCKED_POOL_TASK_ENVIRONMENT,
                                 "manifest": str(path)}}


def test_exact_preinstalled_steps_are_removed_and_task_work_remains(locked_pool):
    steps = sorted(environment.POOL_WARMUP_STEPS)
    warmup = "\n".join([*steps, "export FIXTURES=/tmp/input", "python3 server.py &", "sleep 3"])
    actual, removed = environment.task_warmup(warmup, locked_pool)
    assert removed == steps
    assert actual == "export FIXTURES=/tmp/input\npython3 server.py &\nsleep 3"


@pytest.mark.parametrize("line", ["npm install -g another-browser", "apt install curl -y",
    "pip install unknown", "apt update && rm -rf /tmp/input", "npm install -g agent-browser@latest"])
def test_unregistered_or_combined_installs_are_rejected(locked_pool, line):
    with pytest.raises(ValueError, match="Unpinned install"):
        environment.task_warmup(line, locked_pool)


@pytest.mark.parametrize("field,value", [("pip_check", "broken"), ("ortools_solver", "not_run"),
    ("agent_browser_version", "agent-browser unknown"), ("python_packages", {})])
def test_unproven_dependencies_cannot_authorize_skipping(locked_pool, field, value):
    path = Path(locked_pool["task_environment"]["manifest"])
    manifest = json.loads(path.read_text())
    manifest[field] = value
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="verified preinstalled"):
        environment.task_warmup("apt update", locked_pool)


def test_pool_policy_needs_comparison_and_unchanged_manifest(locked_pool):
    with pytest.raises(ValueError, match="explicit comparison"):
        environment.task_warmup("apt update", {"task_environment": locked_pool["task_environment"]})
    locked_pool["task_environment"]["sha256"] = "b" * 64
    with pytest.raises(ValueError, match="manifest changed"):
        environment.task_warmup("apt update", locked_pool)
