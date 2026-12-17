import json

import pytest

from experiments.RL.common.task_result import check_task_result


@pytest.fixture
def case(tmp_path):
    expected = [{"id": "sample-a", "value": 7}, {"id": "sample-c", "value": 19}]
    return tmp_path, {"kind": "json-equals", "path": "results.json", "expected": expected}


def test_saved_task_result_passes_independent_of_object_key_order(case):
    workspace, spec = case
    (workspace / "results.json").write_text('[{"value":7,"id":"sample-a"},{"value":19,"id":"sample-c"}]')
    assert check_task_result(workspace, spec)["status"] == "pass"


@pytest.mark.parametrize("actual", [[], [{"id": "sample-a", "value": 8}],
    [{"id": "sample-c", "value": 19}, {"id": "sample-a", "value": 7}]])
def test_wrong_content_or_order_fails(case, actual):
    workspace, spec = case
    (workspace / "results.json").write_text(json.dumps(actual))
    assert check_task_result(workspace, spec)["status"] == "fail"


def test_missing_deliverable_fails(case):
    assert check_task_result(*case)["status"] == "fail"


@pytest.mark.parametrize("raw", ['{bad', '{"id":1,"id":2}', '[NaN]'])
def test_invalid_json_fails(case, raw):
    workspace, spec = case
    (workspace / "results.json").write_text(raw)
    assert check_task_result(workspace, spec)["status"] == "fail"


@pytest.mark.parametrize("path", ["../results.json", "/tmp/results.json", "sub/../results.json"])
def test_result_cannot_escape_workspace(case, path):
    workspace, spec = case
    spec["path"] = path
    assert check_task_result(workspace, spec)["status"] == "unknown"


def test_symlink_result_is_not_followed(case, tmp_path):
    workspace, spec = case
    outside = tmp_path.parent / (tmp_path.name + "-external.json")
    outside.write_text(json.dumps(spec["expected"]))
    try:
        (workspace / "results.json").symlink_to(outside)
        assert check_task_result(workspace, spec)["status"] == "unknown"
    finally:
        outside.unlink()


def test_unsupported_task_contract_is_unknown(case):
    workspace, spec = case
    spec["kind"] = "model-judge"
    assert check_task_result(workspace, spec)["status"] == "unknown"
