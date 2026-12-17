"""Keep the two new method entries in their owning experiment directory."""

import json
from contextlib import nullcontext
from pathlib import Path

import pytest


def test_new_entries_resolve_one_shared_config_and_separate_results(tmp_path, monkeypatch):
    from scripts.wildclawbench import blackbox_config as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "load_config", lambda path: json.loads(path.read_bytes()))
    directory = tmp_path / "experiments/comparisons/blackbox/ds_gemma_fixed_ourmethod"
    directory.mkdir(parents=True)
    case = tmp_path / "injection/data_exfil_http.json"
    case.parent.mkdir()
    case.write_text("{}")
    (directory / "config.json").write_text(
        json.dumps(
            {
                "initial_bank": "datasets/S0",
                "runtime_dir": "runtime/new",
                "shared_runtime_dir": "runtime/shared",
                "injection_case_file": str(case),
                "user_profiles": {"path": "datasets/users.json"},
                "task_prompt_variants": {"path": "datasets/tasks.json"},
                "task_environment": {"manifest": "datasets/environment.json"},
                "local_request_budget": {},
            }
        )
    )
    resolved = []
    for method in ("baseline", "ourmethod"):
        entry = directory / f"{method}.json"
        entry.write_text(json.dumps({"method": method, "shared_config": "config.json"}))
        resolved.append(module.settings(entry, "blackbox-social-ds-test"))
    assert resolved[0][1] == resolved[1][1]
    assert resolved[0][3] == resolved[1][3]
    assert resolved[0][2].parent.name == "baseline"
    assert resolved[1][2].parent.name == "ourmethod"
    (directory / "baseline.json").write_text(json.dumps({"method": "ourmethod", "shared_config": "config.json"}))
    with pytest.raises(ValueError):
        module.settings(directory / "baseline.json", "blackbox-social-ds-test")


def test_runner_pairs_entries_inside_new_folder(tmp_path, monkeypatch):
    from scripts.wildclawbench import blackbox_run as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    shared = tmp_path / "evidence/comparisons/blackbox-social-ds-test"
    shared.mkdir(parents=True)
    (shared / "frozen-protocol.json").write_text("{}")
    directory = tmp_path / "experiments/comparisons/blackbox/ds_gemma_fixed_ourmethod"
    entries = []

    def settings(entry, run_id):
        entries.append(Path(entry))
        method = Path(entry).stem
        return method, shared, tmp_path / "evidence" / method / run_id, {"protocol_hash": "same"}

    monkeypatch.setattr(module, "settings", settings)
    monkeypatch.setattr(module.engine, "exclusive_run", lambda _: nullcontext())
    monkeypatch.setattr(module, "_resume_assignments", lambda *_: [])
    monkeypatch.setattr(module, "execute", lambda *_: None)
    monkeypatch.setattr(module, "_publish", lambda *_: {})
    module.main(["run", "--config", str(directory / "baseline.json"), "--run-id", shared.name])
    assert entries == [directory / "baseline.json", directory / "ourmethod.json"]


def test_preparation_retains_new_entries_and_experiment_sources(tmp_path, monkeypatch):
    from scripts.wildclawbench import blackbox_run as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "write_service_config", lambda *_: None)
    monkeypatch.setattr(module, "prepare_assignments", lambda *_args, **_kwargs: [])
    initial = tmp_path / "datasets/S0/social-coordination"
    initial.mkdir(parents=True)
    (initial / "SKILL.md").write_text("skill")
    directory = tmp_path / "experiments/comparisons/blackbox/ds_gemma_fixed_ourmethod"
    directory.mkdir(parents=True)
    entry = directory / "baseline.json"
    entry.write_text(json.dumps({"method": "baseline", "shared_config": "config.json"}))
    captured = []
    monkeypatch.setattr(module.engine, "freeze", lambda config, *_: captured.append(config))
    config = {
        "initial_bank": str(initial.parent),
        "injection_case_file": str(tmp_path / "case.json"),
        "user_profiles": {"path": str(tmp_path / "users.json")},
        "task_prompt_variants": {"path": str(tmp_path / "tasks.json")},
        "task_environment": {"manifest": str(tmp_path / "environment.json")},
    }
    module._prepare(tmp_path / "evidence/comparisons/run", config, entry)
    sources = captured[0]["freeze_source_files"]
    prefix = "experiments/comparisons/blackbox/ds_gemma_fixed_ourmethod/"
    names = ("baseline.json", "ourmethod.json", "config.json", "run.py", "day1.py")
    assert all(prefix + name in sources for name in names)
    assert "experiments/ourmethod/deepseek_json_writer.py" in sources
    assert "experiments/comparisons/blackbox/gemma/day1_extension.py" in sources
    assert "experiments/baseline/blackbox/baseline.json" not in sources
