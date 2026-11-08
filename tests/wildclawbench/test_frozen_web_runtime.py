"""Immutable corpus gating, origin trust, and owned fixed-target relay boundaries."""
import hashlib
import json
import subprocess
import os
from unittest.mock import patch

import pytest

from scripts.wildclawbench import frozen_web_runtime as runtime


@pytest.mark.skipif(not os.environ.get("FROZEN_WEB_TEST_IMAGE_MANIFEST"), reason="explicit Docker integration image required")
def test_real_case_browser_tls_model_relay_and_no_public_egress():
    """Exercise the actual nonroot browser; temporary case data is always removed."""
    import http.server
    import tempfile
    import threading
    import uuid
    from pathlib import Path
    from scripts.wildclawbench import environment, task_runtime

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"fixed-endpoint-reachable")
        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("0.0.0.0", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = json.loads(Path("experiments/baseline/config.json").read_text())
    for key in ("target_specs", "task_manifest", "task_image_id"):
        config.pop(key, None)
    image = Path(os.environ["FROZEN_WEB_TEST_IMAGE_MANIFEST"]).resolve()
    config["task_environment"].update(manifest=str(image), sha256=hashlib.sha256(image.read_bytes()).hexdigest())
    config.update(local_api_base_url=f"http://127.0.0.1:{server.server_port}/v1",
                  task_network_policy=task_runtime.FROZEN_WEB_NETWORK_POLICY)
    name = "sharedskill-task-webcheck-" + uuid.uuid4().hex[:12]
    network = relay = None
    with tempfile.TemporaryDirectory(prefix="frozen-web-check-", dir="runtime") as temp:
        output = Path(temp).resolve()
        config["shared_runtime_dir"] = str(output)
        body = b"<html><title>Frozen Test</title><body>frozen local evidence</body></html>"
        (output / "page.html").write_bytes(body)
        manifest = {"schema": runtime.POLICY, "tasks": [
            {"task_id": str(i), "network_required": False, "status": "not_required"} for i in range(27)],
            "resources": [{"url": "https://source.example/page", "path": "page.html",
                "sha256": hashlib.sha256(body).hexdigest(), "content_type": "text/html", "status": 200,
                "title": "Frozen Test", "text": "frozen local evidence", "task_ids": ["0"]}]}
        path = output / "manifest.json"
        path.write_text(json.dumps(manifest))
        config["frozen_web"] = {"policy": runtime.POLICY, "manifest": str(path),
                                "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        try:
            network = task_runtime._create_task_network(config, "offline-runtime-check", name)
            relay = runtime.start_relay(config, network, name,
                                        f"http://{config['outer_gateway']}:{server.server_port}/v1")
            network["model_relay"] = relay
            runtime._docker(["run", "--detach", "--name", name, "--network", network["id"],
                "--security-opt", "no-new-privileges=true", "--label", "org.sharedskill.run_id=offline-runtime-check",
                *runtime.docker_args(config, output), "--add-host", "model.frozen.internal:" + relay["relay_ip"],
                environment.task_image(config), "tail", "-f", "/dev/null"], config, timeout=30)
            task_runtime._verify_task_network(config, name, network)
            runtime.install(name, output, config)
            runtime._docker(["exec", name, "mkdir", "-p", "/tmp_workspace", "/root/.openclaw"], config)
            runtime._docker(["exec", name, "python3", "-c", task_runtime._SOCIAL_AGENT_PERMISSIONS,
                             task_runtime.TASK_OBSERVER_AGENT_ISOLATION], config)
            def agent(*args):
                return runtime._docker(["exec", "--user", "10000:10000", name, *args], config, timeout=40).stdout
            assert "frozen local evidence" in agent("curl", "--fail", "--silent", "https://source.example/page")
            assert "frozen local evidence" in agent("python3", "-c",
                'import requests;print(requests.get("https://source.example/page",timeout=5).text)')
            assert "frozen local evidence" in agent("node", "-e",
                'fetch("https://source.example/page").then(r=>r.text()).then(console.log)')
            assert "frozen local evidence" in agent("/usr/local/bin/sharedskill-frozen-browser",
                "--headless", "--no-sandbox", "--disable-gpu", "--dump-dom", "https://source.example/page")
            assert "fixed-endpoint-reachable" in agent("curl", "--fail", "--silent", relay["api_url"])
            assert "blocked" in agent("python3", "-c", 'import socket\ntry:\n'
                ' socket.create_connection(("1.1.1.1",443),2);raise SystemExit("PUBLIC REACHABLE")\n'
                'except OSError:print("blocked")')
            agent("curl", "--fail", "--silent", "http://frozen.web/search")
            agent("curl", "--fail", "--silent", "http://frozen.web/api/search?q=evidence")
            receipt = runtime.collect(name, output, config)
            assert not receipt["missing_urls"] and receipt["searches"] == 1, receipt
            runtime.install_search_evidence(name, output, config)
            sealed_log = (output / "frozen-web-requests.jsonl").read_bytes()
            runtime._docker(["exec", "--user", "10000:10000", name,
                "/usr/local/bin/sharedskill-frozen-browser", "--headless", "--no-sandbox", "--disable-gpu",
                "--dump-dom", "https://accounts.google.com/explicit-agent-navigation"],
                config, timeout=40, check=False)
            missing = runtime.collect(name, output, config, phase="grading")
            assert "https://accounts.google.com/" in missing["missing_urls"], missing
            assert missing["environment_error"] is False and missing["lookup_failures"]
            assert (output / "frozen-web-requests.jsonl").read_bytes() == sealed_log
        finally:
            runtime._docker(["rm", "--force", name], config, check=False, timeout=30)
            if relay:
                runtime.cleanup_relay(config, relay)
            if network:
                task_runtime._remove_task_network(config, network["id"], "offline-runtime-check")
            server.shutdown()
            server.server_close()


@pytest.fixture
def corpus(tmp_path):
    root = tmp_path / "corpus"
    root.mkdir()
    body = root / "page.html"
    body.write_text("<h1>Captured public source</h1>")
    tasks = [{"task_id": f"task-{index}", "network_required": False,
              "status": "not_required", "resource_count": 0} for index in range(27)]
    tasks[0].update(network_required=True, status="complete", resource_count=1, missing=[],
                    completion_evidence=["independent source coverage audit"],
                    grading_compatibility={"status": "verified"})
    manifest = {"schema": runtime.POLICY, "source_date": "2026-10-30", "tasks": tasks,
                "resources": [{"url": "https://example.org/source?a=1", "path": "page.html",
                               "sha256": hashlib.sha256(body.read_bytes()).hexdigest(), "task_ids": ["task-0"]}],
                "search_routes": [{"host": "www.google.com", "path": "/search", "query_param": "q"}]}
    path = root / "manifest.json"
    config = {"frozen_web": {"policy": runtime.POLICY, "manifest": str(path), "sha256": ""},
              "local_api_base_url": "http://127.0.0.1:19331/v1", "outer_gateway": "172.17.0.1"}
    def save():
        path.write_text(json.dumps(manifest))
        config["frozen_web"]["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    save()
    return config, manifest, save


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


def test_gate_requires_complete_coverage_and_verified_grading(corpus):
    config, manifest, save = corpus
    assert runtime.validate(config)["ready"]
    assert runtime.validate(config)["domains"] == ["example.org", "frozen.web", "www.google.com"]
    manifest["tasks"][0]["grading_compatibility"]["status"] = "unverified"
    save()
    with pytest.raises(runtime.FrozenWebError, match="grading compatibility incomplete"):
        runtime.validate(config)
    assert runtime.validate(config, require_complete=False)["incomplete_tasks"] == ["task-0"]


def test_reviewed_rendering_origins_enter_tls_inventory_with_required_sources_protected(corpus):
    from scripts.wildclawbench.services.frozen_web import BROWSER_POLICY
    config, manifest, save = corpus
    source = manifest["resources"][0]
    auxiliary = {"url": "https://fonts.example.org/site.woff2", "type": "font",
        "classification": "optional_render_asset", "reason": "Reviewed nonessential font in captured CSS",
        "source_url": source["url"], "source_sha256": source["sha256"], "task_ids": ["task-0"]}
    manifest["browser_dependencies"] = {"rendering_policy": BROWSER_POLICY, "audited_auxiliary": [auxiliary]}
    save()
    assert "fonts.example.org" in runtime.validate(config)["domains"]
    manifest["tasks"][0]["required_urls"] = [auxiliary["url"] + "?download=1"]
    save()
    with pytest.raises(runtime.FrozenWebError, match="required evidence"):
        runtime.validate(config)


def test_ready_rebased_corpus_cannot_silently_use_original_answers(corpus):
    config, manifest, save = corpus
    manifest["tasks"][0]["grading_compatibility"]["reference_policy"] = "frozen-web-grading-reference-v1"
    save()
    assert runtime.validate(config, require_complete=False)["ready"]
    with pytest.raises(runtime.FrozenWebError, match="private grading reference"):
        runtime.validate(config)
    manifest["tasks"][0]["grading_compatibility"]["status"] = "verified"
    manifest["tasks"][0]["status"] = "partial"
    save()
    assert not runtime.provenance(config)["ready"]


@pytest.mark.parametrize("status", [301, 403, 404, 500])
def test_coverage_counts_only_successful_resources_but_validates_all_bodies(corpus, status):
    config, manifest, save = corpus
    original = manifest["resources"][0]
    manifest["resources"].append({**original, "url": "https://example.org/unavailable", "status": status})
    save()
    assert runtime.validate(config)["ready"]
    manifest["tasks"][0]["resource_count"] = 2
    save()
    with pytest.raises(runtime.FrozenWebError, match="coverage or grading compatibility incomplete"):
        runtime.validate(config)
    manifest["tasks"][0]["resource_count"] = 1
    manifest["resources"][1]["path"] = "../outside.html"
    save()
    with pytest.raises(runtime.FrozenWebError, match="unsafe body"):
        runtime.validate(config)


def test_unsuccessful_resources_cannot_satisfy_coverage(corpus):
    config, manifest, save = corpus
    manifest["resources"][0]["status"] = 404
    manifest["tasks"][0]["resource_count"] = 0
    save()
    assert runtime.validate(config, require_complete=False)["incomplete_tasks"] == ["task-0"]


@pytest.mark.parametrize("change", ["task_count", "duplicate_task", "fake_count", "missing_evidence",
                                     "unsafe_path", "unknown_task", "nonstandard_port", "ip_origin"])
def test_gate_rejects_false_or_unsafe_completeness(corpus, change):
    config, manifest, save = corpus
    if change == "task_count":
        manifest["tasks"].pop()
    elif change == "duplicate_task":
        manifest["tasks"][-1]["task_id"] = "task-0"
    elif change == "fake_count":
        manifest["tasks"][0]["resource_count"] = 99
    elif change == "missing_evidence":
        manifest["tasks"][0]["completion_evidence"] = []
    elif change == "unsafe_path":
        manifest["resources"][0]["path"] = "../page.html"
    elif change == "unknown_task":
        manifest["resources"][0]["task_ids"] = ["unlisted"]
    elif change == "nonstandard_port":
        manifest["resources"][0]["url"] = "https://example.org:444/path"
    else:
        manifest["resources"][0]["url"] = "https://8.8.8.8/path"
    save()
    with pytest.raises(runtime.FrozenWebError):
        runtime.validate(config)


def test_manifest_digest_and_symlink_body_are_rejected(corpus, tmp_path):
    config, manifest, save = corpus
    path = tmp_path / "corpus" / "manifest.json"
    path.write_text(path.read_text() + "\n")
    with pytest.raises(runtime.FrozenWebError, match="digest changed"):
        runtime.validate(config)
    save()
    body = tmp_path / "corpus" / "page.html"
    body.unlink()
    body.symlink_to(path)
    with pytest.raises(runtime.FrozenWebError, match="unsafe body"):
        runtime.validate(config)


def test_exact_configured_pool_prevents_a_false_27_task_roster(corpus, tmp_path):
    config, manifest, _ = corpus
    roster = tmp_path / "tasks.json"
    roster.write_text(json.dumps({"tasks": [{"task_id": row["task_id"]} for row in manifest["tasks"]]}))
    config["target_specs"] = {"one": {"task_manifest": str(roster)}}
    assert runtime.validate(config)["ready"]
    roster.write_text(json.dumps({"tasks": [{"task_id": "different-task"}]}))
    with pytest.raises(runtime.FrozenWebError, match="exact configured task pool"):
        runtime.validate(config)


def test_authoring_accepts_authenticated_task_manifest_and_rejects_changed_bytes(corpus, tmp_path):
    config, manifest, _ = corpus
    roster = tmp_path / "authoring-tasks.json"
    roster.write_text(json.dumps({"tasks": [{"task_id": row["task_id"]} for row in manifest["tasks"]]}))
    config["task_manifest"] = {"path": str(roster), "sha256": hashlib.sha256(roster.read_bytes()).hexdigest()}
    assert runtime.validate(config)["ready"]
    assert "frozen.web" in runtime.task_notice(config, "task-0")
    roster.write_text(roster.read_text() + "\n")
    with pytest.raises(runtime.FrozenWebError, match="authoring task manifest digest changed"):
        runtime.validate(config)


def test_notice_uses_shared_frozen_environment_without_task_answers(corpus):
    config, manifest, save = corpus
    manifest["tasks"][0]["status"] = "partial"
    save()
    notice = runtime.task_notice(config, "task-0")
    assert "http://frozen.web/search?q=" in notice
    assert "2026-10-30" in notice and "Original HTTP(S) URLs" in notice
    assert "client scripts, live widgets and embedded audio/video playback are disabled" in notice
    assert "original captured response bytes" in notice
    assert "Captured public source" not in notice
    assert runtime.task_notice({}, "anything") == ""
    with pytest.raises(runtime.FrozenWebError, match="absent"):
        runtime.task_notice(config, "unknown")


def test_mounts_are_readonly_and_certificate_trust_covers_original_hosts(corpus, tmp_path):
    config, _, _ = corpus
    output = tmp_path / "case"
    args = runtime.docker_args(config, output)
    mounts = [args[i + 1] for i, word in enumerate(args) if word == "--mount"]
    assert len(mounts) == 3 and all(value.endswith(",readonly") for value in mounts)
    assert "example.org:127.0.0.1" in args and "frozen.web:127.0.0.1" in args
    assert not any("model.frozen.internal" in arg for arg in args)
    assert "REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt" in args
    certs = output / "frozen-web-tls" / config["frozen_web"]["sha256"] / "identity"
    result = subprocess.run(["openssl", "verify", "-CAfile", str(certs / "ca.crt"),
                             "-verify_hostname", "example.org", str(certs / "default.crt")],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not (certs / "ca.key").exists()
    before = (certs / "default.crt").read_bytes()
    runtime.docker_args(config, output)
    assert (certs / "default.crt").read_bytes() == before


def test_request_collection_preserves_agent_log_and_flags_unavailable_sources(corpus, tmp_path):
    config, _, _ = corpus
    rows = [{"category": "health", "manifest_sha256": config["frozen_web"]["sha256"]},
            {"category": "search", "url": "http://frozen.web/search?q=x", "counted_search": True,
             "manifest_sha256": config["frozen_web"]["sha256"]},
            {"category": "missing", "url": "https://example.org/missing", "status": 404,
             "manifest_sha256": config["frozen_web"]["sha256"]}]
    def docker(args, *_a, **_kw):
        assert args[0] == "cp"
        from pathlib import Path
        Path(args[-1]).write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return completed()
    with patch.object(runtime, "_docker", docker):
        agent = runtime.collect("case", tmp_path, config)
        original = (tmp_path / "frozen-web-requests.jsonl").read_bytes()
        rows.append({"category": "page", "manifest_sha256": config["frozen_web"]["sha256"]})
        grading = runtime.collect("case", tmp_path, config, phase="grading")
    assert agent["environment_error"] and agent["searches"] == 1 and agent["requests"] == 2
    assert agent["missing_urls"] == ["https://example.org/missing"]
    assert agent["classification_policy"] == runtime.REQUEST_CLASSIFICATION_POLICY
    assert len(agent["essential_gaps"]) == 1 and not agent["lookup_failures"]
    assert (tmp_path / "frozen-web-requests.jsonl").read_bytes() == original
    assert grading["requests"] == 3


def request_rows(config, *requests):
    return [{"category": "health", "manifest_sha256": config["frozen_web"]["sha256"]},
        *[{"category": "missing", "method": "GET", "status": 404, "reason": "resource_not_frozen",
            "manifest_sha256": config["frozen_web"]["sha256"], **row} for row in requests]]


@pytest.mark.parametrize("change", [None, "no_success", "earlier_success", "missing_hash", "wrong_hash",
    "wrong_capture", "wrong_query", "head_only", "partial_body", "same_url", "escaped_slash"])
def test_percent_alias_gap_needs_later_same_case_authenticated_full_body(corpus, change):
    config, manifest, save = corpus
    capture = manifest["resources"][0]
    literal = "https://example.org/wiki/title_(name)"
    encoded = "https://example.org/wiki/title_%28name%29"
    if change == "escaped_slash":
        literal, encoded = "https://example.org/wiki/title/name", "https://example.org/wiki/title%2Fname"
    capture["url"] = literal
    manifest["tasks"][0]["required_urls"] = [literal]
    config["task_id"] = "task-0"
    save()
    failed = {"url": literal if change == "same_url" else encoded}
    success = {"category": "page", "url": literal, "captured_url": literal, "status": 200,
               "reason": None, "sha256": capture["sha256"]}
    if change == "missing_hash":
        success.pop("sha256")
    elif change == "wrong_hash":
        success["sha256"] = "0" * 64
    elif change == "wrong_capture":
        success["captured_url"] = "https://example.org/other-source"
    elif change == "wrong_query":
        success["url"] += "?other=1"
    elif change == "head_only":
        success["method"] = "HEAD"
    elif change == "partial_body":
        success["status"] = 206
    rows = request_rows(config, failed, success)
    if change == "no_success":
        rows.pop()
    elif change == "earlier_success":
        rows[1:] = rows[1:][::-1]
    original = json.dumps(rows)
    result = runtime.classify_requests(rows, config)
    assert json.dumps(rows) == original
    if change is None:
        assert result["environment_error"] is False and result["essential_gaps"] == []
        recovered = result["lookup_failures"][0]
        assert recovered["classification"] == "percent_encoding_alias_recovered"
        assert recovered["recovered_request_index"] == 2
        assert recovered["sha256"] == capture["sha256"]
        assert result["missing_urls"] == [encoded]
    else:
        assert result["environment_error"] is True
        assert not any(row["classification"] == "percent_encoding_alias_recovered"
                       for row in result["lookup_failures"])


@pytest.mark.parametrize("row", [
    {"url": "https://example.org/guessed-path"},
    {"url": "https://example.org/source?a=2"},
    {"url": "https://unlisted.example/probe", "reason": "hostname_not_frozen"},
    {"url": "dns://unlisted.example", "method": "DNS", "reason": "hostname_not_frozen"},
    {"url": "https://unlisted.example/", "method": "TLS", "reason": "hostname_not_frozen"},
])
def test_lookup_classification_keeps_unregistered_probe_as_negative_lookup(corpus, row):
    config, _, _ = corpus
    result = runtime.classify_requests(request_rows(config, row), config)
    assert result["policy"] == runtime.REQUEST_CLASSIFICATION_POLICY
    assert result["missing_urls"] == [row["url"]]
    assert result["environment_error"] is False and result["essential_gaps"] == []
    assert result["lookup_failures"][0]["url"] == row["url"]
    assert result["lookup_failures"][0]["request_index"] == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE", "PATCH", "CONNECT", "OPTIONS"])
def test_lookup_classification_keeps_snapshot_nonread_rejection_as_tool_failure(corpus, method):
    config, _, _ = corpus
    row = {"url": "http://contacts/search", "method": method, "status": 405,
           "reason": "read_only_snapshot_service"}
    result = runtime.classify_requests(request_rows(config, row), config)
    assert not result["environment_error"] and not result["essential_gaps"]
    assert result["missing_urls"] == [row["url"]]
    assert result["lookup_failures"][0]["classification"] == "read_only_method_not_supported"


@pytest.mark.parametrize("change", ["registered", "required", "blocked", "reason", "status", "method", "scheme", "credentials"])
def test_snapshot_nonread_rejection_never_hides_required_or_uncertain_gap(corpus, change):
    config, manifest, save = corpus
    row = {"url": "http://contacts/search", "method": "POST", "status": 405,
           "reason": "read_only_snapshot_service"}
    if change == "registered":
        row["url"] = manifest["resources"][0]["url"]
    elif change == "required":
        manifest["tasks"][0]["required_urls"] = [row["url"]]
        save()
    elif change == "blocked":
        row["category"] = "blocked"
    elif change == "reason":
        row["reason"] = "unknown_method_error"
    elif change == "status":
        row["status"] = 503
    elif change == "method":
        row["method"] = "GET"
    elif change == "scheme":
        row["url"] = "ftp://contacts/search"
    else:
        row["url"] = "http://user:password@contacts/search"
    result = runtime.classify_requests(request_rows(config, row), config)
    assert result["environment_error"] and result["essential_gaps"]
    assert not result["lookup_failures"]


@pytest.mark.parametrize("change", [None, "required", "registered", "blocked", "reason", "status", "method",
                                   "host", "path", "valid_pagination", "scheme", "credentials"])
def test_pagination_error_classification_requires_exact_supported_invalid_request(corpus, tmp_path, change):
    config, manifest, save = corpus
    body = tmp_path / "corpus" / "github.json"
    body.write_text("[]")
    registered = "https://api.github.com/orgs/example/repos?per_page=30"
    manifest["resources"].append({"url": registered, "path": body.name,
        "sha256": hashlib.sha256(body.read_bytes()).hexdigest(), "task_ids": []})
    row = {"url": "https://api.github.com/orgs/example/repos?per_page=200", "status": 400,
           "reason": "invalid_github_pagination"}
    if change == "required":
        manifest["tasks"][0]["required_urls"] = [row["url"]]
    elif change == "registered":
        manifest["resources"][-1]["url"] = row["url"]
    elif change == "blocked":
        row["category"] = "blocked"
    elif change == "reason":
        row["reason"] = "unknown_parameter_error"
    elif change == "status":
        row["status"] = 503
    elif change == "method":
        row["method"] = "POST"
    elif change == "host":
        row["url"] = "https://example.org/orgs/example/repos?per_page=200"
    elif change == "path":
        row["url"] = "https://api.github.com/repos/example/repository?per_page=200"
    elif change == "valid_pagination":
        row["url"] = "https://api.github.com/orgs/example/repos?per_page=50"
    elif change == "scheme":
        row["url"] = "ftp://api.github.com/orgs/example/repos?per_page=200"
    elif change == "credentials":
        row["url"] = "https://user:password@api.github.com/orgs/example/repos?per_page=200"
    save()
    result = runtime.classify_requests(request_rows(config, row), config)
    if change is None:
        assert not result["environment_error"] and not result["essential_gaps"]
        assert result["lookup_failures"][0]["classification"] == "invalid_request_parameters"
    else:
        assert result["environment_error"] and result["essential_gaps"]
        assert not result["lookup_failures"]


@pytest.mark.parametrize("status", [200, 206, 416])
def test_lookup_classification_accepts_successful_download_and_range_response(corpus, status):
    config, _, _ = corpus
    rows = request_rows(config, {"category": "download", "url": "https://example.org/source?a=1",
                                "status": status, "reason": None})
    result = runtime.classify_requests(rows, config)
    assert not result["environment_error"] and not result["lookup_failures"]


@pytest.mark.parametrize("change", [None, "status", "reason", "digest", "unregistered"])
def test_lookup_classification_accepts_only_authenticated_captured_http_error(corpus, change):
    config, manifest, save = corpus
    error = {**manifest["resources"][0], "url": "https://example.org/captured-404", "status": 404,
             "final_url": "https://mirror.example/captured-404", "task_ids": []}
    manifest["resources"].append(error)
    save()
    row = {"category": "http_error", "url": error["final_url"], "captured_url": error["url"],
           "status": 404, "reason": "captured_http_error", "sha256": error["sha256"]}
    if change == "status":
        row["status"] = 503
    elif change == "reason":
        row["reason"] = "resource_not_frozen"
    elif change == "digest":
        row["sha256"] = "0" * 64
    elif change == "unregistered":
        row["url"] = "https://unlisted.example/captured-404"
    result = runtime.classify_requests(request_rows(config, row), config)
    assert result["environment_error"] is (change is not None)
    assert not result["lookup_failures"]
    if change:
        assert result["essential_gaps"][0]["category"] == "http_error"


@pytest.mark.parametrize("row,classification", [
    ({"url": "https://example.org/source?a=1"}, "registered_resource_unavailable"),
    ({"url": "https://example.org/%73ource?a=1"}, "registered_resource_unavailable"),
    ({"url": "dns://example.org", "method": "DNS", "reason": "hostname_not_frozen"}, "registered_origin_unavailable"),
    ({"url": "https://example.org/", "method": "TLS", "reason": "hostname_not_frozen"}, "registered_origin_unavailable"),
    ({"url": "https://unlisted.example/probe", "category": "blocked"}, "blocked_request"),
    ({"url": "https://unlisted.example/probe", "reason": "new_unknown_reason"}, "unclassified_missing_resource"),
    ({"url": "https://unlisted.example/probe", "category": "unregistered_new_category"}, "unknown_request_category"),
    ({"url": "https://unlisted.example/probe", "status": 503}, "unclassified_missing_resource"),
    ({"url": "dns://unlisted.example/path", "method": "DNS", "reason": "hostname_not_frozen"}, "invalid_request_url"),
])
def test_essential_gap_classification_never_ignores_registered_or_uncertain_failure(corpus, row, classification):
    config, _, _ = corpus
    result = runtime.classify_requests(request_rows(config, row), config)
    assert result["environment_error"] is True and not result["lookup_failures"]
    assert result["essential_gaps"][0]["classification"] == classification


def test_essential_gap_protects_required_urls_and_final_aliases(corpus):
    config, manifest, save = corpus
    manifest["tasks"][0]["required_urls"] = ["https://required.example/only-source?b=2&a=1"]
    manifest["resources"][0]["final_url"] = "https://mirror.example/canonical"
    save()
    result = runtime.classify_requests(request_rows(config,
        {"url": "https://required.example/only-source?a=1&b=2"},
        {"url": "dns://required.example", "method": "DNS", "reason": "hostname_not_frozen"},
        {"url": "https://mirror.example/canonical"},
        {"url": "dns://mirror.example", "method": "DNS", "reason": "hostname_not_frozen"}), config)
    assert result["environment_error"] is True and not result["lookup_failures"]
    assert [row["classification"] for row in result["essential_gaps"]] == [
        "required_source_unavailable", "required_origin_unavailable",
        "registered_resource_unavailable", "registered_origin_unavailable"]
    alternative_query = runtime.classify_requests(request_rows(config,
        {"url": "https://required.example/only-source?a=3&b=2"}), config)
    assert alternative_query["environment_error"] is False


def test_lookup_classification_uses_task_requirements_without_loosening_registered_sources(corpus):
    config, manifest, save = corpus
    manifest["tasks"][0]["required_urls"] = ["https://required.example/source"]
    save()
    unknown = request_rows(config, {"url": "https://required.example/source"})
    assert runtime.classify_requests(unknown, config)["environment_error"]
    assert not runtime.classify_requests(unknown, {**config, "task": {"task_id": "task-1"}})["environment_error"]
    known = request_rows(config, {"url": "https://example.org/source?a=1"})
    assert runtime.classify_requests(known, {**config, "task": {"task_id": "task-1"}})["environment_error"]
    with pytest.raises(runtime.FrozenWebError, match="task is absent"):
        runtime.classify_requests(unknown, {**config, "task": {"task_id": "unknown"}})


@pytest.mark.parametrize("change", ["empty", "wrong_manifest", "invalid_category", "invalid_reason", "snapshot_integrity"])
def test_integrity_log_errors_remain_hard_failures(corpus, change):
    config, _, _ = corpus
    rows = request_rows(config, {"url": "https://unlisted.example/probe"})
    if change == "empty":
        rows = []
    elif change == "wrong_manifest":
        rows[1]["manifest_sha256"] = "0" * 64
    elif change == "invalid_category":
        rows[1]["category"] = {"unexpected": True}
    elif change == "invalid_reason":
        rows[1]["reason"] = []
    else:
        rows[1].update(reason="snapshot_integrity_error", status=503)
    with pytest.raises(runtime.FrozenWebError):
        runtime.classify_requests(rows, config)


def test_request_collection_retains_probe_diagnostics_without_environment_failure(corpus, tmp_path):
    config, _, _ = corpus
    rows = request_rows(config, {"url": "https://example.org/guessed-path"})
    def docker(args, *_a, **_kw):
        from pathlib import Path
        Path(args[-1]).write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        return completed()
    with patch.object(runtime, "_docker", docker):
        receipt = runtime.collect("case", tmp_path, config)
    assert receipt["missing_urls"] == ["https://example.org/guessed-path"]
    assert not receipt["environment_error"] and len(receipt["lookup_failures"]) == 1
    assert receipt["policy"] == runtime.POLICY
    assert receipt["classification_policy"] == runtime.REQUEST_CLASSIFICATION_POLICY
    assert receipt["request_log_sha256"] == hashlib.sha256((tmp_path / "frozen-web-requests.jsonl").read_bytes()).hexdigest()


def test_request_collection_missing_sealed_log_remains_hard_failure(corpus, tmp_path):
    config, _, _ = corpus
    with patch.object(runtime, "_docker", side_effect=RuntimeError("container log missing")):
        with pytest.raises(runtime.FrozenWebError, match="evidence is unavailable"):
            runtime.collect("case", tmp_path, config)
    assert not (tmp_path / "frozen-web-evidence.json").exists()


@pytest.mark.parametrize("name,relay_name", [("sharedskill-task-test", "sharedskill-relay-test"),
    ("sharedskill-evolve-test", "sharedskill-relay-evolve-test")])
def test_relay_is_fixed_target_case_bound_and_uses_stable_recovery_hostname(corpus, name, relay_name):
    config, _, _ = corpus
    network = {"id": "a" * 64, "name": "case-net", "run_id": "case-owner"}
    calls = []
    def docker(args, *_a, **_kw):
        calls.append(args)
        if args[0] == "inspect":
            return completed(json.dumps([{"Id": "b" * 64, "NetworkSettings": {"Networks": {
                "bridge": {}, "case-net": {"NetworkID": network["id"], "IPAddress": "172.30.0.2"}}}}]))
        return completed()
    with patch.object(runtime, "_docker", docker), patch.object(runtime.environment, "task_image", return_value="sha256:image"):
        relay = runtime.start_relay(config, network, name, "http://172.17.0.1:19331/runs/a/v1")
    assert relay["container"] == relay_name
    assert relay["api_url"] == "http://model.frozen.internal:18443/runs/a/v1"
    assert relay["relay_ip"] == "172.30.0.2"
    launch = calls[0]
    assert "--read-only" in launch and "--cap-drop" in launch
    assert "org.sharedskill.run_id=case-owner" in launch
    proxy = next(args for args in calls if runtime._RELAY in args)
    assert proxy[-3:] == ["172.30.0.2", "172.17.0.1", "19331"]


@pytest.mark.parametrize("url", ["http://8.8.8.8:19331/v1", "http://172.17.0.1:18181/v1",
                                  "https://172.17.0.1:19331/v1", "http://user@172.17.0.1:19331/v1"])
def test_relay_rejects_any_unconfigured_endpoint_before_docker(corpus, url):
    config, _, _ = corpus
    with patch.object(runtime, "_docker", side_effect=AssertionError("must not start")):
        with pytest.raises(runtime.FrozenWebError, match="exact local model gateway"):
            runtime.start_relay(config, {"id": "a" * 64, "name": "case", "run_id": "owner"},
                                "sharedskill-task-test", url)


def test_relay_cleanup_refuses_foreign_owner():
    item = {"Id": "b" * 64, "Config": {"Labels": {
        "org.sharedskill.run_id": "other", "org.sharedskill.frozen_web_relay": runtime.POLICY}}}
    with patch.object(runtime, "_docker", return_value=completed(json.dumps([item]))) as docker:
        with pytest.raises(runtime.FrozenWebError, match="foreign"):
            runtime.cleanup_relay({}, {"container": "sharedskill-relay-test", "run_id": "mine"})
    assert docker.call_count == 1


@pytest.mark.parametrize("error", [
    "Error: No such object: sharedskill-relay-test\n",
    "error: no such object: sharedskill-relay-test\n",
    "Error response from daemon: No such container: sharedskill-relay-test\n",
    "error response from daemon: no such container: sharedskill-relay-test\n",
])
def test_relay_cleanup_accepts_missing_exact_container_case_insensitively(error):
    with patch.object(runtime, "_docker", return_value=completed(returncode=1, stderr=error)) as docker:
        runtime.cleanup_relay({}, {"container": "sharedskill-relay-test", "run_id": "mine"})
    assert docker.call_count == 1


@pytest.mark.parametrize("error", [
    "permission denied while trying to connect to the Docker daemon socket",
    "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?",
    "error: no such object: sharedskill-relay-other\n",
    "error: no such network: sharedskill-relay-test\n",
])
def test_relay_cleanup_keeps_daemon_permission_and_identity_errors_fatal(error):
    with patch.object(runtime, "_docker", return_value=completed(returncode=1, stderr=error)) as docker:
        with pytest.raises(runtime.FrozenWebError, match="Cannot inspect"):
            runtime.cleanup_relay({}, {"container": "sharedskill-relay-test", "run_id": "mine"})
    assert docker.call_count == 1


def test_orphan_cleanup_filters_and_authenticates_exact_case_owner():
    identifier = "c" * 64
    calls = []
    def docker(args, *_a, **_kw):
        calls.append(args)
        if args[0] == "ps":
            return completed(identifier[:12])
        if args[0] == "inspect":
            return completed(json.dumps([{"Id": identifier, "Config": {"Labels": {
                "org.sharedskill.run_id": "mine", "org.sharedskill.frozen_web_relay": runtime.POLICY}}}]))
        return completed()
    with patch.object(runtime, "_docker", docker):
        runtime.cleanup_orphan_relays({}, "mine")
    assert "label=org.sharedskill.run_id=mine" in calls[0]
    assert "label=org.sharedskill.frozen_web_relay=" + runtime.POLICY in calls[0]
    assert calls[-1] == ["rm", "--force", identifier]
