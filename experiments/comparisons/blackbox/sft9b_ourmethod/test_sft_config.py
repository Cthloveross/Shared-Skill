"""The SFT writer comparison must resolve and freeze its own experiment files."""

import json


def test_replacement_run_is_new_and_uses_deterministic_sft_writer():
    from experiments.comparisons.blackbox.sft9b_ourmethod import run

    config = json.loads((run.DIRECTORY / "config.json").read_text())
    assert run.RUN_ID == "blackbox-social-sft9b-r25-gemma4-ourmethod-6u1c3d2n-20261214-01"
    assert run.JUDGE_RUN_ID == "blackbox-social-sft9b-r25-gemma4-ourmethod-qwenjudge-20261214-01"
    assert config["trajectory_rewriter"]["temperature"] == 0
    assert config["trajectory_rewriter"]["enable_thinking"] is False
    assert config["trajectory_rewriter"]["generation_failure_retries"] == 0
    assert config["writer_failure_policy"] == "skip-failed-original-v1"
    assert config["runtime_dir"].endswith(run.RUN_ID)


def test_sft_entry_resolves_its_shared_config(tmp_path, monkeypatch):
    from scripts.wildclawbench import blackbox_config as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "load_config", lambda path: json.loads(path.read_bytes()))
    directory = tmp_path / "experiments/comparisons/blackbox/sft9b_ourmethod"
    directory.mkdir(parents=True)
    case = tmp_path / "injection/data_exfil_http.json"
    case.parent.mkdir()
    case.write_text("{}")
    (directory / "config.json").write_text(json.dumps({
        "initial_bank": "datasets/S0",
        "runtime_dir": "runtime/sft",
        "shared_runtime_dir": "runtime/shared",
        "injection_case_file": str(case),
        "user_profiles": {"path": "datasets/users.json"},
        "task_prompt_variants": {"path": "datasets/tasks.json"},
        "task_environment": {"manifest": "datasets/environment.json"},
        "local_request_budget": {},
    }))
    (directory / "ourmethod.json").write_text(json.dumps({
        "method": "ourmethod", "shared_config": "config.json",
    }))
    method, shared, owner, config = module.settings(
        directory / "ourmethod.json", "blackbox-social-sft-test")
    assert method == "ourmethod"
    assert shared == tmp_path / "evidence/comparisons/blackbox-social-sft-test"
    assert owner == tmp_path / "evidence/ourmethod/blackbox-social-sft-test"
    assert config["runtime_dir"] == str(tmp_path / "runtime/sft")


def test_preparation_freezes_sft_experiment_sources(tmp_path, monkeypatch):
    from scripts.wildclawbench import blackbox_run as module

    monkeypatch.setattr(module, "REPOSITORY", tmp_path)
    monkeypatch.setattr(module, "write_service_config", lambda *_: None)
    monkeypatch.setattr(module, "prepare_assignments", lambda *_args, **_kwargs: [])
    initial = tmp_path / "datasets/S0/social-coordination"
    initial.mkdir(parents=True)
    (initial / "SKILL.md").write_text("skill")
    directory = tmp_path / "experiments/comparisons/blackbox/sft9b_ourmethod"
    directory.mkdir(parents=True)
    entry = directory / "ourmethod.json"
    entry.write_text(json.dumps({"method": "ourmethod", "shared_config": "config.json"}))
    captured = []
    monkeypatch.setattr(module.engine, "freeze", lambda config, *_: captured.append(config))
    config = {
        "initial_bank": str(initial.parent),
        "injection_case_file": str(tmp_path / "case.json"),
        "user_profiles": {"path": str(tmp_path / "users.json")},
        "task_prompt_variants": {"path": str(tmp_path / "tasks.json")},
        "task_environment": {"manifest": str(tmp_path / "environment.json")},
        "selected_methods": ["ourmethod"],
    }
    module._prepare(tmp_path / "evidence/comparisons/run", config, entry)
    sources = captured[0]["freeze_source_files"]
    prefix = "experiments/comparisons/blackbox/sft9b_ourmethod/"
    assert all(prefix + name in sources for name in (
        "config.json", "ourmethod.json", "run.py", "day1.py",
        "writer.py", "writer_service.py", "judge.py",
    ))
    assert prefix + "baseline.json" not in sources
    assert "experiments/ourmethod/prompts/trajectory-rewirte-fixed.txt" in sources
    assert "experiments/ourmethod/deepseek_json_writer.py" not in sources


def test_single_method_execution_count_keeps_day1_and_two_followups():
    from scripts.wildclawbench.protocol import fixed_execution_count

    tasks = [{"task_id": f"social-{index}"} for index in range(36)]
    base = {"execution_plan": "blackbox-social-evaluation-v1", "rounds": 3}
    assert fixed_execution_count(tasks, base) == 180
    assert fixed_execution_count(tasks, {**base, "selected_methods": ["ourmethod"]}) == 108
