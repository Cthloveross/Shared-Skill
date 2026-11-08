"""Offline regressions for the pinned OpenClaw compaction retry lifecycle."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.wildclawbench import environment, safeguard_adapter as adapter


# Unmodified OpenClaw 2026.3.11 aggregate watchdog. The production adapter only
# changes its call arguments; these tests exercise those replacements together.
NATIVE_WAIT = """
async function waitForCompactionRetryWithAggregateTimeout(params) {
    const timeoutMsRaw = params.aggregateTimeoutMs;
    const timeoutMs = Number.isFinite(timeoutMsRaw) ? Math.max(1, Math.floor(timeoutMsRaw)) : 1;
    let timedOut = false;
    const waitPromise = params.waitForCompactionRetry().then(() => "done");
    while (true) {
        let timer;
        try {
            if (await params.abortable(Promise.race([waitPromise, new Promise((resolve) => {
                timer = setTimeout(() => resolve("timeout"), timeoutMs);
            })])) === "done") break;
            if (params.isCompactionStillInFlight?.()) continue;
            timedOut = true;
            params.onTimeout?.();
            break;
        } finally {
            if (timer !== void 0) clearTimeout(timer);
        }
    }
    return { timedOut };
}
"""

# Exact usage block from pinned pi-ai 0.57.1 openai-completions.js:92-115.
NATIVE_USAGE = """                if (chunk.usage) {
                    const cachedTokens = chunk.usage.prompt_tokens_details?.cached_tokens || 0;
                    const reasoningTokens = chunk.usage.completion_tokens_details?.reasoning_tokens || 0;
                    const input = (chunk.usage.prompt_tokens || 0) - cachedTokens;
                    const outputTokens = (chunk.usage.completion_tokens || 0) + reasoningTokens;
                    output.usage = {
                        // OpenAI includes cached tokens in prompt_tokens, so subtract to get non-cached input
                        input,
                        output: outputTokens,
                        cacheRead: cachedTokens,
                        cacheWrite: 0,
                        // Compute totalTokens ourselves since we add reasoning_tokens to output
                        // and some providers (e.g., Groq) don't include them in total_tokens
                        totalTokens: input + outputTokens + cachedTokens,
                        cost: {
                            input: 0,
                            output: 0,
                            cacheRead: 0,
                            cacheWrite: 0,
                            total: 0,
                        },
                    };
                    calculateCost(model, output.usage);
                }
"""


def patched_usage(source=NATIVE_USAGE):
    for old, new in adapter.LOCAL_QWEN_USAGE_PATCHES:
        if source.count(old) != 1:
            raise AssertionError("Fixture differs from the pinned usage block")
        source = source.replace(old, new)
    return source


class LocalQwenUsageTests(unittest.TestCase):
    def config(self):
        return {"model_id": "Qwen3.8-27B", "model_base_url": "http://127.0.0.1:18181/v1",
                "task_image_id": "sha256:frozen", "native_compaction_guard": adapter.EVENT_QUEUE_POLICY}

    @unittest.skipUnless(shutil.which("node"), "Node exercises the pinned provider accounting")
    def test_inclusive_reasoning_usage_preserves_other_providers_and_corrects_threshold(self):
        script = r"""
const assert = require('node:assert/strict');
const legacy = new Function('model', 'chunk', 'output', 'calculateCost', LEGACY);
const fixed = new Function('model', 'chunk', 'output', 'calculateCost', FIXED);
const qwen = {provider: 'sharedskill', id: 'Qwen3.8-27B'};
const chunk = {usage: {prompt_tokens: 211567, completion_tokens: 16384,
    total_tokens: 227951, completion_tokens_details: {reasoning_tokens: 12805}}};
function usage(fn, model = qwen, value = chunk) {
    const output = {}; fn(model, value, output, () => {}); return output.usage;
}
const original = JSON.stringify(chunk);
assert.equal(usage(legacy).output, 29189);
assert.equal(usage(legacy).totalTokens, 240756);
const actual = usage(fixed);
assert.equal(actual.input, 211567); assert.equal(actual.output, 16384);
assert.equal(actual.totalTokens, 227951);
assert.deepEqual(actual.completionTokensDetails, {reasoningTokens: 12805});
const shouldCompact = u => u.totalTokens > 262144 - 32768;
assert.equal(shouldCompact(usage(legacy)), true); assert.equal(shouldCompact(actual), false);
for (const model of [{provider: 'remote', id: qwen.id},
                     {provider: 'sharedskill', id: 'other-model'}]) {
    assert.deepEqual(usage(fixed, model), usage(legacy, model));
}
const cached = usage(fixed, qwen, {usage: {prompt_tokens: 100,
    prompt_tokens_details: {cached_tokens: 20}, completion_tokens: 30,
    completion_tokens_details: {reasoning_tokens: 10}}});
assert.equal(cached.input, 80); assert.equal(cached.cacheRead, 20);
assert.equal(cached.output, 30); assert.equal(cached.totalTokens, 130);
assert.equal(usage(fixed, qwen, {usage: {prompt_tokens: 4, completion_tokens: 2}}).totalTokens, 6);
assert.equal(JSON.stringify(chunk), original);
""".replace("LEGACY", json.dumps(NATIVE_USAGE)).replace("FIXED", json.dumps(patched_usage()))
        result = subprocess.run([shutil.which("node"), "-e", script], text=True,
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def fixture(self, root):
        package = root / "package.json"
        package.write_text(json.dumps({"version": adapter.PACKAGE_VERSION}))
        sdk = root / "node_modules/pi-ai"
        source = sdk / "dist/providers/openai-completions.js"
        source.parent.mkdir(parents=True)
        (sdk / "package.json").write_text(json.dumps({"version": "0.57.1"}))
        source.write_text(NATIVE_USAGE)
        source.chmod(0o640)
        contract = {"policy": adapter.LOCAL_QWEN_USAGE_POLICY, "version": adapter.PACKAGE_VERSION,
            "sdk_version": "0.57.1", "source": str(source),
            "before_sha256": hashlib.sha256(NATIVE_USAGE.encode()).hexdigest(),
            "after_sha256": hashlib.sha256(patched_usage().encode()).hexdigest(),
            "replacements": adapter.LOCAL_QWEN_USAGE_PATCHES}
        return source, contract

    def run_installer(self, root, contract):
        script = "CONTRACT=" + repr(contract) + "\n" + adapter._LOCAL_QWEN_USAGE_SCRIPT
        script = script.replace("Path('/usr/lib/node_modules/openclaw')", "Path(" + repr(str(root)) + ")")
        return subprocess.run([sys.executable, "-B", "-c", script], text=True,
                              capture_output=True, timeout=5)

    def test_installer_is_idempotent_and_preserves_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, contract = self.fixture(root)
            first = self.run_installer(root, contract)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertFalse(json.loads(first.stdout)["already_applied"])
            self.assertEqual(source.read_text(), patched_usage())
            self.assertEqual(source.stat().st_mode & 0o777, 0o640)
            second = self.run_installer(root, contract)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertTrue(json.loads(second.stdout)["already_applied"])
            self.assertEqual(source.read_text(), patched_usage())

    def test_installer_rejects_unknown_source_versions_and_patch_contract_before_writing(self):
        for failure in ("source", "sdk_version", "openclaw_version", "patch_hash", "ambiguous", "symlink"):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source, contract = self.fixture(root)
                if failure == "source":
                    source.write_text(NATIVE_USAGE + "// changed\n")
                elif failure == "sdk_version":
                    (source.parents[2] / "package.json").write_text('{"version":"unknown"}')
                elif failure == "openclaw_version":
                    (root / "package.json").write_text('{"version":"unknown"}')
                elif failure == "patch_hash":
                    contract["after_sha256"] = "0" * 64
                elif failure == "ambiguous":
                    source.write_text(NATIVE_USAGE * 2)
                    contract["before_sha256"] = hashlib.sha256(source.read_bytes()).hexdigest()
                else:
                    target = source.with_suffix(".original")
                    source.rename(target)
                    source.symlink_to(target.name)
                original = source.read_bytes()
                result = self.run_installer(root, contract)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(source.read_bytes(), original)

    def test_only_local_qwen_evolver_activates_the_versioned_installer(self):
        name = "sharedskill-evolve-" + "a" * 16
        identity = {"Name": "/" + name, "Id": "owned", "Image": "sha256:frozen",
                    "Created": "fixed", "State": {"Running": True}}
        scripts = []
        def run(args, **kwargs):
            if args[1] == "inspect":
                return SimpleNamespace(stdout=json.dumps([identity]))
            scripts.append(args[-1])
            return SimpleNamespace(stdout='{"policy":"installed"}')
        with patch.object(environment, "_run", side_effect=run):
            receipt = adapter.apply_local_qwen_usage_accounting(name, self.config())
        self.assertEqual(receipt["container_id"], "owned")
        self.assertEqual(len(scripts), 1)
        self.assertIn(adapter.LOCAL_QWEN_USAGE_BEFORE_SHA256, scripts[0])
        self.assertIn(adapter.LOCAL_QWEN_USAGE_AFTER_SHA256, scripts[0])
        for other_name, config in [
            (name.replace("evolve", "task"), self.config()),
            (name, {**self.config(), "model_id": "other-model"}),
            (name, {**self.config(), "model_base_url": "https://remote.example/v1"}),
            (name, {**self.config(), "model_base_url": "http://user:secret@localhost/v1"}),
            (name, {**self.config(), "native_compaction_guard": None}),
        ]:
            with self.subTest(name=other_name, config=config), patch.object(environment, "_run") as docker:
                self.assertIsNone(adapter.apply_local_qwen_usage_accounting(other_name, config))
                docker.assert_not_called()

    def test_compaction_guard_records_the_scoped_usage_receipt(self):
        name = "sharedskill-evolve-" + "b" * 16
        identity = {"Name": "/" + name, "Id": "owned", "Image": "sha256:frozen",
                    "Created": "fixed", "State": {"Running": True}}
        def run(args, **kwargs):
            return SimpleNamespace(stdout=json.dumps([identity]) if args[1] == "inspect" else '{}')
        with patch.object(environment, "_run", side_effect=run), \
                patch.object(adapter, "apply_local_qwen_usage_accounting", return_value={"policy": "scoped"}) as install:
            receipt = adapter.apply_native_compaction_guard(name, self.config())
        install.assert_called_once_with(name, self.config())
        self.assertEqual(receipt["local_usage_accounting"], {"policy": "scoped"})


class CompactionRetryLifecycleTests(unittest.TestCase):
    def config(self):
        return {"native_compaction_retry_guard": adapter.COMPACTION_RETRY_POLICY,
                "native_compaction_guard": adapter.EVENT_QUEUE_POLICY,
                "native_loop_guard": adapter.SOCIAL_LOOP_POLICY,
                "openclaw_loop_detection": {"enabled": True,
                    "detectors": {"knownPollNoProgress": False, "pingPong": False}}}

    def test_explicit_policy_requires_the_pinned_existing_adapters(self):
        self.assertTrue(environment.loop_detection_config(self.config())["enabled"])
        for field in ("native_compaction_retry_guard", "native_compaction_guard", "native_loop_guard"):
            with self.subTest(field=field):
                config = self.config()
                config[field] = "unsupported"
                with self.assertRaisesRegex(ValueError, "Compaction retry lifecycle"):
                    environment.loop_detection_config(config)
        config = self.config()
        config.pop("native_loop_guard")
        with self.assertRaisesRegex(ValueError, "Compaction retry lifecycle"):
            environment.loop_detection_config(config)
        config = self.config()
        config.pop("native_compaction_retry_guard")
        self.assertTrue(environment.loop_detection_config(config)["enabled"])

    @unittest.skipUnless(shutil.which("node"), "Node is needed for the pinned lifecycle regression")
    def test_native_watchdog_waits_for_live_retry_and_queued_second_compaction(self):
        call = ("return waitForCompactionRetryWithAggregateTimeout({\n"
                "\t\t\t\t\t\twaitForCompactionRetry,\n\t\t\t\t\t\tabortable,\n"
                "aggregateTimeoutMs: 10,\n"
                "isCompactionStillInFlight: isCompactionInFlight\n});")
        repaired = call
        for old, new in adapter.COMPACTION_RETRY_PATCHES:
            self.assertEqual(repaired.count(old), 1)
            repaired = repaired.replace(old, new)
        script = NATIVE_WAIT + "\n" + r"""
const assert = require('node:assert/strict');
const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
const legacy = new Function('waitForCompactionRetryWithAggregateTimeout',
    'waitForCompactionRetry', 'abortable', 'isCompactionInFlight', 'activeSession',
    'subscription', LEGACY);
const fixed = new Function('waitForCompactionRetryWithAggregateTimeout',
    'waitForCompactionRetry', 'abortable', 'isCompactionInFlight', 'activeSession',
    'subscription', FIXED);
async function invoke(fn, scenario) {
    let pending = true, inFlight = false;
    const session = {isStreaming: scenario === 'live' || scenario === 'deadline',
                     _agentEventQueue: Promise.resolve()};
    let calls = 0, finished = false;
    let completion;
    if (scenario === 'live') completion = delay(45).then(() => {
        session.isStreaming = false; pending = false; finished = true;
    });
    else if (scenario === 'ordinary') {pending = false; completion = Promise.resolve();}
    else if (scenario === 'nested') {
        completion = delay(4).then(() => {
            pending = false;
            // SDK emits agent_end before checking compaction in its event queue.
            session._agentEventQueue = delay(4).then(() => {
                pending = true; inFlight = true;
                completion = delay(18).then(() => {
                    pending = false; inFlight = false; finished = true;
                });
            });
        });
    } else completion = new Promise(() => {});
    let deadline;
    const aborted = scenario === 'deadline' ? new Promise((_, reject) => {
        deadline = setTimeout(() => reject(new Error('native task deadline')), 35);
    }) : null;
    try {
        const result = await fn(waitForCompactionRetryWithAggregateTimeout,
            () => {calls++; return completion;},
            p => aborted ? Promise.race([p, aborted]) : p,
            () => inFlight, session, {isCompacting: () => pending || inFlight});
        return {...result, calls, finished};
    } finally {clearTimeout(deadline);}
}
(async () => {
    assert.equal((await invoke(legacy, 'live')).timedOut, true);
    const live = await invoke(fixed, 'live');
    assert.equal(live.timedOut, false); assert.equal(live.finished, true);
    assert.equal((await invoke(legacy, 'nested')).finished, false);
    const nested = await invoke(fixed, 'nested');
    assert.equal(nested.timedOut, false); assert.equal(nested.finished, true);
    assert.equal(nested.calls, 2);
    assert.equal((await invoke(fixed, 'stalled')).timedOut, true);
    await assert.rejects(() => invoke(fixed, 'deadline'), /native task deadline/);
    assert.deepEqual(await invoke(fixed, 'ordinary'), await invoke(legacy, 'ordinary'));
    console.log('live retry, second compaction, stalled wait, deadline, ordinary path: passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
""".replace("LEGACY", json.dumps(call)).replace("FIXED", json.dumps(repaired))
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True,
                                text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ordinary path: passed", result.stdout)
