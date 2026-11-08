import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time

import pytest

from scripts.wildclawbench.frozen_web_corpus import (
    acquire, canonical_url, describe_body, deterministic_archive, discover, fetch,
    dependency_links, public_dependency_url, task_coverage, validate_config,
)


@pytest.fixture
def public_source():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/page")
                self.end_headers()
                return
            if self.path == "/slow":
                time.sleep(0.25)
            self.send_response(503 if self.path.startswith("/unavailable") else 404 if self.path == "/missing" else 200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Set-Cookie", "session=not-to-archive")
            self.end_headers()
            try:
                self.wfile.write(b"x" * 8192 if self.path.startswith("/large") else
                                 b'<title>Original title</title><script>not searchable</script>'
                                 b'<div id="page-content"><p>Authentic page text</p><img src="/photo.jpg"></div>')
            except BrokenPipeError:
                pass

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}", requests
    server.shutdown()
    server.server_close()
    thread.join()


def configuration(url):
    return {"schema": "frozen-web-acquisition-v1", "corpus_id": "test",
            "tasks": [{"task_id": "t1", "short_id": "01.01", "network_required": True,
                       "missing": ["Full task scope still unaudited"]}],
            "seeds": [{"url": url, "task_ids": ["t1"]}], "search_routes": [],
            "limits": {"request_timeout_seconds": 2, "max_resource_bytes": 4096,
                       "max_total_bytes": 16384, "max_resources": 10,
                       "wall_seconds": 10, "workers": 1}}


def test_actual_http_capture_redirect_headers_mime_and_immutable_resume(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/moved")
    manifest = acquire(config, tmp_path)
    resource = manifest["resources"][0]
    assert resource["url"] == base + "/moved"
    assert resource["final_url"] == base + "/page"
    assert resource["status"] == 200
    assert resource["title"] == "Original title"
    assert resource["content_type"] == "text/html; charset=utf-8"
    assert "set-cookie" not in resource["headers"]
    assert "not searchable" not in resource["text"]
    assert hashlib.sha256((tmp_path / resource["path"]).read_bytes()).hexdigest() == resource["sha256"]
    assert manifest["tasks"][0]["status"] == "partial"
    assert manifest["tasks"][0]["grading_compatibility"]["status"] == "unverified"
    assert manifest["ready"] is False
    acquire(config, tmp_path)
    assert requests == ["/moved", "/page"]
    (tmp_path / resource["path"]).write_text("tampered")
    with pytest.raises(ValueError, match="missing or modified"):
        acquire(config, tmp_path)


def test_http_errors_preserved_and_size_limit_has_no_partial_body(public_source):
    base, _ = public_source
    config = configuration(base)
    missing, body = fetch({"url": base + "/missing", "task_ids": ["t1"]}, config["limits"])
    assert missing["status"] == 404 and body
    large, body = fetch({"url": base + "/large", "task_ids": ["t1"]}, config["limits"])
    assert large["error"] == "curl_exit_63" and body is None


def test_selected_url_capture_retains_unfetched_queue(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/page")
    config["seeds"][0]["follow"] = [{"attribute": "src", "pattern": r"/photo\.jpg$", "limit": 1}]
    config["seeds"].append({"url": base + "/other", "task_ids": ["t1"]})
    result = acquire(config, tmp_path, only_urls=[base + "/page"])
    assert requests == ["/page"]
    assert result["acquisition"]["new_requests"] == 1
    assert result["acquisition"]["pending_resources"] == 2
    assert result["acquisition"]["only_urls"] == [base + "/page"]
    acquire(config, tmp_path, only_urls=[base + "/photo.jpg"])
    assert requests == ["/page", "/photo.jpg"]


def test_static_visual_audit_never_clears_an_unreviewed_missing_url(public_source, tmp_path, monkeypatch):
    base, requests = public_source
    monkeypatch.setattr("scripts.wildclawbench.frozen_web_corpus.public_dependency_url", lambda *a, **k: None)
    config = configuration(base + "/page")
    config["tasks"][0].update(audited_complete=True, required_urls=[base + "/page"], missing=[],
                              completion_evidence=["Public source content checked"],
                              grading_compatibility={"status": "verified"})
    config["browser_dependencies"] = {"policy": "public-page-assets-v1", "max_depth": 3,
                                       "max_children_per_resource": 10,
                                       "rendering_policy": "captured-html-without-client-scripts-v1"}
    first = acquire(config, tmp_path, only_urls=[base + "/page"])
    assert first["ready"] is False
    config["browser_dependencies"]["audited_auxiliary"] = [{
        "url": base + "/photo.jpg", "classification": "optional_render_asset", "type": "image",
        "source_url": base + "/page", "source_sha256": first["resources"][0]["sha256"],
        "reason": "Independently checked decorative page image", "task_ids": ["t1"]}]
    reviewed = acquire(config, tmp_path, extend=True, only_urls=[])
    assert reviewed["ready"] is True and reviewed["browser_dependencies"]["status"] == "audited_static_partial_visual"
    config["seeds"].append({"url": base + "/unknown-image", "task_ids": ["t1"],
                             "dependency": {"kind": "image", "depth": 1}})
    unknown = acquire(config, tmp_path, extend=True, only_urls=[])
    assert unknown["ready"] is False
    assert unknown["browser_dependencies"]["unaccounted_urls"] == [base + "/unknown-image"]
    assert requests == ["/page"]


def test_complete_requires_explicit_audit_required_urls_and_no_gaps():
    config = configuration("https://source.example/paper")
    task = config["tasks"][0]
    captured = [{"url": config["seeds"][0]["url"], "task_ids": ["t1"], "status": 200}]
    task.update(audited_complete=True, completion_evidence=["Source inventory checked"], missing=[])
    assert task_coverage(config, captured, [])[0]["status"] == "partial"
    task["required_urls"] = [captured[0]["url"]]
    assert task_coverage(config, captured, [])[0]["status"] == "partial"
    task["grading_compatibility"] = {"status": "verified", "reason": "Independent contract audit"}
    assert task_coverage(config, captured, [])[0]["status"] == "complete"
    assert task_coverage(config, [], [])[0]["status"] == "blocked"


def test_discovery_is_scoped_and_preserves_api_pagination():
    seed = {"url": "https://scp.example/scp-001", "task_ids": ["t1"],
            "follow": [{"attribute": "src", "pattern": r"^https://", "scope_id": "page-content", "limit": 1}]}
    record = {"url": seed["url"], "final_url": seed["url"], "headers": {}, "content_type": "text/html"}
    body = b'<img src="/logo.png"><div id="page-content"><img src="/body.jpg"><img src="/second.jpg"></div>'
    assert [x["url"] for x in discover(seed, record, body)] == ["https://scp.example/body.jpg"]
    seed = {"url": "https://api.github.com/repos/org/repo/contributors?page=1", "task_ids": ["t1"], "paginate": True}
    record.update(url=seed["url"], headers={"link": '<https://api.github.com/repos/org/repo/contributors?page=2>; rel="next"'})
    assert discover(seed, record, b"[]")[0]["url"].endswith("page=2")


def test_canonical_queries_keep_duplicate_values():
    assert canonical_url("https://site.test/path?b=2&a=1&a=3#fragment") == "https://site.test/path?a=1&a=3&b=2"
    with pytest.raises(ValueError):
        canonical_url("file:///private")


def test_archive_is_deterministic_and_configuration_cannot_drift(public_source, tmp_path):
    base, _ = public_source
    config = configuration(base + "/page")
    acquire(config, tmp_path)
    first = deterministic_archive(tmp_path, tmp_path / "first.tar.gz")
    second = deterministic_archive(tmp_path, tmp_path / "second.tar.gz")
    assert first == second
    config["limits"]["workers"] = 2
    with pytest.raises(ValueError, match="configuration differs"):
        acquire(config, tmp_path)


def test_total_request_budget_and_same_error_circuit(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/missing")
    config["seeds"] += [{"url": base + "/missing?other=1", "task_ids": ["t1"]},
                        {"url": base + "/page", "task_ids": ["t1"]}]
    config["limits"]["max_resources"] = 1
    manifest = acquire(config, tmp_path)
    assert requests == ["/missing"]
    assert manifest["acquisition"]["stop_reason"] == "acquisition_budget_exhausted"
    assert manifest["acquisition"]["pending_resources"] == 2


def test_resource_caps_do_not_trip_provider_circuit(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/large?first")
    config["seeds"] += [{"url": base + "/large?second", "task_ids": ["t1"]},
                        {"url": base + "/page", "task_ids": ["t1"]}]
    manifest = acquire(config, tmp_path)
    assert requests == ["/large?first", "/large?second", "/page"]
    assert len(manifest["resources"]) == 1 and len(manifest["failures"]) == 2


def test_two_provider_failures_open_circuit(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/unavailable?first")
    config["seeds"] += [{"url": base + "/unavailable?second", "task_ids": ["t1"]},
                        {"url": base + "/page", "task_ids": ["t1"]}]
    manifest = acquire(config, tmp_path)
    assert len(requests) == 2
    assert manifest["failures"][0]["error"] == "host_circuit_open"


def test_transfer_timeout_and_total_byte_budget(public_source, tmp_path):
    base, _ = public_source
    config = configuration(base + "/slow")
    limits = {**config["limits"], "request_timeout_seconds": 0.05}
    started = time.monotonic()
    record, body = fetch(config["seeds"][0], limits)
    assert record["error"] == "curl_exit_28" and body is None
    assert time.monotonic() - started < 2
    config["seeds"][0]["url"] = base + "/page"
    config["limits"]["max_total_bytes"] = 30
    manifest = acquire(config, tmp_path)
    assert manifest["acquisition"]["resource_bytes"] == 0


def test_explicit_extension_preserves_provenance_and_public_inputs(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/page")
    acquire(config, tmp_path)
    config["seeds"].append({"url": base + "/other", "task_ids": ["t1"]})
    source = tmp_path / "original.jpg"
    source.write_bytes(b"public-input-bytes")
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    config["tasks"][0]["public_inputs"] = [{"source_path": str(source), "path": "inputs/image.jpg", "sha256": digest}]
    manifest = acquire(config, tmp_path, extend=True)
    assert len(requests) == 2
    assert sum(r["new_requests"] for r in manifest["acquisition_rounds"]) == 2
    assert len(list((tmp_path / "acquisition-history").glob("config-*.json"))) == 1
    assert manifest["tasks"][0]["public_inputs"][0]["sha256"] == digest
    assert (tmp_path / "inputs/image.jpg").read_bytes() == source.read_bytes()


def test_larger_acquisition_cap_resolves_only_previously_oversized_capture(public_source, tmp_path):
    base, requests = public_source
    config = configuration(base + "/large")
    first = acquire(config, tmp_path)
    assert first["failures"][0]["error"] == "curl_exit_63"
    config["limits"]["max_resource_bytes"] = 16384
    result = acquire(config, tmp_path, extend=True)
    assert len(requests) == 2
    assert result["resources"][0]["size_bytes"] == 8192
    assert result["failures"][0]["resolved_by"] == result["resources"][0]["sha256"]
    acquire(config, tmp_path)
    assert len(requests) == 2


def test_audited_optional_404_is_retained_without_overriding_required_evidence():
    config = configuration("https://source.example/paper")
    config["tasks"][0].update(audited_complete=True, missing=[],
                              required_urls=["https://source.example/paper"],
                              completion_evidence=["Checked actual public source scope"],
                              grading_compatibility={"status": "verified"})
    rows = [{"url": "https://source.example/paper", "task_ids": ["t1"], "status": 200},
            {"url": "https://source.example/old-link", "task_ids": ["t1"], "status": 404}]
    coverage = task_coverage(config, rows, [])[0]
    assert coverage["status"] == "complete"
    assert coverage["acquisition_error_count"] == 1
    assert coverage["resource_count"] == 1


def test_baseline_plan_covers_27_tasks_and_16_network_requirements():
    config = json.loads(Path("experiments/baseline/frozen-web.json").read_text())
    validate_config(config)
    assert len(config["tasks"]) == 27
    assert sum(t["network_required"] for t in config["tasks"]) == 16
    photo = next(t for t in config["tasks"] if t["short_id"] == "04.07")
    assert photo["network_required"] is False and photo["public_inputs"]
    assert all(t["audited_complete"] and not t["missing"] and t["required_urls"]
               and t["grading_compatibility"]["status"] == "verified"
               for t in config["tasks"] if t["network_required"])
    assert len(config["seeds"]) >= 100


def test_dependency_graph_follows_real_subresources_and_never_navigation():
    record = {"url": "https://page.example/index", "content_type": "text/html", "headers": {}, "sha256": "a" * 64}
    body = b'''<base href="https://cdn.example/static/">
      <a href="/unrelated">ordinary navigation</a><link rel="preconnect" href="https://unused.example">
      <link rel="stylesheet" href="style.css"><script src="script.js"></script>
      <img srcset="small.png 1x, large.png 2x"><img src="data:image/png;base64,AAAA">
      <style>@import "theme.css"; p{background:url('../bg.png')}</style>
      <div style="background:url(inline.png)"></div><iframe src="frame.html"></iframe>
      <script type="module">import './module.js'; import('./lazy.js');new Worker('./worker.js');</script>
      <script type="importmap">{"imports":{"lib":"https://modules.example/lib.js"}}</script>'''
    urls = {url for _, url in dependency_links(record, body)}
    assert urls == {"https://cdn.example/static/" + name for name in (
        "style.css", "script.js", "small.png", "large.png", "theme.css", "inline.png", "frame.html",
        "module.js", "lazy.js", "worker.js")} | {"https://cdn.example/bg.png", "https://modules.example/lib.js"}
    css = {**record, "url": "https://cdn.example/static/style.css", "content_type": "text/css"}
    links = dependency_links(css, b'@import url("theme.css"); @font-face{src:url(../font.woff2)} x{fill:url(#local)}')
    assert {url for _, url in links} == {"https://cdn.example/static/theme.css", "https://cdn.example/font.woff2"}


def test_dependency_limits_and_nonpublic_references_are_explicit_failures():
    settings = {"policy": "public-page-assets-v1", "max_depth": 1, "max_children_per_resource": 1}
    seed = {"url": "https://page.example/index", "task_ids": ["t1"], "browser_dependencies": settings}
    record = {"url": seed["url"], "content_type": "text/html", "headers": {}, "sha256": "a" * 64}
    rows = discover(seed, record, b'<img src="a.png"><img src="b.png"><img src="http://127.0.0.1/private">')
    assert "discovery_error" not in rows[0]
    assert rows[1]["discovery_error"] == "dependency_children_limit"
    assert rows[2]["discovery_error"] == "dependency_nonpublic_origin"
    assert rows[0]["dependency"]["parent_sha256"] == "a" * 64
    deep = discover({**seed, "dependency": {"depth": 1}}, record, b'<img src="a.png">')
    assert deep[0]["discovery_error"] == "dependency_depth_limit"
    for url in ["http://127.0.0.1/a", "http://169.254.169.254/latest", "http://localhost/a",
                "http://host.internal/a", "https://name:secret@cdn.example/a"]:
        with pytest.raises(ValueError):
            public_dependency_url(url)


def test_real_asset_capture_recurses_existing_pages_without_refetch_and_preserves_bytes(tmp_path, monkeypatch):
    from scripts.wildclawbench import frozen_web_corpus as collector
    requests = []
    bodies = {"/index": ("text/html", b'<link rel="stylesheet" href="/style.css"><script src="/module.js"></script>'),
              "/style.css": ("text/css", b'@import "theme.css";@font-face{src:url(font.woff2)}'),
              "/theme.css": ("text/css", b'p{color:blue}'), "/font.woff2": ("font/woff2", b'wOF2\x00\xffrealbytes'),
              "/module.js": ("application/javascript", b'import "./chunk.js";'),
              "/chunk.js": ("application/javascript", b'export const value=42;')}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            content_type, body = bodies[self.path]
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.end_headers()
            self.wfile.write(body)
        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # The production origin guard rejects loopback. Only this local fixture bypasses it.
    monkeypatch.setattr(collector, "public_dependency_url", lambda *_args, **_kwargs: None)
    try:
        config = configuration(f"http://127.0.0.1:{server.server_port}/index")
        acquire(config, tmp_path)
        config["browser_dependencies"] = {"policy": "public-page-assets-v1", "max_depth": 4,
                                          "max_children_per_resource": 10}
        result = acquire(config, tmp_path, extend=True)
        assert len(requests) == 6 and requests.count("/index") == 1
        assert result["browser_dependencies"]["resource_count"] == 5
        assert result["browser_dependencies"]["status"] == "captured_not_browser_verified"
        assert result["ready"] is False
        for row in result["resources"]:
            assert (tmp_path / row["path"]).read_bytes() == bodies[row["url"].split(str(server.server_port))[1]][1]
        acquire(config, tmp_path)
        assert len(requests) == 6
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
