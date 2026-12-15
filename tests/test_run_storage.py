import json

from scripts.run_storage import evidence_dir, log_dir
from scripts.wildclawbench.protocol import write_json


def test_results_follow_updates_without_publishing_raw_requests(tmp_path):
    run = evidence_dir(tmp_path, "trial", "comparisons")
    output = log_dir(run.parent, run.name)
    write_json(output / "api-evidence" / "summary.json", {"response": "private"})
    destination = tmp_path / "artifacts/comparisons/trial"
    assert not destination.exists()
    scores = run / "branches/clean/rounds/02/day-results.json"
    row = {"task_id": "03.01", "score": 0, "status": "completed", "session": {"turns": ["private"]}}
    write_json(scores, [row])
    published = destination / scores.relative_to(run)
    assert json.loads(published.read_text()) == [{"task_id": "03.01", "score": 0, "status": "completed"}]
    assert json.loads(scores.read_text()) == [row]
    write_json(output / "metrics.json", {"completed": 1})
    write_json(output / "metrics.json", {"completed": 2})
    assert json.loads((destination / "metrics.json").read_text()) == {"completed": 2}
    assert not (destination / "metrics.json").samefile(output / "metrics.json")


def test_run_log_roots_preserve_run_and_subdirectory(tmp_path):
    base = tmp_path / "evidence/baseline"
    assert log_dir(base, "trial/shared/authoring") == base / "trial/logs/shared/authoring"
    custom = tmp_path / "custom"
    assert log_dir(custom, "trial/shared/authoring") == custom / "trial/shared/authoring"
