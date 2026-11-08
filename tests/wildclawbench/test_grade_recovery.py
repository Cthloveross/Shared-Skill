"""Independent grading recovery: immutable execution, policy-specific replay, no models."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import types
import urllib.request

import httpx
import pytest
import requests

from scripts.wildclawbench import alignment_catalog, alignment_snapshot, grade_recovery, grading_cache
from scripts.wildclawbench import task_runtime as runtime
from scripts.wildclawbench.grader_corrections import FrozenReferenceError, REFERENCE_POLICY
from scripts.wildclawbench.protocol import canonical_hash, write_json


def response(content='{"score": 1}', finish="stop"):
    return json.dumps({"choices": [{"finish_reason": finish, "message": {"content": content}}]}).encode()


def source_fixture(root, *, completed=False, successful=False, config_overrides=None):
    output = root / "source"
    (output / "workspace").mkdir(parents=True)
    (output / "workspace" / "answer.txt").write_text("sealed Agent answer")
    bank = root / "bank"
    (bank / "audit").mkdir(parents=True)
    (bank / "audit" / "SKILL.md").write_text("---\nname: audit\ndescription: audit test\n---\nCheck work.\n")
    config = {"model_id": "test-qwen", "model_revision": "fixed", "max_tokens": 4096,
              "enable_thinking": True, "context_length": 32000, "seed": 42,
              "protocol_hash": "frozen-protocol", "alignment": {"version": "test"},
              "runtime_dir": str(root / "runtime"), "gateway_log_dir": str(root / "gateway"),
              "phase": "day", "round": 1, "user_id": "user1", "grading_timeout_seconds": 300,
              "case_timeout_seconds": 300, "local_api_base_url": "http://old-gateway/v1"}
    config.update(config_overrides or {})
    binding = alignment_catalog.prepare_binding(config, "old-execution", "execution-one", bank)
    write_json(output / "runtime-config.json", config)
    write_json(output / "execution-binding.json", binding)
    write_json(output / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
    (output / "chat.jsonl").write_text(json.dumps({"message": {"role": "assistant", "content": "finished"}}) + "\n")
    checks = "def grade(**kwargs): return {'overall_score': .75}"
    (output / "automated-checks.py").write_text(checks)
    (output / "execution-prompt.txt").write_text("original complete task prompt")
    write_json(output / "task-variant.json", {
        "modified_prompt_sha256": hashlib.sha256((output / "execution-prompt.txt").read_bytes()).hexdigest(),
        "modified_checks_sha256": hashlib.sha256(checks.encode()).hexdigest()})
    write_json(output / "mock-replay.json", {"http://localhost:9110/audit": {"status": 200, "body": "[]"}})
    identity = alignment_snapshot.execution_identity("03_fixture", "old-execution", binding, config)
    agent = alignment_snapshot.freeze_agent_output(output, identity)
    recovery = alignment_snapshot.seal_grading_recovery(output, identity, "", [])
    write_json(output / "execution.json", {"status": "agent_completed", "task_id": "03_fixture",
        "output_snapshot_sha256": agent["manifest_sha256"], "grading_recovery_sha256": recovery["manifest_sha256"]})
    write_json(output / "runtime-result.json", {"task_id": "03_fixture", "run_id": "old-execution",
        "status": "completed" if completed else "pending_score", "score": .375 if completed else None})
    if successful:
        url = "http://old-gateway/runs/old-execution/v1/chat/completions"
        raw = json.dumps({"model": "test-qwen", "messages": [{"role": "user", "content": "score"}],
                          "response_format": {"type": "json_object"}}).encode()
        event = {"kind": "model_api", "status": 200, "error": None, "url": url,
                 "fingerprint": hashlib.sha256(url.encode() + raw).hexdigest()}
        (output / "judge-api.jsonl").write_text(json.dumps(event) + "\n")
        evidence = Path(config["gateway_log_dir"]) / binding["run_id"] / "request"
        write_json(evidence / "record.json", {"status": "completed", "http_status": 200,
            "protocol_hash": config["protocol_hash"], "actual_model": config["model_id"]})
        (evidence / "incoming.json").write_bytes(raw)
        (evidence / "response.bin").write_bytes(response())
    return output


def overrides(**extra):
    return {"grading_recovery_max_requests": 8, **extra}


def all_bytes(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in root.rglob("*") if path.is_file()}


@pytest.fixture
def web_gap_source(tmp_path, monkeypatch):
    from scripts.wildclawbench import frozen_web_runtime

    source = source_fixture(tmp_path)
    for name in ("agent-output-manifest.json", "grading-recovery-manifest.json", "mock-replay.json",
                 "snapshots/pre-grade-mock-replay.json"):
        (source / name).unlink(missing_ok=True)
    config = json.loads((source / "runtime-config.json").read_text())
    config["frozen_web"] = {"policy": "frozen-web-v1", "manifest": str(tmp_path / "public.json"), "sha256": "a" * 64}
    write_json(source / "runtime-config.json", config)
    task_id = "01_Productivity_Flow_task_1_arxiv_digest"
    rows = [{"url": "https://example.org/optional-probe", "status": 404, "missing": True}]
    (source / "frozen-web-requests.jsonl").write_text(json.dumps(rows[0]) + "\n")
    write_json(source / "frozen-web-evidence.json", {"phase": "agent", "manifest_sha256": "a" * 64,
        "request_log_sha256": hashlib.sha256((source / "frozen-web-requests.jsonl").read_bytes()).hexdigest()})
    write_json(source / "agent-quiescence.json", {"quiescent": True, "surviving_writers": [],
        "agent_exit_code": 0, "deadline_expired": False})
    binding = json.loads((source / "execution-binding.json").read_text())
    identity = alignment_snapshot.execution_identity(task_id, binding["run_id"], binding, config)
    sealed = alignment_snapshot.freeze_agent_output(source, identity)
    write_json(source / "execution.json", {"task_id": task_id, "status": "agent_infrastructure_error",
        "error_type": "frozen_web_environment_gap", "timed_out": False,
        "output_snapshot_sha256": sealed["manifest_sha256"]})
    write_json(source / "runtime-result.json", {"task_id": task_id, "run_id": binding["run_id"],
        "status": "infrastructure_error", "error_type": "frozen_web_environment_gap", "score": None,
        "gateway_main_errors": [], "transcript_model_errors": [], "unconfirmed_agent_abort": False})
    def classify(actual, original):
        assert actual == rows and original["frozen_web"] == config["frozen_web"]
        return {"environment_error": False, "optional_missing_urls": [rows[0]["url"]]}
    monkeypatch.setattr(frozen_web_runtime, "classify_requests", classify, raising=False)
    return source


def web_gap_overrides():
    return {"frozen_web_recovery_policy": grade_recovery.WEB_GAP_POLICY, "grading_recovery_max_requests": 0}


def test_web_gap_recovery_scores_only_copied_sealed_outputs_and_is_idempotent(web_gap_source, tmp_path, monkeypatch):
    source = web_gap_source
    original = all_bytes(source)
    attempt = tmp_path / "deterministic-attempt"
    receipt = grade_recovery.prepare_recovery(source, attempt, web_gap_overrides())
    assert receipt["frozen_web_recovery_policy"] == grade_recovery.WEB_GAP_POLICY
    assert receipt["web_gate_reassessment"]["classification"]["environment_error"] is False
    assert receipt["max_new_requests"] == 0 and receipt["new_agent_executions"] == 0
    assert receipt["source_recovery_manifest_sha256"] is None
    seal = json.loads((attempt / "grading-recovery-manifest.json").read_text())
    assert seal["recoverable"] and not seal["mock_required"] and seal["mock_snapshot"] is None
    assert not (source / "grading-recovery-manifest.json").exists()
    calls = []
    def execute(task_id, bank, output, config):
        calls.append(task_id)
        assert config["grade_recovery"]["attempt"] == str(attempt)
        assert config["grading_recovery_max_requests"] == 0
        assert json.loads((output / "execution.json").read_text())["status"] == "agent_infrastructure_error"
        result = {"status": "completed", "score": .75, "task_id": task_id, "run_id": receipt["scoring_run_id"]}
        write_json(output / "runtime-result.json", result)
        return result
    monkeypatch.setattr(runtime, "execute_task", execute)
    assert grade_recovery.run_recovery(attempt)["score"] == .75
    assert grade_recovery.run_recovery(attempt)["score"] == .75
    assert grade_recovery.prepare_recovery(source, attempt, web_gap_overrides())["status"] == "completed"
    assert calls == [receipt["task_id"]]
    assert grade_recovery.verify_recovery(attempt)["copied_recovery_manifest_sha256"] == hashlib.sha256(
        (attempt / "grading-recovery-manifest.json").read_bytes()).hexdigest()
    assert all_bytes(source) == original


@pytest.mark.parametrize("change", ["real_web_error", "other_agent_error", "prior_grading", "new_model_allowance"])
def test_web_gap_recovery_rejects_unproven_or_nonzero_request_cases(web_gap_source, tmp_path, monkeypatch, change):
    from scripts.wildclawbench import frozen_web_runtime

    source = web_gap_source
    settings = web_gap_overrides()
    if change == "real_web_error":
        monkeypatch.setattr(frozen_web_runtime, "classify_requests", lambda *args: {"environment_error": True})
    elif change == "other_agent_error":
        path = source / "execution.json"
        value = json.loads(path.read_text()); value["error_type"] = "provider_error"; write_json(path, value)
    elif change == "prior_grading":
        write_json(source / "grading-recovery-manifest.json", {})
    else:
        settings["grading_recovery_max_requests"] = 1
    with pytest.raises(ValueError):
        grade_recovery.prepare_recovery(source, tmp_path / "attempt", settings)


@pytest.mark.parametrize("change", ["classification", "seal"])
def test_web_gap_reassessment_and_new_seal_cannot_be_changed(web_gap_source, tmp_path, monkeypatch, change):
    from scripts.wildclawbench import frozen_web_runtime

    attempt = tmp_path / "attempt"
    grade_recovery.prepare_recovery(web_gap_source, attempt, web_gap_overrides())
    if change == "classification":
        monkeypatch.setattr(frozen_web_runtime, "classify_requests", lambda *args: {"environment_error": False})
    else:
        path = attempt / "grading-recovery-manifest.json"
        path.chmod(0o644)
        path.write_text(path.read_text() + " ")
    with pytest.raises(ValueError, match="reassessment"):
        grade_recovery.verify_recovery(attempt, require_result=False)


@pytest.mark.parametrize("expression,allowed", [
    ("__import__('json')", True), ("__import__('requests')", False),
    ("__import__(kwargs['module'])", False), ("eval('1')", False),
])
def test_web_gap_grader_allows_only_literal_local_stdlib_imports(web_gap_source, tmp_path, expression, allowed):
    source = web_gap_source
    manifest = json.loads((source / "agent-output-manifest.json").read_text())
    (source / "agent-output-manifest.json").unlink()
    checks = "def grade(**kwargs):\n    " + expression + "\n    return {'overall_score': .75}\n"
    (source / "automated-checks.py").write_text(checks)
    variant = json.loads((source / "task-variant.json").read_text())
    variant["modified_checks_sha256"] = hashlib.sha256(checks.encode()).hexdigest()
    write_json(source / "task-variant.json", variant)
    seal = alignment_snapshot.freeze_agent_output(source, manifest["identity"])
    execution = json.loads((source / "execution.json").read_text())
    execution["output_snapshot_sha256"] = seal["manifest_sha256"]
    write_json(source / "execution.json", execution)
    if allowed:
        assert grade_recovery.prepare_recovery(source, tmp_path / "attempt", web_gap_overrides())["status"] == "prepared"
    else:
        with pytest.raises(ValueError, match="local deterministic grader"):
            grade_recovery.prepare_recovery(source, tmp_path / "attempt", web_gap_overrides())


def test_zero_request_allowance_requires_explicit_web_gap_policy(tmp_path):
    source = source_fixture(tmp_path)
    with pytest.raises(ValueError, match="grading_recovery_max_requests"):
        grade_recovery.prepare_recovery(source, tmp_path / "attempt", {"grading_recovery_max_requests": 0})


def test_deterministic_result_reuses_without_agent_or_grader_and_is_idempotent(tmp_path, monkeypatch):
    source = source_fixture(tmp_path, completed=True)
    original = all_bytes(source)
    attempt = tmp_path / "attempt"
    receipt = grade_recovery.prepare_recovery(source, attempt, overrides(
        local_judge_enable_thinking=False, local_judge_max_tokens=4096))
    assert receipt["deterministic_reuse"] and receipt["judge_policy_changed"] and not receipt["full_rejudge"]
    monkeypatch.setattr(runtime, "execute_task", lambda *a: pytest.fail("No new Agent or grader allowed"))
    assert grade_recovery.run_recovery(attempt)["score"] == .375
    assert grade_recovery.run_recovery(attempt)["score"] == .375
    final = grade_recovery.verify_recovery(attempt)
    assert final["source_run_id"] == "old-execution"
    assert final["scoring_run_id"] != final["source_run_id"]
    assert final["new_agent_executions"] == 0
    assert all_bytes(source) == original


def test_same_policy_replays_success_but_changed_policy_requires_full_rejudge(tmp_path):
    source = source_fixture(tmp_path, successful=True)
    same = grade_recovery.prepare_recovery(source, tmp_path / "same", overrides())
    assert same["cached_successful_requests"] == 1 and not same["full_rejudge"]
    changed = grade_recovery.prepare_recovery(source, tmp_path / "changed", overrides(
        local_judge_enable_thinking=False, local_judge_max_tokens=4096))
    assert changed["cached_successful_requests"] == 0 and changed["full_rejudge"]
    cache = json.loads((tmp_path / "same" / "model-replay.json").read_text())
    request = (tmp_path / "gateway" / "old-execution" / "request" / "incoming.json").read_bytes()
    assert grading_cache.request_key("http://new-gateway/runs/new/local-judge/v1/chat/completions",
                                    request, same["judge_policy_sha256"]) in cache["entries"]


def test_independent_judge_temperature_changes_policy_and_prevents_old_score_replay(tmp_path):
    source = source_fixture(tmp_path, successful=True)
    same = grade_recovery.prepare_recovery(source, tmp_path / "same", overrides())
    changed = grade_recovery.prepare_recovery(source, tmp_path / "greedy", overrides(local_judge_temperature=0))
    assert changed["judge_policy"]["temperature"] == 0
    assert same["judge_policy"]["temperature"] is None
    assert changed["judge_policy_changed"] and changed["full_rejudge"]
    assert changed["cached_successful_requests"] == 0
    assert changed["judge_policy_sha256"] != same["judge_policy_sha256"]


def test_reference_version_changes_judge_cache_identity_and_cannot_override_recovery(tmp_path):
    source = source_fixture(tmp_path, successful=True)
    config = json.loads((source / "runtime-config.json").read_text())
    reference = {"policy": "frozen-web-grading-reference-v1", "manifest": "/private/manifest.json", "sha256": "a" * 64}
    original = grade_recovery.judge_policy(config)
    rebased = grade_recovery.judge_policy({**config, "frozen_web_grading_reference": reference})
    assert canonical_hash(original) != canonical_hash(rebased)
    changed = grade_recovery.judge_policy({**config, "frozen_web_grading_reference": {**reference, "sha256": "b" * 64}})
    assert canonical_hash(changed) != canonical_hash(rebased)
    with pytest.raises(ValueError, match="only explicit judge"):
        grade_recovery.prepare_recovery(source, tmp_path / "changed", overrides(frozen_web_grading_reference=reference))


@pytest.mark.parametrize("completed", [False, True])
@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("target", ["manifest", "gt"])
def test_recovery_shortcuts_authenticate_actual_private_reference(tmp_path, monkeypatch, completed, missing, target):
    def digest(path):
        return hashlib.sha256(path.read_bytes()).hexdigest()

    corpus = tmp_path / "public/manifest.json"
    origin = {"url": "https://example.org/data", "sha256": hashlib.sha256(b"public evidence").hexdigest()}
    write_json(corpus, {"resources": [{**origin, "status": 200}], "tasks": [{"task_id": "03_fixture"}]})
    private = tmp_path / "private"
    values = private / "03_fixture/gt/values.json"
    write_json(values, {"count": 1})
    builder = private / "builder.py"
    builder.write_text("# deterministic source-derived fixture\n")
    manifest = private / "manifest.json"
    write_json(manifest, {"schema": REFERENCE_POLICY,
        "corpus_manifest": {"path": str(corpus), "sha256": digest(corpus)},
        "builder_source": {"path": "builder.py", "sha256": digest(builder)},
        "tasks": {"03_fixture": {"status": "complete", "problems": [], "gt_path": "03_fixture/gt",
            "files": [{"path": "values.json", "sha256": digest(values)}], "sources": [origin]}}})
    source = source_fixture(tmp_path, completed=True, config_overrides={
        "frozen_web": {"policy": "frozen-web-v1", "manifest": str(corpus), "sha256": digest(corpus)},
        "frozen_web_grading_reference": {"policy": REFERENCE_POLICY, "manifest": str(manifest),
                                         "sha256": digest(manifest)}})
    attempt = tmp_path / "attempt"
    receipt = grade_recovery.prepare_recovery(source, attempt, overrides())
    assert receipt["deterministic_reuse"]
    monkeypatch.setattr(runtime, "execute_task", lambda *a: pytest.fail("No new Agent or grader allowed"))
    if completed:
        assert grade_recovery.run_recovery(attempt)["score"] == .375
    changed = manifest if target == "manifest" else values
    if missing:
        changed.unlink()
    else:
        changed.write_text("changed")
    with pytest.raises(FrozenReferenceError):
        grade_recovery.run_recovery(attempt)


@pytest.mark.parametrize("name", ["workspace/answer.txt", "chat.jsonl", "model-replay.json", "runtime-config.json"])
def test_attempt_tampering_fails_closed(tmp_path, name):
    source = source_fixture(tmp_path)
    attempt = tmp_path / "attempt"
    grade_recovery.prepare_recovery(source, attempt, overrides())
    (attempt / name).write_text("changed")
    with pytest.raises((ValueError, alignment_snapshot.SnapshotError)):
        grade_recovery.verify_recovery(attempt, require_result=False)


def test_source_tampering_and_agent_config_overrides_are_rejected(tmp_path):
    source = source_fixture(tmp_path)
    attempt = tmp_path / "attempt"
    with pytest.raises(ValueError, match="only explicit judge"):
        grade_recovery.prepare_recovery(source, attempt, overrides(required_shared_skill="audit"))
    grade_recovery.prepare_recovery(source, attempt, overrides())
    (source / "runtime-result.json").write_text("{}")
    with pytest.raises(ValueError, match="Original"):
        grade_recovery.verify_recovery(attempt, require_result=False)


def test_started_attempt_cannot_silently_receive_a_new_allowance(tmp_path, monkeypatch):
    source = source_fixture(tmp_path)
    attempt = tmp_path / "attempt"
    grade_recovery.prepare_recovery(source, attempt, overrides())
    def fail(*args):
        raise RuntimeError("interrupted")
    monkeypatch.setattr(runtime, "execute_task", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        grade_recovery.run_recovery(attempt)
    with pytest.raises(ValueError, match="already started"):
        grade_recovery.run_recovery(attempt)


def test_real_runtime_rescore_uses_original_binding_and_never_executes_agent(tmp_path, monkeypatch):
    source = source_fixture(tmp_path)
    attempt = tmp_path / "attempt"
    grade_recovery.prepare_recovery(source, attempt, overrides(
        local_judge_enable_thinking=False, local_judge_max_tokens=4096))
    work = tmp_path / "task-input"
    (work / "exec").mkdir(parents=True)
    spec = {"task_id": "03_fixture", "prompt": "task", "timeout_seconds": 300,
            "workspace_path": str(work), "automated_checks": "unused", "warmup": ""}
    calls = []
    def docker(args, *a, **kw):
        calls.append(args)
        assert not ("openclaw" in args and "agent" in args), "Agent was rerun"
        return subprocess.CompletedProcess(args, 0, "", "")
    grading = types.ModuleType("src.utils.grading")
    grading.extract_usage_from_jsonl = lambda path: {}
    monkeypatch.setitem(sys.modules, "src.utils.grading", grading)
    monkeypatch.setattr(runtime.environment, "paths", lambda c: {"upstream": tmp_path, "assets": tmp_path / "assets"})
    monkeypatch.setattr(runtime.environment, "container_api_url", lambda *a, **kw: "http://new/v1")
    monkeypatch.setattr(runtime.environment, "openclaw_config", lambda *a, **kw: {})
    monkeypatch.setattr(runtime.environment, "apply_python_bootstrap", lambda *a, **kw: None)
    monkeypatch.setattr(runtime.environment, "apply_local_tool_adapters", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "task_spec", lambda *a: spec)
    monkeypatch.setattr(runtime, "_docker", docker)
    monkeypatch.setattr(runtime, "_copy_in", lambda *a, **kw: None)
    monkeypatch.setattr(runtime, "_grade", lambda *a, **kw: ({"overall_score": .75}, []))
    original = all_bytes(source)
    monkeypatch.setattr(runtime, "execute_task", lambda task, bank, out, conf:
                        runtime._execute_child(task, bank, out, conf, True))
    result = grade_recovery.run_recovery(attempt)
    assert result["status"] == "completed", result.get("error")
    assert result["score"] == .75 and result["rescore"]
    assert grade_recovery.verify_recovery(attempt)["source_run_id"] == "old-execution"
    assert all_bytes(source) == original
    assert any(command[:2] == ["rm", "--force"] for command in calls)


@pytest.fixture
def installed_cache(tmp_path, monkeypatch):
    # install() intentionally wraps the real libraries as in the private grader;
    # register restoration first so these wrappers never leak into other tests.
    for owner, name in ((httpx.Client, "send"), (requests.Session, "send"), (urllib.request, "urlopen")):
        monkeypatch.setattr(owner, name, getattr(owner, name))
    def install(entries=None, limit=2, policy="same"):
        cache, captures = tmp_path / "cache.json", tmp_path / "captures.json"
        write_json(cache, {"judge_policy_sha256": policy, "max_new_requests": limit, "entries": entries or {}})
        events = []
        grading_cache.install({"_is_local_model_api": lambda url: "/v1/" in url,
                               "_audit": lambda *a, **kw: events.append(kw)}, str(cache), str(captures))
        return captures, events
    return install


def test_exact_success_cache_skips_backend_missing_request_calls_once(installed_cache):
    old = b'{"model":"q","messages":[{"role":"user","content":"old"}]}'
    new = b'{"model":"q","messages":[{"role":"user","content":"new"}]}'
    url = "http://fake/v1/chat/completions"
    key = grading_cache.request_key(url, old, "same")
    captures, audit = installed_cache({key: {"status": 200, "body": response().decode()}})
    requests_sent = []
    def backend(request):
        requests_sent.append(request.content)
        return httpx.Response(200, content=response())
    with httpx.Client(transport=httpx.MockTransport(backend)) as client:
        assert client.post(url, content=old).status_code == 200
        assert client.post(url, content=new).status_code == 200
        assert client.post(url, content=new).status_code == 200
    assert requests_sent == [new]
    assert len(audit) == 2 and all(event["cached_response"] for event in audit)
    assert json.loads(captures.read_text())["requests"] == 1


def test_failed_requests_keep_allowance_and_are_not_cached(installed_cache):
    captures, audit = installed_cache(limit=2)
    sent = []
    def backend(request):
        sent.append(1)
        return httpx.Response(200, content=response("", "length"))
    with httpx.Client(transport=httpx.MockTransport(backend)) as client:
        for _ in range(2):
            client.post("http://fake/v1/chat/completions", json={"model": "q"})
        with pytest.raises(RuntimeError, match="budget exhausted"):
            client.post("http://fake/v1/chat/completions", json={"model": "q"})
    assert len(sent) == 2
    assert json.loads(captures.read_text())["requests"] == 2
    assert audit[-1]["error"]


def test_transport_error_keeps_reservation(installed_cache):
    captures, _ = installed_cache(limit=1)
    def fail(request):
        raise httpx.ConnectError("offline", request=request)
    with httpx.Client(transport=httpx.MockTransport(fail)) as client:
        with pytest.raises(httpx.ConnectError):
            client.post("http://fake/v1/chat/completions", json={})
        with pytest.raises(RuntimeError, match="budget exhausted"):
            client.post("http://fake/v1/chat/completions", json={})
    assert json.loads(captures.read_text())["requests"] == 1


@pytest.mark.parametrize("library", ["httpx", "requests", "urllib"])
def test_zero_request_allowance_blocks_every_model_transport(installed_cache, monkeypatch, library):
    def forbidden(*args, **kwargs):
        pytest.fail("Zero-request recovery must not reach a model transport")
    monkeypatch.setattr(requests.Session, "send", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    captures, audit = installed_cache(limit=0)
    with pytest.raises(RuntimeError, match="budget exhausted"):
        if library == "httpx":
            with httpx.Client(transport=httpx.MockTransport(forbidden)) as client:
                client.post("http://fake/v1/chat/completions", json={"model": "q"})
        elif library == "requests":
            requests.post("http://fake/v1/chat/completions", json={"model": "q"})
        else:
            urllib.request.urlopen(urllib.request.Request("http://fake/v1/chat/completions", data=b'{}'))
    assert audit[-1]["error"] == "Independent grading request budget exhausted"
    assert not captures.exists()


def test_invalid_json_and_truncated_responses_do_not_certify_success():
    request = b'{"response_format":{"type":"json_object"}}'
    assert grading_cache.successful_response(200, response(), request)
    assert not grading_cache.successful_response(200, response("not JSON"), request)
    assert not grading_cache.successful_response(200, response("{}", "length"), request)
    assert not grading_cache.successful_response(200, response(""), request)
    assert not grading_cache.successful_response(503, response(), request)
    assert grading_cache.request_key("http://a/v1/chat/completions", request, "A") != \
        grading_cache.request_key("http://a/v1/chat/completions", request, "B")


@pytest.mark.parametrize("library", ["requests", "urllib"])
def test_successful_replay_supports_other_official_grader_clients(installed_cache, library):
    url, body = "http://fake/v1/chat/completions", b'{"model":"q"}'
    key = grading_cache.request_key(url, body, "same")
    installed_cache({key: {"status": 200, "body": response().decode()}})
    if library == "requests":
        assert requests.post(url, data=body).status_code == 200
    else:
        with urllib.request.urlopen(urllib.request.Request(url, data=body)) as result:
            assert result.status == 200


def _appledouble_request():
    import base64
    data = bytes.fromhex('0005160700020000') + bytes(16) + (1).to_bytes(2, 'big')
    data += (9).to_bytes(4, 'big') + (38).to_bytes(4, 'big') + (3).to_bytes(4, 'big') + b'ABC'
    return {'messages': [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {
        'url': 'data:image/jpeg;base64,' + base64.b64encode(data).decode()}}]}]}


@pytest.fixture
def appledouble_source(tmp_path):
    source = source_fixture(tmp_path)
    for name in ('agent-output-manifest.json', 'grading-recovery-manifest.json', 'mock-replay.json',
                 'snapshots/pre-grade-mock-replay.json'):
        (source / name).unlink(missing_ok=True)
    config = json.loads((source / 'runtime-config.json').read_text())
    binding = json.loads((source / 'execution-binding.json').read_text())
    task_id = '01_Productivity_Flow_task_8_real_image_category'
    deadline = {'confirmed': True, 'outer_timeout': True}
    write_json(source / 'agent-deadline.json', deadline)
    write_json(source / 'agent-quiescence.json', {'quiescent': True, 'surviving_writers': [],
        'deadline_expired': True, 'agent_started_unix': 100})
    messages = [
        {'timestamp': '1970-01-01T00:01:40Z', 'message': {'role': 'assistant', 'stopReason': 'toolUse',
            'content': [{'type': 'toolCall', 'name': 'exec', 'id': 'helper', 'arguments': {}}]}},
        {'timestamp': '1970-01-01T00:01:45Z', 'message': {'role': 'assistant', 'stopReason': 'toolUse',
            'content': [{'type': 'toolCall', 'name': 'process', 'id': 'poll', 'arguments': {}}]}},
    ]
    (source / 'chat.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in messages))
    directory = Path(config['gateway_log_dir']) / binding['run_id'] / 'bad-image'
    request = _appledouble_request()
    write_json(directory / 'request.json', request)
    write_json(directory / 'incoming.json', request)
    record = {'request_id': directory.name, 'run_id': binding['run_id'], 'role': 'main',
        'status': 'error', 'purpose': 'unbound_execution', 'http_status': 400,
        'error_code': 'context_tokenization_rejected', 'input_rejection_code': 'context_tokenization_rejected',
        'upstream_attempted': False, 'started_unix': 101, 'finished_unix': 102}
    write_json(directory / 'record.json', record)
    identity = alignment_snapshot.execution_identity(task_id, binding['run_id'], binding, config)
    sealed = alignment_snapshot.freeze_agent_output(source, identity)
    write_json(source / 'execution.json', {'task_id': task_id, 'status': 'agent_infrastructure_error',
        'error_type': 'main_model_api_failure', 'timed_out': True, 'task_deadline_evidence': deadline,
        'output_snapshot_sha256': sealed['manifest_sha256']})
    write_json(source / 'runtime-result.json', {'task_id': task_id, 'run_id': binding['run_id'],
        'status': 'infrastructure_error', 'error_type': 'main_model_api_failure', 'score': None,
        'gateway_main_errors': [{**record, 'evidence_directory': str(directory)}],
        'transcript_model_errors': [], 'unconfirmed_agent_abort': False})
    return source


def test_appledouble_recovery_preserves_source_and_uses_real_grader_once(appledouble_source, tmp_path, monkeypatch):
    source, attempt = appledouble_source, tmp_path / 'input-recovery'
    original = all_bytes(source)
    receipt = grade_recovery.prepare_recovery(source, attempt, {
        'task_input_recovery_policy': grade_recovery.TASK_INPUT_POLICY, 'grading_recovery_max_requests': 0})
    assert receipt['task_input_reassessment']['rejected_requests'] == 1
    assert receipt['source_recovery_manifest_sha256'] is None
    assert receipt['new_agent_executions'] == 0
    calls = []
    def grade(task, bank, output, config):
        calls.append(task)
        assert config['grading_recovery_max_requests'] == 0
        assert json.loads((output / 'execution.json').read_text())['status'] == 'agent_infrastructure_error'
        return {'task_id': task, 'run_id': receipt['scoring_run_id'], 'status': 'completed', 'score': 0.0}
    monkeypatch.setattr(runtime, 'execute_task', grade)
    assert grade_recovery.run_recovery(attempt)['score'] == 0
    assert grade_recovery.run_recovery(attempt)['score'] == 0
    assert calls == [receipt['task_id']]
    assert all_bytes(source) == original


@pytest.mark.parametrize('change', ['provider', 'stream', 'normal_image', 'changed_record', 'no_later_activity'])
def test_appledouble_client_classification_rejects_ambiguous_cases(appledouble_source, change):
    source = appledouble_source
    raw = json.loads((source / 'runtime-result.json').read_text())
    record = raw['gateway_main_errors'][0]
    directory = Path(record['evidence_directory'])
    request = json.loads((directory / 'request.json').read_text())
    messages = [json.loads(line) for line in (source / 'chat.jsonl').read_text().splitlines()]
    assert len(runtime._tool_input_errors([record], messages)[1]) == 1
    if change == 'provider': record['upstream_attempted'] = True
    elif change == 'stream':
        request['stream'] = True; write_json(directory / 'request.json', request)
    elif change == 'normal_image':
        request['messages'][0]['content'][0]['image_url']['url'] = 'data:image/png;base64,aGVsbG8='
        write_json(directory / 'request.json', request); write_json(directory / 'incoming.json', request)
    elif change == 'changed_record':
        stored = json.loads((directory / 'record.json').read_text()); stored['finished_unix'] += 1
        write_json(directory / 'record.json', stored)
    else: messages = messages[:1]
    remaining, classified = runtime._tool_input_errors([record], messages)
    assert remaining == [record] and classified == []


@pytest.mark.parametrize('change', ['provider', 'active_writer', 'prior_grade', 'positive_allowance'])
def test_appledouble_recovery_rejects_nonrecoverable_sources(appledouble_source, tmp_path, change):
    source = appledouble_source
    options = {'task_input_recovery_policy': grade_recovery.TASK_INPUT_POLICY, 'grading_recovery_max_requests': 0}
    if change == 'provider':
        raw = json.loads((source / 'runtime-result.json').read_text())
        raw['gateway_main_errors'][0]['upstream_attempted'] = True
        write_json(source / 'runtime-result.json', raw)
    elif change == 'active_writer':
        q = json.loads((source / 'agent-quiescence.json').read_text()); q['surviving_writers'] = [9]
        write_json(source / 'agent-quiescence.json', q)
    elif change == 'prior_grade': write_json(source / 'grading-recovery-manifest.json', {})
    else: options['grading_recovery_max_requests'] = 1
    with pytest.raises(ValueError):
        grade_recovery.prepare_recovery(source, tmp_path / 'recovery', options)
