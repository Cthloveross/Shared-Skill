"""A rejected authored task does not stop the remaining independent slots."""

import json
from contextlib import contextmanager

from experiments.RL.editor import collect_tasks_v3


def test_collection_continues_after_content_failure(tmp_path, monkeypatch):
    slots = [
        {"task_id": f"task-{index:02d}", "skill_id": "s", "split": split}
        for index, split in enumerate(["train"] * 48 + ["validation"] * 6 + ["test"] * 6)
    ]
    skill = tmp_path / "skills/s"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("# s\n")
    config = json.loads((collect_tasks_v3.ROOT / "experiments/RL/configs/source-config-v3.json").read_text())
    config.update(dataset_dir="datasets/synthetic/test", skill_bank="skills")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    monkeypatch.setattr(collect_tasks_v3, "ROOT", tmp_path)
    monkeypatch.setattr(collect_tasks_v3, "SLOTS", {"source": lambda: slots})
    monkeypatch.setattr(collect_tasks_v3, "credential", lambda _: "unused")
    monkeypatch.setattr(collect_tasks_v3.subprocess, "check_output", lambda *args, **kwargs: "revision")

    class Service:
        model_id = "test"
        revision = "test"

    @contextmanager
    def source_service(*args, **kwargs):
        yield Service()

    monkeypatch.setattr(collect_tasks_v3, "source_service", source_service)
    called = []

    def fake_case(slot, config, service, evidence, *args):
        called.append(slot["task_id"])
        case = evidence / "cases" / slot["task_id"]
        if case.exists():
            case = case / "recovery-01"
        tokens = {1: 8, 2: 9, 3: None}[len(called)]
        receipt = case / "author-01/usage.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(json.dumps({"total_tokens": tokens}))
        return {**slot, "status": "author_failed" if len(called) == 1 else "ready",
                "author_requests": 1, "author_tokens_reported": tokens or 0,
                "author_usage_unknown": int(tokens is None)}

    monkeypatch.setattr(collect_tasks_v3, "_case", fake_case)
    result = collect_tasks_v3.collect(config_path, "collect-test", "source", max_cases=2)

    assert called == ["task-00", "task-01"]
    assert result["status"] == "incomplete"
    assert result["status_counts"] == {"author_failed": 1, "ready": 1}

    recovered = collect_tasks_v3.collect(config_path, "collect-test", "source", task_id="task-00")
    assert recovered["author_requests"] == 3
    assert recovered["author_tokens_reported"] == 17
    assert recovered["author_usage_unknown"] == 1
