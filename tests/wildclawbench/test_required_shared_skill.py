from __future__ import annotations

import json

import pytest

from scripts.wildclawbench import task_runtime
from scripts.wildclawbench.protocol import execution_environment_contract, load_config
from scripts.wildclawbench.skill_assignments import make_assignment


def _spec(tmp_path):
    source = tmp_path / "task.md"
    source.write_text("task source")
    return {
        "task_id": "fixture_task",
        "file_path": str(source),
        "prompt": "Produce the requested local artifact.",
        "automated_checks": "def grade(**kwargs): return {'overall_score': 1.0}",
        "warmup": "",
        "env": "",
        "timeout_seconds": 60,
    }


def test_required_shared_skill_is_an_explicit_hashed_execution_instruction(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    patched = task_runtime._variants(
        _spec(tmp_path),
        {"model_id": "local", "required_shared_skill": "artifact-finalization"},
        output,
        "http://127.0.0.1:18182/v1",
    )
    manifest = json.loads((output / "task-variant.json").read_text())
    instruction = "read /root/skills/artifact-finalization/SKILL.md"
    assert instruction in patched["execution_preamble"]
    assert instruction in patched["prompt"]
    assert instruction not in patched["task_prompt"]
    assert manifest["required_shared_skill"] == "artifact-finalization"


@pytest.mark.parametrize("name", ["../escape", "/absolute", "two names", ""])
def test_required_shared_skill_rejects_unsafe_names(tmp_path, name):
    output = tmp_path / "output"
    output.mkdir()
    with pytest.raises(ValueError, match="safe skill name"):
        task_runtime._variants(
            _spec(tmp_path),
            {"model_id": "local", "required_shared_skill": name},
            output,
            "http://127.0.0.1:18182/v1",
        )


def test_environment_contract_is_in_execution_prompt_and_rescore_preserves_original(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    spec = _spec(tmp_path)
    task = make_assignment({"task_id": spec["task_id"], "short_id": "03.01"}, "target", "user-01", 1)
    contract = "Save the requested report under /tmp_workspace/results/. Use the documented live service API."
    config = {"model_id": "local", "experiment_protocol": "skill-centric-v1", "task": task,
              "execution_id": "sealed-execution", "execution_environment_contract": contract}
    patched = task_runtime._variants(spec, config, output, "http://127.0.0.1:18182/v1")
    assert contract in patched["execution_preamble"]
    assert contract in (output / "execution-prompt.txt").read_text()
    assert contract not in patched["task_prompt"]
    manifest_path = output / "task-variant.json"
    original_manifest = manifest_path.read_bytes()
    assert json.loads(original_manifest)["execution_environment_contract"] == contract
    rescored = task_runtime._variants(spec, {**config, "execution_environment_contract": "Changed current settings."},
                                     output, "http://127.0.0.1:18182/v1", True)
    assert rescored["prompt"] == patched["prompt"]
    assert rescored["execution_preamble"] == patched["execution_preamble"]
    assert manifest_path.read_bytes() == original_manifest


def test_absent_environment_contract_keeps_legacy_prompt(tmp_path):
    output = tmp_path / "output"
    output.mkdir()
    spec = _spec(tmp_path)
    patched = task_runtime._variants(spec, {"model_id": "local"}, output, "http://127.0.0.1:18182/v1")
    assert patched["prompt"] == task_runtime._execution_preamble(60) + spec["prompt"]
    assert "execution_environment_contract" not in json.loads((output / "task-variant.json").read_text())
    assert execution_environment_contract({}) is None


@pytest.mark.parametrize("value", [None, False, 123, [], {}, "", " \n\t", "x" * 8001])
def test_environment_contract_rejects_invalid_values(value):
    with pytest.raises(ValueError, match="execution_environment_contract"):
        execution_environment_contract({"experiment_protocol": "skill-centric-v1", "execution_environment_contract": value})


def test_environment_contract_cannot_change_legacy_protocols():
    with pytest.raises(ValueError, match="skill-centric-v1"):
        execution_environment_contract({"execution_environment_contract": "Follow environment requirements."})


def test_configuration_loader_validates_environment_contract_before_preparation(tmp_path):
    config = {"model_id": "local", "model_base_url": "http://127.0.0.1/v1", "local_api_base_url": "http://127.0.0.1/v1",
              "audio_base_url": "http://127.0.0.1/v1", "image_base_url": "http://127.0.0.1/v1",
              "max_tokens": 100, "temperature": 1, "evolution_timeout_seconds": 10, "paid_api_budget_usd": 0,
              "users": 1, "experiment_protocol": "skill-centric-v1", "execution_environment_contract": None}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="execution_environment_contract"):
        load_config(path)
