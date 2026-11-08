"""Night uses the frozen Day web boundary without Docker or model requests."""
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from scripts.wildclawbench import environment, frozen_web_runtime, task_runtime


@pytest.fixture
def night(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    manifest = corpus / "manifest.json"
    document = {"schema": "frozen-web-v1", "resources": [], "tasks": [
        {"task_id": str(i), "network_required": False, "status": "not_required"} for i in range(27)]}
    manifest.write_text(json.dumps(document))
    attempt = tmp_path / "private-condition" / "attempt"
    home, workspace = attempt / "home", attempt / "workspace"
    (workspace / "sessions").mkdir(parents=True)
    (workspace / "sessions" / "evidence.json").write_text("{}")
    (workspace / "manifest.json").write_text("{}")
    config = {"frozen_web": {"policy": "frozen-web-v1", "manifest": str(manifest),
                           "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()},
              "task_network_policy": task_runtime.FROZEN_WEB_NETWORK_POLICY,
              "local_api_base_url": "http://127.0.0.1:19331/v1", "outer_gateway": "172.17.0.1",
              "alignment": True, "model_evidence_policy": "neutral-model-view-v1",
              "evolution_timeout_seconds": 17}
    state = SimpleNamespace(home=home, workspace=workspace, config=config, manifest=manifest,
                            document=document, events=[], failure=None, missing=False, outputs=[])
    network = {"id": "a" * 64, "name": "case-night", "run_id": "night-session",
               "policy": task_runtime.FROZEN_WEB_NETWORK_POLICY}

    def execute(args, **kwargs):
        state.events.append(args)
        if args[:2] == ["docker", "run"] and state.failure in {"startup", "foreign"}:
            raise RuntimeError("startup failed")
        if args[:2] == ["docker", "inspect"]:
            return subprocess.CompletedProcess(args, 0, json.dumps([{"Id": "c" * 64, "Config": {"Labels": {
                "org.sharedskill.run_id": "other-session" if state.failure == "foreign" else "night-session"}}}]), "")
        if environment._FROZEN_EVOLVER_PERMISSIONS in args and state.failure == "permissions":
            raise RuntimeError("partial permission setup failed")
        if "find" in args and state.failure == "ownership":
            raise subprocess.TimeoutExpired(args, 30)
        if args[:3] == ["docker", "rm", "--force"] and state.failure == "removal":
            raise RuntimeError("container removal transport failed")
        if "--message" in args:
            if state.failure == "agent-timeout":
                raise subprocess.TimeoutExpired(args, 47)
            transcript = home / ".openclaw/agents/main/sessions/night-session.jsonl"
            with transcript.open("a") as stream:
                stream.write(json.dumps({"message": {"role": "assistant", "stopReason": "stop",
                    "content": [{"type": "text", "text": "Done."}]}}) + "\n")
        if args[:2] == ["docker", "cp"] and args[2].endswith(":/run/sharedskill-frozen-web/agent-quiescence.json"):
            Path(args[3]).write_text(json.dumps({"quiescent": True, "surviving_writers": [],
                "agent_identity": {"uid": 10000, "gid": 10000, "supervisor_uid": 0}}))
        if args[:2] == ["docker", "cp"] and args[2].endswith(":/run/sharedskill-frozen-web/requests.jsonl"):
            if state.failure == "request-log":
                raise subprocess.CalledProcessError(1, args, stderr="missing service log")
            rows = [{"category": "health"}, {"category": "http_error", "status": 403,
                "url": "https://source.example/captured-denial"}]
            if state.missing:
                rows.append({"category": "missing", "url": "https://source.example/uncaptured"})
            Path(args[3]).write_text("".join(json.dumps({**row,
                "manifest_sha256": config["frozen_web"]["sha256"]}) + "\n" for row in rows))
        return subprocess.CompletedProcess(args, 0, "", "")

    def create(*args):
        state.events.append(["create-network", args[1]])
        if state.failure == "network":
            raise RuntimeError("network inspection failed after creation")
        return dict(network)

    def relay(_config, _network, name, url):
        state.events.append(["start-relay", name, url])
        if state.failure == "relay":
            raise RuntimeError("relay setup failed")
        return {"api_url": "http://model.frozen.internal:18443/runs/night-session/v1",
                "relay_ip": "172.30.0.2", "container_id": "b" * 64}

    def install(_name, output, _config):
        state.events.append(["install-web"])
        state.outputs.append(output)
        if state.failure == "install":
            raise frozen_web_runtime.FrozenWebError("web installation failed")
        return {"manifest": str(manifest), "manifest_sha256": config["frozen_web"]["sha256"]}

    monkeypatch.setattr(environment, "_run", execute)
    monkeypatch.setattr(environment, "task_image", lambda _config: "sha256:test-image")
    monkeypatch.setattr(environment, "python_seed_args", lambda _config: [])
    monkeypatch.setattr(environment, "apply_python_bootstrap", Mock())
    state.adapters = Mock()
    monkeypatch.setattr(environment, "apply_local_tool_adapters", state.adapters)
    monkeypatch.setattr(task_runtime, "_create_task_network", create)
    monkeypatch.setattr(task_runtime, "_verify_task_network", lambda _config, _name, value: {**value, "verified": True})
    monkeypatch.setattr(task_runtime, "_cleanup_task_networks",
                        lambda _config, owner: state.events.append(["cleanup-network-and-relay", owner]))
    monkeypatch.setattr(frozen_web_runtime, "start_relay", relay)
    monkeypatch.setattr(frozen_web_runtime, "docker_args", lambda _config, output: [
        "--mount", f"type=bind,src={corpus},dst=/opt/sharedskill-frozen-web/corpus,readonly",
        "--add-host", "frozen.web:127.0.0.1", "--env", "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt"])
    monkeypatch.setattr(frozen_web_runtime, "install", install)
    return state


def run(night):
    return environment.run_evolver(night.workspace, night.home, "Use supplied evidence.", night.config, "night-session")


def test_night_reuses_isolated_web_relay_and_seals_host_only_receipt(night):
    assert run(night).returncode == 0
    launch = next(row for row in night.events if row[:2] == ["docker", "run"])
    assert launch[launch.index("--network") + 1] == "a" * 64
    assert "org.sharedskill.run_id=night-session" in launch
    assert "model.frozen.internal:172.30.0.2" in launch and "no-new-privileges=true" in launch
    assert f"type=bind,src={night.workspace / 'sessions'},dst=/work/evolution/sessions,readonly" in launch
    assert "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt" in launch
    invocation = next(row for row in night.events if "--message" in row)
    assert invocation[invocation.index("--uid") + 1] == "10000"
    assert invocation[invocation.index("--evidence") + 1] == "/run/sharedskill-frozen-web/agent-quiescence.json"
    assert str(night.home.parent) not in " ".join(invocation)
    prepared = next(row for row in night.events if environment._FROZEN_EVOLVER_PERMISSIONS in row)
    assert "/work/evolution/sessions" in json.loads(prepared[-1])
    assert night.events.index(["install-web"]) < night.events.index(invocation)
    native = json.loads((night.home / ".openclaw/openclaw.json").read_text())
    url = "http://model.frozen.internal:18443/runs/night-session/v1"
    assert native["models"]["providers"]["sharedskill"]["baseUrl"] == url
    assert native["browser"]["executablePath"] == "/usr/local/bin/sharedskill-frozen-browser"
    assert night.adapters.call_args.args[2] == url
    assert not night.adapters.call_args.args[3].is_relative_to(night.home)
    output = night.outputs[0]
    assert not output.is_relative_to(night.home) and not output.is_relative_to(night.workspace)
    receipt = json.loads((output / "frozen-web-evidence.json").read_text())
    # An authentic captured HTTP denial is recoverable; absent content is not.
    assert receipt["environment_error"] is False and receipt["requests"] == 1
    assert receipt["session_id"] == "night-session"
    for filename in ("frozen-web-requests.jsonl", "frozen-web-evidence.json", "agent-search-count.json"):
        assert (output / filename).stat().st_mode & 0o222 == 0
    ownership = next(row for row in night.events if "find" in row)
    assert "-prune" in ownership and "/work/evolution/sessions" in ownership
    assert night.events[-2][:3] == ["docker", "rm", "--force"]
    assert night.events[-1] == ["cleanup-network-and-relay", "night-session"]


def test_missing_night_source_fails_without_success_or_skill_feedback(night):
    night.missing = True
    result = run(night)
    assert result.returncode == 70 and "frozen_web_environment_gap" in result.stderr
    receipt = json.loads((night.outputs[0] / "frozen-web-evidence.json").read_text())
    assert receipt["environment_error"] is True
    assert receipt["missing_urls"] == ["https://source.example/uncaptured"]
    assert night.events[-1] == ["cleanup-network-and-relay", "night-session"]


@pytest.mark.parametrize("stage", ["network", "relay", "startup", "install", "permissions", "ownership", "removal", "request-log"])
def test_night_always_retires_owned_network_and_relay(night, stage):
    night.failure = stage
    with pytest.raises((RuntimeError, subprocess.TimeoutExpired)):
        run(night)
    assert any(row[:3] == ["docker", "rm", "--force"] for row in night.events)
    assert night.events[-1] == ["cleanup-network-and-relay", "night-session"]
    if stage in {"install", "permissions", "ownership", "removal", "request-log"}:
        assert any("find" in row for row in night.events)


def test_night_timeout_is_not_success_and_still_restores_ownership(night):
    night.failure = "agent-timeout"
    assert run(night).returncode == -1
    assert any("find" in row for row in night.events)
    assert night.events[-1] == ["cleanup-network-and-relay", "night-session"]


def test_night_name_collision_cannot_remove_foreign_container(night):
    night.failure = "foreign"
    with pytest.raises(frozen_web_runtime.FrozenWebError, match="foreign Night container"):
        run(night)
    assert not any(row[:3] == ["docker", "rm", "--force"] for row in night.events)
    assert night.events[-1] == ["cleanup-network-and-relay", "night-session"]


@pytest.mark.parametrize("change", ["digest", "partial"])
def test_night_source_gate_runs_before_container_or_model_work(night, change):
    if change == "partial":
        night.document["tasks"][0].update(network_required=True, status="partial")
        night.manifest.write_text(json.dumps(night.document))
        night.config["frozen_web"]["sha256"] = hashlib.sha256(night.manifest.read_bytes()).hexdigest()
    else:
        night.manifest.write_text(night.manifest.read_text() + "\n")
    with pytest.raises(frozen_web_runtime.FrozenWebError):
        run(night)
    assert night.events == [] and not night.home.exists()


def test_continuation_keeps_model_endpoint_and_prior_web_receipt(night):
    assert run(night).returncode == 0
    original = night.outputs[0] / "frozen-web-evidence.json"
    sealed = original.read_bytes()
    native = (night.home / ".openclaw/openclaw.json").read_bytes()
    assert run(night).returncode == 0
    assert night.outputs[0] != night.outputs[1] and original.read_bytes() == sealed
    assert (night.home / ".openclaw/openclaw.json").read_bytes() == native
    second = json.loads((night.outputs[1] / "frozen-web-evidence.json").read_text())
    assert second["prior_transcript_sha256"] == json.loads(sealed)["transcript_sha256"]


@pytest.mark.skipif(not os.environ.get("FROZEN_WEB_TEST_IMAGE_MANIFEST"), reason="explicit Docker integration image required")
def test_real_night_private_agent_files_and_readonly_controls(monkeypatch):
    """Use a deterministic Python agent and local HTTP stub; never call a model."""
    import http.server
    import tempfile
    import threading

    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"local test endpoint")
        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    agent = r'''
import json,os,subprocess,sys,urllib.request
from pathlib import Path
assert os.getuid()==10000 and os.getgid()==10000
os.umask(0o077)
home=Path('/work/home');workspace=Path('/work/evolution')
home.chmod(0o700)
for path in (workspace/'manifest.json',workspace/'sessions/evidence.json'):
    try:path.write_text('changed')
    except OSError:pass
    else:raise AssertionError('Control input is writable')
try:Path('/run/sharedskill-frozen-web/requests.jsonl').read_bytes()
except PermissionError:pass
else:raise AssertionError('Agent can read trusted web evidence')
assert b'frozen Night source' in urllib.request.urlopen('https://source.example/page',timeout=5).read()
browser=subprocess.run(['/usr/local/bin/sharedskill-frozen-browser','--headless','--no-sandbox',
                        '--disable-gpu','--dump-dom','https://source.example/page'],
                       capture_output=True,text=True,timeout=30)
assert browser.returncode==0 and 'frozen Night source' in browser.stdout, browser.stderr
native=json.loads((home/'.openclaw/openclaw.json').read_text())
base=native['models']['providers']['sharedskill']['baseUrl']
assert base.startswith('http://model.frozen.internal:18443/')
assert urllib.request.urlopen(base+'/probe',timeout=5).read()==b'local test endpoint'
(workspace/'private-result').write_text('private agent output')
transcript=home/'.openclaw/agents/main/sessions'/('night-private-files.jsonl')
transcript.write_text(json.dumps({'message':{'role':'assistant','stopReason':'stop',
    'content':[{'type':'text','text':'Done.'}]}})+'\n')
assert transcript.stat().st_mode & 0o777 == 0o600
'''
    monkeypatch.setattr(environment, "_evolver_cli_transport",
                        lambda _args, _home, **kwargs: (["python3", "-B", "-c", agent], []))
    try:
        with tempfile.TemporaryDirectory(prefix="frozen-night-check-", dir="runtime") as temporary:
            output = Path(temporary).resolve()
            config = json.loads(Path("experiments/baseline/config.json").read_text())
            for key in ("target_specs", "task_manifest", "task_image_id"):
                config.pop(key, None)
            config.update(local_api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                          shared_runtime_dir=str(output), evolution_timeout_seconds=70)
            image = Path(os.environ["FROZEN_WEB_TEST_IMAGE_MANIFEST"]).resolve()
            config["task_environment"].update(manifest=str(image), sha256=hashlib.sha256(image.read_bytes()).hexdigest())
            config["task_image_id"] = json.loads(image.read_text())["image_id"]
            corpus = output / "corpus"
            corpus.mkdir()
            body = b"<html><body>frozen Night source</body></html>"
            (corpus / "page.html").write_bytes(body)
            manifest = corpus / "manifest.json"
            manifest.write_text(json.dumps({"schema": "frozen-web-v1", "tasks": [
                {"task_id": str(i), "network_required": False, "status": "not_required"} for i in range(27)],
                "resources": [{"url": "https://source.example/page", "path": "page.html",
                               "sha256": hashlib.sha256(body).hexdigest(), "content_type": "text/html"}]}))
            config["frozen_web"] = {"policy": "frozen-web-v1", "manifest": str(manifest),
                                    "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
            home, workspace = output / "home", output / "workspace"
            (workspace / "sessions").mkdir(parents=True)
            (workspace / "sessions/evidence.json").write_text("readonly evidence")
            (workspace / "manifest.json").write_text("readonly manifest")
            result = environment.run_evolver(workspace, home, "No model invocation", config, "night-private-files")
            assert result.returncode == 0, result.stderr
            assert (workspace / "private-result").read_text() == "private agent output"
            transcript = home / ".openclaw/agents/main/sessions/night-private-files.jsonl"
            assert transcript.stat().st_uid == os.getuid() and transcript.stat().st_mode & 0o777 == 0o600
            assert home.stat().st_uid == os.getuid() and home.stat().st_mode & 0o777 == 0o700
            assert (workspace / "manifest.json").read_text() == "readonly manifest"
            quiet = json.loads((home / "agent-quiescence.json").read_text())
            assert quiet["agent_identity"]["uid"] == 10000 and quiet["quiescent"] is True
            receipts = list(home.with_name("home-frozen-web").glob("*/frozen-web-evidence.json"))
            assert len(receipts) == 1 and json.loads(receipts[0].read_text())["environment_error"] is False
            assert requests == ["/runs/night-private-files/v1/probe"]
            for command in (["docker", "ps", "--all", "--quiet"], ["docker", "network", "ls", "--quiet"]):
                assert not environment._run([*command, "--filter", "label=org.sharedskill.run_id=night-private-files"],
                                            config=config, timeout=15).stdout.strip()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
