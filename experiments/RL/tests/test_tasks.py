"""Exercise task construction with public input and a private, independently computed score."""
import json
from pathlib import Path

import pytest

from experiments.RL.legacy.pipeline.tasks import make_task, check_config


CONFIG = Path(__file__).resolve().parents[1] / "configs/legacy/config.json"


@pytest.mark.parametrize("family,split,expected", [
    ("reservation-conflicts", "development", [{"item": "A", "shortfall": 2}]),
    ("zone-stock-totals", "train", [{"zone": "east", "units": 9}]),
    ("stock-leader", "validation", [{"zone": "east", "item": "B"}]),
])
def test_public_task_and_private_score(family, split, expected):
    config = json.loads(CONFIG.read_text())
    check_config(config)
    def author(messages, *, schema):
        request = schema["properties"]["user_request"]["enum"][0]
        assert "expected" not in json.loads(messages[1]["content"])
        return json.dumps({"user_request": request, "records": [
            {"item": "A", "zone": "east", "on_hand": 3, "reserved": 5},
            {"item": "B", "zone": "east", "on_hand": 6, "reserved": 2},
        ]})
    task = make_task("source-01", family, "test seed", "skill text", author)
    assert (task["task_family_id"], task["split"]) == (family, split)
    assert task["task_check"]["expected"] == expected
    assert set(task["initial_files"]) == {"records.json"}


def test_config_rejects_unassigned_family():
    config = json.loads(CONFIG.read_text())
    config["source_family"] = "unassigned"
    with pytest.raises(ValueError):
        check_config(config)


def test_native_router_can_forward_generation_settings():
    from types import SimpleNamespace
    from experiments.RL.common.runtime import runtime
    service = SimpleNamespace(model_id="Qwen3.8-27B", revision="test", base_url="http://127.0.0.1:18181/v1")
    settings = runtime(json.loads(CONFIG.read_text()), service)
    assert [settings[k] for k in ("top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty")] == [
        .95, 20, 0, 0, 1]
