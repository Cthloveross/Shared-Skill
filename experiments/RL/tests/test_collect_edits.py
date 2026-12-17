"""Cover one attempt per source, split preservation and interruption evidence."""

from collections import Counter
import json
import pytest

from experiments.RL.editor import collect_edits as edits


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


@pytest.fixture
def collection(tmp_path, monkeypatch):
    dataset = tmp_path / "datasets/sources"
    specs, rows = [], []
    for index, split in enumerate(("train", "train", "validation", "validation", "test", "test")):
        spec = {"task_id": f"task-{index}", "skill_id": f"skill-{index}",
                "task_family_id": f"skill-{index}/family", "split": split, "scenario_seed": 1}
        task = {**spec, "user_request": f"Complete task-{index}", "initial_files": {}, "task_check": []}
        task_path = dataset / spec["task_id"] / "task.json"
        execution_path = tmp_path / "evidence/source" / spec["task_id"] / "execution.json"
        execution = {"task_id": spec["task_id"], "complete": True, "real_execution": True,
                     "messages": [{"role": "user", "content": task["user_request"]},
                                  {"role": "assistant", "content": "Delivered."}]}
        save(task_path, task)
        save(execution_path, execution)
        rows.append({**spec, "task_path": str(task_path.relative_to(tmp_path)),
                     "execution_path": str(execution_path.relative_to(tmp_path))})
        specs.append(spec)
    for split in ("train", "validation", "test"):
        (dataset / f"{split}.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows if row["split"] == split))
    config = {"source_dataset": "datasets/sources", "dataset_dir": "datasets/edited", "collection_workers": 3,
              "budgets": {"wall_seconds": 120, "request_seconds": 30, "requests": 6,
                          "tokens": 7_000_000, "cost_usd": 10}}
    config_path = tmp_path / "config.json"
    save(config_path, config)
    writer_path = tmp_path / "experiments/ourmethod/deepseek_json_writer.py"
    writer_path.parent.mkdir(parents=True)
    writer_path.write_bytes((edits.ROOT / "experiments/ourmethod/deepseek_json_writer.py").read_bytes())
    monkeypatch.setattr(edits, "ROOT", tmp_path)
    monkeypatch.setattr(edits, "source_specs", lambda: specs)
    monkeypatch.setattr(edits, "delivery_reward", lambda *_: {"reward": 1})
    monkeypatch.setattr(edits, "credential", lambda _: "test-key")
    return tmp_path, dataset, config_path, rows


def response(prompt, *, valid=True):
    payload = json.loads(prompt[1]["content"])
    completion = json.dumps(payload["recorded_trajectory"]) if valid else "not a JSON array"
    return {"model": "deepseek-flash", "choices": [{"finish_reason": "stop", "message": {"content": completion}}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30}}


def sender(calls):
    def send(prompt, spec, directory, **kwargs):
        task = json.loads(prompt[1]["content"])["task_requirement"].removeprefix("Complete ")
        calls.append(task)
        result = response(prompt, valid=task != "task-0")
        save(directory / "attempt-0.json", {"request": {"messages": prompt}, "status": "received"})
        (directory / "attempt-0.response.bin").write_bytes(json.dumps(result).encode())
        return result
    return send


def test_all_splits_each_source_is_sampled_once_and_format_failures_are_kept(collection, monkeypatch):
    root, dataset, config, rows = collection
    assert len(edits.source_records(dataset)) == 6
    calls = []
    monkeypatch.setattr(edits, "send_once", sender(calls))
    result = edits.collect(config, "new")
    assert Counter(calls) == Counter(row["task_id"] for row in rows)
    assert result["status"] == "generation_completed" and result["model_requests"] == 6
    assert len(result["cases"]) == 6 and result["format_invalid"] == 1
    for row in result["cases"]:
        assert row["id"] == row["task_id"] + "-candidate-01"
        assert row["stage"] == "offline_dataset_preparation"
        assert row["split"] == row["source_split"]
        assert row["functional_score"] is None
    failed = next(row for row in result["cases"] if row["task_id"] == "task-0")
    assert failed["completion"] == "not a JSON array" and failed["reward"] == -1


def test_interrupted_submission_is_retained_and_cost_is_settled(collection, monkeypatch):
    root, _, config_path, _ = collection
    config = json.loads(config_path.read_text())
    config["collection_workers"] = 1
    save(config_path, config)
    calls = []

    def interrupted(prompt, spec, directory, **kwargs):
        calls.append(prompt)
        save(directory / "attempt-0.json", {"request": {"messages": prompt}, "status": "started"})
        raise KeyboardInterrupt("interrupted after submission")

    monkeypatch.setattr(edits, "send_once", interrupted)
    with pytest.raises(KeyboardInterrupt):
        edits.collect(config_path, "interrupted")
    summary = json.loads((root / "artifacts/RL/interrupted/summary.json").read_text())
    assert len(calls) == len(summary["cases"]) == summary["model_requests"] == 1
    assert summary["cases"][0]["format_valid"] is None and summary["generation_unknown"] == 1
    paid = json.loads((root / "evidence/RL/interrupted/logs/provider/paid-api/budget.json").read_text())
    assert paid["requests_settled"] == paid["missing_usage_requests"] == 1 and not paid["pending"]
