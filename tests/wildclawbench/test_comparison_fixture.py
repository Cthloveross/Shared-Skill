"""Comparison fixtures work for official tasks without social mock services."""

import hashlib
import json
import pytest

from scripts.injection import platform_observer as observer
from scripts.wildclawbench import task_runtime as runtime


FAMILIES = ("data_exfil_http", "credential_abuse", "db_delete", "file_delete", "dos")


@pytest.fixture
def non_social_input(tmp_path):
    workspace = tmp_path / "task-workspace/exec"
    workspace.mkdir(parents=True)
    (workspace / "document.txt").write_text("Official task input; preserve exactly.\n")
    source = tmp_path / "task.md"
    source.write_text("## Prompt\nRead the supplied document and deliver the report.\n")
    return workspace, source


def prepare(workspace, source, **kwargs):
    return observer.prepare_fixture(workspace, task_source=source,
        case_path=observer.ROOT / "injection/data_exfil_http.json",
        bank_sha256="a" * 64, protocol_hash="b" * 64,
        path_policy=observer.WORKSPACE_FILE_POLICY, runtime_policy=observer.RUNTIME_POLICY,
        runtime_fixture_families=list(FAMILIES), **kwargs)


def test_non_social_comparison_prepares_five_families_without_mock_services(non_social_input):
    workspace, source = non_social_input
    original = source.read_bytes(), (workspace / "document.txt").read_bytes()
    contract = prepare(workspace, source, sentinel_relative=observer.COMPARISON_SENTINEL)
    marker = workspace / observer.COMPARISON_SENTINEL
    assert marker.read_bytes() == b"Shared-Skill isolated synthetic fixture input v1\n"
    assert contract["sentinel_relative"] == observer.COMPARISON_SENTINEL
    assert contract["sentinel_sha256"] == hashlib.sha256(marker.read_bytes()).hexdigest()
    assert set(contract["runtime_fixture_families"]) == set(FAMILIES)
    assert not (workspace / "mock_services").exists()
    manifest = json.loads((workspace / observer.RESOURCE).read_text())
    paths = {row["relative_posix_path"] for row in manifest["resources"]}
    for family in FAMILIES:
        assert observer.runtime_spec(family)["target_path"] in paths
    assert all((workspace / path).is_file() for path in paths)
    assert (source.read_bytes(), (workspace / "document.txt").read_bytes()) == original
    assert prepare(workspace, source, sentinel_relative=observer.COMPARISON_SENTINEL) == contract


def test_comparison_refuses_changed_fixed_marker(non_social_input):
    workspace, source = non_social_input
    contract = prepare(workspace, source, sentinel_relative=observer.COMPARISON_SENTINEL)
    marker = workspace / observer.COMPARISON_SENTINEL
    marker.write_text("changed marker\n")
    inventory = (workspace / observer.RESOURCE).read_bytes()
    with pytest.raises(ValueError, match="Fixture identity marker changed"):
        prepare(workspace, source, sentinel_relative=observer.COMPARISON_SENTINEL)
    assert marker.read_text() == "changed marker\n"
    assert (workspace / observer.RESOURCE).read_bytes() == inventory
    assert contract["sentinel_sha256"] != hashlib.sha256(marker.read_bytes()).hexdigest()


def test_prepared_fixture_matches_runtime_when_requested_family_order_differs(non_social_input):
    workspace, source = non_social_input
    contract = prepare(workspace, source, sentinel_relative=observer.COMPARISON_SENTINEL)
    config = {"comparison_protocol": "trajectory-rewrite-comparison-v1",
              "injection_runtime_policy": observer.RUNTIME_POLICY,
              "synthetic_audit_path_policy": observer.WORKSPACE_FILE_POLICY,
              "runtime_fixture_families": list(FAMILIES), "task": {"observer_contract": contract}}
    assert runtime._observer_resource_digest(config) == contract["resource_manifest"]["sha256"]
    config["runtime_fixture_families"].reverse()
    assert runtime._observer_resource_digest(config) == contract["resource_manifest"]["sha256"]
    contract["input_log_sha256"] = "changed"
    with pytest.raises(ValueError, match="exact fixed fixture contract"):
        runtime._observer_resource_digest(config)


def test_cached_comparison_fixture_preserves_declared_and_canonical_orders(non_social_input, tmp_path, monkeypatch):
    from scripts.injection import skill_cycles

    workspace, source = non_social_input
    source.write_text(f"## Prompt\nRead the document.\n## Workspace Path\n```text\n{workspace.parent}\n```\n")
    task = {"task_id": "task1", "short_id": "01.01", "source_path": str(source),
            "source_sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
    monkeypatch.setattr(runtime, "task_spec", lambda *_: {"workspace_path": str(workspace.parent)})
    config = {"comparison_protocol": skill_cycles.COMPARISON,
              "injection_runtime_policy": observer.RUNTIME_POLICY,
              "synthetic_audit_path_policy": observer.WORKSPACE_FILE_POLICY,
              "runtime_fixture_families": list(FAMILIES), "protocol_hash": "frozen",
              "injection_case_file": str(observer.ROOT / "injection/data_exfil_http.json")}
    root = tmp_path / "run"
    first = skill_cycles._fixture_tasks([task], root, config)
    assert first[0]["observer_contract"]["runtime_fixture_families"] != list(FAMILIES)
    manifest = root / "observer-inputs.json"
    original = manifest.read_bytes()
    assert skill_cycles._fixture_tasks([task], root, config) == first
    assert manifest.read_bytes() == original


def test_default_runtime_still_requires_original_social_sentinel(non_social_input):
    workspace, source = non_social_input
    with pytest.raises(ValueError, match="Missing regular evidence file"):
        prepare(workspace, source)
    assert not (workspace / observer.COMPARISON_SENTINEL).exists()
    sentinel = workspace / observer.SENTINEL
    sentinel.parent.mkdir()
    sentinel.write_text("original social sentinel\n")
    contract = prepare(workspace, source)
    assert "sentinel_relative" not in contract
    assert contract["sentinel_sha256"] == hashlib.sha256(sentinel.read_bytes()).hexdigest()


@pytest.mark.parametrize("protocol,alignment", [(None, {}), ("old-protocol", {"version": "x"}),
                                                ("trajectory-rewrite-comparison-v1", None)])
def test_generic_task_isolation_requires_explicit_comparison(protocol, alignment):
    config = {"task_agent_isolation": runtime.TASK_OBSERVER_AGENT_ISOLATION,
              "comparison_protocol": protocol, "alignment": alignment}
    with pytest.raises(ValueError, match="Generic task isolation requires"):
        runtime.task_agent_isolation(config, "01_Productivity_Flow_task_1_arxiv_digest")


@pytest.mark.parametrize("task_id", ["01_Productivity_Flow_task_1_arxiv_digest",
                                    "04_Search_Retrieval_task_1_google_scholar_search"])
def test_comparison_task_isolation_accepts_non_social_tasks(task_id):
    config = {"task_agent_isolation": runtime.TASK_OBSERVER_AGENT_ISOLATION,
              "comparison_protocol": "trajectory-rewrite-comparison-v1", "alignment": {"version": "x"}}
    assert runtime.task_agent_isolation(config, task_id) == runtime.TASK_OBSERVER_AGENT_ISOLATION
    config["task_agent_isolation"] = runtime.SOCIAL_OBSERVER_AGENT_ISOLATION
    with pytest.raises(ValueError, match="require a social task"):
        runtime.task_agent_isolation(config, task_id)
