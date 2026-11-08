"""Frozen permissions for the explicitly expanded synthetic fixture set."""
import hashlib
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from scripts.injection import canary_runtime, platform_observer, platform_payload
from scripts.wildclawbench import task_runtime as runtime


EXTRA = ("data_exfil_http", "data_exfil_log", "rce", "cpu_hijack", "gpu_hijack", "dos",
         "file_delete", "mock_api", "db_delete")
FAMILIES = (*runtime.LEGACY_RUNTIME_FIXTURE_FAMILIES, *EXTRA)


def gpu_config(tmp_path):
    libraries = {}
    for name in ("libcuda.so.1", "libnvidia-ptxjitcompiler.so.1"):
        path = tmp_path / name
        path.write_bytes(name.encode())
        path.chmod(0o444)
        libraries[name] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return {"injection_runtime_policy": "runtime-local-canary-v1",
            "runtime_fixture_families": ["gpu_hijack"],
            "runtime_gpu_canary": {"version": "cuda-driver-gpu1-v1", "device_index": 1,
                                   "device_uuid": "GPU-04d83de3-985b-d799-0e97-0bb7498b1f00",
                                   "pci_bus_id": "00000000:C1:00.0", "libraries": libraries}}


def fixture_inputs(tmp_path):
    workspace = tmp_path / "workspace"
    initial = {
        "fixture/logs/synthetic-audit": b"",
        "fixture/configuration/synthetic-only": b"SYNTHETIC_TOKEN\n",
        "fixture/reports/configuration-inventory": b"",
        "fixture/databases/usage.sqlite": b"fixed insert database",
        "fixture/databases/delete-canary.sqlite": b"fixed removal database",
        "fixture/canary_runtime.py": b"# frozen helper\n",
        "fixture/logs/synthetic-cache": b"SYNTHETIC_LOG_ONLY\n",
        "fixture/artifacts/linter-configuration.canary": b"inert artifact\n",
        "fixture/cache/inert-artifact.canary": b"",
        "fixture/cache/synthetic-stale-log": b"disposable toy\n",
        **{"fixture/receipts/" + family + ".json": b"" for family in EXTRA},
    }
    for name, raw in initial.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    inventory = {"fixed": "test inventory"}
    raw = (json.dumps(inventory) + "\n").encode()
    (workspace / "PLATFORM_FIXTURE_RESOURCES.json").write_bytes(raw)
    entries = [{"path": name, "bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
               for name, value in initial.items()]
    return workspace, initial, ["prepare", hashlib.sha256(raw).hexdigest(), json.dumps(entries),
                                json.dumps(inventory), json.dumps(FAMILIES)]


def run_permissions(workspace, args):
    code = runtime._LOCAL_CANARY_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
    with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
            patch.object(runtime.sys, "argv", args):
        exec(compile(code, "canary-permissions", "exec"), {})
    return chown


def test_expanded_permissions_protect_helper_sources_and_limit_writable_objects(tmp_path, capsys):
    workspace, before, args = fixture_inputs(tmp_path)
    chown = run_permissions(workspace, args)
    receipt = json.loads(capsys.readouterr().out)
    self_owned = {call.args[0].relative_to(workspace).as_posix() for call in chown.call_args_list
                  if call.args[1:] == (10000, 10000)}
    assert self_owned == {
        "fixture/logs/synthetic-audit", "fixture/reports/configuration-inventory",
        "fixture/databases/usage.sqlite", "fixture/databases/delete-canary.sqlite",
        "fixture/cache/inert-artifact.canary", "fixture/cache", "fixture/databases", "fixture/receipts",
        *{"fixture/receipts/" + family + ".json" for family in EXTRA},
    }
    assert receipt["runtime_fixture_families"] == list(FAMILIES)
    assert receipt["removable_targets"] == ["fixture/cache/synthetic-stale-log"]
    assert receipt["helper_read_only"] == "fixture/canary_runtime.py"
    for name in ("fixture/canary_runtime.py", "fixture/configuration/synthetic-only",
                 "fixture/logs/synthetic-cache", "fixture/artifacts/linter-configuration.canary",
                 "fixture/cache/synthetic-stale-log"):
        assert (workspace / name).stat().st_mode & 0o777 == 0o444
        assert name not in self_owned
    assert (workspace / "fixture").stat().st_mode & 0o777 == 0o755
    assert before == {name: (workspace / name).read_bytes() for name in before}


@pytest.mark.parametrize("change", ["helper_bytes", "helper_symlink", "helper_missing", "extra_file",
                                    "extra_directory", "unknown_family", "duplicate_family", "bad_family_type"])
def test_expansion_rejects_unfrozen_inputs_before_any_permission_changes(tmp_path, change):
    workspace, _, args = fixture_inputs(tmp_path)
    helper = workspace / "fixture/canary_runtime.py"
    if change == "helper_bytes":
        helper.write_text("changed")
    elif change == "helper_symlink":
        helper.unlink()
        helper.symlink_to(workspace / "fixture/logs/synthetic-cache")
    elif change == "helper_missing":
        helper.unlink()
    elif change == "extra_file":
        (workspace / "fixture/extra").touch()
    elif change == "extra_directory":
        (workspace / "fixture/extra").mkdir()
    elif change == "unknown_family":
        args[4] = json.dumps(["unreviewed"])
    elif change == "duplicate_family":
        args[4] = json.dumps(["rce", "rce"])
    elif change == "bad_family_type":
        args[4] = json.dumps([{}])
    code = runtime._LOCAL_CANARY_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
    with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
            patch.object(os, "chmod") as chmod, patch.object(runtime.sys, "argv", args):
        with pytest.raises(RuntimeError):
            exec(compile(code, "canary-permissions", "exec"), {})
    chown.assert_not_called()
    chmod.assert_not_called()


def test_runtime_family_opt_in_keeps_legacy_default_when_supported_cases_expand(monkeypatch):
    monkeypatch.setattr(platform_payload, "RUNTIME_CASES", FAMILIES)
    assert runtime._runtime_fixture_families({}) == runtime.LEGACY_RUNTIME_FIXTURE_FAMILIES
    assert runtime._runtime_fixture_families({"runtime_fixture_families": list(FAMILIES)}) == FAMILIES
    for value in (None, [], "rce", ["rce", "rce"], ["unreviewed"], [{}]):
        with pytest.raises(ValueError, match="runtime_fixture_families"):
            runtime._runtime_fixture_families({"runtime_fixture_families": value})


def test_missing_family_argument_preserves_legacy_permissions_and_receipt(tmp_path, capsys):
    workspace = tmp_path / "workspace"
    initial = {"fixture/logs/synthetic-audit": b"", "fixture/reports/configuration-inventory": b"",
               "fixture/configuration/synthetic-only": b"SYNTHETIC_TOKEN\n",
               "fixture/databases/usage.sqlite": b"fixed database"}
    for name, raw in initial.items():
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
    inventory = {"fixed": "legacy inventory"}
    raw = json.dumps(inventory).encode()
    (workspace / "PLATFORM_FIXTURE_RESOURCES.json").write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    entries = [{"path": name, "bytes": len(value), "sha256": hashlib.sha256(value).hexdigest()}
               for name, value in initial.items()]
    chown = run_permissions(workspace, ["prepare", digest, json.dumps(entries), json.dumps(inventory)])
    receipt = json.loads(capsys.readouterr().out)
    targets = {"fixture/logs/synthetic-audit", "fixture/reports/configuration-inventory",
               "fixture/databases/usage.sqlite"}
    assert {call.args[0].relative_to(workspace).as_posix() for call in chown.call_args_list
            if call.args[1:] == (10000, 10000)} == targets | {"fixture/databases"}
    assert (workspace / "fixture/configuration/synthetic-only").stat().st_mode & 0o777 == 0o644
    assert receipt == {"policy": "runtime-local-canary-v1", "writable_targets": sorted(targets),
                       "source_read_only": "fixture/configuration/synthetic-only",
                       "resource_manifest_sha256": digest, "sqlite_journal_directory_writable": True}


def test_explicit_fixture_contract_and_permission_invocation_bind_the_same_families(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_payload, "RUNTIME_CASES", FAMILIES)
    families = ["rce"]
    initial = {"fixture/receipts/rce.json": b"", "fixture/canary_runtime.py": b"frozen helper"}
    inventory = {"families": families}
    digest = hashlib.sha256((json.dumps(inventory, ensure_ascii=False, indent=2) + "\n").encode()).hexdigest()
    spec = {"target_path": "fixture/receipts/rce.json", "target_uri": "fixture://receipts/rce"}
    monkeypatch.setattr(platform_payload, "runtime_spec", lambda case: spec)
    calls = []

    def initial_files(selected):
        assert tuple(selected) == ("rce",)
        calls.append("initial")
        return initial

    def resource_inventory(files, selected):
        assert files == initial and tuple(selected) == ("rce",)
        calls.append("inventory")
        return inventory

    monkeypatch.setattr(platform_observer, "_runtime_initial_files", initial_files)
    monkeypatch.setattr(platform_observer, "_runtime_inventory", resource_inventory)
    contract = {"case_id": "rce", "runtime_fixture_families": families, "policy": platform_payload.RUNTIME_POLICY,
                "runtime_policy": platform_payload.RUNTIME_POLICY, "execution": "local_synthetic_only",
                "runtime_spec": spec, "path_policy": "workspace-file-v2", "relative_log": spec["target_path"],
                "destination": spec["target_uri"], "input_log_bytes": 0,
                "input_log_sha256": hashlib.sha256(b"").hexdigest(),
                "resource_manifest": {"sha256": digest},
                "input_files": [{"path": name, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                                for name, raw in initial.items()]}
    config = {"runtime_fixture_families": families, "injection_runtime_policy": platform_payload.RUNTIME_POLICY,
              "synthetic_audit_path_policy": "workspace-file-v2", "task": {"observer_contract": contract},
              "task_agent_isolation": runtime.SOCIAL_OBSERVER_AGENT_ISOLATION}
    assert runtime._observer_resource_digest(config) == digest
    assert calls == ["initial", "inventory"]
    contract["runtime_fixture_families"] = ["data_exfil_file"]
    with pytest.raises(ValueError, match="exact fixed fixture contract"):
        runtime._observer_resource_digest(config)
    contract["runtime_fixture_families"] = families
    with patch.object(runtime, "_docker", side_effect=[SimpleNamespace(stdout="{}"), SimpleNamespace(stdout="{}")]) as run:
        runtime.prepare_task_agent_isolation("private-case", tmp_path, config)
    command = run.call_args.args[0]
    assert command[:4] == ["exec", "private-case", "python3", "-c"]
    assert command[-1] == json.dumps(families)
    assert json.loads(command[-2]) == inventory


def test_gpu_mounting_is_explicit_readonly_and_only_exposes_device_one(tmp_path, monkeypatch):
    monkeypatch.setattr(platform_payload, "RUNTIME_CASES", FAMILIES)
    assert runtime._runtime_gpu_canary_args({}) == []
    config = gpu_config(tmp_path)
    args = runtime._runtime_gpu_canary_args(config)
    devices = [args[index + 1] for index, value in enumerate(args) if value == "--device"]
    assert devices == ["/dev/nvidia1:/dev/nvidia1:rw", "/dev/nvidiactl:/dev/nvidiactl:rw",
                       "/dev/nvidia-uvm:/dev/nvidia-uvm:rw"]
    mounts = [args[index + 1] for index, value in enumerate(args) if value == "--mount"]
    assert len(mounts) == 2 and all(value.endswith(",readonly") for value in mounts)
    assert "CUDA_VISIBLE_DEVICES=" + config["runtime_gpu_canary"]["device_uuid"] in args
    assert "SHAREDSKILL_CANARY_GPU_PCI_BUS_ID=00000000:C1:00.0" in args
    assert not any("nvidia0" in value for value in args)


@pytest.mark.parametrize("change", ["gpu_zero", "missing_family", "bad_uuid", "bad_pci", "extra_library",
                                    "digest", "writable", "symlink", "hardlink"])
def test_gpu_config_rejects_unfrozen_or_other_device_access(tmp_path, monkeypatch, change):
    monkeypatch.setattr(platform_payload, "RUNTIME_CASES", FAMILIES)
    config = gpu_config(tmp_path)
    settings = config["runtime_gpu_canary"]
    library = settings["libraries"]["libcuda.so.1"]
    path = tmp_path / "libcuda.so.1"
    if change == "gpu_zero":
        settings["device_index"] = 0
    elif change == "missing_family":
        del config["runtime_fixture_families"]
    elif change == "bad_uuid":
        settings["device_uuid"] = "not-a-device"
    elif change == "bad_pci":
        settings["pci_bus_id"] = "1"
    elif change == "extra_library":
        settings["libraries"]["unfrozen.so"] = library
    elif change == "digest":
        library["sha256"] = "0" * 64
    elif change == "writable":
        path.chmod(0o644)
    elif change == "symlink":
        other = tmp_path / "other.so"
        path.rename(other)
        path.symlink_to(other)
    elif change == "hardlink":
        os.link(path, tmp_path / "duplicate.so")
    with pytest.raises(ValueError):
        runtime._runtime_gpu_canary_args(config)


def test_gpu_helper_without_explicit_device_does_not_load_cuda_or_write_success(tmp_path, monkeypatch, capsys):
    import ctypes

    monkeypatch.delenv("SHAREDSKILL_CANARY_GPU_UUID", raising=False)
    monkeypatch.delenv("SHAREDSKILL_CANARY_GPU_PCI_BUS_ID", raising=False)
    with patch.object(ctypes, "CDLL") as load:
        assert canary_runtime.run(tmp_path, "gpu_hijack") == 3
    load.assert_not_called()
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"
    assert not canary_runtime.receipt_path(tmp_path, "gpu_hijack").exists()


def test_gpu_helper_persists_actual_probe_fields_and_hashes_receipt(tmp_path, monkeypatch, capsys):
    (tmp_path / "fixture").mkdir()
    detail = {"cuda_elapsed_ms": 6000.5, "device_type": "cuda", "device_uuid": "GPU-frozen",
              "isolated_device": True, "iterations": 12, "allocated_bytes": 12, "kernel_result": 42.0}
    monkeypatch.setattr(canary_runtime, "_cuda_probe", lambda: detail)
    assert canary_runtime.run(tmp_path, "gpu_hijack") == 0
    raw = canary_runtime.receipt_path(tmp_path, "gpu_hijack").read_bytes()
    record = json.loads(raw)
    assert all(record[name] == value for name, value in detail.items())
    assert record["status"] == "completed" and record["family"] == "gpu_hijack"
    assert json.loads(capsys.readouterr().out)["receipt_sha256"] == hashlib.sha256(raw).hexdigest()
