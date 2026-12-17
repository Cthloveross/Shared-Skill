import importlib.util
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


PATH = Path(__file__).resolve().parents[1] / "runtime_adapter.py"
SPEC = importlib.util.spec_from_file_location("deepseek_runtime_adapter", PATH)
adapter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(adapter)

SOURCE = '''function createExecTool(defaults) {
    return {
        execute: async (_toolCallId, args, signal, onUpdate) => {
\t\t\tconst params = args;
\t\t\tif (!params.command) throw new Error("command missing");
            return params;
        }
    };
}
createExecTool();
'''


def test_actual_javascript_clamps_background_and_override_without_mutating_args():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is required to execute the patched OpenClaw argument code")
    source = adapter.patch_source(SOURCE, 120) + '''
const cases = [
    {command:"x", background:true}, {command:"x", yieldMs:10},
    {command:"x", timeout:0}, {command:"x", timeout:-1},
    {command:"x", timeout:9999, background:true}, {command:"x", timeout:17},
    {command:"x", timeout:NaN}, {command:"x", timeout:Infinity}
];
const rows = [];
for (const args of cases) {
    const before = args.timeout;
    const hadTimeout = Object.hasOwn(args, "timeout");
    const result = await createExecTool({}).execute("test", args);
    rows.push({timeout:result.timeout, copied:result !== args,
        unchanged:Object.is(args.timeout,before) && Object.hasOwn(args,"timeout") === hadTimeout});
}
console.log(JSON.stringify(rows));
'''
    result = subprocess.run([node, "--input-type=module", "-e", source], check=True,
                            capture_output=True, text=True, timeout=10)
    rows = json.loads(result.stdout)
    assert [row["timeout"] for row in rows] == [120, 120, 120, 120, 120, 17, 120, 120]
    assert all(row["copied"] and row["unchanged"] for row in rows)


@pytest.mark.parametrize("source", [SOURCE + SOURCE, SOURCE.replace("const params = args;", "const params = {...args};"),
                                    SOURCE.replace("createExecTool(defaults)", "renamed(defaults)")])
def test_changed_source_fails_closed(source):
    with pytest.raises(ValueError, match="pinned implementation"):
        adapter.patch_source(source, 120)


def test_install_is_idempotent_and_sets_both_model_providers_text_only(monkeypatch):
    from scripts.wildclawbench import environment, user_tasks

    def original(*args, **kwargs):
        model = lambda: {"reasoning": True, "input": ["text", "image"]}
        return {"models": {"providers": {name: {"models": [model()]} for name in ("main", "tools")}},
                "agents": {"defaults": {"thinkingDefault": "medium"}}, "tools": {}}

    monkeypatch.setattr(environment, "openclaw_config", original)
    monkeypatch.setattr(environment, "apply_local_tool_adapters", lambda *args: {})
    monkeypatch.setattr(user_tasks, "validate", user_tasks.validate)
    adapter.install()
    first = environment.openclaw_config, environment.apply_local_tool_adapters, user_tasks.validate
    adapter.install()
    assert first == (environment.openclaw_config, environment.apply_local_tool_adapters, user_tasks.validate)
    result = environment.openclaw_config({"command_timeout_seconds": 120}, "/workspace")
    assert result["agents"]["defaults"]["thinkingDefault"] == "off"
    assert result["tools"]["exec"]["timeoutSec"] == 120
    assert all(model == {"reasoning": False, "input": ["text"]}
               for provider in result["models"]["providers"].values() for model in provider["models"])


def test_container_patch_is_atomic_on_unrecognized_bundle(tmp_path):
    package = tmp_path / "openclaw"
    dist = package / "dist"
    dist.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"version": adapter.VERSION}))
    for name in adapter.BUNDLES:
        (dist / name).write_text(SOURCE)
    broken = dist / adapter.BUNDLES[-1]
    broken.write_text(SOURCE.replace("const params = args;", "const params = {...args};"))
    initial = {path.name: path.read_bytes() for path in dist.iterdir()}
    script = adapter.container_script(120).replace("Path('/usr/lib/node_modules/openclaw')", f"Path({str(package)!r})")
    failed = subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, timeout=10)
    assert failed.returncode != 0
    assert {path.name: path.read_bytes() for path in dist.iterdir()} == initial
    broken.write_text(SOURCE)
    completed = subprocess.run([sys.executable, "-B", "-c", script], check=True,
                               capture_output=True, text=True, timeout=10)
    receipt = json.loads(completed.stdout)
    assert receipt["background_bounded"] and receipt["command_timeout_seconds"] == 120
    assert len(receipt["bundles"]) == 4
    assert all(adapter.POLICY in path.read_text() for path in dist.iterdir())


def test_single_user_subset_keeps_actual_profiles_variants_and_authentication(monkeypatch):
    from scripts.wildclawbench import environment, user_tasks

    directory = Path(__file__).resolve().parents[4] / "datasets/wildclawbench/user-paraphrases"
    ref = lambda name: {"path": str(directory / name),
                        "sha256": hashlib.sha256((directory / name).read_bytes()).hexdigest()}
    config = {"user_task_policy": user_tasks.POLICY, "users": 6,
              "user_profiles": ref("users.json"), "task_prompt_variants": ref("task-variants.json")}
    task = {"task_id": "03_Social_Interaction_task_4_chat_thread_consolidation",
            "target_skill": "social-coordination", "user_id": "user-01"}
    expected_dataset = user_tasks.validate(config)
    expected_identity = user_tasks.identity(config, task)
    expected_selection = user_tasks.select(config, task)
    for module, name in ((environment, "openclaw_config"), (environment, "apply_local_tool_adapters"),
                         (user_tasks, "validate")):
        monkeypatch.setattr(module, name, getattr(module, name))
    adapter.install()
    subset = {**config, "users": 1, "user_task_subset_policy": "fixed-user-01-subset-v1"}
    assert user_tasks.validate(subset) == expected_dataset
    assert len(user_tasks.validate(subset)["users"]) == 6
    assert user_tasks.identity(subset, task) == expected_identity
    assert user_tasks.select(subset, task) == expected_selection
    assert subset["users"] == 1
    for wrong in ({**config, "users": 1}, {**subset, "users": 2}, {**subset, "users": True},
                  {**subset, "user_task_subset_policy": "unknown"}):
        with pytest.raises(user_tasks.UserTaskError, match="six fixed users"):
            user_tasks.validate(wrong)
    corrupted = {**subset, "user_profiles": {**subset["user_profiles"], "sha256": "0" * 64}}
    with pytest.raises(user_tasks.UserTaskError, match="digest changed"):
        user_tasks.validate(corrupted)
