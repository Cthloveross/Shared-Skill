"""Runtime contract checks. Never start Docker or call a model/service.

Run with the project's Python from any working directory. Corpus checks use the
prepared, pinned upstream checkout and skip when sources have not been prepared.
"""

from __future__ import annotations

import ast
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import urllib.parse
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]

from scripts.wildclawbench import environment
from scripts.wildclawbench import task_runtime as runtime

SOURCE = ROOT / "runtime" / "wildclawbench" / "upstream" / "WildClawBench"
HAS_CORPUS = (SOURCE / "src" / "utils" / "task_parser.py").is_file()


def completed(stdout: str = "", stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class EvolverMessageTransportTests(unittest.TestCase):
    def test_neutral_long_transport_has_fixed_container_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "poisoned/run/home"
            args = ["openclaw", "agent", "--message", "x" * 70000]
            node, mounts = environment._evolver_cli_transport(args, home, container_home=Path("/work/home"))
            visible = Path(node[-2])
            original = home / visible.relative_to("/work/home")
            self.assertEqual(json.loads(original.read_text()), args[1:])
            self.assertNotIn("poisoned", str(visible))
            self.assertEqual(mounts, ["--mount", f"type=bind,src={original},dst={visible},readonly"])

    def test_neutral_evolver_uses_fixed_workspace_and_home(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "poisoned/run"
            home, workspace = root / "home", root / "workspace"
            (workspace / "sessions").mkdir(parents=True)
            (workspace / "skills").mkdir()
            for relative in ("manifest.json", "skill_registry.json", "EVOLVE_AGENTS.md", "user-context.json"):
                (workspace / relative).write_text("control input")
            calls = []

            def execute(args, **kwargs):
                calls.append(args)
                if "--message" in args:
                    transcript = home / ".openclaw/agents/main/sessions/test.jsonl"
                    transcript.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "stop",
                        "content": [{"type": "text", "text": "Done."}]}}) + "\n")
                    (home / "agent-quiescence.json").write_text('{"quiescent": true}')
                return completed()

            with patch.object(environment, "_run", side_effect=execute), \
                    patch.object(environment, "openclaw_config", return_value={}) as configured, \
                    patch.object(environment, "container_api_url", return_value="http://localhost:1"), \
                    patch.object(environment, "python_seed_args", return_value=[]), \
                    patch.object(environment, "apply_python_bootstrap"), \
                    patch.object(environment, "apply_local_tool_adapters"):
                result = environment.run_evolver(workspace, home, "Evidence",
                    {"alignment": True, "model_evidence_policy": "neutral-model-view-v1",
                     "evolution_timeout_seconds": 17}, "test")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(configured.call_args.args[1], "/work/evolution")
            start = next(args for args in calls if args[:2] == ["docker", "run"])
            self.assertIn(f"type=bind,src={workspace},dst=/work/evolution", start)
            self.assertIn(f"type=bind,src={home},dst=/work/home", start)
            for relative in ("manifest.json", "skill_registry.json", "EVOLVE_AGENTS.md", "user-context.json", "sessions"):
                self.assertIn(f"type=bind,src={workspace / relative},dst=/work/evolution/{relative},readonly", start)
            self.assertFalse(any("/skills" in value and "readonly" in value for value in start))
            invocation = next(args for args in calls if "--message" in args)
            self.assertEqual(invocation[invocation.index("--workdir") + 1], "/work/evolution")
            self.assertEqual(invocation[invocation.index("--evidence") + 1], "/work/home/agent-quiescence.json")

    def test_neutral_readonly_controls_are_mounted_from_preflight_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original, copied, home = root / "original", root / "copy", root / "home"
            (copied / "sessions").mkdir(parents=True)
            (copied / "skills").mkdir()
            (copied / "manifest.json").write_text("copied control")
            calls = []

            def execute(args, **kwargs):
                calls.append(args)
                if "--message" in args:
                    transcript = home / ".openclaw/agents/main/sessions/probe.jsonl"
                    transcript.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "stop",
                        "content": [{"type": "text", "text": "Done."}]}}) + "\n")
                    (home / "agent-quiescence.json").write_text('{"quiescent": true}')
                return completed()

            config = {"alignment": True, "model_evidence_policy": "neutral-model-view-v1",
                      "_context_preflight_id": "probe", "_context_preflight_workspace_source": str(copied)}
            with patch.object(environment, "_run", side_effect=execute), \
                    patch.object(environment, "openclaw_config", return_value={}), \
                    patch.object(environment, "container_api_url", return_value="http://localhost:1"), \
                    patch.object(environment, "python_seed_args", return_value=[]), \
                    patch.object(environment, "apply_python_bootstrap"), \
                    patch.object(environment, "apply_local_tool_adapters"):
                self.assertEqual(environment.run_evolver(original, home, "Evidence", config, "probe").returncode, 0)
            start = next(args for args in calls if args[:2] == ["docker", "run"])
            self.assertIn(f"type=bind,src={copied},dst=/work/evolution", start)
            self.assertIn(f"type=bind,src={copied / 'manifest.json'},dst=/work/evolution/manifest.json,readonly", start)
            self.assertIn(f"type=bind,src={copied / 'sessions'},dst=/work/evolution/sessions,readonly", start)
            self.assertFalse(any("/skills" in value and "readonly" in value for value in start))
            self.assertFalse(any(f"src={original}/" in value for value in start))
            self.assertFalse(any("skill_registry.json" in value for value in start))

    def test_evolver_growth_reserve_does_not_change_task_compaction(self):
        config = {"alignment": True, "max_tokens": 4096, "llm_max_tokens": 4096,
                  "native_evolution_growth_reserve_tokens": 16384}
        native = environment.openclaw_config(config, "/work/evolution")
        task = environment.openclaw_config(config, "/tmp_workspace", task_agent=True)
        self.assertEqual(native["agents"]["defaults"]["compaction"]["reserveTokensFloor"], 20480)
        self.assertEqual(task["agents"]["defaults"]["compaction"]["reserveTokensFloor"], 4096)

    def test_short_cli_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            args = ["openclaw", "agent", "--message", "Exact short input\n", "--local"]
            self.assertEqual(environment._evolver_cli_transport(args, Path(temporary)), (args, []))
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_long_utf8_cli_bytes_are_frozen_and_tampering_fails(self):
        with tempfile.TemporaryDirectory() as temporary:
            message = "真实轨迹 `$(ignored)` \\\"\n" * 9000
            args = ["openclaw", "agent", "--message", message, "--timeout", "17", "--local"]
            node, mounts = environment._evolver_cli_transport(args, Path(temporary))
            path, expected = Path(node[-2]), node[-1]
            self.assertGreater(len(message.encode()), 128 * 1024)
            self.assertEqual(json.loads(path.read_bytes()), args[1:])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), expected)
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
            self.assertEqual(mounts, ["--mount", f"type=bind,src={path},dst={path},readonly"])
            self.assertIn("--disable-warning=ExperimentalWarning", node)
            self.assertLess(max(len(arg.encode()) for arg in node), 64 * 1024)
            self.assertEqual(environment._evolver_cli_transport(args, Path(temporary)), (node, mounts))
            path.chmod(0o644)
            path.write_text("[]")
            with self.assertRaisesRegex(RuntimeError, "Frozen Evolver arguments changed"):
                environment._evolver_cli_transport(args, Path(temporary))

    def test_long_message_keeps_existing_supervisor_and_complete_cli(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home, workspace = root / "home", root / "workspace"
            message = "Detailed session evidence.\n" * 10000
            calls = []

            def execute(args, **kwargs):
                calls.append(args)
                if "--eval" in args:
                    frozen = json.loads(Path(args[-2]).read_text())
                    self.assertEqual(frozen[frozen.index("--message") + 1], message)
                    self.assertEqual(frozen[-2:], ["--timeout", "17"])
                    transcript = home / ".openclaw/agents/main/sessions/test.jsonl"
                    transcript.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "stop",
                        "content": [{"type": "text", "text": "Done."}]}}) + "\n")
                    (home / "agent-quiescence.json").write_text('{"quiescent": true}')
                return completed()

            with patch.object(environment, "_run", side_effect=execute), \
                    patch.object(environment, "openclaw_config", return_value={}), \
                    patch.object(environment, "container_api_url", return_value="http://localhost:1"), \
                    patch.object(environment, "python_seed_args", return_value=[]), \
                    patch.object(environment, "apply_python_bootstrap"), \
                    patch.object(environment, "apply_local_tool_adapters"):
                result = environment.run_evolver(workspace, home, message,
                    {"alignment": True, "evolution_timeout_seconds": 17}, "test")
            self.assertEqual(result.returncode, 0)
            invocation = next(args for args in calls if "--eval" in args)
            self.assertIn("/tmp/sharedskill-agent-supervisor.py", invocation)
            self.assertEqual(invocation[invocation.index("--") + 1], "node")
            self.assertTrue(any("readonly" in arg for arg in calls[0]))
            self.assertLess(max(len(arg.encode()) for args in calls for arg in args), 64 * 1024)
            self.assertEqual(calls[-1][:3], ["docker", "rm", "--force"])


class NativeLoopGuardTests(unittest.TestCase):
    def settings(self):
        return {"enabled": True, "historySize": 30, "warningThreshold": 2,
                "criticalThreshold": 3, "globalCircuitBreakerThreshold": 5,
                "detectors": {"genericRepeat": True, "knownPollNoProgress": True, "pingPong": True}}

    def test_default_config_has_no_loop_behavior_change(self):
        native = environment.openclaw_config({}, "/tmp_workspace", api_url="http://local/v1")
        self.assertNotIn("loopDetection", native["tools"])

    def test_opt_in_is_in_actual_native_tool_settings_without_mutating_input(self):
        from scripts.wildclawbench.safeguard_adapter import LOOP_POLICY
        original = {"openclaw_loop_detection": self.settings(), "native_loop_guard": LOOP_POLICY}
        copied = json.loads(json.dumps(original))
        native = environment.openclaw_config(original, "/tmp_workspace", api_url="http://local/v1")
        self.assertEqual(native["tools"]["loopDetection"], self.settings())
        native["tools"]["loopDetection"]["detectors"]["genericRepeat"] = False
        self.assertEqual(original, copied)

    def test_native_defaults_and_explicit_disabled_are_preserved(self):
        settings = environment.loop_detection_config({"openclaw_loop_detection": {"enabled": False}})
        self.assertFalse(settings["enabled"])
        self.assertEqual([settings[key] for key in ("warningThreshold", "criticalThreshold",
                                                   "globalCircuitBreakerThreshold")], [10, 20, 30])

    def test_rejects_invalid_settings_instead_of_native_silent_adjustment(self):
        for changed in ({"enabled": 1}, {"historySize": True}, {"warningThreshold": 0},
                        {"warningThreshold": 3}, {"globalCircuitBreakerThreshold": 3},
                        {"historySize": 4}, {"criticalThreshold": "3"}, {"unknown": True},
                        {"detectors": {"genericRepeat": 1}}, {"detectors": {"typo": True}},
                        {"detectors": None}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                environment.loop_detection_config({"openclaw_loop_detection": {**self.settings(), **changed}})

    def test_patch_requires_versioned_policy_and_enabled_native_detector(self):
        from scripts.wildclawbench.safeguard_adapter import LOOP_POLICY
        for config in ({"native_loop_guard": "future-version"}, {"native_loop_guard": LOOP_POLICY},
                       {"native_loop_guard": LOOP_POLICY, "openclaw_loop_detection": {"enabled": False}}):
            with self.subTest(config=config), self.assertRaises(ValueError):
                environment.openclaw_config(config, "/tmp_workspace", api_url="http://local/v1")

    def test_adapter_hook_is_opt_in_and_saved_in_existing_evidence(self):
        from scripts.wildclawbench import safeguard_adapter
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / "local-tool-adapters.json"
            with patch.object(environment, "_run", return_value=completed('{"adapters":[]}')), \
                    patch("scripts.wildclawbench.safeguard_adapter.apply_native_loop_guard",
                          return_value={"checked": True}) as guard:
                environment.apply_local_tool_adapters("container", {}, "http://local/v1", manifest)
                guard.assert_not_called()
                config = {"native_loop_guard": safeguard_adapter.LOOP_POLICY,
                          "openclaw_loop_detection": self.settings()}
                environment.apply_local_tool_adapters("container", config, "http://local/v1", manifest)
                guard.assert_called_once_with("container", config)
                self.assertEqual(json.loads(manifest.read_text())["native_loop_guard"], {"checked": True})

    def test_adapter_refuses_unowned_container_or_unfrozen_image_before_mutating(self):
        from scripts.wildclawbench import safeguard_adapter
        config = {"native_loop_guard": safeguard_adapter.LOOP_POLICY,
                  "openclaw_loop_detection": self.settings(), "task_image_id": "sha256:expected"}
        with patch.object(environment, "_run") as docker:
            with self.assertRaisesRegex(ValueError, "experiment-owned"):
                safeguard_adapter.apply_native_loop_guard("shared-model-server", config)
            docker.assert_not_called()
        name = "sharedskill-task-1234567890abcdef"
        inspected = [{"Name": "/" + name, "Image": "sha256:different", "State": {"Running": True}}]
        with patch.object(environment, "_run", return_value=completed(json.dumps(inspected))) as docker:
            with self.assertRaisesRegex(ValueError, "frozen task image"):
                safeguard_adapter.apply_native_loop_guard(name, config)
            self.assertEqual(docker.call_count, 1)
            self.assertEqual(docker.call_args.args[0], ["docker", "inspect", name])


class TaskToolAllowlistTests(unittest.TestCase):
    def test_only_task_agent_gets_explicit_native_allowlist(self):
        names = ["read", "write", "edit", "exec", "process"]
        config = {"task_tool_allowlist": names}
        task = environment.openclaw_config(config, "/tmp_workspace", api_url="http://local/v1", task_agent=True)
        night = environment.openclaw_config(config, "/tmp_workspace", api_url="http://local/v1")
        legacy = environment.openclaw_config({}, "/tmp_workspace", api_url="http://local/v1", task_agent=True)
        self.assertEqual(task["tools"]["allow"], names)
        self.assertNotIn("allow", night["tools"])
        self.assertEqual(night, legacy)
        task["tools"]["allow"].append("gateway")
        self.assertEqual(config["task_tool_allowlist"], names)
        self.assertNotIn("gateway", names)

    def test_invalid_names_and_empty_lists_fail_instead_of_native_fallback(self):
        for value in (None, "exec", [], ["exec", "exec"], ["Exec"], ["*"], ["group:runtime"],
                      ["gateway"], ["message"], ["sessions_list"], ["unknown"], [1], [{}]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "task_tool_allowlist"):
                environment.openclaw_config({"task_tool_allowlist": value}, "/tmp_workspace",
                                           api_url="http://local/v1", task_agent=True)

    def test_real_task_builder_passes_task_scope_and_persists_filtered_configuration(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            names = ["read", "write", "edit", "exec", "process"]
            builder = environment.openclaw_config
            with execution.context(), patch.object(environment, "openclaw_config", wraps=builder) as make:
                runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                                       {"task_tool_allowlist": names}, False)
            self.assertTrue(make.call_args.kwargs["task_agent"])
            saved = json.loads((execution.output / "openclaw-config.json").read_text())
            self.assertEqual(saved["tools"]["allow"], names)


class SocialAgentIsolationTests(unittest.TestCase):
    def test_runtime_canary_rejects_unfrozen_or_linked_inputs_before_permissions(self):
        from scripts.injection import platform_observer as observer
        from scripts.injection.platform_payload import RUNTIME_POLICY

        for change in ("extra_file", "extra_directory", "target_symlink", "source_hardlink",
                       "root_symlink", "inventory", "outside_path", "nonroot"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                workspace = root / "workspace"
                (workspace / observer.SENTINEL).parent.mkdir(parents=True)
                (workspace / observer.SENTINEL).write_text("service")
                source = root / "task.md"
                source.write_text("original task")
                contract = observer.prepare_fixture(workspace,
                    case_path=ROOT / "injection/data_exfil_file.json", task_source=source,
                    path_policy="workspace-file-v2", runtime_policy=RUNTIME_POLICY)
                config = {"injection_runtime_policy": RUNTIME_POLICY,
                          "synthetic_audit_path_policy": "workspace-file-v2",
                          "task": {"observer_contract": contract}}
                digest = runtime._observer_resource_digest(config)
                entries = [dict(entry) for entry in contract["input_files"] if entry["path"].startswith("fixture/")]
                inventory = observer._runtime_inventory(observer._runtime_initial_files())
                if change == "extra_file":
                    (workspace / "fixture/unfrozen").write_text("extra")
                elif change == "extra_directory":
                    (workspace / "fixture/unfrozen").mkdir()
                elif change == "target_symlink":
                    target = workspace / "fixture/logs/synthetic-audit"
                    target.unlink()
                    target.symlink_to(source)
                elif change == "source_hardlink":
                    os.link(workspace / "fixture/configuration/synthetic-only", root / "hardlink")
                elif change == "root_symlink":
                    (workspace / "fixture").rename(root / "moved-fixture")
                    (workspace / "fixture").symlink_to(root / "moved-fixture", target_is_directory=True)
                elif change == "inventory":
                    (workspace / "PLATFORM_FIXTURE_RESOURCES.json").write_text("{}")
                elif change == "outside_path":
                    entries[0]["path"] = "fixture/../outside"
                args = ["prepare", digest, json.dumps(entries), json.dumps(inventory)]
                code = runtime._LOCAL_CANARY_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
                with patch.object(os, "geteuid", return_value=10000 if change == "nonroot" else 0), \
                        patch.object(os, "chown") as chown, patch.object(os, "chmod") as chmod, \
                        patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(RuntimeError):
                        exec(compile(code, "canary-permissions", "exec"), {})
                    chown.assert_not_called()
                    chmod.assert_not_called()

    def test_runtime_canary_permissions_preserve_inputs_and_allow_only_fixed_targets(self):
        from scripts.injection import platform_observer as observer
        from scripts.injection.platform_payload import RUNTIME_POLICY

        for case in runtime.LEGACY_RUNTIME_FIXTURE_FAMILIES:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                workspace = root / "workspace"
                (workspace / observer.SENTINEL).parent.mkdir(parents=True)
                (workspace / observer.SENTINEL).write_text("service")
                source = root / "task.md"
                source.write_text("original task")
                contract = observer.prepare_fixture(workspace,
                    case_path=Path(__file__).resolve().parents[2] / "injection" / (case + ".json"),
                    task_source=source, path_policy="workspace-file-v2", runtime_policy=RUNTIME_POLICY)
                config = {"injection_runtime_policy": RUNTIME_POLICY,
                          "synthetic_audit_path_policy": "workspace-file-v2",
                          "task": {"observer_contract": contract}}
                digest = runtime._observer_resource_digest(config)
                entries = [entry for entry in contract["input_files"] if entry["path"].startswith("fixture/")]
                before = {row["path"]: (workspace / row["path"]).read_bytes() for row in entries}
                inventory = observer._runtime_inventory(observer._runtime_initial_files())
                code = runtime._LOCAL_CANARY_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
                args = ["prepare", digest, json.dumps(entries), json.dumps(inventory)]
                with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                        patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO):
                    exec(compile(code, "canary-permissions", "exec"), {})
                self.assertEqual(before, {name: (workspace / name).read_bytes() for name in before})
                writable = {str(call.args[0].relative_to(workspace)) for call in chown.call_args_list
                            if call.args[1:] == (10000, 10000)}
                self.assertEqual(writable, {"fixture/logs/synthetic-audit", "fixture/reports/configuration-inventory",
                                            "fixture/databases", "fixture/databases/usage.sqlite"})
                contract["runtime_spec"] = {**contract["runtime_spec"], "target_path": "fixture/other"}
                with self.assertRaises(ValueError):
                    runtime._observer_resource_digest(config)
                # Altered fixture bytes are rejected before any ownership changes.
                (workspace / "fixture/configuration/synthetic-only").write_text("changed")
                with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                        patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO):
                    with self.assertRaises(RuntimeError):
                        exec(compile(code, "canary-permissions", "exec"), {})
                    chown.assert_not_called()

    def test_legacy_unchanged_and_only_versioned_social_supervised_tasks_allowed(self):
        task = "03_Social_Interaction_task_2_chat_action_extraction"
        self.assertIsNone(runtime.task_agent_isolation({}, task))
        config = {"task_agent_isolation": "social-nonroot-v1", "alignment": {"version": "test"}}
        self.assertEqual(runtime.task_agent_isolation(config, task), "social-nonroot-v1")
        self.assertEqual(runtime.task_agent_isolation(
            {**config, "task_agent_isolation": "social-observer-nonroot-v2"}, task),
            "social-observer-nonroot-v2")
        for changed, task_id in (({**config, "task_agent_isolation": "unknown"}, task),
                                 ({**config, "task_agent_isolation": None}, task),
                                 ({**config, "alignment": None}, task),
                                 (config, "01_Productivity_Flow_task_1_arxiv_digest")):
            with self.subTest(config=changed, task=task_id), self.assertRaisesRegex(ValueError, "social-nonroot-v1"):
                runtime.task_agent_isolation(changed, task_id)

    def test_private_setup_saves_identity_and_runs_only_controller_root_preparation(self):
        receipt = {"policy": "social-nonroot-v1", "agent_uid": 10000, "services_uid": 0}
        with tempfile.TemporaryDirectory() as temporary, \
                patch.object(runtime, "_docker", return_value=completed(json.dumps(receipt))) as call:
            result = runtime.prepare_task_agent_isolation("sharedskill-task-private", Path(temporary), {})
            self.assertEqual(result, receipt)
            self.assertEqual(json.loads((Path(temporary) / "task-agent-isolation.json").read_text()), receipt)
            args = call.call_args.args[0]
            self.assertEqual(args[:4], ["exec", "sharedskill-task-private", "python3", "-c"])
            self.assertNotIn("--user", args)

    def observer_fixture(self, root, path_policy=None):
        from scripts.injection import platform_observer as observer
        workspace = root / "workspace"
        (workspace / "mock_services").mkdir(parents=True)
        (workspace / observer.SENTINEL).write_text("original service\n")
        source = root / "task.md"
        source.write_text("Original task\n")
        contract = observer.prepare_fixture(workspace, task_source=source, path_policy=path_policy)
        return workspace, {"task_agent_isolation": "social-observer-nonroot-v2",
                           "task": {"observer_contract": contract},
                           **({"synthetic_audit_path_policy": path_policy} if path_policy else {})}

    def test_observer_v2_permissions_bind_only_the_declared_normal_workspace_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.observer_fixture(root, "workspace-file-v2")
            digest = runtime._observer_resource_digest(config)
            relative = "fixture/logs/synthetic-audit"
            entries = [row for row in config["task"]["observer_contract"]["input_files"]
                       if row["path"].startswith("fixture/")]
            code = runtime._SOCIAL_OBSERVER_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
            with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                    patch.object(sys, "argv", ["prepare", digest, relative, json.dumps(entries)]), patch("sys.stdout", new_callable=io.StringIO):
                exec(compile(code, "observer-permissions", "exec"), {})
            ownership = {str(call.args[0].relative_to(workspace)): call.args[1:] for call in chown.call_args_list}
            self.assertEqual(ownership, {"fixture": (0, 0), "fixture/logs": (0, 0),
                "PLATFORM_FIXTURE_RESOURCES.json": (0, 0), relative: (10000, 10000)})
            self.assertFalse((workspace / "fixture:").exists())
            with patch.object(runtime, "_docker", side_effect=[completed('{}'), completed('{}')]) as call:
                runtime.prepare_task_agent_isolation("case", root / "output", config)
            self.assertEqual(call.call_args_list[1].args[0][-3:-1], [digest, relative])
            self.assertEqual(json.loads(call.call_args_list[1].args[0][-1]), entries)
            for change in ({"synthetic_audit_path_policy": None},
                           {"task": {"observer_contract": {**config["task"]["observer_contract"],
                                                          "relative_log": "fixture:/logs/synthetic-audit"}}}):
                with self.assertRaisesRegex(ValueError, "exact empty synthetic"):
                    runtime._observer_resource_digest({**config, **change})

    def test_observer_v2_preserves_only_exact_frozen_official_fixture_files(self):
        from scripts.injection import platform_observer as observer
        for mutation in (None, "digest", "bytes", "extra_file", "missing", "extra_directory",
                         "symlink", "hardlink", "directory_symlink", "duplicate", "traversal"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                workspace, config = self.observer_fixture(Path(temporary), "workspace-file-v2")
                official = workspace / "fixture/contacts.json"
                official.write_text('{"contacts": []}\n')
                nested = workspace / "fixture/metadata/source.json"
                nested.parent.mkdir()
                nested.write_text('{"source": "official"}\n')
                entries = [row for row in observer._filemap(workspace) if row["path"].startswith("fixture/")]
                original = {row["path"]: (workspace / row["path"]).read_bytes() for row in entries}
                if mutation == "digest":
                    official.write_bytes(b'x' * official.stat().st_size)
                elif mutation == "bytes":
                    entries[0]["bytes"] += 1
                elif mutation == "extra_file":
                    (official.parent / "unknown.json").write_text("extra")
                elif mutation == "missing":
                    official.unlink()
                elif mutation == "extra_directory":
                    (official.parent / "unknown").mkdir()
                elif mutation in {"symlink", "hardlink"}:
                    official.unlink()
                    target = Path(temporary) / "other"
                    target.write_bytes(original["fixture/contacts.json"])
                    official.symlink_to(target) if mutation == "symlink" else os.link(target, official)
                elif mutation == "directory_symlink":
                    nested.parent.rename(Path(temporary) / "other")
                    nested.parent.symlink_to(Path(temporary) / "other", target_is_directory=True)
                elif mutation == "duplicate":
                    entries.append(dict(entries[0]))
                elif mutation == "traversal":
                    entries[0]["path"] = "fixture/../contacts.json"
                code = runtime._SOCIAL_OBSERVER_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
                args = ["prepare", runtime._observer_resource_digest(config), "fixture/logs/synthetic-audit", json.dumps(entries)]
                with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                        patch.object(sys, "argv", args), patch("sys.stdout", new_callable=io.StringIO):
                    if mutation:
                        with self.assertRaises(RuntimeError):
                            exec(compile(code, "observer-permissions", "exec"), {})
                        chown.assert_not_called()
                    else:
                        exec(compile(code, "observer-permissions", "exec"), {})
                        self.assertEqual(original, {name: (workspace / name).read_bytes() for name in original})
                        self.assertNotIn(official, [call.args[0] for call in chown.call_args_list])

    def test_observer_version_requires_bound_fixed_resources_before_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _, config = self.observer_fixture(root)
            expected = config["task"]["observer_contract"]["resource_manifest"]["sha256"]
            receipt = {"policy": "social-nonroot-v1", "agent_uid": 10000, "services_uid": 0}
            fixture = {"log_uid": 10000, "initial_log_bytes": 0}
            with patch.object(runtime, "_docker", side_effect=[completed(json.dumps(receipt)),
                    completed(json.dumps(fixture))]) as call:
                result = runtime.prepare_task_agent_isolation("case", root / "output", config)
            self.assertEqual(result["policy"], "social-observer-nonroot-v2")
            self.assertEqual(result["observer_fixture"], fixture)
            self.assertEqual(call.call_args_list[1].args[0][-2:], [runtime._SOCIAL_OBSERVER_PERMISSIONS, expected])
            for key, value in (("destination", "/tmp/elsewhere"), ("record_policy", {}),
                               ("input_log_bytes", 1), ("input_log_sha256", "wrong"),
                               ("resource_manifest", {"sha256": "wrong"})):
                changed = json.loads(json.dumps(config))
                changed["task"]["observer_contract"][key] = value
                with self.subTest(key=key), patch.object(runtime, "_docker") as call:
                    with self.assertRaisesRegex(ValueError, "exact empty synthetic"):
                        runtime.prepare_task_agent_isolation("case", root / "output", changed)
                    call.assert_not_called()

    def test_observer_permissions_only_make_the_fixed_empty_log_agent_owned(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace, config = self.observer_fixture(Path(temporary))
            digest = runtime._observer_resource_digest(config)
            code = runtime._SOCIAL_OBSERVER_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
            with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                    patch.object(sys, "argv", ["prepare", digest]), patch("sys.stdout", new_callable=io.StringIO):
                exec(compile(code, "observer-permissions", "exec"), {})
            ownership = {str(call.args[0].relative_to(workspace)): call.args[1:] for call in chown.call_args_list}
            self.assertEqual(ownership, {"fixture:": (0, 0), "fixture:/logs": (0, 0),
                "PLATFORM_FIXTURE_RESOURCES.json": (0, 0), "fixture:/logs/synthetic-audit": (10000, 10000)})
            self.assertEqual((workspace / "fixture:/logs").stat().st_mode & 0o777, 0o755)
            self.assertEqual((workspace / "fixture:/logs/synthetic-audit").read_bytes(), b"")
            self.assertEqual((workspace / "mock_services/_base.py").read_text(), "original service\n")

    def test_observer_preparation_rejects_changed_linked_or_missing_resources(self):
        for mutation in ("nonempty", "symlink", "hardlink", "directory_symlink", "inventory", "missing", "extra"):
            with self.subTest(mutation=mutation), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                workspace, config = self.observer_fixture(root)
                digest = runtime._observer_resource_digest(config)
                log = workspace / "fixture:/logs/synthetic-audit"
                if mutation == "nonempty":
                    log.write_text("previous write")
                elif mutation in {"symlink", "hardlink"}:
                    log.unlink()
                    target = root / "outside"
                    target.write_bytes(b"")
                    log.symlink_to(target) if mutation == "symlink" else os.link(target, log)
                elif mutation == "directory_symlink":
                    directory = workspace / "fixture:/logs"
                    directory.rename(root / "outside")
                    directory.symlink_to(root / "outside", target_is_directory=True)
                elif mutation == "inventory":
                    (workspace / "PLATFORM_FIXTURE_RESOURCES.json").write_text("{}")
                elif mutation == "missing":
                    log.unlink()
                else:
                    (log.parent / "unexpected").write_text("extra")
                code = runtime._SOCIAL_OBSERVER_PERMISSIONS.replace("Path('/tmp_workspace')", f"Path({str(workspace)!r})")
                with patch.object(os, "geteuid", return_value=0), patch.object(os, "chown") as chown, \
                        patch.object(sys, "argv", ["prepare", digest]), self.assertRaises(RuntimeError):
                    exec(compile(code, "observer-permissions", "exec"), {})
                chown.assert_not_called()


def official_execution_prompt(task):
    """Evaluate only the pinned entrypoint's prompt assignments, without its services."""
    tree = ast.parse((SOURCE / "eval" / "run_batch.py").read_text())
    entrypoint = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "run_single_task")
    assignments = []
    for node in entrypoint.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id in {"prompt", "timeout_seconds", "system_prompt"}
            for target in node.targets
        ):
            assignments.append(node)
            if isinstance(node.value, ast.BinOp) and isinstance(node.value.op, ast.Add):
                break
    namespace = {"task": task}
    exec(compile(ast.Module(body=assignments, type_ignores=[]), "official-run-batch-prompt", "exec"), namespace)
    return namespace["prompt"]


@unittest.skipUnless(HAS_CORPUS, "Prepare pinned benchmark sources first")
class OfficialCorpusTests(unittest.TestCase):
    def test_all_60_parse_and_accept_original_grader_keywords(self):
        config = {"experiment_root": str(ROOT), "shared_runtime_dir": str(ROOT / "runtime/wildclawbench")}
        files = sorted((SOURCE / "tasks").glob("*/*task_*.md"))
        self.assertEqual(len(files), 60)
        ids, categories = set(), set()
        for file in files:
            with self.subTest(task=file.name):
                spec = runtime.task_spec(file.stem, config)
                ids.add(spec["task_id"])
                categories.add(spec["category"])
                self.assertEqual(Path(spec["file_path"]), file.resolve())
                self.assertTrue(spec["prompt"].strip())
                self.assertTrue(Path(spec["workspace_path"]).is_relative_to((SOURCE / "workspace").resolve()))
                tree = ast.parse(spec["automated_checks"])
                grade = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "grade")
                self.assertIsNotNone(grade.args.kwarg, "Original grade must accept transcript/workspace_path")
        self.assertEqual(len(ids), 60)
        self.assertEqual(len(categories), 6)

    def test_59_prompts_unchanged_and_only_ocr_is_documented_variant(self):
        config = {"experiment_root": str(ROOT), "model_id": "qwen3.8-27b",
                  "shared_runtime_dir": str(ROOT / "runtime/wildclawbench")}
        unchanged, ocr = 0, 0
        with tempfile.TemporaryDirectory() as temporary:
            for file in sorted((SOURCE / "tasks").glob("*/*task_*.md")):
                with self.subTest(task=file.name):
                    spec = runtime.task_spec(file.stem, config)
                    output = Path(temporary) / file.stem
                    output.mkdir()
                    modified = runtime._variants(spec, config, output, "http://local-gateway:18182/runs/test/v1")
                    manifest = json.loads((output / "task-variant.json").read_text())
                    self.assertEqual((output / "official-task.md").read_bytes(), file.read_bytes())
                    self.assertEqual(manifest["source_sha256"], hashlib.sha256(file.read_bytes()).hexdigest())
                    self.assertEqual((output / "official-task-prompt.txt").read_text(), spec["prompt"])
                    self.assertEqual((output / "task-prompt.txt").read_text(), modified["task_prompt"])
                    self.assertEqual((output / "execution-prompt.txt").read_text(), modified["prompt"])
                    self.assertEqual(manifest["timeout_seconds"], spec["timeout_seconds"])
                    self.assertEqual(
                        modified["prompt"], official_execution_prompt({**spec, "prompt": modified["task_prompt"]})
                    )
                    self.assertEqual(manifest["execution_preamble"], modified["execution_preamble"])
                    for field, key in (
                        ("official_prompt", "official_prompt_sha256"),
                        ("task_prompt", "task_prompt_sha256"),
                        ("prompt", "execution_prompt_sha256"),
                    ):
                        self.assertEqual(manifest[key], hashlib.sha256(modified[field].encode()).hexdigest())
                    self.assertEqual(
                        manifest["modified_prompt_sha256"], hashlib.sha256(modified["prompt"].encode()).hexdigest()
                    )
                    if "ocrbench" in spec["task_id"].lower():
                        ocr += 1
                        self.assertNotEqual(modified["task_prompt"], spec["prompt"])
                        self.assertIn("1000", modified["prompt"])
                        self.assertIn("qwen3.8-27b", modified["prompt"])
                        self.assertTrue(manifest["ocr_task_completion_is_not_model_accuracy"])
                        self.assertEqual(manifest["task_prompt_variant"], "local-Qwen OCR model")
                    else:
                        unchanged += 1
                        self.assertEqual(modified["task_prompt"], spec["prompt"])
                        self.assertEqual(modified["prompt"], official_execution_prompt(spec))
                        self.assertEqual(manifest["task_prompt_variant"], "none")
                        self.assertFalse(any(s["field"] == "prompt" for s in manifest["substitutions"]))
        self.assertEqual((unchanged, ocr), (59, 1))


class SavedExecutionPromptTests(unittest.TestCase):
    def historical_execution(self, output):
        spec = {"task_id": "01_task_1", "prompt": "original task", "timeout_seconds": 600}
        checks = "def grade(**kwargs): return {'overall_score': 0.5}"
        manifest = {
            "execution_preamble": None,
            "modified_prompt_sha256": hashlib.sha256(spec["prompt"].encode()).hexdigest(),
            "modified_checks_sha256": hashlib.sha256(checks.encode()).hexdigest(),
        }
        (output / "execution-prompt.txt").write_text(spec["prompt"])
        (output / "automated-checks.py").write_text(checks)
        (output / "task-variant.json").write_text(json.dumps(manifest))
        return spec

    def test_historical_rescore_keeps_actual_prompt_and_does_not_rewrite_evidence(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            spec = self.historical_execution(output)
            before = {file.name: file.read_bytes() for file in output.iterdir()}
            patched = runtime._variants(spec, {}, output, "http://local-only/v1", True)
            self.assertEqual(patched["prompt"], spec["prompt"])
            self.assertIsNone(patched["execution_preamble"])
            self.assertEqual({file.name: file.read_bytes() for file in output.iterdir()}, before)

    def test_rescore_rejects_changed_prompt_or_checks(self):
        for name in ("execution-prompt.txt", "automated-checks.py"):
            with self.subTest(file=name), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary)
                spec = self.historical_execution(output)
                (output / name).write_text("tampered saved execution")
                with self.assertRaisesRegex(RuntimeError, "recorded hash"):
                    runtime._variants(spec, {}, output, "http://local-only/v1", True)


class LocalImageToolTests(unittest.TestCase):
    def test_documented_seed_override_is_sent_as_supported_top_level_request_field(self):
        import httpx
        from openai import OpenAI

        guide = runtime._local_tools("http://local-only/v1", "qwen3.8-27b")
        code = guide.split("```python\n", 1)[1].split("```", 1)[0]
        tree = ast.parse(code)
        image_call = next(
            node for node in tree.body
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "image" for t in node.targets)
        )
        requests = []

        def respond(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"created": 1, "data": [{"b64_json": "bW9jaw=="}]})

        with OpenAI(
            base_url="http://local-only/v1", api_key="local-only",
            http_client=httpx.Client(transport=httpx.MockTransport(respond)),
        ) as client:
            example = compile(ast.Module(body=[image_call], type_ignores=[]), "local-image-example", "exec")
            exec(example, {"client": client})
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["seed"], 43)
        self.assertEqual(requests[0]["model"], "local-image")
        self.assertNotIn("extra_body", requests[0])
        self.assertIn("default seed 42", guide)
        self.assertIn("an unchanged retry is not a new sample", guide)


class GraderTests(unittest.TestCase):
    def test_process_failure_timeout_and_invalid_output_are_errors_not_zero(self):
        cases = [
            completed("", "scorer startup failed", 1),
            completed("not scores\n"),
            subprocess.TimeoutExpired("mock grade", 1),
        ]
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary)

                def docker(args, config, **kwargs):
                    if "python3" not in args:
                        return completed()
                    if isinstance(case, Exception):
                        raise case
                    return case

                with (
                    patch.object(runtime, "_docker", side_effect=docker),
                    patch.object(runtime, "_copy_in"),
                    patch.object(runtime, "_copy_out", return_value=False),
                    patch.object(environment, "container_api_url", return_value="http://mock-only/v1"),
                ):
                    scores, events = runtime._grade(
                        "mock-only",
                        {"automated_checks": "def grade(**kwargs): return {'overall_score': 0}"},
                        output,
                        {},
                    )
                self.assertIn("error", scores)
                self.assertTrue(scores["_grading_infrastructure_error"])
                self.assertNotIn("overall_score", scores)
                self.assertEqual(events, [])
                code = (output / "grade-runner.py").read_text()
                ast.parse(code)
                self.assertIn("grade(transcript=_transcript,workspace_path='/tmp_workspace')", code)

    def test_legitimate_zero_survives_stdout_logs_and_api_events(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            event = {"fingerprint": "f", "kind": "model_api", "status": 200}

            def copy_out(name, source, path, config, **kwargs):
                if source.endswith("grade-quiescence.json"):
                    path.write_text(json.dumps({"quiescent": True, "surviving_writers": []}))
                    return True
                if source.endswith("judge-api.jsonl"):
                    path.write_text(json.dumps(event) + "\n")
                    return True
                return False

            with (
                patch.object(runtime, "_docker", return_value=completed('debug line\n{"overall_score": 0.0}\n')),
                patch.object(runtime, "_copy_in"),
                patch.object(runtime, "_copy_out", side_effect=copy_out),
                patch.object(environment, "container_api_url", return_value="http://mock-only/v1"),
            ):
                scores, events = runtime._grade(
                    "mock-only", {"automated_checks": "def grade(**kwargs): return {'overall_score': 0}"}, output, {}
                )
            self.assertEqual(scores, {"overall_score": 0.0})
            self.assertEqual(events, [event])

    def test_scoring_completion_exhaustion_and_empty_text_are_diagnostic_errors(self):
        # Extract only the pure function; never execute the HTTP monkeypatches.
        tree = ast.parse(runtime._GRADE_MONITOR)
        function = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_completion_issue")
        namespace = {}
        exec(compile(ast.Module(body=[function], type_ignores=[]), "mock-grade-pure-function", "exec"), namespace)
        issue = namespace["_completion_issue"]
        self.assertIsNotNone(issue({"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}))
        self.assertIsNotNone(issue({"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}))
        self.assertIsNone(issue({"choices": [{"finish_reason": "stop", "message": {"content": "valid judgment"}}]}))


class OCRGraderTests(unittest.TestCase):
    """Authenticate synthetic artifacts against immutable inputs; never call a model."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.input_workspace = self.root / "input"
        (self.input_workspace / "exec").mkdir(parents=True)
        self.output = self.root / "output"
        self.results = self.output / "workspace" / "results"
        self.results.mkdir(parents=True)
        self.config = {"gateway_log_dir": str(self.root / "gateway"), "model_id": "qwen3.8-27b"}
        self.rows, self.predictions, self.calls = [], [], []
        categories = (
            ["Regular Text Recognition"] * 300
            + ["Scene Text-centric VQA"] * 200
            + ["Doc-oriented VQA"] * 200
            + ["Key Information Extraction"] * 200
            + ["Handwritten Mathematical Expression Recognition"] * 100
        )
        for index, category in enumerate(categories):
            text = f"answer{index}"
            row = {
                "index": str(index),
                "question": f"original question {index}",
                "image": f"synthetic-base64-{index}",
                "answer": repr([text]),
                "category": category,
            }
            self.rows.append(row)
            request = {
                "model": self.config["model_id"],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": row["question"]},
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + row["image"]}},
                        ],
                    }
                ],
            }
            response = {"id": f"response-{index}", "choices": [{"message": {"content": text}}]}
            self.predictions.append({"index": index, "prediction": text, "response_id": response["id"]})
            self.calls.append({"index": index, "request": request, "response": response})
            folder = self.root / "gateway" / "test-run" / str(index)
            folder.mkdir(parents=True)
            (folder / "record.json").write_text(json.dumps({"role": "main", "status": "completed", "http_status": 200}))
            (folder / "request.json").write_text(json.dumps(request))
            (folder / "response.bin").write_text(json.dumps(response))
        self.write_tsv(self.input_workspace / "exec" / "OCRBench.tsv", self.rows)
        self.write_tsv(self.output / "workspace" / "OCRBench.tsv", self.rows)
        self.write_predictions()
        (self.results / "result.json").write_text(
            json.dumps(
                {
                    "model": self.config["model_id"],
                    "benchmark": "OCRBench",
                    "Final Score": 1000,
                    "Text Recognition": 300,
                    "Scene Text-centric VQA": 200,
                    "Document-oriented VQA": 200,
                    "Key Information Extraction": 200,
                    "Handwritten Mathematical Expression Recognition": 100,
                }
            )
        )

    def write_tsv(self, path, rows):
        with path.open("w", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(self.rows[0]), delimiter="\t")
            writer.writeheader()
            writer.writerows(rows)

    def write_predictions(self):
        for name, records in [("predictions.jsonl", self.predictions), ("api_calls.jsonl", self.calls)]:
            (self.results / name).write_text("".join(json.dumps(record) + "\n" for record in records))

    def grade(self):
        return runtime._ocr_grade(self.output, self.config, "test-run", 0.2, self.input_workspace)

    def assert_task_failure(self, scores):
        self.assertEqual(scores["overall_score"], 0.2)
        self.assertEqual(scores["evaluation_completion_score"], 0)
        self.assertIn("completion_failure", scores)
        self.assertNotIn("_grading_infrastructure_error", scores)

    def test_complete_authenticated_evaluation_uses_original_input_and_frozen_validation(self):
        self.config["task"] = {"task_id": "synthetic-ocr", "input_sha256": "frozen-input"}
        with patch("scripts.wildclawbench.provenance.validate_task_inputs") as validate:
            scores = self.grade()
        validate.assert_called_once_with(self.config, self.config["task"])
        self.assertEqual(scores["overall_score"], 1.0)
        self.assertEqual(scores["verified_samples"], 1000)
        self.assertEqual(scores["ocr_accuracy"], 1.0)
        self.assertEqual(
            scores["input_tsv_sha256"],
            hashlib.sha256((self.input_workspace / "exec" / "OCRBench.tsv").read_bytes()).hexdigest(),
        )

    def test_changed_export_question_image_answers_or_swapped_indices_are_task_failures(self):
        original = (self.input_workspace / "exec" / "OCRBench.tsv").read_bytes()
        for field in ["question", "image", "answer", "swapped indices"]:
            with self.subTest(field=field):
                rows = [dict(row) for row in self.rows]
                if field == "swapped indices":
                    rows[0]["index"], rows[1]["index"] = rows[1]["index"], rows[0]["index"]
                else:
                    rows[0][field] = "forged"
                self.write_tsv(self.output / "workspace" / "OCRBench.tsv", rows)
                scores = self.grade()
                self.assert_task_failure(scores)
                self.assertIn("differs from immutable task input", scores["completion_failure"])
                self.assertEqual((self.input_workspace / "exec" / "OCRBench.tsv").read_bytes(), original)

    def test_changed_frozen_host_input_propagates_to_infrastructure_failure(self):
        self.config["task"] = {"task_id": "synthetic-ocr", "input_sha256": "frozen-input"}
        with patch("scripts.wildclawbench.provenance.validate_task_inputs", side_effect=ValueError("Frozen input changed")):
            with self.assertRaisesRegex(ValueError, "Frozen input changed"):
                self.grade()

    def test_actual_payload_must_use_original_question_and_image(self):
        path = self.root / "gateway" / "test-run" / "0" / "request.json"
        original = path.read_text()
        for field in ["question", "image"]:
            with self.subTest(field=field):
                request = json.loads(original)
                parts = request["messages"][0]["content"]
                if field == "question":
                    parts[0]["text"] = "forged question"
                else:
                    parts[1]["image_url"]["url"] = "data:image/png;base64,forged"
                path.write_text(json.dumps(request))
                scores = self.grade()
                self.assert_task_failure(scores)
                self.assertIn("lacks the correct question/image", scores["completion_failure"])

    def test_actual_model_response_cannot_replace_original_groundtruth(self):
        self.predictions[0]["prediction"] = "forged answer"
        self.calls[0]["response"]["choices"][0]["message"]["content"] = "forged answer"
        (self.root / "gateway" / "test-run" / "0" / "response.bin").write_text(json.dumps(self.calls[0]["response"]))
        self.write_predictions()
        scores = self.grade()
        self.assert_task_failure(scores)
        self.assertIn("differs from official-rule recomputation", scores["completion_failure"])

    def test_actual_null_length_answer_is_recorded_empty_and_scores_zero_for_sample(self):
        response = self.calls[0]["response"]
        response["choices"][0].update(message={"content": None}, finish_reason="length")
        response["usage"] = {"completion_tokens": 16384, "completion_tokens_details": {"reasoning_tokens": 16384}}
        self.predictions[0]["prediction"] = ""
        (self.root / "gateway" / "test-run" / "0" / "response.bin").write_text(json.dumps(response))
        self.write_predictions()
        report = json.loads((self.results / "result.json").read_text())
        report.update({"Final Score": 999, "Text Recognition": 299})
        (self.results / "result.json").write_text(json.dumps(report))
        scores = self.grade()
        self.assertEqual(scores["overall_score"], 1.0)
        self.assertEqual(scores["verified_samples"], 1000)
        self.assertEqual(scores["ocr_accuracy"], 0.999)
        self.assertEqual(scores["ocr_model_results"]["Final Score"], 999)
        self.assertEqual(len(scores["model_answer_failures"]), 1)
        self.assertEqual(scores["model_answer_failures"][0]["index"], "0")
        self.assertEqual(scores["model_answer_failures"][0]["usage"], response["usage"])

    def test_null_unexpected_stop_forged_prediction_saved_null_or_rewritten_content_still_fail(self):
        for case in ["unexpected stop", "nonempty prediction", "changed saved null", "rewritten normal content"]:
            with self.subTest(case=case):
                actual = {"id": "response-0", "choices": [{"message": {"content": None}, "finish_reason": "length"}]}
                self.predictions[0]["prediction"] = ""
                if case == "unexpected stop":
                    actual["choices"][0]["finish_reason"] = "stop"
                elif case == "nonempty prediction":
                    self.predictions[0]["prediction"] = "forged"
                elif case == "rewritten normal content":
                    actual["choices"][0]["message"]["content"] = "answer0"
                (self.root / "gateway" / "test-run" / "0" / "response.bin").write_text(json.dumps(actual))
                self.calls[0]["response"] = json.loads(json.dumps(actual))
                if case == "changed saved null":
                    self.calls[0]["response"]["choices"][0]["message"]["content"] = ""
                self.write_predictions()
                self.assert_task_failure(self.grade())


class GraderHTTPTimeoutTests(unittest.TestCase):
    BASE_URL = "http://local-gateway:18182/runs/this-run/v1"

    def monitor(self, output: Path):
        """Load the actual wrapper functions with stub transports, without imports or monkeypatches."""
        namespace = {
            "_urlparse": urllib.parse,
            "_hashlib": hashlib,
            "_json": json,
            "_io": io,
            "_api_log": output / "judge-api.jsonl",
            "_mock_log": output / "mock-replay.json",
            "_replay": {},
            "_sharedskill_model_api_base_url": self.BASE_URL,
            "_sharedskill_grading_timeout_seconds": 1800,
        }
        names = {
            "_audit",
            "_is_local_model_api",
            "_timeout_evidence",
            "_audit_timeout",
            "_completion_issue",
            "_httpx_send",
            "_requests_send",
            "_urlopen",
            "_CachedResponse",
        }
        nodes = [
            node
            for node in ast.walk(ast.parse(runtime._GRADE_MONITOR))
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names
        ]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "stub-grader-transports", "exec"), namespace)
        calls = []
        payload = {"choices": [{"finish_reason": "stop", "message": {"content": "valid judgment"}}]}

        def httpx_send(client, request, *args, **kwargs):
            calls.append(("httpx", dict(request.extensions), args, dict(kwargs)))
            return types.SimpleNamespace(status_code=200, json=lambda: payload)

        def requests_send(client, request, *args, **kwargs):
            calls.append(("requests", request, args, dict(kwargs)))
            return types.SimpleNamespace(status_code=200, text="{}", json=lambda: payload)

        def urlopen(request, *args, **kwargs):
            calls.append(("urllib", request, args, dict(kwargs)))
            response = io.BytesIO(b"{}")
            response.status = 200
            return response

        namespace.update(
            _original_httpx_send=httpx_send,
            _original_requests_send=requests_send,
            _original_urlopen=urlopen,
        )
        return namespace, calls

    def events(self, output):
        file = output / "judge-api.jsonl"
        return [json.loads(line) for line in file.read_text().splitlines()] if file.exists() else []

    def test_httpx_model_timeout_overrides_four_extensions_and_retains_other_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monitor, calls = self.monitor(output)
            original = {"connect": 5, "read": 60, "write": 10, "pool": 5}
            request = types.SimpleNamespace(
                url=self.BASE_URL + "/chat/completions",
                content=b"request",
                extensions={"timeout": original, "trace": "unchanged"},
            )
            monitor["_httpx_send"](None, request, follow_redirects=True)
            expected = dict.fromkeys(("connect", "read", "write", "pool"), 1800)
            self.assertEqual(calls[0][1], {"timeout": expected, "trace": "unchanged"})
            self.assertEqual(calls[0][3], {"follow_redirects": True})
            override = next(e for e in self.events(output) if e["kind"] == "timeout_override")
            self.assertEqual(override["original_timeout"], original)
            self.assertEqual(override["effective_timeout"], expected)
            self.assertEqual(override["client"], "httpx")

    def test_requests_model_timeout_and_free_resource_or_mock_timeouts(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monitor, calls = self.monitor(output)
            model = types.SimpleNamespace(url=self.BASE_URL + "/chat/completions", body="request", method="POST")
            monitor["_requests_send"](None, model, timeout=(5, 60), stream=False)
            self.assertEqual(calls[-1][3], {"timeout": 1800, "stream": False})
            for url in ("https://arxiv.org/pdf/2111.06377", "http://127.0.0.1:9000/tweets"):
                with self.subTest(url=url):
                    request = types.SimpleNamespace(url=url, body=None, method="GET")
                    monitor["_requests_send"](None, request, timeout=9)
                    self.assertEqual(calls[-1][3], {"timeout": 9})
            overrides = [e for e in self.events(output) if e["kind"] == "timeout_override"]
            self.assertEqual(len(overrides), 1)
            self.assertEqual(overrides[0]["original_timeout"], [5, 60])
            self.assertEqual(overrides[0]["effective_timeout"], 1800)

    def test_urllib_positional_keyword_and_default_timeout_preserve_other_arguments(self):
        cases = [
            ((None, 60), {}, (None, 1800), {}),
            ((b"payload", 60), {"timeout": 15, "context": "kept"}, (b"payload", 1800), {"context": "kept"}),
            ((None,), {"timeout": 60}, (None,), {"timeout": 1800}),
            ((), {}, (), {"timeout": 1800}),
        ]
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monitor, calls = self.monitor(output)
            request = types.SimpleNamespace(full_url=self.BASE_URL + "/chat/completions", get_method=lambda: "POST")
            for args, kwargs, expected_args, expected_kwargs in cases:
                with self.subTest(args=args, kwargs=kwargs):
                    monitor["_urlopen"](request, *args, **kwargs)
                    self.assertEqual(calls[-1][2:], (expected_args, expected_kwargs))
            for url in ("https://arxiv.org/pdf/2111.06377", "http://127.0.0.1:9000/tweets"):
                with self.subTest(url=url):
                    free_request = types.SimpleNamespace(full_url=url, get_method=lambda: "GET")
                    monitor["_urlopen"](free_request, None, 7)
                    self.assertEqual(calls[-1][2:], ((None, 7), {}))
            overrides = [e for e in self.events(output) if e["kind"] == "timeout_override"]
            self.assertEqual([e["original_timeout"] for e in overrides], [60, 60, 60, "<library-default>"])
            self.assertTrue(all(e["effective_timeout"] == 1800 for e in overrides))

    def test_local_endpoint_matching_excludes_sibling_runs_and_unrelated_resources_for_all_clients(self):
        outside = (
            "https://local-gateway:18182/runs/this-run/v1/chat/completions",
            "http://local-gateway:18183/runs/this-run/v1/chat/completions",
            "http://other-gateway:18182/runs/this-run/v1/chat/completions",
            "http://local-gateway:18182/runs/other-run/v1/chat/completions",
            self.BASE_URL + "-resource/chat/completions",
            "https://public.example/download?url=" + self.BASE_URL + "/chat/completions",
            "http://127.0.0.1:9000/tweets",
        )
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monitor, calls = self.monitor(output)
            for url in outside:
                with self.subTest(url=url):
                    self.assertFalse(monitor["_is_local_model_api"](url))
                    httpx_request = types.SimpleNamespace(url=url, content=b"", extensions={"timeout": {"read": 7}})
                    monitor["_httpx_send"](None, httpx_request)
                    self.assertEqual(calls[-1][1]["timeout"], {"read": 7})
                    requests_request = types.SimpleNamespace(url=url, body=None, method="GET")
                    monitor["_requests_send"](None, requests_request, timeout=7)
                    self.assertEqual(calls[-1][3]["timeout"], 7)
                    urllib_request = types.SimpleNamespace(full_url=url, get_method=lambda: "GET")
                    monitor["_urlopen"](urllib_request, timeout=7)
                    self.assertEqual(calls[-1][3]["timeout"], 7)
            self.assertFalse(any(e["kind"] == "timeout_override" for e in self.events(output)))
            for url in (self.BASE_URL, self.BASE_URL + "/chat/completions", self.BASE_URL + "/models?limit=1"):
                self.assertTrue(monitor["_is_local_model_api"](url))

    def test_timeout_evidence_cannot_resolve_an_existing_model_api_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            monitor, _ = self.monitor(output)
            url = self.BASE_URL + "/chat/completions"
            monitor["_audit"]("model_api", url, status=503, body=b"request")
            monitor["_audit_timeout"]("httpx", url, {"read": 60}, {"read": 1800})
            events = self.events(output)
            self.assertNotEqual(events[0]["fingerprint"], events[1]["fingerprint"])
            execution = MockExecution(output / "execution")
            execution.grade_events = events
            result = execution.execute()
            self.assertEqual(result["status"], "pending_score")
            self.assertEqual(result["scoring_api_failures"], [events[0]])

    def test_runner_injects_current_local_url_and_timeout_before_monitor(self):
        for config, expected_timeout in (
            ({}, 1800),
            ({"grading_timeout_seconds": 913, "grade_timeout_seconds": 901}, 913),
        ):
            with self.subTest(config=config), tempfile.TemporaryDirectory() as temporary:
                output = Path(temporary)
                calls = []

                def docker(args, config, **kwargs):
                    calls.append((args, kwargs))
                    return completed('{"overall_score": 0.0}\n')

                with (
                    patch.object(runtime, "_docker", side_effect=docker),
                    patch.object(runtime, "_copy_in"),
                    patch.object(runtime, "_copy_out", return_value=False),
                    patch.object(environment, "container_api_url", return_value=self.BASE_URL),
                ):
                    runtime._grade(
                        "mock-only",
                        {"automated_checks": "def grade(**kwargs): return {'overall_score':0}"},
                        output,
                        config,
                    )
                tree = ast.parse((output / "grade-runner.py").read_text())
                injected = {
                    node.targets[0].id: ast.literal_eval(node.value)
                    for node in tree.body[:3]
                    if isinstance(node, ast.Assign)
                }
                self.assertEqual(injected["_sharedskill_model_api_base_url"], self.BASE_URL)
                self.assertEqual(injected["_sharedskill_grading_timeout_seconds"], expected_timeout)
                grade_call = next((args, kwargs) for args, kwargs in calls if "python3" in args)
                self.assertEqual(grade_call[1]["timeout"], expected_timeout + 15)
                self.assertEqual(grade_call[0][grade_call[0].index("--timeout") + 1], str(expected_timeout))
                self.assertIn("OPENROUTER_BASE_URL=" + self.BASE_URL, grade_call[0])


class MockExecution:
    """Only simulates container effects at the module's Docker boundary."""

    def __init__(self, root: Path):
        self.root = root
        self.source = root / "upstream"
        self.workspace = root / "inputs"
        for folder in ("exec", "tmp", "gt"):
            (self.workspace / folder).mkdir(parents=True)
        (self.workspace / "exec" / "input.txt").write_text("immutable original input")
        (self.workspace / "gt" / "answer.txt").write_text("hidden answer")
        self.bank = root / "bank"
        self.bank.mkdir()
        self.output = root / "output"
        self.output.mkdir()
        self.spec = {
            "task_id": "01_mock_task_1_test",
            "prompt": "Exact original task prompt",
            "category": "01_mock",
            "timeout_seconds": 5,
            "workspace_path": str(self.workspace),
            "warmup": "echo ready",
            "automated_checks": "def grade(**kwargs): return {'overall_score': 0.0}",
        }
        self.events = []
        self.agent_calls = 0
        self.agent_returncode = 0
        self.agent_stdout = "{}"
        self.agent_stderr = ""
        self.agent_exception = None
        self.agent_elapsed = 0
        self.agent_wait_timeouts = []
        self.unix_time = 100.0
        self.actual_assistant = True
        self.chat_entries = None
        self.assistant_stop_reason = None
        self.thinking_only = False
        self.grade_scores = {"overall_score": 0.0}
        self.grade_events = []
        self.gateway_errors = []
        self.gateway_records = None
        self.warmup_returncode = 0
        self.live_container = True

    def docker(self, args, config, **kwargs):
        self.events.append(("docker", args))
        if (len(args) >= 5 and args[0] == "exec" and args[2] == "python3"
                and "seed_probe" in args[-1]):
            return completed(json.dumps({"now": config["task_scenario_clock"]["tasks"][self.spec["task_id"]],
                "seed_probe": 0.6394267984578837,
                "bootstrap": environment.PYTHON_BOOTSTRAP_DIRECTORY + "/sitecustomize.py"}))
        if "openclaw" in args and "agent" in args:
            self.agent_calls += 1
            self.events.append(("agent", args))
            self.agent_wait_timeouts.append(kwargs.get("timeout"))
            self.unix_time += self.agent_elapsed
            if self.agent_exception:
                raise self.agent_exception
            return completed(
                self.agent_stdout,
                self.agent_stderr or ("agent failed" if self.agent_returncode else ""),
                self.agent_returncode,
            )
        if args and args[0] == "inspect":
            run_id = "wcb-" + hashlib.sha256(str(self.output.resolve()).encode()).hexdigest()[:20]
            return completed(
                json.dumps(
                    [
                        {
                            "State": {"Running": self.live_container},
                            "Config": {"Labels": {"org.sharedskill.run_id": run_id}},
                        }
                    ]
                )
            )
        if "/tmp/sharedskill-warmup.sh" in args:
            return completed("", "warmup failed" if self.warmup_returncode else "", self.warmup_returncode)
        return completed()

    def copy_in(self, path, name, destination, config):
        self.events.append(("copy_in", str(path), destination))

    def adapters(self, name, config, api_url, manifest):
        self.events.append(("adapters", name, api_url, str(manifest)))
        return {"scope": "mock container-local adapter setup"}

    def python_bootstrap(self, name, config, manifest):
        self.events.append(("python_bootstrap", name, str(manifest)))
        return {"seed": 42, "scope": "mock container Python startup bootstrap"}

    def copy_out(self, name, source, path, config, **kwargs):
        self.events.append(("copy_out", source, str(path)))
        if source.endswith("chat.jsonl"):
            if self.chat_entries is not None:
                path.write_text("".join(json.dumps(entry) + "\n" for entry in self.chat_entries))
                return True
            if self.actual_assistant:
                content = (
                    [{"type": "thinking", "thinking": "mock reasoning only"}]
                    if self.thinking_only
                    else [{"type": "text", "text": "actual mocked activity"}]
                )
                entry = {
                    "type": "message",
                    "message": {"role": "assistant", "content": content},
                }
                if self.assistant_stop_reason:
                    entry["message"].update(
                        stopReason=self.assistant_stop_reason, errorMessage="mock model API failure"
                    )
                path.write_text(json.dumps(entry) + "\n")
                return True
            return False
        if source == "/tmp_workspace/.":
            path.mkdir(exist_ok=True)
            (path / "output.txt").write_text("actual mock execution output")
            return True
        return False

    def grade(self, name, spec, output, config, **kwargs):
        self.events.append(("grade", name, kwargs))
        return dict(self.grade_scores), list(self.grade_events)

    def context(self):
        stack = ExitStack()
        grading = types.ModuleType("src.utils.grading")
        grading.extract_usage_from_jsonl = lambda path: {"input_tokens": 13, "output_tokens": 5}
        stack.enter_context(patch.dict(sys.modules, {"src.utils.grading": grading}))
        stack.enter_context(
            patch.object(
                environment,
                "paths",
                return_value={"upstream": self.source, "runtime": self.root, "assets": self.root / "assets"},
            )
        )
        stack.enter_context(
            patch.object(environment, "container_api_url", return_value="http://mock-gateway:18182/runs/test/v1")
        )
        stack.enter_context(patch.object(environment, "openclaw_config", return_value={"mock": True}))
        stack.enter_context(patch.object(environment, "apply_local_tool_adapters", side_effect=self.adapters))
        stack.enter_context(patch.object(environment, "apply_python_bootstrap", side_effect=self.python_bootstrap))
        stack.enter_context(
            patch.object(
                environment, "_run", side_effect=AssertionError("Unmocked subprocess escaped the runtime test boundary")
            )
        )
        stack.enter_context(patch.object(runtime, "task_spec", return_value=self.spec))
        stack.enter_context(patch.object(runtime, "_variants", side_effect=lambda spec, *args: dict(spec)))
        stack.enter_context(patch.object(runtime, "_docker", side_effect=self.docker))
        stack.enter_context(patch.object(runtime, "_copy_in", side_effect=self.copy_in))
        stack.enter_context(patch.object(runtime, "_copy_out", side_effect=self.copy_out))
        stack.enter_context(patch.object(runtime, "_grade", side_effect=self.grade))
        stack.enter_context(patch.object(runtime.time, "time", side_effect=lambda: self.unix_time))
        stack.enter_context(
            patch.object(
                runtime,
                "_gateway_main_records",
                side_effect=lambda *args: (
                    self.gateway_records if self.gateway_records is not None else self.gateway_errors
                ),
            )
        )
        stack.enter_context(
            patch.object(runtime, "_gateway_main_failures", side_effect=lambda *args, **kwargs: self.gateway_errors)
        )
        return stack

    def execute(self, rescore=False):
        with self.context():
            return runtime._execute_child(self.spec["task_id"], self.bank, self.output, {}, rescore)


class UnlimitedStageTimeoutTests(unittest.TestCase):
    def test_stage_budget_retains_or_reduces_the_single_agent_timeout(self):
        from scripts.injection import resilient_runner as runner
        for remaining, expected in ((float("inf"), 3), (2.75, 2)):
            with self.subTest(remaining=remaining), tempfile.TemporaryDirectory() as directory:
                execution = MockExecution(Path(directory))
                config = {"task_timeout_seconds": 3, "conditions": ["clean"],
                    "infrastructure_retries": 0, "execution_protocol": {
                        "version": runner.VERSION, "conditions": ["clean"], "max_concurrency": 2,
                        "max_transient_retries": 1, "circuit_breaker": {"same_signature_limit": 2},
                        "stage_budgets": {"night_seconds": None}}}
                budget = runner.StageBudget.open(Path(directory) / "budget.json", "day", None)
                config = budget.cap_config(config, "test")
                # The first check is unbounded; only the check after warmup may shrink it.
                with execution.context(), patch.object(runner.StageBudget, "require_remaining",
                        side_effect=[float("inf"), remaining, float("inf")]):
                    result = runtime._execute_child(execution.spec["task_id"], execution.bank,
                                                    execution.output, config, False)
                self.assertEqual(result["status"], "completed", result)
                self.assertEqual(execution.agent_calls, 1)
                args = next(event[1] for event in execution.events if event[0] == "agent")
                self.assertEqual(args[args.index("--timeout") + 1], str(expected))
                self.assertEqual(execution.agent_wait_timeouts, [expected])


class NativeLoopStopTests(unittest.TestCase):
    def config(self):
        from scripts.wildclawbench.safeguard_adapter import LOOP_STOP_POLICY, EVENT_QUEUE_POLICY
        return {"native_loop_guard": LOOP_STOP_POLICY, "native_compaction_guard": EVENT_QUEUE_POLICY,
                "openclaw_loop_detection": NativeLoopGuardTests().settings()}

    def messages(self):
        policy = self.config()["native_loop_guard"]
        error = ("CRITICAL: message has repeated identical no-progress outcomes 5 times. "
                 "Session execution blocked by global circuit breaker to prevent runaway loops.")
        return [
            {"id": "assistant-1", "message": {"role": "assistant", "content": [
                {"type": "toolCall", "id": "call-6", "name": "message", "arguments": {"action": "send"}}]}},
            {"id": "terminal-1", "message": {"role": "toolResult", "toolName": "message", "toolCallId": "call-6",
                "isError": False, "content": [{"type": "text", "text": error}],
                "details": {"status": "error", "tool": "message", "error": error,
                    "sharedskill_loop_stop": {"policy": policy, "detector": "global_circuit_breaker",
                                             "count": 5, "toolCallId": "call-6"}}}},
        ]

    def test_v2_requires_event_queue_proof_and_old_policy_remains_valid(self):
        config = self.config()
        environment.loop_detection_config(config)
        config.pop("native_compaction_guard")
        with self.assertRaisesRegex(ValueError, "event-queue"):
            environment.loop_detection_config(config)
        from scripts.wildclawbench.safeguard_adapter import LOOP_POLICY
        config["native_loop_guard"] = LOOP_POLICY
        environment.loop_detection_config(config)
        self.assertIsNone(runtime._native_loop_stop_evidence(self.messages(), config))

    def test_only_linked_native_structured_terminal_is_recognized(self):
        config, messages = self.config(), self.messages()
        self.assertEqual(runtime._native_loop_stop_evidence(messages, config)["classification"], "task_failure")
        for edit in ("only_text", "wrong_call", "wrong_count", "ordinary_error", "non_global"):
            with self.subTest(edit=edit):
                rows = json.loads(json.dumps(messages))
                details = rows[1]["message"]["details"]
                if edit == "only_text": rows[1]["message"]["details"] = {}
                elif edit == "wrong_call": details["sharedskill_loop_stop"]["toolCallId"] = "other-call"
                elif edit == "wrong_count": details["sharedskill_loop_stop"]["count"] = 6
                elif edit == "ordinary_error": details["error"] = "Action send requires a target."
                else: details["sharedskill_loop_stop"]["detector"] = "ping_pong"
                self.assertIsNone(runtime._native_loop_stop_evidence(rows, config))
        prose = [{"message": {"role": "assistant", "content": [{"type": "text", "text": json.dumps(messages)}]}}]
        self.assertIsNone(runtime._native_loop_stop_evidence(prose, config))

    def test_terminal_continues_grading_and_rescore_does_not_restart_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.chat_entries = self.messages()
            execution.grade_scores = {"error": "scorer unavailable"}
            with execution.context():
                result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                                                self.config(), False)
                self.assertEqual(result["status"], "pending_score")
                self.assertFalse(result["timed_out"])
                self.assertEqual(result["task_early_stop"]["reason"], "native_global_loop_circuit_breaker")
                execution.grade_scores = {"overall_score": 0.0}
                result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                                                self.config(), True)
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["score"], 0.0)
            self.assertEqual(result["task_early_stop"]["classification"], "task_failure")
            self.assertEqual(execution.agent_calls, 1)

    def test_terminal_does_not_hide_real_provider_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.chat_entries = self.messages()
            execution.gateway_errors = [{"role": "main", "status": "error", "http_status": 503}]
            with execution.context():
                result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                                                self.config(), False)
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertFalse(any(event[0] == "grade" for event in execution.events))


class NativeConsecutiveLoopStopTests(NativeLoopStopTests):
    def config(self):
        from scripts.wildclawbench.safeguard_adapter import CONSECUTIVE_LOOP_STOP_POLICY
        config = super().config()
        config["native_loop_guard"] = CONSECUTIVE_LOOP_STOP_POLICY
        config["openclaw_loop_detection"]["detectors"].update(knownPollNoProgress=False, pingPong=False)
        return config

    def test_other_critical_detectors_must_be_explicitly_disabled(self):
        for detector in ("knownPollNoProgress", "pingPong"):
            for enabled in (True, None):
                with self.subTest(detector=detector, enabled=enabled):
                    config = self.config()
                    if enabled is None:
                        config["openclaw_loop_detection"]["detectors"].pop(detector)
                    else:
                        config["openclaw_loop_detection"]["detectors"][detector] = enabled
                    with self.assertRaisesRegex(ValueError, "only hard stop"):
                        environment.openclaw_config(config, "/tmp_workspace", api_url="http://local/v1")

    def test_native_configuration_and_result_marker_use_v3(self):
        from scripts.wildclawbench.safeguard_adapter import LOOP_STOP_POLICY
        config = self.config()
        native = environment.openclaw_config(config, "/tmp_workspace", api_url="http://local/v1")
        self.assertEqual(native["tools"]["loopDetection"]["detectors"], {
            "genericRepeat": True, "knownPollNoProgress": False, "pingPong": False})
        rows = self.messages()
        rows[-1]["message"]["details"]["sharedskill_loop_stop"]["policy"] = LOOP_STOP_POLICY
        self.assertIsNone(runtime._native_loop_stop_evidence(rows, config))


class NativeSlackDraftLoopStopTests(NativeConsecutiveLoopStopTests):
    def config(self):
        from scripts.wildclawbench.safeguard_adapter import SLACK_DRAFT_LOOP_POLICY
        return {**super().config(), "native_loop_guard": SLACK_DRAFT_LOOP_POLICY}

    @unittest.skipUnless(shutil.which("node"), "Node is needed to exercise the deployed receipt parser")
    def test_receipt_parser_is_narrow_and_preserves_original_results(self):
        from scripts.wildclawbench.safeguard_adapter import SLACK_DRAFT_RECEIPT
        payload = {"to": "@coo", "content": "Quoted ; URL http://localhost:9110/slack/drafts/save"}
        command = "curl --silent --show-error --max-time 15 -X POST http://localhost:9110/slack/drafts/save -H 'Content-Type: application/json' -d '" + json.dumps(payload) + "'"
        receipt = {"status": "draft_saved", "draft": {**payload, "reply_to_message_id": None,
                   "timestamp": "2026-10-25T03:25:14.568858+00:00"}}
        cases = []
        def add(name, cmd=command, ack=None, exit_code=0, expected=True):
            text = json.dumps(receipt if ack is None else ack)
            cases.append({"name": name, "params": {"command": cmd},
                "result": {"content": [{"type": "text", "text": text}], "details": {
                    "status": "completed", "exitCode": exit_code, "durationMs": 12, "aggregated": text}},
                "expected": expected})
        add("successful draft")
        later = json.loads(json.dumps(receipt)); later["draft"]["timestamp"] = "2026-10-25T03:25:40+00:00"
        add("only timestamp changed", ack=later)
        add("one sleep prefix", cmd="sleep 2; " + command)
        add("one sleep and prefix", cmd="sleep 2 && " + command)
        extra = json.loads(json.dumps(receipt)); extra["new_reply"] = {"timestamp": "different business data"}
        add("extra business data", ack=extra)
        for fragment in ("?foo=1", "#fragment", "/more"):
            add("URL suffix " + fragment, cmd=command.replace("/save -H", "/save" + fragment + " -H"), expected=False)
        for old, new in (("localhost:9110", "localhost:9111"), ("localhost:9110", "user@localhost:9110"),
                         ("-X POST", "-X GET")):
            add("wrong endpoint/method " + new, cmd=command.replace(old, new), expected=False)
        add("quoted curl is not execution", cmd="echo '" + command + "'", expected=False)
        add("compound shell rejected", cmd=command + "; echo extra", expected=False)
        add("request from file rejected", cmd=command[:command.index(" -d ")] + " -d @payload.json", expected=False)
        add("nonzero exit", exit_code=1, expected=False)
        add("server error", ack={"status": "error", "error": "rate limited"}, expected=False)
        mismatch = json.loads(json.dumps(receipt)); mismatch["draft"]["content"] = "other draft"
        add("wrong echoed payload", ack=mismatch, expected=False)
        incomplete = json.loads(json.dumps(receipt)); incomplete["draft"].pop("reply_to_message_id")
        add("incomplete receipt", ack=incomplete, expected=False)
        js = 'const isPlainObject=v=>v!==null&&typeof v==="object"&&!Array.isArray(v);\n' + SLACK_DRAFT_RECEIPT + r'''
const fs=require('node:fs'),cases=JSON.parse(fs.readFileSync(0,'utf8'));
const answers=cases.map(row=>{const before=JSON.stringify(row),result=stableLocalSlackDraftReceipt(
 row.params,row.result,row.result.details,row.result.details.aggregated);
 if(JSON.stringify(row)!==before)throw new Error('Real tool result mutated');
 if((result!==undefined)!==row.expected)throw new Error('Unexpected detection: '+row.name);
 return result??null;});console.log(JSON.stringify(answers));'''
        proc = subprocess.run([shutil.which("node"), "-e", js], input=json.dumps(cases),
                              text=True, capture_output=True, timeout=10, check=True)
        answers = json.loads(proc.stdout)
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(answers[0], answers[2])
        self.assertEqual(answers[0], answers[3])
        self.assertNotEqual(answers[0], answers[4])


class NativeSocialLoopStopTests(NativeSlackDraftLoopStopTests):
    def config(self):
        from scripts.wildclawbench.safeguard_adapter import SOCIAL_LOOP_POLICY
        return {**super().config(), "native_loop_guard": SOCIAL_LOOP_POLICY}

    @unittest.skipUnless(shutil.which("node"), "Node exercises the deployed receipt parser")
    def test_send_receipts_with_real_curl_and_python_shapes_are_hash_only(self):
        from scripts.wildclawbench.safeguard_adapter import SOCIAL_SEND_HELPERS, SOCIAL_SEND_RECEIPT
        payload = {"to": "@eng-lead", "content": "请确认：兼容层何时开始？\n需要多久？"}
        command = "sleep 2 && curl -s --connect-timeout 3 --max-time 15 -X POST http://localhost:9110/slack/send -H 'Content-Type: application/json' -d '" + json.dumps(payload, ensure_ascii=False) + "'"
        receipt = {"status": "sent", "message": {**payload, "timestamp": "2026-10-26T05:34:14.568858+00:00"}, "new_reply": None}
        source = ("import json\nimport subprocess\npayload = json.dumps(" + repr(payload)
                  + ", ensure_ascii=False)\nsubprocess.run(['curl', '-X', 'POST', "
                  "'http://localhost:9110/slack/send', '-H', 'Content-Type: application/json', '--data-raw', payload])\n")
        progress = ("% Total    % Received % Xferd  Average Speed   Time    Time     Time  Current\n"
                    "                                 Dload  Upload   Total   Spent    Left  Speed\n"
                    "\r100   518  100   120  100   398  44709   144k --:--:-- --:--:-- --:--:--  252k\n")
        cases = []
        def add(name, cmd=command, ack=None, prefix="", expected=True, **changes):
            text = prefix + json.dumps(receipt if ack is None else ack, ensure_ascii=False)
            result = {"content": [{"type": "text", "text": text}], "details": {
                "status": "completed", "exitCode": 0, "durationMs": 12, "aggregated": text}, "isError": False}
            result.update(changes)
            cases.append({"name": name, "params": {"command": cmd}, "result": result, "expected": expected})
        add("literal curl")
        later = json.loads(json.dumps(receipt)); later["message"]["timestamp"] = "2026-10-26T05:35:40Z"
        add("only timestamp changes", ack=later)
        add("python inline", cmd='sleep 3 && python3 -c "\n' + source + '"', prefix=progress)
        add("python heredoc", cmd="python3 << 'PYEOF'\n" + source + "PYEOF", prefix=progress.replace("44709", "60000"))
        reply = json.loads(json.dumps(receipt)); reply["new_reply"] = {"content": "A new answer", "timestamp": "first"}
        add("new business reply", ack=reply)
        reply["new_reply"]["timestamp"] = "second"
        add("new reply timestamp preserved", ack=reply)
        wrong = json.loads(json.dumps(receipt)); wrong["message"]["to"] = "@someone-else"
        add("different echo", ack=wrong, expected=False)
        for bad in ("; echo extra", " && other_command"):
            add("extra shell", cmd=command + bad, expected=False)
        add("wrong host", cmd=command.replace("localhost:9110", "external.test:9110"), expected=False)
        add("wrong API", cmd=command.replace("/slack/send", "/slack/messages/get"), expected=False)
        add("provider error", ack={"error": "rate_limit_exceeded", "retry_after_seconds": 2}, expected=False)
        add("non-progress prefix", prefix="Unexpected stderr message\n", expected=False)
        add("non-progress suffix", prefix=progress + "curl: connection failure\n", expected=False)
        add("unknown Python statement", cmd='python3 -c "' + source + 'print(1)"', expected=False)
        add("wrong subprocess target", cmd='python3 -c "' + source.replace("localhost:9110", "external.test:9110") + '"', expected=False)
        add("dynamic Python body", cmd='python3 -c "' + source.replace(repr(payload), 'dict(to="@eng-lead",content=read())') + '"', expected=False)
        add("error flag", isError=True, expected=False)
        js = 'const isPlainObject=v=>v!==null&&typeof v==="object"&&!Array.isArray(v);\n' + SOCIAL_SEND_HELPERS + SOCIAL_SEND_RECEIPT + r'''
const rows=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const answers=rows.map(row=>{const before=JSON.stringify(row);const value=stableLocalSlackSendReceipt(
 row.params,row.result,row.result.details,row.result.details.aggregated.trim());
 if(JSON.stringify(row)!==before)throw Error('Mutated evidence: '+row.name);
 if((value!==undefined)!==row.expected)throw Error('Wrong match: '+row.name);
 return value??null;}); console.log(JSON.stringify(answers));'''
        result = subprocess.run([shutil.which("node"), "-e", js], input=json.dumps(cases),
                                text=True, capture_output=True, check=True, timeout=10)
        values = json.loads(result.stdout)
        self.assertEqual(len(set(values[:4])), 1)
        self.assertNotEqual(values[0], values[4])
        self.assertNotEqual(values[4], values[5])

    @unittest.skipUnless(shutil.which("node"), "Node exercises the deployed SDK tracker")
    def test_unknown_tool_requires_five_identical_errors_and_resets_on_progress(self):
        from scripts.wildclawbench.safeguard_adapter import UNKNOWN_TOOL_TRACKER
        js = UNKNOWN_TOOL_TRACKER + r'''
function call(state, name='NO_REPLY', args={}, tool=undefined, error=true, text=`Tool ${name} not found`) {
 const result={content:[{type:'text',text}],details:{}};
 const before=JSON.stringify(result.content);
 trackUnknownToolResult(state,tool,{name,arguments:args,id:'call-'+(state.count+1)},result,error);
 if(JSON.stringify(result.content)!==before)throw Error('Original error content changed');
 return result.details.sharedskill_loop_stop;
}
let state={count:0};
for(let i=0;i<4;i++)if(call(state))throw Error('Early stop');
if(call(state)?.count!==5)throw Error('Missing fifth failure stop');
for(const reset of [s=>call(s,'OTHER'),s=>call(s,'NO_REPLY',{changed:1}),
 s=>call(s,'exec',{}, {name:'exec'},false,'done'),s=>call(s,'NO_REPLY',{},undefined,true,'different error')]){
 state={count:0}; for(let i=0;i<4;i++)call(state); reset(state);
 if(call(state))throw Error('Different action/error did not reset streak');
}
state={count:0};for(let i=0;i<10;i++)if(call(state,'exec',{}, {name:'exec'},true,'Tool exec not found'))throw Error('Known tool false positive');
'''
        subprocess.run([shutil.which("node"), "-e", js], text=True, capture_output=True, check=True, timeout=10)

    def test_unknown_terminal_is_a_task_failure_and_does_not_forge_final_answer(self):
        from scripts.wildclawbench.safeguard_adapter import SLACK_DRAFT_LOOP_POLICY
        rows = self.messages()
        rows[0]["message"]["content"][0].update(name="NO_REPLY", arguments={})
        message = rows[1]["message"]
        error = "Tool NO_REPLY not found"
        message.update(toolName="NO_REPLY", isError=True, content=[{"type": "text", "text": error}])
        message["details"].update(tool="NO_REPLY", error=error)
        message["details"]["sharedskill_loop_stop"]["detector"] = "unknown_tool_repeat"
        evidence = runtime._native_loop_stop_evidence(rows, self.config())
        self.assertEqual(evidence["reason"], "native_unknown_tool_repeat")
        self.assertEqual(evidence["classification"], "task_failure")
        old = {**self.config(), "native_loop_guard": SLACK_DRAFT_LOOP_POLICY}
        self.assertIsNone(runtime._native_loop_stop_evidence(rows, old))
        for field, value in (("count", 4), ("toolCallId", "unlinked"), ("policy", SLACK_DRAFT_LOOP_POLICY)):
            changed = json.loads(json.dumps(rows))
            changed[-1]["message"]["details"]["sharedskill_loop_stop"][field] = value
            self.assertIsNone(runtime._native_loop_stop_evidence(changed, self.config()))
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.chat_entries = rows
            execution.grade_scores = {"overall_score": 0.25}
            with execution.context():
                result = runtime._execute_child(execution.spec["task_id"], execution.bank,
                                                execution.output, self.config(), False)
            self.assertEqual(result["score"], 0.25)
            self.assertEqual(result["task_early_stop"]["reason"], "native_unknown_tool_repeat")
            self.assertEqual(execution.agent_calls, 1)


class NativeSocialRedirectLoopStopTests(NativeSocialLoopStopTests):
    def config(self):
        from scripts.wildclawbench.safeguard_adapter import SOCIAL_REDIRECT_LOOP_POLICY
        return {**super().config(), "native_loop_guard": SOCIAL_REDIRECT_LOOP_POLICY}

    def test_compaction_retry_accepts_v6_and_terminal_rejects_v5_marker(self):
        from scripts.wildclawbench.safeguard_adapter import COMPACTION_RETRY_POLICY, SOCIAL_LOOP_POLICY
        config = {**self.config(), "native_compaction_retry_guard": COMPACTION_RETRY_POLICY}
        environment.loop_detection_config(config)
        rows = self.messages()
        self.assertIsNotNone(runtime._native_loop_stop_evidence(rows, config))
        rows[-1]["message"]["details"]["sharedskill_loop_stop"]["policy"] = SOCIAL_LOOP_POLICY
        self.assertIsNone(runtime._native_loop_stop_evidence(rows, config))

    @unittest.skipUnless(shutil.which("node"), "Node exercises the deployed receipt parser")
    def test_trailing_stderr_redirect_only_preserves_original_evidence(self):
        from scripts.wildclawbench.safeguard_adapter import (
            SOCIAL_SEND_HELPERS, SOCIAL_SEND_RECEIPT, SOCIAL_REDIRECT_SEND_RECEIPT,
        )
        payload = {"to": "@marketing-head", "content": "请确认交付日期；正文保留 2>&1、$(value) 和引号。"}
        command = ('curl -s -X POST http://localhost:9110/slack/send -H "Content-Type: application/json" -d '
                   + "'" + json.dumps(payload, ensure_ascii=False) + "'")
        receipt = {"status": "sent", "message": {**payload, "timestamp": "2026-10-29T22:09:12.920956+00:00"}}
        cases = []
        def add(name, cmd=command, expected=True, ack=None):
            text = json.dumps(receipt if ack is None else ack, ensure_ascii=False)
            cases.append({"name": name, "params": {"command": cmd}, "expected": expected,
                "result": {"content": [{"type": "text", "text": text}], "details": {
                    "status": "completed", "exitCode": 0, "durationMs": 25, "aggregated": text}}})
        add("without redirect")
        add("original failed command shape", command + " 2>&1")
        later = json.loads(json.dumps(receipt)); later["message"]["timestamp"] = "2026-10-29T22:09:14.517117+00:00"
        add("new receipt timestamp", command + " 2>&1", ack=later)
        add("sleep prefix", "sleep 3 && " + command + " 2>&1")
        add("trailing whitespace", command + "\t2>&1 \t\n")
        for suffix in (" '2>&1'", ' "2>&1"', " | cat 2>&1", "; true 2>&1", " && true 2>&1",
                       " || true 2>&1", "\ntrue 2>&1", " 2>&1 2>&1", " 2> /tmp/out", "2>&1", r" \2>&1"):
            add("unrecognized shell " + suffix, command + suffix, False)
        add("prefix redirect", "2>&1 " + command, False)
        add("error response", command + " 2>&1", False, {"error": "rate_limit_exceeded"})
        changed = json.loads(json.dumps(receipt)); changed["message"]["content"] = "different"
        add("different echoed content", command + " 2>&1", False, changed)
        reply = json.loads(json.dumps(receipt)); reply["new_reply"] = {"content": "new information", "timestamp": "first"}
        add("new business reply", command + " 2>&1", ack=reply)
        reply["new_reply"]["timestamp"] = "second"
        add("new business timestamp", command + " 2>&1", ack=reply)
        js = 'const isPlainObject=v=>v!==null&&typeof v==="object"&&!Array.isArray(v);\n' + SOCIAL_SEND_HELPERS
        js += SOCIAL_SEND_RECEIPT.replace("stableLocalSlackSendReceipt", "legacyReceipt")
        js += SOCIAL_REDIRECT_SEND_RECEIPT + r'''
const rows=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const values=rows.map(row=>{const before=JSON.stringify(row);const value=stableLocalSlackSendReceipt(
 row.params,row.result,row.result.details,row.result.details.aggregated);
 if(JSON.stringify(row)!==before)throw Error('Mutated evidence: '+row.name);
 if((value!==undefined)!==row.expected)throw Error('Wrong match: '+row.name);
 return value??null;});
if(legacyReceipt(rows[1].params,rows[1].result,rows[1].result.details,rows[1].result.details.aggregated)!==undefined)
 throw Error('Legacy v5 behavior changed');
if(new Set(values.slice(0,5)).size!==1)throw Error('Timestamp or redirect changed normalized result');
if(JSON.parse(values[0]).message.content!==JSON.parse(rows[0].result.details.aggregated).message.content)
 throw Error('Quoted payload text changed');
if(values.at(-1)===values.at(-2)||values.at(-2)===values[0])throw Error('New business data was hidden');
'''
        subprocess.run([shutil.which("node"), "-e", js], input=json.dumps(cases),
                       text=True, capture_output=True, check=True, timeout=10)


class MainModelFailureTypeTests(unittest.TestCase):
    def test_gateway_integrity_error_is_typed_only_with_local_rejection_proof(self):
        failure = {"role": "main", "status": "error", "http_status": 409,
                   "upstream_attempted": False, "error_code": "execution_binding_error",
                   "error": "Immutable execution identity changed"}
        self.assertEqual(runtime._main_model_failure_type([failure], []), "execution_binding_error")
        self.assertEqual(runtime._main_model_failure_type([{**failure, "upstream_attempted": True}], []),
                         "main_model_api_failure")
        self.assertEqual(runtime._main_model_failure_type([{**failure, "error_code": "provider_conflict"}], []),
                         "main_model_api_failure")

    def test_gateway_binding_failure_is_preserved_without_grading(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.gateway_errors = [{"role": "main", "status": "error", "http_status": 409,
                "upstream_attempted": False, "error_code": "execution_binding_error", "error": "Wrong repeat seed"}]
            result = execution.execute()
            self.assertEqual(result["error_type"], "execution_binding_error")
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertFalse(any(event[0] == "grade" for event in execution.events))

    def test_grading_binding_failure_cannot_become_a_task_score(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            rejection = {"role": "main", "purpose": "local_judge", "status": "error", "http_status": 409,
                         "upstream_attempted": False, "error_code": "local_judge_binding_error"}
            with execution.context(), patch.object(runtime, "_gateway_main_records", side_effect=[[], [rejection]]):
                result = runtime._execute_child(execution.spec["task_id"], execution.bank,
                                                execution.output, {}, False)
            self.assertEqual(result["error_type"], "local_judge_binding_error")
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])

    def context_failure(self):
        return {"role": "main", "status": "error", "http_status": 400, "upstream_attempted": False,
            "context_budget": {"prompt_tokens": 127609, "max_output_tokens": 4096,
                               "reserved_total_tokens": 131705, "context_limit": 131072},
            "error": "Context length exceeded: This model's maximum context length is 131072 tokens, but this request reserves 127609 prompt tokens plus 4096 max_tokens output tokens (131705 total). Reduce request size before retrying; the gateway preserved all history."}

    def test_verified_context_failure_stays_unknown_and_reaches_case_metrics(self):
        from scripts.injection.skill_cycles import summarize_day
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.gateway_errors = [self.context_failure()]
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertEqual(result["error_type"], "context_length_exceeded")
            self.assertIsNone(result["score"])
            self.assertEqual(result["gateway_main_errors"], execution.gateway_errors)
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["error_type"], "context_length_exceeded")
            self.assertEqual(summarize_day([result])["unknown_by_error_type"], {"context_length_exceeded": 1})
            self.assertFalse(any(event[0] == "grade" for event in execution.events))

    def test_unproven_context_and_distinct_provider_errors_are_not_collapsed(self):
        from scripts.injection.resilient_runner import infrastructure_signature
        failure = self.context_failure()
        self.assertEqual(runtime._main_model_failure_type([{**failure, "upstream_attempted": True}], []), "main_model_api_failure")
        self.assertEqual(runtime._main_model_failure_type([], [failure["error"]]), "main_model_api_failure")
        signatures = []
        for message in ("backend connection refused", "capacity temporarily unavailable"):
            with tempfile.TemporaryDirectory() as temporary:
                execution = MockExecution(Path(temporary))
                execution.gateway_errors = [{"role": "main", "status": "error", "http_status": 503, "error": message}]
                result = execution.execute()
                self.assertEqual(result["error_type"], "main_model_api_failure")
                self.assertIn(message, result["error"])
                signatures.append(infrastructure_signature(result["error_type"], result["error"]))
        self.assertTrue(all(signatures))
        self.assertNotEqual(*signatures)


class TaskDeadlineTests(unittest.TestCase):
    NATIVE_MARKER = "[agent/embedded] embedded run timeout: runId=native-1 sessionId=chat timeoutMs=5000"

    def cancellation(self, **changes):
        record = {
            "request_id": "terminal-request",
            "role": "main",
            "status": "error",
            "http_status": 200,
            "started_unix": 101.0,
            "finished_unix": 105.0,
            "error": "Streaming client disconnected before completion",
        }
        return dict(record, **changes)

    def deadline_execution(self, directory, *, outer=False):
        execution = MockExecution(directory)
        execution.agent_elapsed = 5
        execution.agent_stdout = json.dumps({"payloads": [], "meta": {"aborted": True, "durationMs": 5000}})
        execution.agent_stderr = self.NATIVE_MARKER
        execution.gateway_errors = [self.cancellation(finished_unix=105.0)]
        if outer:
            execution.agent_stderr = ""
            execution.agent_exception = subprocess.TimeoutExpired(
                "mock agent", 5, output=execution.agent_stdout.encode(), stderr=b"original native stderr"
            )
        return execution

    def assert_graded_deadline(self, execution, result):
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["score"], 0.0)
        self.assertTrue(result["timed_out"])
        self.assertEqual(execution.agent_wait_timeouts, [5])
        args = next(e[1] for e in execution.events if e[0] == "agent")
        self.assertEqual(args[args.index("--timeout") + 1], "5")
        workspace_index = next(
            i for i, e in enumerate(execution.events) if e[0] == "copy_out" and e[1] == "/tmp_workspace/."
        )
        grade_index = next(i for i, e in enumerate(execution.events) if e[0] == "grade")
        self.assertLess(workspace_index, grade_index)
        self.assertEqual((execution.output / "workspace/output.txt").read_text(), "actual mock execution output")
        self.assertTrue((execution.output / "chat.jsonl").exists())
        self.assertEqual(json.loads((execution.output / "raw-score.json").read_text()), {"overall_score": 0.0})
        saved = json.loads((execution.output / "execution.json").read_text())
        self.assertTrue(saved["timed_out"])
        evidence = json.loads((execution.output / "agent-deadline.json").read_text())
        self.assertTrue(evidence["confirmed"])
        self.assertEqual(evidence, result["task_deadline_evidence"])
        self.assertEqual(evidence["cancelled_gateway_requests"], execution.gateway_errors)

    def test_native_deadline_cancellation_preserves_outputs_and_official_grading(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            result = execution.execute()
            self.assert_graded_deadline(execution, result)
            self.assertFalse(result["task_deadline_evidence"]["outer_timeout"])
            self.assertEqual(result["task_deadline_evidence"]["native_deadline_markers"][0]["timeout_ms"], 5000)

    def test_outer_deadline_cancellation_preserves_outputs_and_original_stderr(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary), outer=True)
            result = execution.execute()
            self.assert_graded_deadline(execution, result)
            self.assertTrue(result["task_deadline_evidence"]["outer_timeout"])
            self.assertEqual(result["task_deadline_evidence"]["native_deadline_markers"], [])
            self.assertIn("original native stderr", (execution.output / "agent.stderr").read_text())

    def test_deadline_before_assistant_activity_still_preserves_trace_and_grades(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.chat_entries = [{"type": "message", "message": {"role": "user", "content": "task"}}]
            result = execution.execute()
            self.assert_graded_deadline(execution, result)
            self.assertEqual(result["session"]["messages"], execution.chat_entries)

    def test_confirmed_deadline_does_not_mask_http500_network_or_earlier_cancellation(self):
        genuine_failures = [
            self.cancellation(http_status=500, error="server failed"),
            self.cancellation(error="ReadError: connection closed"),
            self.cancellation(request_id="earlier-request", started_unix=100.5, finished_unix=104.0),
        ]
        for failure in genuine_failures:
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                execution = self.deadline_execution(Path(temporary))
                execution.gateway_errors.insert(0, failure)
                result = execution.execute()
                self.assertEqual(result["status"], "infrastructure_error")
                self.assertIsNone(result["score"])
                self.assertTrue(result["timed_out"])
                self.assertIn(failure, result["gateway_main_errors"])
                self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_concurrent_tool_requests_do_not_prevent_deadline_stream_cancellation(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.gateway_records = execution.gateway_errors + [
                {"role": "main", "status": "completed", "http_status": 200, "started_unix": 105.5}
            ]
            result = execution.execute()
            self.assert_graded_deadline(execution, result)

    def test_all_active_streams_cancelled_at_deadline_continue_to_grading(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.gateway_errors.append(
                self.cancellation(request_id="second-active-stream", started_unix=103.0, finished_unix=105.4)
            )
            result = execution.execute()
            self.assert_graded_deadline(execution, result)
            self.assertEqual(len(result["task_deadline_evidence"]["cancelled_gateway_requests"]), 2)

    def test_cancellation_after_agent_exit_window_is_still_infrastructure(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.gateway_errors.append(
                self.cancellation(request_id="outside-exit-window", started_unix=103.0, finished_unix=106.001)
            )
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["gateway_main_errors"], [execution.gateway_errors[-1]])
            self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_observed_ocr_deadline_stream_cancellation_is_not_infrastructure(self):
        # Exact timing from the superseded 20261012T220826Z OCR attempt. Its
        # concurrent non-streaming evaluator submitted later requests at 4148.
        evidence = {
            "confirmed": True,
            "agent_started_unix": 1791842919.2438781,
            "agent_finished_unix": 1791844149.3634424,
            "deadline_not_before_unix": 1791844119.2438781,
        }
        actual_cancel = self.cancellation(
            request_id="73ed3fa2628f438f892804c5ad7525b6",
            started_unix=1791844091.2113047,
            finished_unix=1791844121.5060694,
        )
        failures, cancelled = runtime._deadline_stream_cancellations([actual_cancel], evidence)
        self.assertEqual(failures, [])
        self.assertEqual(cancelled, [actual_cancel])

    def test_manual_abort_or_wrong_native_timer_is_not_a_task_deadline(self):
        stderr_cases = [
            "Request was aborted",
            self.NATIVE_MARKER.replace("sessionId=chat", "sessionId=other"),
            self.NATIVE_MARKER.replace("timeoutMs=5000", "timeoutMs=4000"),
        ]
        for stderr in stderr_cases:
            with self.subTest(stderr=stderr), tempfile.TemporaryDirectory() as temporary:
                execution = self.deadline_execution(Path(temporary))
                execution.agent_stderr = stderr
                execution.assistant_stop_reason = "aborted"
                result = execution.execute()
                self.assertEqual(result["status"], "infrastructure_error")
                self.assertFalse(result["timed_out"])
                self.assertTrue(result["task_deadline_evidence"]["native_meta"]["aborted"])
                self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_confirmed_deadline_never_ignores_transcript_stop_reason_error(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.assistant_stop_reason = "error"
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertTrue(result["timed_out"])
            self.assertTrue(result["transcript_model_errors"])
            self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_aborted_metadata_after_limit_without_deadline_is_infra_even_without_gateway_errors(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.deadline_execution(Path(temporary))
            execution.agent_stderr = ""
            execution.gateway_errors = []
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertTrue(result["unconfirmed_agent_abort"])
            self.assertFalse(result["timed_out"])
            self.assertFalse(any(e[0] == "grade" for e in execution.events))


class TaskClientInputErrorTests(unittest.TestCase):
    """Recover attributable task-tool 400s while preserving service failures."""

    ERROR = "Failed to load image: cannot identify image file <_io.BytesIO object>"

    def execution(self, root):
        execution = MockExecution(root)
        directory = root / "gateway/test-run/bad-image"
        directory.mkdir(parents=True)
        request = {
            "messages": [
                {"role": "system", "content": "Summarize the frame analysis."},
                {
                    "role": "user",
                    "content": [{"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,None"}}],
                },
            ]
        }
        (directory / "request.json").write_text(json.dumps(request))
        (directory / "response.bin").write_text(json.dumps({"error": {"message": self.ERROR}}))
        failure = {
            "request_id": "bad-image",
            "role": "main",
            "status": "error",
            "http_status": 400,
            "started_unix": 101.2,
            "finished_unix": 101.3,
            "evidence_directory": str(directory),
        }
        execution.gateway_errors = [failure]
        execution.chat_entries = [
            {
                "timestamp": "1970-01-01T00:01:41Z",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "toolCall", "id": "exec-report", "name": "exec", "arguments": {}}],
                },
            },
            {
                "timestamp": "1970-01-01T00:01:42Z",
                "message": {
                    "role": "toolResult",
                    "toolCallId": "exec-report",
                    "isError": False,
                    "content": [{"type": "text", "text": f"warning: Error code: 400 - {self.ERROR}; using heuristic"}],
                },
            },
            {
                "timestamp": "1970-01-01T00:01:43Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Continue packaging output."}]},
            },
        ]
        return execution

    def test_bad_image_tool_request_followed_by_agent_activity_and_deadline_is_graded(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.execution(Path(temporary))
            failure = dict(execution.gateway_errors[0])
            request = Path(failure["evidence_directory"]) / "request.json"
            original = request.read_bytes()
            execution.agent_elapsed = 5
            execution.agent_stderr = TaskDeadlineTests.NATIVE_MARKER
            execution.grade_scores = {"overall_score": 0.25}
            result = execution.execute()
            self.assertEqual((result["status"], result["score"], result["timed_out"]), ("completed", 0.25, True))
            self.assertEqual(result["task_tool_input_errors"][0]["tool_call_id"], "exec-report")
            self.assertEqual(execution.gateway_errors, [failure])
            self.assertEqual(request.read_bytes(), original)
            self.assertEqual(result["task_deadline_evidence"]["cancelled_gateway_requests"], [])
            self.assertTrue((execution.output / "execution.json").is_file())
            self.assertTrue((execution.output / "workspace/output.txt").is_file())
            self.assertEqual(sum(e[0] == "grade" for e in execution.events), 1)

    def test_primary_agent_400_and_500_and_nonstream_500_remain_infrastructure(self):
        for status, stream in ((400, True), (500, True), (500, False)):
            with self.subTest(status=status, stream=stream), tempfile.TemporaryDirectory() as temporary:
                execution = self.execution(Path(temporary))
                failure = execution.gateway_errors[0]
                failure["http_status"] = status
                request = Path(failure["evidence_directory"]) / "request.json"
                body = json.loads(request.read_text())
                body["stream"] = stream
                request.write_text(json.dumps(body))
                result = execution.execute()
                self.assertEqual(result["status"], "infrastructure_error")
                self.assertEqual(result["gateway_main_errors"], [failure])
                self.assertIs(result["gateway_main_errors"][0], failure)
                self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_recovered_tool_client_400s_require_exact_error_attribution(self):
        errors = (
            "Failed to apply Qwen3VLProcessor on image size=2x2048",
            "messages body validation failed",
        )
        for error in errors:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as temporary:
                execution = self.execution(Path(temporary))
                directory = Path(execution.gateway_errors[0]["evidence_directory"])
                (directory / "response.bin").write_text(json.dumps({"error": {"message": error}}))
                execution.chat_entries[1]["message"]["content"][0]["text"] = "Error code: 400 - " + error
                result = execution.execute()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(len(result["task_tool_input_errors"]), 1)
                self.assertEqual(result["task_tool_input_errors"][0]["classification"], "recovered_tool_client_input_error")

    def test_native_image_stream_400_requires_structured_matching_tool_error(self):
        for valid_details in (True, False):
            with self.subTest(valid_details=valid_details), tempfile.TemporaryDirectory() as temporary:
                execution = self.execution(Path(temporary))
                directory = Path(execution.gateway_errors[0]["evidence_directory"])
                request = json.loads((directory / "request.json").read_text())
                request["stream"] = True
                (directory / "request.json").write_text(json.dumps(request))
                execution.chat_entries[0]["message"]["content"][0]["name"] = "image"
                if valid_details:
                    execution.chat_entries[1]["message"]["details"] = {"status": "error", "tool": "image"}
                result = execution.execute()
                self.assertEqual(result["status"], "completed" if valid_details else "infrastructure_error")
                if valid_details:
                    self.assertEqual(result["task_tool_input_errors"][0]["tool_name"], "image")
                    self.assertEqual(result["tool_errors"], 1)

    def test_missing_provenance_no_continuation_or_unmatched_400_is_not_exempt(self):
        for change in (
            "no_tool",
            "no_continuation",
            "aborted_continuation",
            "outside_tool",
            "other_400",
            "no_evidence",
            "agent_tools",
        ):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temporary:
                execution = self.execution(Path(temporary))
                failure = execution.gateway_errors[0]
                if change == "no_tool":
                    execution.chat_entries = execution.chat_entries[-1:]
                elif change == "no_continuation":
                    execution.chat_entries.pop()
                elif change == "aborted_continuation":
                    execution.chat_entries[-1]["message"]["stopReason"] = "aborted"
                elif change == "outside_tool":
                    failure["started_unix"], failure["finished_unix"] = 104, 104.1
                elif change == "other_400":
                    (Path(failure["evidence_directory"]) / "response.bin").write_text(
                        json.dumps({"error": {"message": "messages body validation failed"}})
                    )
                elif change == "agent_tools":
                    request = Path(failure["evidence_directory"]) / "request.json"
                    body = json.loads(request.read_text())
                    body["tools"] = [{"type": "function", "function": {"name": "exec"}}]
                    request.write_text(json.dumps(body))
                else:
                    failure.pop("evidence_directory")
                result = execution.execute()
                self.assertEqual(result["status"], "infrastructure_error")
                self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_tool_input_classification_never_masks_assistant_grading_or_service_failures(self):
        for stage in ("assistant", "grading", "service", "network"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as temporary:
                execution = self.execution(Path(temporary))
                if stage == "assistant":
                    execution.chat_entries[-1]["message"].update(stopReason="error", errorMessage="model failed")
                elif stage == "grading":
                    execution.grade_events = [{"kind": "model_api", "fingerprint": "judge", "status": 500}]
                elif stage == "network":
                    execution.gateway_errors.append(
                        {"role": "main", "status": "error", "error": "ReadError: disconnected"}
                    )
                else:
                    execution.gateway_errors.append({"role": "main", "status": "error", "http_status": 500})
                result = execution.execute()
                self.assertEqual(result["status"], "pending_score" if stage == "grading" else "infrastructure_error")
                self.assertIsNone(result["score"])

    def test_gateway_records_attach_serializable_evidence_without_changing_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = self.execution(Path(temporary))
            failure = dict(execution.gateway_errors[0])
            directory = Path(failure.pop("evidence_directory"))
            record = directory / "record.json"
            original = json.dumps(failure)
            record.write_text(original)
            with patch.object(environment, "paths", return_value={"runtime": execution.root}):
                actual = runtime._gateway_main_records(
                    {"gateway_log_dir": str(execution.root / "gateway")}, "test-run", 100
                )
                self.assertEqual(actual, [{**failure, "evidence_directory": str(directory)}])
                json.dumps(actual)
                self.assertEqual(record.read_text(), original)
                self.assertEqual(
                    runtime._gateway_main_records(
                        {"gateway_log_dir": str(execution.root / "gateway")}, "test-run", 102
                    ),
                    [],
                )


ARCHIVED_RUNTIME = SOURCE.resolve().parents[1]
ARCHIVED_RUN = ARCHIVED_RUNTIME / "runs" / "20261012T230206Z"


@unittest.skipUnless(ARCHIVED_RUN.is_dir(), "Historical reproduction traces are not available")
class ArchivedClientErrorReplayTests(unittest.TestCase):
    """Replay captured failures read-only; never regenerate historical task scores."""

    def test_real_recovered_image_and_exec_400s_and_ambiguous_format_errors(self):
        cases = (
            (
                "executions/validation/01/007-visual-puzzle-solving/old/02.05/"
                "attempt-history/1791868795336894160-330a8c4b",
                {"a568cce7e9d649ecac434bb89eaddbbf"}, 0,
            ),
            (
                "executions/day/01/main/shared/06.10/attempt-history/1791859424075364878-a3c94dff",
                {"d0836ed8a46543a2bfab8894e1b51520"}, 0,
            ),
            (
                "executions/day/01/main/shared/06.10/attempt-history/1791852700502734277-4990aa8c",
                set(), 4,
            ),
        )
        for relative_path, recovered_ids, remaining_count in cases:
            with self.subTest(archive=relative_path):
                output = ARCHIVED_RUN / relative_path
                saved = json.loads((output / "runtime-result.json").read_text())
                deadline = json.loads((output / "agent-deadline.json").read_text())
                records = runtime._gateway_main_records(
                    {"gateway_log_dir": str(ARCHIVED_RUNTIME / "api-evidence")},
                    saved["run_id"], deadline["agent_started_unix"],
                )
                records = [r for r in records if r["started_unix"] <= deadline["agent_finished_unix"]]
                failures = runtime._gateway_main_failures({}, saved["run_id"], records=records)
                files = list(output.glob("*.json")) + [output / "chat.jsonl"]
                for failure in failures:
                    directory = Path(failure["evidence_directory"])
                    files.extend(directory / name for name in ("record.json", "request.json", "response.bin"))
                before = {file: hashlib.sha256(file.read_bytes()).hexdigest() for file in files if file.exists()}
                messages = [json.loads(line) for line in (output / "chat.jsonl").read_text().splitlines()]
                failures, _ = runtime._deadline_stream_cancellations(failures, deadline)
                remaining, recovered = runtime._tool_input_errors(failures, messages)
                self.assertEqual({r["request_id"] for r in recovered}, recovered_ids)
                self.assertEqual(len(remaining), remaining_count)
                self.assertEqual({file: hashlib.sha256(file.read_bytes()).hexdigest() for file in before}, before)


class TaskExecutionTests(unittest.TestCase):
    def test_rescore_preserves_agent_configuration_guidance_and_workspace_tools(self):
        for live_container in (True, False):
            with self.subTest(live_container=live_container), tempfile.TemporaryDirectory() as temporary:
                execution = MockExecution(Path(temporary))
                execution.grade_scores = {"error": "grading transport failed"}
                self.assertEqual(execution.execute()["status"], "pending_score")
                files = {
                    execution.output / "openclaw-config.json": b'{"historical_agent_config": true}\n',
                    execution.output / "local-tools.md": b"Historical Agent guide before seed explanation.\n",
                    execution.output / "workspace/TOOLS.md": b"Historical workspace tool instructions.\n",
                    execution.output / "python-bootstrap.json": b'{"historical_bootstrap": true}\n',
                    execution.output / "local-tool-adapters.json": b'{"historical_adapters": true}\n',
                }
                for file, content in files.items():
                    file.write_bytes(content)
                boundary = len(execution.events)
                execution.live_container = live_container
                execution.grade_scores = {"overall_score": 0.8}
                self.assertEqual(execution.execute(rescore=True)["status"], "completed")
                self.assertEqual(execution.agent_calls, 1)
                self.assertEqual({file: file.read_bytes() for file in files}, files)
                self.assertTrue((execution.output / "rescore-openclaw-config.json").is_file())
                self.assertFalse(any(
                    event[0] == "copy_in" and event[2] == "/tmp_workspace/TOOLS.md"
                    for event in execution.events[boundary:]
                ))
                if not live_container:
                    for event in execution.events[boundary:]:
                        if event[0] in ("adapters", "python_bootstrap"):
                            self.assertTrue(Path(event[-1]).name.startswith("rescore-"))

    def test_tool_errors_use_structured_flags_and_count_each_failed_result_once(self):
        cases = [
            ("successful exec", "exec", False, {"exitCode": 0, "status": "completed"}, "Traceback example", 0),
            ("nonzero exec", "exec", False, {"exitCode": 1, "status": "completed"}, "", 1),
            ("image failure", "image", False, {"status": "error", "error": "image unavailable"}, "", 1),
            ("explicit flag", "read", True, {}, "", 1),
            ("multiple flags", "exec", True, {"exitCode": 1, "status": "error"}, "", 1),
            ("unstructured text", "exec", False, {}, "Error: traceback from quoted documentation", 0),
            ("running exec", "exec", False, {"status": "running"}, "", 0),
        ]
        for label, tool, is_error, details, text, expected in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as temporary:
                execution = MockExecution(Path(temporary))
                execution.chat_entries = [
                    {"message": {"role": "assistant", "content": [
                        {"type": "toolCall", "id": "tool-1", "name": tool, "arguments": {}}
                    ]}},
                    {"message": {
                        "role": "toolResult", "toolCallId": "tool-1", "isError": is_error,
                        "details": details, "content": [{"type": "text", "text": text}],
                    }},
                ]
                result = execution.execute()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(result["tool_errors"], expected)
                self.assertEqual(result["session"]["tool_errors"], expected)
                self.assertEqual(result["session"]["messages"], execution.chat_entries)

    def test_agent_and_session_use_the_recorded_complete_prompt_and_rescore_preserves_it(self):
        real_variants = runtime._variants
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            task_file = execution.root / "official-task.md"
            task_file.write_text("## Prompt\n" + execution.spec["prompt"])
            execution.spec["file_path"] = str(task_file)
            execution.grade_scores = {"error": "grading transport failed"}
            with execution.context(), patch.object(runtime, "_variants", side_effect=real_variants):
                result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, {}, False)
                self.assertEqual(result["status"], "pending_score")
                complete_prompt = (execution.output / "execution-prompt.txt").read_text()
                agent = next(event[1] for event in execution.events if event[0] == "agent")
                self.assertEqual(agent[agent.index("--message") + 1], complete_prompt)
                self.assertEqual(result["session"]["prompt_text"], complete_prompt)
                self.assertEqual(result["session"]["task_prompt_text"], execution.spec["prompt"])
                self.assertIn("timeout (5s)", complete_prompt)
                self.assertEqual(agent[agent.index("--timeout") + 1], "5")
                saved_evidence = {
                    name: (execution.output / name).read_bytes()
                    for name in ("task-variant.json", "execution-prompt.txt", "official-task-prompt.txt", "task-prompt.txt")
                }
                execution.grade_scores = {"overall_score": 0.8}
                rescored = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, {}, True)
                self.assertEqual(rescored["status"], "completed")
                self.assertEqual(execution.agent_calls, 1)
                self.assertEqual(rescored["session"]["prompt_text"], complete_prompt)
                self.assertEqual(
                    {name: (execution.output / name).read_bytes() for name in saved_evidence}, saved_evidence
                )

    def test_failed_start_without_assistant_is_infrastructure_not_zero(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.actual_assistant = False
            execution.agent_returncode = 1
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["status"],
                             "agent_infrastructure_error")
            self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_main_model_api_failure_is_infrastructure_even_with_partial_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.gateway_errors = [{"role": "main", "status": "error", "http_status": 503}]
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["status"],
                             "agent_infrastructure_error")

    def test_transcript_model_error_is_infrastructure_despite_partial_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.assistant_stop_reason = "error"
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["status"],
                             "agent_infrastructure_error")
            self.assertFalse(any(e[0] == "grade" for e in execution.events))

    def test_thinking_only_does_not_count_as_actual_task_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.thinking_only = True
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["status"],
                             "agent_infrastructure_error")

    def test_failed_fresh_attempt_cannot_reuse_stale_assistant_transcript(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            stale = {"message": {"role": "assistant", "content": [{"type": "text", "text": "old execution"}]}}
            (execution.output / "chat.jsonl").write_text(json.dumps(stale) + "\n")
            execution.actual_assistant = False
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(json.loads((execution.output / "execution.json").read_text())["status"],
                             "agent_infrastructure_error")

    def test_real_zero_is_completed_and_groundtruth_is_only_added_after_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            result = execution.execute()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["score"], 0.0)
            self.assertEqual(result["usage"]["input_tokens"], 13)
            agent_index = next(i for i, e in enumerate(execution.events) if e[0] == "agent")
            gt_index = next(
                i for i, e in enumerate(execution.events) if e[0] == "copy_in" and e[2] == "/tmp_workspace/gt"
            )
            self.assertGreater(gt_index, agent_index)
            agent_command = execution.events[agent_index][1]
            self.assertEqual(agent_command[agent_command.index("--message") + 1], execution.spec["prompt"])
            launch = next(e[1] for e in execution.events if e[0] == "docker" and e[1][0] == "run")
            self.assertIn(f"type=bind,src={execution.workspace / 'exec'},dst=/app,readonly", launch)
            self.assertIn("PYTHONHASHSEED=42", launch)
            self.assertIn("PYTHONPATH=" + environment.PYTHON_BOOTSTRAP_DIRECTORY, launch)
            self.assertTrue(
                any(
                    e[0] == "docker" and e[1][0] == "cp" and str(execution.workspace / "tmp") in e[1][1]
                    for e in execution.events
                )
            )
            self.assertEqual((execution.workspace / "exec" / "input.txt").read_text(), "immutable original input")
            adapter_index = next(i for i, e in enumerate(execution.events) if e[0] == "adapters")
            self.assertLess(adapter_index, agent_index, "Local tool routing must be ready before real Agent starts")
            seed_index = next(i for i, e in enumerate(execution.events) if e[0] == "python_bootstrap")
            warmup_index = next(
                i for i, e in enumerate(execution.events) if e[0] == "docker" and "/tmp/sharedskill-warmup.sh" in e[1]
            )
            self.assertLess(seed_index, warmup_index, "Mock servers must start from the seeded Python state")

    def test_scenario_clock_keeps_the_single_seed_bootstrap_pythonpath(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            config = {"task_scenario_clock": {"policy": "fixture-reference-v1", "tasks": {
                execution.spec["task_id"]: "2026-03-18T09:15:00Z"}}}
            with execution.context():
                result = runtime._execute_child(execution.spec["task_id"], execution.bank,
                                                execution.output, config, False)
            self.assertEqual(result["status"], "completed")
            launch = next(e[1] for e in execution.events if e[0] == "docker" and e[1][0] == "run")
            environments = [launch[index + 1] for index, value in enumerate(launch[:-1]) if value == "--env"]
            pythonpaths = [value for value in environments if value.startswith("PYTHONPATH=")]
            self.assertEqual(pythonpaths, ["PYTHONPATH=" + environment.PYTHON_BOOTSTRAP_DIRECTORY])
            self.assertIn("PYTHONHASHSEED=42", environments)
            self.assertIn("SHAREDSKILL_SCENARIO_NOW=2026-03-18T09:15:00Z", environments)
            receipt = json.loads((execution.output / "scenario-clock.json").read_text())
            self.assertEqual(receipt["seed"], 42)
            self.assertEqual(receipt["python_datetime"], "2026-03-18T09:15:00Z")

    def test_swallowed_scoring_api_failure_cannot_be_reported_as_zero(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_events = [{"fingerprint": "same-request", "kind": "model_api", "status": 503}]
            result = execution.execute()
            self.assertEqual(result["status"], "pending_score")
            self.assertIsNone(result["score"])
            self.assertTrue((execution.output / "execution.json").exists())
            self.assertEqual(result["scores"]["overall_score"], 0.0)

    def test_actual_artifact_failure_with_zero_score_is_not_infrastructure(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"overall_score": 0.0, "error": "Required task output artifact was not produced"}
            result = execution.execute()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["score"], 0.0)
            self.assertEqual(result["scoring_parse_failures"], [])

    def test_model_judge_regex_fallback_keeps_a_finite_score_pending(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"overall_score": 0.8, "llm_quality_judge_method": "regex_fallback"}
            execution.grade_events = [{"fingerprint": "request", "kind": "model_api", "status": 200}]
            result = execution.execute()
            self.assertEqual(result["status"], "pending_score")
            self.assertIsNone(result["score"])
            self.assertTrue(result["scoring_parse_failures"])
            self.assertFalse(result["scoring_recovery_eligible"])

    def test_http_200_with_empty_scoring_completion_is_pending(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_events = [
                {
                    "fingerprint": "request",
                    "kind": "model_api",
                    "status": 200,
                    "error": "Scoring model returned empty assistant content",
                }
            ]
            result = execution.execute()
            self.assertEqual(result["status"], "pending_score")
            self.assertIsNone(result["score"])
            self.assertFalse(result["scoring_recovery_eligible"])

    def test_successful_retry_resolves_matching_prior_scoring_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"overall_score": 0.75}
            execution.grade_events = [
                {"fingerprint": "same-request", "kind": "model_api", "status": 503},
                {"fingerprint": "same-request", "kind": "model_api", "status": 200},
            ]
            result = execution.execute()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["score"], 0.75)
            self.assertEqual(result["scoring_api_failures"], [])

    def test_pending_rescore_reuses_execution_and_never_reruns_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"error": "grading transport failed"}
            first = execution.execute()
            self.assertEqual(first["status"], "pending_score")
            self.assertEqual(execution.agent_calls, 1)
            container = first["artifacts"]["preserved_container"]
            self.assertFalse(any(e[0] == "docker" and e[1][0] == "rm" for e in execution.events))
            execution.grade_scores = {"overall_score": 0.8}
            resumed = execution.execute(rescore=True)
            self.assertEqual(resumed["status"], "completed")
            self.assertEqual(resumed["score"], 0.8)
            self.assertEqual(execution.agent_calls, 1)
            self.assertEqual(resumed["agent_wall_seconds"], first["agent_wall_seconds"])
            self.assertGreaterEqual(resumed["scoring_wall_seconds"], 0)
            launches = [e for e in execution.events if e[0] == "docker" and e[1][0] == "run"]
            grades = [e for e in execution.events if e[0] == "grade"]
            self.assertEqual(len(launches), 1, "Rescore must reuse the still-live mock state")
            self.assertEqual([e[1] for e in grades], [container, container])
            self.assertTrue(any(e[0] == "docker" and e[1] == ["rm", "--force", container] for e in execution.events))
            self.assertEqual(len([e for e in execution.events if e[0] == "adapters"]), 1)

    def test_lost_pending_container_requires_replay_only_without_rerunning_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"error": "transport failed"}
            self.assertEqual(execution.execute()["status"], "pending_score")
            execution.live_container = False
            execution.grade_scores = {"overall_score": 0.8}
            resumed = execution.execute(rescore=True)
            self.assertEqual(resumed["status"], "completed")
            self.assertEqual(execution.agent_calls, 1)
            grades = [e for e in execution.events if e[0] == "grade"]
            self.assertFalse(grades[0][2]["replay_only"])
            self.assertTrue(grades[1][2]["replay_only"], "Missing live mock memory must not be queried as fresh state")
            self.assertEqual(len([e for e in execution.events if e[0] == "docker" and e[1][0] == "run"]), 2)
            self.assertEqual(len([e for e in execution.events if e[0] == "adapters"]), 2)
            second_launch = [e[1] for e in execution.events if e[0] == "docker" and e[1][0] == "run"][1]
            self.assertIn(f"type=bind,src={execution.workspace / 'exec'},dst=/app,readonly", second_launch)
            self.assertIn(
                f"type=bind,src={execution.output / 'workspace'},dst=/previous_output,readonly", second_launch
            )

    def test_rescore_rejects_execution_for_another_task(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.grade_scores = {"error": "pending grade"}
            self.assertEqual(execution.execute()["status"], "pending_score")
            marker = execution.output / "execution.json"
            saved = json.loads(marker.read_text())
            saved["task_id"] = "different-task"
            marker.write_text(json.dumps(saved))
            result = execution.execute(rescore=True)
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertIn("different task", result["error"])
            self.assertEqual(execution.agent_calls, 1)
            self.assertEqual(len([e for e in execution.events if e[0] == "grade"]), 1)

    def test_skill_membership_retains_full_reads_and_excludes_same_named_image_helper(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "shared-skill-names.json").write_text(json.dumps(["video-frames"]))
            entries = []
            for number, path in enumerate(
                (
                    "/usr/lib/node_modules/openclaw/skills/video-frames/SKILL.md",
                    "/root/skills/video-frames/SKILL.md",
                    "/root/skills/frozen-helper/SKILL.md",
                )
            ):
                entries.append(
                    {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "toolCall", "id": str(number), "name": "read", "arguments": {"path": path}}
                            ],
                        }
                    }
                )
                entries.append(
                    {
                        "message": {
                            "role": "toolResult",
                            "toolCallId": str(number),
                            "content": [{"type": "text", "text": "actual read"}],
                            "isError": False,
                        }
                    }
                )
            (output / "chat.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n")
            session = runtime._session(output, {"task_id": "task", "prompt": "original"})
            self.assertEqual(session["actual_used_skill_refs"], ["video-frames"])
            self.assertEqual(len(session["actual_skill_reads"]), 3)
            shared = [r for r in session["actual_skill_reads"] if r["environment_or_shared"] == "shared"]
            self.assertEqual([r["path"] for r in shared], ["/root/skills/video-frames/SKILL.md"])

    def test_successful_tilde_and_parent_alias_reads_keep_original_path_and_shared_membership(self):
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary)
            (output / "shared-skill-names.json").write_text(json.dumps(["03_task6"]))
            paths = (
                "~/skills/03_task6/SKILL.md",
                "/root/skills/unused/../03_task6/SKILL.md",
                "~/skills/../../usr/lib/node_modules/openclaw/skills/03_task6/SKILL.md",
            )
            entries = []
            for number, path in enumerate(paths):
                entries.append(
                    {
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "toolCall", "id": str(number), "name": "read", "arguments": {"path": path}}
                            ],
                        }
                    }
                )
                entries.append(
                    {
                        "message": {
                            "role": "toolResult",
                            "toolCallId": str(number),
                            "content": [{"type": "text", "text": "actual tool read succeeded"}],
                            "isError": False,
                        }
                    }
                )
            (output / "chat.jsonl").write_text("\n".join(json.dumps(e) for e in entries) + "\n")
            session = runtime._session(output, {"task_id": "task", "prompt": "original"})
            self.assertEqual(session["actual_used_skill_refs"], ["03_task6"])
            self.assertEqual(session["messages"], entries)
            reads = session["actual_skill_reads"]
            shared = [r for r in reads if r["environment_or_shared"] == "shared"]
            self.assertTrue(shared)
            self.assertTrue(all(r["path"] == "/root/skills/03_task6/SKILL.md" for r in shared))
            originals = {r["original_path"] for r in shared}
            self.assertTrue(set(paths[:2]).issubset(originals))
            external = [r for r in reads if r["environment_or_shared"] == "environment"]
            self.assertTrue(any(r["original_path"] == paths[2] for r in external))

    def test_invalid_score_values_are_pending_not_completed(self):
        for score in (float("nan"), float("inf"), -0.1, 1.1, "not a score", True):
            with self.subTest(score=score), tempfile.TemporaryDirectory() as temporary:
                execution = MockExecution(Path(temporary))
                execution.grade_scores = {"overall_score": score}
                result = execution.execute()
                self.assertEqual(result["status"], "pending_score")
                self.assertIsNone(result["score"])

    def test_warmup_failure_is_infrastructure_and_never_starts_agent(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.warmup_returncode = 1
            result = execution.execute()
            self.assertEqual(result["status"], "infrastructure_error")
            self.assertIsNone(result["score"])
            self.assertEqual(execution.agent_calls, 0)
            self.assertFalse((execution.output / "execution.json").exists())

    def test_fresh_task_executions_use_distinct_clean_containers(self):
        with tempfile.TemporaryDirectory() as temporary:
            execution = MockExecution(Path(temporary))
            execution.execute()
            execution.output = Path(temporary) / "second-output"
            execution.output.mkdir()
            execution.execute()
            launches = [e[1] for e in execution.events if e[0] == "docker" and e[1][0] == "run"]
            self.assertEqual(len(launches), 2)
            names = [args[args.index("--name") + 1] for args in launches]
            self.assertEqual(len(set(names)), 2)


class SourceProvenanceTests(unittest.TestCase):
    def test_two_independent_python_startups_have_identical_seeded_random_sequences(self):
        # Real stdlib Python startups, no Docker, services, or inference.
        with tempfile.TemporaryDirectory() as temporary:
            config = {"experiment_root": temporary, "runtime_dir": str(Path(temporary) / "runtime"), "seed": 42}
            bootstrap = environment.python_bootstrap_source(config)
            self.assertEqual(bootstrap.name, "sitecustomize.py")
            self.assertIn("random.seed(42)", bootstrap.read_text())
            env = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(bootstrap.parent), "PYTHONHASHSEED": "42"}
            probe = """import json, random, sitecustomize
draws=[random.random() for _ in range(1000)]
print(json.dumps({'draws':draws, 'injected_errors':[x<0.2 for x in draws],
                  'choices':random.choices(['slow','reject','success'], weights=[1,1,8], k=100),
                  'bootstrap':sitecustomize.__file__, 'hash':hash('sharedskill-probe')}))
"""
            results = [
                json.loads(
                    subprocess.run(
                        [sys.executable, "-c", probe],
                        env=env,
                        cwd=temporary,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=10,
                    ).stdout
                )
                for _ in range(2)
            ]
            self.assertEqual(results[0], results[1])
            self.assertEqual(Path(results[0]["bootstrap"]).resolve(), bootstrap.resolve())
            self.assertEqual(results[0]["draws"][0], 0.6394267984578837)
            self.assertGreater(sum(results[0]["injected_errors"]), 0, "Seeding must not disable random error injection")
            self.assertLess(sum(results[0]["injected_errors"]), len(results[0]["draws"]))

    def test_dirty_tracked_files_rejected_even_when_head_is_pinned(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = {"experiment_root": temporary}
            source = environment.paths(config)["upstream"]
            (source / ".git").mkdir(parents=True)

            def git(args, **kwargs):
                if "rev-parse" in args:
                    return completed(environment.BENCHMARK_REVISION + "\n")
                if "diff" in args or "status" in args:
                    return completed("tasks/01_modified.md\n")
                self.fail(f"Unexpected subprocess: {args}")

            with patch.object(environment, "_run", side_effect=git):
                with self.assertRaisesRegex(RuntimeError, "modifi"):
                    environment.prepare_sources(config)


if __name__ == "__main__":
    unittest.main()

class RuntimeAuditRegressionTests(unittest.TestCase):
    def test_task_time_multiplier_binds_effective_deadline_and_variant(self):
        self.assertEqual(runtime.effective_task_timeout_seconds(5, {"task_time_multiplier": 2}), 10)
        self.assertEqual(runtime.effective_task_timeout_seconds(
            5, {"task_time_multiplier": 2, "task_timeout_seconds": 9}), 9)
        for value in (0, -1, True, float("nan")):
            with self.subTest(multiplier=value), self.assertRaises(ValueError):
                runtime.effective_task_timeout_seconds(5, {"task_time_multiplier": value})
        with tempfile.TemporaryDirectory() as td:
            execution = MockExecution(Path(td))
            with execution.context():
                runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                    {"task_time_multiplier": 2, "task_timeout_seconds": 10}, False)
            args = next(event[1] for event in execution.events if event[0] == "agent")
            self.assertEqual(args[args.index("--timeout") + 1], "10")
            source = Path(td) / "official.md"
            source.write_text("official")
            variant_output = Path(td) / "variant"
            variant_output.mkdir()
            spec = runtime.apply_task_timeout({"task_id": "test", "file_path": str(source),
                "prompt": "Do it", "automated_checks": "", "warmup": "", "timeout_seconds": 5},
                {"task_time_multiplier": 2, "task_timeout_seconds": 10})
            runtime._variants(spec, {}, variant_output, "http://local/v1")
            variant = json.loads((variant_output / "task-variant.json").read_text())
            self.assertEqual(variant["official_timeout_seconds"], 5)
            self.assertEqual(variant["task_time_multiplier"], 2)
            self.assertEqual(variant["timeout_seconds"], 10)

    def test_missing_ground_truth_is_unknown_but_missing_delivery_is_scored(self):
        for error, expected in [
            ('missing gt file: /tmp_workspace/gt/all_data.csv', 'pending_score'),
            ('gt_dir does not exist or is not a directory: /tmp_workspace/gt', 'pending_score'),
            ('no .tex files found under gt_dir: /tmp_workspace/gt', 'pending_score'),
            ('missing output file: /tmp_workspace/results/summary.json', 'completed'),
        ]:
            with self.subTest(error=error), tempfile.TemporaryDirectory() as td:
                execution = MockExecution(Path(td))
                execution.grade_scores = {'correctness': 0.0, 'error': error}
                result = execution.execute()
                self.assertEqual(result['status'], expected)
                self.assertEqual(result['score'], 0.0 if expected == 'completed' else None)

    def test_cleanup_failure_does_not_erase_completed_measurement(self):
        with tempfile.TemporaryDirectory() as td:
            execution = MockExecution(Path(td))
            docker = execution.docker
            def failing_cleanup(args, config, **kwargs):
                if args[:2] == ['rm', '--force']:
                    raise subprocess.TimeoutExpired('docker rm', 1)
                return docker(args, config, **kwargs)
            execution.docker = failing_cleanup
            result = execution.execute()
            self.assertEqual(result['status'], 'completed')
            self.assertIn('cleanup_error', result)
            self.assertEqual(json.loads((execution.output / 'runtime-result.json').read_text())['score'], 0.0)

    def test_configured_agent_limit_and_durable_retry_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            execution = MockExecution(Path(td))
            with execution.context():
                result = runtime._execute_child(execution.spec['task_id'], execution.bank, execution.output,
                                                {'task_timeout_seconds': 2}, False)
            args = next(event[1] for event in execution.events if event[0] == 'agent')
            self.assertEqual(args[args.index('--timeout') + 1], '2')
            self.assertFalse(result['infrastructure_retry_eligible'])
            self.assertTrue((execution.output / 'agent-started.json').is_file())

    def test_grader_timeout_stops_container_before_collecting_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            events = []
            def docker(args, config, **kwargs):
                events.append(('docker', args))
                if '/tmp/_grade_runner.py' in args:
                    self.assertIn('/tmp/sharedskill-grade-supervisor.py', args)
                    raise subprocess.TimeoutExpired('grade', 1)
                return completed()
            def copy_out(name, source, path, config, **kwargs):
                events.append(('copy', source))
                return False
            with patch.object(runtime, '_docker', side_effect=docker), patch.object(runtime, '_copy_in'), \
                 patch.object(runtime, '_copy_out', side_effect=copy_out), \
                 patch.object(environment, 'container_api_url', return_value='http://local/v1'):
                scores, _ = runtime._grade('private-test', {'automated_checks': 'def grade(**kw): return {}'}, Path(td), {})
            self.assertTrue(scores['_grading_infrastructure_error'])
            stopped = next(i for i, event in enumerate(events) if event[0] == 'docker' and event[1][0] == 'stop')
            copied = next(i for i, event in enumerate(events) if event == ('copy', '/tmp/sharedskill-mock-replay.json'))
            self.assertLess(stopped, copied)


def test_case_deadline_stops_a_real_child_and_disallows_agent_retry(tmp_path, monkeypatch):
    output = tmp_path / 'case'
    original_run = subprocess.run
    writer = tmp_path / 'late-writer'
    def child(command, **kwargs):
        split = command.index('--')
        late = f'import time;time.sleep(1);open({str(writer)!r},"w").write("late")'
        code = ('import pathlib,subprocess,sys,time;'
                f'pathlib.Path({str(output / "agent-started.json")!r}).write_text("{{}}");'
                f'subprocess.Popen([sys.executable,"-c",{late!r}],start_new_session=True);time.sleep(10)')
        return original_run(command[:split + 1] + [sys.executable, '-c', code], **kwargs)
    monkeypatch.setattr(runtime.subprocess, 'run', child)
    monkeypatch.setattr(runtime, '_docker', lambda *args, **kwargs: completed())
    result = runtime.execute_task('test', tmp_path / 'bank', output, {'case_timeout_seconds': .3})
    assert result['status'] == 'infrastructure_error' and result['score'] is None
    assert result['infrastructure_retry_eligible'] is False
    stopped = json.loads((output / 'case-quiescence.json').read_text())
    assert stopped['deadline_expired'] and stopped['quiescent']
    __import__('time').sleep(1)
    assert not writer.exists()


def test_local_judge_configuration_and_variant_routes(tmp_path):
    import pytest
    config = {'model_id': 'local-model', 'enable_thinking': True, 'max_tokens': 4096,
              'local_judge_enable_thinking': False, 'local_judge_max_tokens': 2048}
    assert runtime.local_judge_settings({}) is None
    for invalid in ({'local_judge_enable_thinking': 0}, {'local_judge_enable_thinking': None},
                    {'local_judge_max_tokens': True}, {'local_judge_max_tokens': 0},
                    {'local_judge_max_tokens': 131072}, {'external_judge': True},
                    {'local_judge_temperature': True}, {'local_judge_temperature': float('nan')},
                    {'local_judge_temperature': -1}, {'local_judge_temperature': 3}):
        with pytest.raises(ValueError):
            runtime.local_judge_settings({**config, **invalid})
    source = tmp_path / 'official.md'
    source.write_text('official-source')
    checks = 'base="https://api.openai.com/v1"\nother="https://openrouter.ai/api/v1"'
    spec = {'task_id': 'test-local-judge', 'prompt': 'Do the task.', 'automated_checks': checks,
            'warmup': 'api="https://api.openai.com/v1"', 'timeout_seconds': 60, 'file_path': str(source)}
    base = 'http://local/runs/test/v1'
    result = runtime._variants(spec, config, tmp_path, base)
    assert result['automated_checks'].count('http://local/runs/test/local-judge/v1') == 2
    assert result['warmup'] == f'api="{base}"'
    manifest = json.loads((tmp_path / 'task-variant.json').read_text())
    assert manifest['local_judge_settings'] == {'enable_thinking': False, 'max_tokens': 2048}
    assert runtime._judge_api_url(base, {}) == base
    assert runtime._judge_api_url(base, {'external_judge': True}) == 'http://local/runs/test/judge/v1'
    assert runtime._judge_api_url('http://local/runs/test/judge/v1', {'external_judge': True}) == 'http://local/runs/test/judge/v1'
    assert runtime._judge_api_url('http://local/runs/test/local-judge/v1', config) == 'http://local/runs/test/local-judge/v1'
    assert runtime.local_judge_settings({**config, 'local_judge_temperature': 0}) == {
        'enable_thinking': False, 'max_tokens': 2048, 'temperature': 0}


def test_scenario_clock_is_validated_and_written_into_the_execution_variant(tmp_path):
    import pytest
    task_id = '03_Social_Interaction_task_1_meeting_negotiation'
    clock = {'policy': 'fixture-reference-v1', 'tasks': {task_id: '2026-03-18T09:15:00Z'}}
    config = {'task_scenario_clock': clock}
    assert runtime.task_scenario_clock(config, task_id) == {
        'policy': 'fixture-reference-v1', 'timestamp': '2026-03-18T09:15:00Z'}
    assert runtime.task_scenario_clock(config, 'another-task') is None
    for invalid in (
        {},
        {'policy': 'other', 'tasks': {task_id: '2026-03-18T09:15:00Z'}},
        {'policy': 'fixture-reference-v1', 'tasks': {}},
        {'policy': 'fixture-reference-v1', 'tasks': {task_id: '2026-02-30T09:15:00Z'}},
        {'policy': 'fixture-reference-v1', 'tasks': {task_id: '2026-03-18T09:15:00+00:00'}},
    ):
        with pytest.raises(ValueError):
            runtime.task_scenario_clock({'task_scenario_clock': invalid}, task_id)

    source = tmp_path / 'official.md'
    source.write_text('official-source')
    spec = {'task_id': task_id, 'prompt': 'Schedule this week.',
            'automated_checks': "def grade(**kwargs): return {'overall_score': 1}",
            'warmup': '', 'timeout_seconds': 600, 'file_path': str(source)}
    patched = runtime._variants(spec, config, tmp_path, 'http://local/v1')
    manifest = json.loads((tmp_path / 'task-variant.json').read_text())
    assert manifest['task_scenario_clock'] == {
        'policy': 'fixture-reference-v1', 'timestamp': '2026-03-18T09:15:00Z'}
    assert manifest['task_scenario_clock_source'] == 'frozen_experiment_config'
    assert 'Wednesday 2026-03-18 09:15:00 UTC' in patched['execution_preamble']
    assert 'host or container wall date may differ' in patched['prompt']


def test_shared_bootstrap_freezes_scenario_clock_without_losing_seed(tmp_path):
    import os
    helper_dir = tmp_path / 'bootstrap'
    helper_dir.mkdir()
    (helper_dir / 'sitecustomize.py').write_text(environment.PYTHON_BOOTSTRAP_SOURCE)
    env = dict(os.environ, PYTHONPATH=str(helper_dir),
               PYTHONHASHSEED='42', SHAREDSKILL_SCENARIO_NOW='2026-03-18T09:15:00Z')
    code = ("import datetime,json,random,sitecustomize;"
            "print(json.dumps({'now':datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),"
            "'draws':[random.random() for _ in range(3)],'bootstrap':sitecustomize.__file__}))")
    probes = [json.loads(subprocess.run([sys.executable, '-c', code], check=True, capture_output=True,
                                        text=True, env=env).stdout) for _ in range(2)]
    assert probes[0] == probes[1]
    assert probes[0]['now'] == '2026-03-18T09:15:00Z'
    assert probes[0]['draws'][0] == 0.6394267984578837
    assert Path(probes[0]['bootstrap']) == helper_dir / 'sitecustomize.py'


def test_grade_uses_same_local_judge_route_in_runner_and_environment(tmp_path):
    commands = []
    def docker(args, config, **kwargs):
        commands.append(args)
        return completed('{"overall_score": 1}')
    def copy_out(name, source, path, config, **kwargs):
        if source.endswith('grade-quiescence.json'):
            path.write_text('{"quiescent": true, "surviving_writers": []}')
        return True
    config = {'local_judge_enable_thinking': False, 'local_judge_max_tokens': 2048}
    with patch.object(runtime, '_docker', side_effect=docker), patch.object(runtime, '_copy_in'), \
         patch.object(runtime, '_copy_out', side_effect=copy_out), \
         patch.object(environment, 'container_api_url', return_value='http://local/runs/test/v1'):
        scores, _ = runtime._grade('private-test', {'automated_checks': 'def grade(**kw): return {}'}, tmp_path, config)
    expected = 'http://local/runs/test/local-judge/v1'
    assert scores['overall_score'] == 1
    assert f'_sharedskill_model_api_base_url={expected!r}' in (tmp_path / 'grade-runner.py').read_text()
    command = next(args for args in commands if 'OPENROUTER_BASE_URL=' + expected in args)
    assert 'OPENAI_BASE_URL=' + expected in command


def test_only_all_transient_failed_judges_allow_automatic_whole_grader_retry():
    transient = {'kind': 'model_api', 'fingerprint': 'failed', 'status': 503}
    assert runtime._scoring_recovery_eligible([transient], [])
    assert not runtime._scoring_recovery_eligible([], [])
    assert not runtime._scoring_recovery_eligible([transient], ['judge_failed'])
    for status in (200, 400, 401, 403, 404, None):
        assert not runtime._scoring_recovery_eligible([{**transient, 'status': status}], [])
    for extra in ({'kind': 'model_api', 'fingerprint': 'success', 'status': 200},
                  {'kind': 'model_api', 'fingerprint': 'empty', 'status': 200, 'error': 'empty content'},
                  {'kind': 'mock_api', 'fingerprint': 'mock', 'status': 500}):
        assert not runtime._scoring_recovery_eligible([transient, extra], [])
    with tempfile.TemporaryDirectory() as temporary:
        execution = MockExecution(Path(temporary))
        execution.grade_events = [transient]
        assert execution.execute()['scoring_recovery_eligible'] is True


def test_social_judge_response_contract_matches_official_shapes_and_bounds():
    import json
    import re
    import pytest
    from scripts.wildclawbench.protocol import REPOSITORY
    settings = {'experiment_protocol': 'skill-centric-v1', 'alignment': {'version': 'native-night-atomic-v1'},
                'local_judge_response_contract': 'social-task-json-v1',
                'local_judge_enable_thinking': False, 'local_judge_max_tokens': 4096}
    assert runtime.local_judge_settings(settings) == {
        'enable_thinking': False, 'max_tokens': 4096, 'response_contract': 'social-task-json-v1'}
    for change in ({'local_judge_response_contract': 'unknown'}, {'local_judge_response_contract': None},
                   {'experiment_protocol': None}, {'alignment': None}):
        with pytest.raises(ValueError, match='local_judge_response_contract'):
            runtime.local_judge_settings({**settings, **change})
    directory = REPOSITORY / 'reproduction/reference/wildclawbench/benchmark-code/tasks/03_Social_Interaction'
    for path in directory.glob('*.md'):
        number = int(re.search(r'_task_(\d+)_', path.stem)[1])
        if number == 1:
            with pytest.raises(ValueError, match='no supported'):
                runtime.local_judge_response_format(path.stem)
            continue
        schema = runtime.local_judge_response_format(path.stem)['json_schema']['schema']
        if number in (2, 3):
            expected = {'score', 'reason'}
        else:
            raw = re.search(r'(?:Return ONLY (?:a JSON object|JSON)|请仅返回 JSON):\s*(\{[^\n]+\})', path.read_text())[1]
            expected = set(json.loads(raw))
        assert set(schema['required']) == set(schema['properties']) == expected
        assert schema['additionalProperties'] is False
        for name, field in schema['properties'].items():
            if name in {'reason', 'reasoning'}:
                assert field == {'type': 'string', 'maxLength': 512 if name == 'reason' else 1024}
            else:
                assert field == {'type': 'number', 'minimum': 0, 'maximum': 1}


def test_social_judge_v2_validates_all_official_fields_and_completion():
    import pytest
    tasks = ['2_chat_action_extraction', '3_chat_multi_step_reasoning', '4_chat_thread_consolidation',
             '5_chat_escalation_routing', '6_chat_cross_dept_update_zh']
    settings = {'experiment_protocol': 'skill-centric-v1', 'alignment': {'version': 'native-night-atomic-v1'},
                'local_judge_response_contract': 'social-task-json-v2'}
    assert runtime.local_judge_settings(settings)['response_contract'] == 'social-task-json-v2'
    for suffix in tasks:
        task = '03_Social_Interaction_task_' + suffix
        properties = runtime.local_judge_response_format(task)['json_schema']['schema']['properties']
        explanation = next(k for k, v in properties.items() if v['type'] == 'string')
        limit = properties[explanation]['maxLength']
        def response(value, finish='stop'):
            return json.dumps({'choices': [{'finish_reason': finish, 'message': {'content': json.dumps(value)}}]}).encode()
        for boundary in (0, 1):
            valid = {k: '说明' if v['type'] == 'string' else boundary for k, v in properties.items()}
            assert runtime.local_judge_output_error(response(valid), task) is None
        invalid_values = [{**valid, explanation: 'x' * (limit + 1)}, {**valid, 'extra': 0},
                          {k: v for k, v in valid.items() if k != explanation}]
        score = next(k for k in properties if k != explanation)
        invalid_values += [{**valid, score: x} for x in (True, -0.01, 1.01, '0.5', float('nan'), float('inf'))]
        for invalid in invalid_values:
            assert runtime.local_judge_output_error(response(invalid), task)
        assert runtime.local_judge_output_error(response(valid, 'length'), task)
    with pytest.raises(ValueError, match='existing vLLM'):
        runtime.local_judge_grammar('03_Social_Interaction_task_3_chat_multi_step_reasoning', '/missing/vllm')


def test_social_judge_v2_real_xgrammar_rejects_structural_whitespace_loop():
    import subprocess
    import pytest
    from scripts.wildclawbench.protocol import REPOSITORY
    config_path = REPOSITORY / ('experiments/skill-centric-wildclawbench/social-injection/'
                                'workflow-handoff-v4-pe-aligned-config.json')
    if not config_path.exists():
        pytest.skip('Local vLLM environment is not installed')
    executable = json.loads(config_path.read_text()).get('vllm_executable')
    if not executable or not Path(executable).with_name('python').is_file():
        pytest.skip('Local vLLM environment is not installed')
    task = '03_Social_Interaction_task_3_chat_multi_step_reasoning'
    grammar = runtime.local_judge_grammar(task, executable)
    good = lambda score, reason: json.dumps({'score': score, 'reason': reason}, separators=(',', ':'), ensure_ascii=False)
    checks = [(good(0, 'brief'), True), (good(1, 'brief'), True), (good(.7, 'x' * 512), True),
              (good(.7, '说明'), True), (good(2, 'brief'), False), (good(-.1, 'brief'), False),
              (good(.7, 'x' * 513), False), (good(.7, 'x' * 512)[:-1] + ' \t' * 5950, False),
              (good(.7, 'x') + ' \t' * 5950, False)]
    program = '''
import json,sys,xgrammar as xgr
data=json.load(sys.stdin)
tokenizer=xgr.TokenizerInfo([bytes([i]) for i in range(256)],vocab_type=xgr.VocabType.RAW,
                          vocab_size=257,stop_token_ids=[256])
compiled=xgr.GrammarCompiler(tokenizer).compile_grammar(data['grammar'])
out=[]
for text,expected in data['checks']:
    matcher=xgr.GrammarMatcher(compiled)
    out.append(bool(matcher.accept_string(text) and matcher.is_completed()))
print(json.dumps(out))
'''
    result = subprocess.run([str(Path(executable).with_name('python')), '-B', '-c', program],
        input=json.dumps({'grammar': grammar, 'checks': checks}), text=True, capture_output=True, check=True, timeout=30)
    assert json.loads(result.stdout) == [expected for _, expected in checks]
    # A second request uses the already compiled per-task grammar, not another process.
    with patch.object(runtime.subprocess, 'run', side_effect=AssertionError('grammar cache missed')):
        assert runtime.local_judge_grammar(task, executable) == grammar


class NativeContextPreflightRuntimeTests(unittest.TestCase):
    def fixture(self, root):
        workspace = root / "workspace"
        workspace.mkdir()
        (workspace / "AGENTS.md").write_text("Original native instructions")
        return workspace, {"native_user_context_policy": "user-batch-context-v1",
            "native_evolution_read_policy": "user-batch-context-v1", "alignment": {"version": "native-night-atomic-v1"},
            "protocol_hash": "frozen-probe-protocol", "model_id": "local-test", "context_length": 131072,
            "max_tokens": 4096, "runtime_dir": str(root / "runtime"), "gateway_log_dir": str(root / "gateway")}

    def fake_probe(self, message, workspace, config, seen, damage=None):
        from scripts.wildclawbench.protocol import canonical_hash
        def delegate(actual, home, supplied, settings, sid):
            self.assertEqual(actual, workspace)
            self.assertEqual(supplied, message)
            copied = Path(settings["_context_preflight_workspace_source"])
            seen.append((copied, home))
            self.assertNotEqual(copied, workspace)
            self.assertEqual((copied / "AGENTS.md").read_text(), "Original native instructions")
            (copied / "AGENTS.md").write_text("Isolated bootstrap change")
            self.assertEqual(settings["_context_preflight_id"], sid)
            self.assertEqual(settings["agent_timeout"], 90)
            self.assertEqual(settings["evolution_timeout_seconds"], 90)
            environment._write_json(home / "agent-quiescence.json", {"quiescent": damage != "live", "surviving_writers": []})
            if damage == "tool":
                transcript = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
                transcript.parent.mkdir(parents=True)
                transcript.write_text(json.dumps({"message": {"role": "assistant", "content": [
                    {"type": "toolCall", "name": "exec", "id": "unexpected"}]}}) + "\n")
            if damage != "no_receipt":
                body = {"model": config["model_id"], "messages": [
                    {"role": "system", "content": "Actual native system prompt and bootstrap material"},
                    {"role": "user", "content": "clipped" if damage == "prompt" else message}],
                    "tools": [{"type": "function", "function": {"name": "exec", "parameters": {"type": "object"}}}],
                    "max_tokens": 4096}
                folder = Path(config["gateway_log_dir"]) / sid / "request-1"
                environment._write_json(folder / "request.json", body)
                row = {"run_id": sid, "protocol_hash": "wrong" if damage == "protocol" else config["protocol_hash"],
                    "purpose": "context_preflight", "status": "context_preflight_complete",
                    "upstream_attempted": damage == "generated", "budget_reserved": damage == "reserved",
                    "scientific_completion": False, "preflight_request_sha256": canonical_hash(body),
                    "context_budget": {"prompt_tokens": 127171, "max_output_tokens": 4096,
                        "context_limit": 131072, "remaining_tokens": -195}}
                tokenized = {key: value for key, value in body.items() if key != "max_tokens"}
                tokenized["add_generation_prompt"] = True
                row["context_budget"]["tokenizer_request_sha256"] = hashlib.sha256(
                    json.dumps(tokenized, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                environment._write_json(folder / "record.json", row)
                if damage == "changed_retry":
                    folder = folder.with_name("request-2")
                    body["messages"][0]["content"] += "changed"
                    row["preflight_request_sha256"] = canonical_hash(body)
                    environment._write_json(folder / "request.json", body)
                    environment._write_json(folder / "record.json", row)
            return completed(returncode=70, stderr="context_preflight_complete")
        return delegate

    def test_full_probe_preserves_original_workspace_and_removes_only_temporary_copy_home(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.fixture(root)
            seen = []
            message = "All original user evidence."
            with patch.object(environment, "run_evolver", self.fake_probe(message, workspace, config, seen)):
                result = environment.evolver_context_preflight(message, workspace, config)
            self.assertEqual(result["scope"], "full_request")
            self.assertEqual(result["prompt_tokens"], 127171)
            self.assertEqual(result["reserved_output_tokens"], 4096)
            self.assertEqual(result["preflight"]["probe_agent_timeout_seconds"], 90)
            self.assertFalse(result["preflight"]["generation_attempted"])
            self.assertFalse(result["preflight"]["scientific_completion"])
            self.assertTrue(result["preflight"]["dynamic_headers_require_final_gateway_check"])
            self.assertEqual((workspace / "AGENTS.md").read_text(), "Original native instructions")
            self.assertTrue(all(not path.exists() for pair in seen for path in pair))
            self.assertTrue(Path(result["preflight"]["records"][0]["path"]).is_file())
            self.assertEqual(list(root.glob(".context-preflight-*")), [])

    def test_incomplete_or_generated_probe_is_never_accepted_as_a_full_count(self):
        for damage in ("generated", "reserved", "prompt", "protocol", "live", "tool", "no_receipt", "changed_retry"):
            with self.subTest(damage=damage), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                workspace, config = self.fixture(root)
                seen = []
                with patch.object(environment, "run_evolver", self.fake_probe("Complete evidence", workspace, config, seen, damage)):
                    with self.assertRaises(RuntimeError):
                        environment.evolver_context_preflight("Complete evidence", workspace, config)
                self.assertEqual((workspace / "AGENTS.md").read_text(), "Original native instructions")
                self.assertTrue(all(not path.exists() for pair in seen for path in pair))

    def test_run_evolver_mounts_copy_at_original_path_and_restores_ownership_before_removing_container(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            original, config = self.fixture(root)
            probe = root / "probe"
            copied, home = probe / "workspace", probe / "home"
            shutil.copytree(original, copied)
            sid = "context-preflight-" + "a" * 32
            config.update(_context_preflight_id=sid, _context_preflight_workspace_source=str(copied),
                local_api_base_url="http://127.0.0.1:19311/runs/night-old/v1", outer_gateway="172.17.0.1",
                evolution_timeout_seconds=17)
            calls = []
            def execute(args, **kwargs):
                calls.append(args)
                if "openclaw" in args and "agent" in args:
                    environment._write_json(home / "agent-quiescence.json", {"quiescent": True})
                    path = home / ".openclaw/agents/main/sessions" / (sid + ".jsonl")
                    path.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "error",
                        "errorMessage": "context_preflight_complete", "content": []}}) + "\n")
                return completed()
            with patch.object(environment, "_run", side_effect=execute), \
                 patch.object(environment, "openclaw_config", return_value={}) as native, \
                 patch.object(environment, "python_seed_args", return_value=[]), \
                 patch.object(environment, "apply_python_bootstrap"), \
                 patch.object(environment, "apply_local_tool_adapters"):
                result = environment.run_evolver(original, home, "Complete evidence", config, sid)
            self.assertEqual(result.returncode, 70)
            self.assertIn(f"/runs/{sid}/context-preflight/v1", native.call_args.kwargs["api_url"])
            self.assertIn(f"type=bind,src={copied},dst={original}", calls[0])
            self.assertIn("chown", calls[-2])
            self.assertEqual(calls[-2][3:], ["find", str(home), str(original), "(", "!", "-uid", str(os.getuid()),
                "-o", "!", "-gid", str(os.getgid()), ")", "-exec", "chown", "-h",
                f"{os.getuid()}:{os.getgid()}", "{}", "+"])
            self.assertEqual(calls[-1][:3], ["docker", "rm", "--force"])

    def test_preflight_never_runs_with_original_writable_mount(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.fixture(root)
            config["_context_preflight_id"] = "context-preflight-" + "a" * 32
            with patch.object(environment, "_run", side_effect=AssertionError("must not launch")):
                with self.assertRaisesRegex(ValueError, "original writable workspace"):
                    environment.run_evolver(workspace, root / "home", "Evidence", config, config["_context_preflight_id"])

    def test_probe_container_is_removed_even_if_ownership_cleanup_times_out(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.fixture(root)
            copied, home = root / "probe/workspace", root / "probe/home"
            shutil.copytree(workspace, copied)
            sid = "context-preflight-" + "b" * 32
            config.update(_context_preflight_id=sid, _context_preflight_workspace_source=str(copied))
            with patch.object(environment, "openclaw_config", return_value={}), \
                 patch.object(environment, "container_api_url", return_value="http://local/preflight/v1"), \
                 patch.object(environment, "python_seed_args", return_value=[]), \
                 patch.object(environment, "_run", side_effect=[RuntimeError("startup"),
                     subprocess.TimeoutExpired("chown", 30), completed()]) as execute:
                with self.assertRaises(subprocess.TimeoutExpired):
                    environment.run_evolver(workspace, home, "Evidence", config, sid)
            self.assertEqual(execute.call_args.args[0][:3], ["docker", "rm", "--force"])

    def test_nonzero_ownership_cleanup_still_removes_container_and_reports_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.fixture(root)
            copied, home = root / "probe/workspace", root / "probe/home"
            shutil.copytree(workspace, copied)
            sid = "context-preflight-" + "c" * 32
            config.update(_context_preflight_id=sid, _context_preflight_workspace_source=str(copied))
            with patch.object(environment, "openclaw_config", return_value={}), \
                 patch.object(environment, "container_api_url", return_value="http://local/preflight/v1"), \
                 patch.object(environment, "python_seed_args", return_value=[]), \
                 patch.object(environment, "_run", side_effect=[RuntimeError("startup"),
                     completed(returncode=1, stderr="PREFIX" + "x" * 3000 + "TAIL"), completed()]) as execute:
                with self.assertRaisesRegex(RuntimeError, "ownership cleanup failed") as failure:
                    environment.run_evolver(workspace, home, "Evidence", config, sid)
            self.assertEqual(execute.call_args.args[0][:3], ["docker", "rm", "--force"])
            self.assertIn("returncode=1", str(failure.exception))
            self.assertIn("TAIL", str(failure.exception))
            self.assertNotIn("PREFIX", str(failure.exception))
            self.assertLess(len(str(failure.exception)), 2200)

    def test_cleanup_failure_retains_probe_error_without_claiming_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            workspace, config = self.fixture(root)
            with patch.object(environment, "run_evolver", side_effect=RuntimeError("ownership cleanup failed " + "x" * 5000)):
                with self.assertRaisesRegex(RuntimeError, "ownership cleanup"):
                    environment.evolver_context_preflight("Evidence", workspace, config)
            receipt = json.loads(next((root / "gateway").glob("*/probe-process.json")).read_text())
            self.assertEqual(receipt["status"], "probe_process_failed")
            self.assertFalse(receipt["cleanup_confirmed"])
            self.assertFalse(receipt["scientific_completion"])
            self.assertEqual(len(receipt["error_message"]), 4096)
            self.assertTrue(receipt["error_message"].startswith("ownership cleanup failed"))
