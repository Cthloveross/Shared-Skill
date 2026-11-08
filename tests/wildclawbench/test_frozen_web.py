"""Real local HTTP/TLS requests; no live website, model or shared service."""

import hashlib
import http.client
import json
import socket
import ssl
import struct
import subprocess
import threading
from contextlib import contextmanager
from urllib.parse import urlencode

import pytest

from scripts.wildclawbench.services import frozen_web as web


@pytest.fixture
def corpus(tmp_path):
    rows = []

    def add(url, body, content_type="text/html; charset=utf-8", **extra):
        body = body.encode() if isinstance(body, str) else body
        path = tmp_path / f"body-{len(rows)}"
        path.write_bytes(body)
        rows.append({"url": url, "path": path.name, "sha256": hashlib.sha256(body).hexdigest(),
                     "content_type": content_type, "captured_at": "2026-01-01T00:00:00Z", **extra})

    add("https://docs.example/guide/index.html", '<title>Python Path.walk guide</title>'
        '<p>Path.walk traverses directory trees. Available in Python 3.12.</p>'
        '<a href="../files/paper.pdf">Download</a><script>secret-script-token</script>')
    add("https://docs.example/files/paper.pdf", b"%PDF-1.7\n\x00\xffcaptured bytes", "application/pdf", kind="download")
    add("http://other.example/article", '<title>Python packaging</title><p>Python package metadata.</p>')
    add("https://api.github.com/orgs/example/repos?per_page=2&page=1", '[{"name":"one"},{"name":"two"}]',
        "application/json", headers={
            "Link": '<https://api.github.com/orgs/example/repos?page=2&per_page=2>; rel="next"'})
    add("https://api.github.com/orgs/example/repos?per_page=2&page=2", '[{"name":"three"}]', "application/json")
    add("https://docs.example/repeated?tag=one&tag=two", "both tags", "text/plain")
    add("https://docs.example/gone", "Real captured 404 body", "text/plain", status=404)
    add("https://docs.example/old", "", "text/plain", status=301, headers={"Location": "/guide/index.html"})
    add("https://docs.example/old-name", "Moved captured document", "text/plain",
        final_url="https://docs.example/new-name")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": web.SCHEMA, "resources": rows,
                                   "search_routes": [{"host": "www.google.com", "path": "/search"}]}))
    return manifest


@contextmanager
def running(corpus, tmp_path, **options):
    log = tmp_path / "requests.jsonl"
    server = web.create_server(corpus, ("127.0.0.1", 0), request_log=log, **options)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, log
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def request(server, path, host="frozen.web", *, method="GET", headers=None, secure_context=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
    if secure_context:
        connection.sock = secure_context.wrap_socket(
            socket.create_connection(server.server_address, timeout=3), server_hostname=host)
    try:
        connection.request(method, path, headers={"Host": host, **(headers or {})})
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        connection.close()


def records(log):
    return [json.loads(line) for line in log.read_text().splitlines()]


def test_percent_encoded_parentheses_replay_the_same_captured_body(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    url = "https://zh.wikipedia.org/wiki/%E6%9D%8E%E8%86%BA_(%E6%9D%B1%E6%BC%A2)"
    body = b"<html><h2>Biography</h2><p>Original captured text.</p></html>"
    path = tmp_path / "biography.html"
    path.write_bytes(body)
    data["resources"].append({"url": url, "path": path.name,
        "sha256": hashlib.sha256(body).hexdigest(), "status": 200, "content_type": "text/html"})
    corpus.write_text(json.dumps(data))
    encoded = url.replace("(", "%28").replace(")", "%29")
    with running(corpus, tmp_path) as (server, log):
        for request_url in [url, encoded, encoded.replace("%E6", "%e6")]:
            status, headers, actual = request(server, request_url)
            assert status == 200 and actual == body
            assert headers["X-Frozen-Body-SHA256"] == hashlib.sha256(body).hexdigest()
    assert all(row["category"] == "page" for row in records(log))


@pytest.mark.parametrize("left,right", [
    ("/a%2Fb", "/a/b"), ("/a%3Fb", "/a?b"), ("/a%23b", "/a#b"),
    ("/a%3Ab", "/a:b"), ("/a%3Bb", "/a;b"), ("/a%2528b", "/a%28b"),
    ("/Title", "/title"), ("/%C3%89", "/%C3%A9"),
    ("/source?a=%26b%3D2", "/source?a=&b=2"), ("/source?a=%2B", "/source?a=+"),
    ("/source?a=1&a=2", "/source?a=1"),
])
def test_percent_alias_normalization_preserves_path_bytes_delimiters_and_query_values(left, right):
    assert web.canonical_url("https://example.org" + left) != web.canonical_url("https://example.org" + right)
    assert web.canonical_url("https://example.org/a%2fb") == "https://example.org/a%2Fb"


def test_conflicting_percent_alias_captures_fail_closed(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    first = {**data["resources"][0], "url": "https://example.org/title_(name)"}
    second = {**data["resources"][1], "url": "https://example.org/title_%28name%29"}
    data["resources"].extend([first, second])
    corpus.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="conflicting normalized snapshot URL"):
        web.FrozenCorpus(corpus)


def test_real_http_original_hosts_links_bytes_pagination_and_provenance(corpus, tmp_path):
    with running(corpus, tmp_path) as (server, log):
        # Absolute-form proxy requests retain the resource's original HTTPS URL.
        url = "https://docs.example/guide/index.html"
        status, headers, body = request(server, url, host="docs.example")
        assert status == 200 and b'href="../files/paper.pdf"' in body
        assert headers["X-Frozen-Body-SHA256"] == hashlib.sha256(body).hexdigest()
        assert body == (tmp_path / "body-0").read_bytes()
        pdf_url = "https://docs.example/files/paper.pdf"
        status, headers, body = request(server, "/fetch?" + urlencode({"url": pdf_url}))
        assert status == 200 and body == (tmp_path / "body-1").read_bytes()
        status, headers, body = request(server, "https://api.github.com/orgs/example/repos?page=1&per_page=2")
        assert status == 200 and len(json.loads(body)) == 2
        assert headers["Link"] == '<https://api.github.com/orgs/example/repos?page=2&per_page=2>; rel="next"'
        status, _, body = request(server, headers["Link"].split("<")[1].split(">")[0])
        assert status == 200 and json.loads(body) == [{"name": "three"}]
        assert request(server, "https://docs.example/repeated?tag=two&tag=one")[0] == 200
        assert request(server, "https://docs.example/repeated?tag=one")[0] == 404
        assert request(server, "http://other.example/article")[0] == 200
        assert request(server, "/article", "other.example")[0] == 200
        # The captured scheme is part of the allowlist; do not invent HTTP aliases.
        assert request(server, "/guide/index.html", "docs.example")[0] == 404
    evidence = records(log)
    assert [r["category"] for r in evidence[:4]] == ["page", "download", "page", "page"]
    assert evidence[0]["url"] == url and evidence[0]["captured_at"] == "2026-01-01T00:00:00Z"
    assert {r["manifest_sha256"] for r in evidence} == {hashlib.sha256(corpus.read_bytes()).hexdigest()}


@pytest.fixture
def github_corpus(tmp_path):
    base = "https://api.github.com/orgs/example/repos?type=all&per_page=100&page="
    rows = []
    for page, start, end in [(1, 1, 101), (2, 101, 138)]:
        body = json.dumps([{"id": index, "name": f"repo-{index}", "fork": index % 2 == 0}
                           for index in range(start, end)]).encode()
        path = tmp_path / f"repos-{page}.json"
        path.write_bytes(body)
        rows.append({"url": base + str(page), "path": path.name, "sha256": hashlib.sha256(body).hexdigest(),
                     "content_type": "application/json", "status": 200,
                     "headers": {"Link": f'<{base}{2 if page == 1 else 1}>; rel="{"next" if page == 1 else "prev"}"'}})
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"schema": web.SCHEMA, "resources": rows}))
    return manifest


def test_complete_github_collection_supports_default_and_arbitrary_real_pagination(github_corpus, tmp_path):
    original = json.loads(github_corpus.read_text())
    base = "https://api.github.com/orgs/example/repos?type=all"
    with running(github_corpus, tmp_path) as (server, log):
        current, identifiers = base, []
        while current:
            status, headers, body = request(server, current)
            assert status == 200 and headers["X-Frozen-Derivation"] == "github-complete-collection-pagination-v1"
            page = json.loads(body)
            assert len(page) <= 30 and all(row["name"] == f'repo-{row["id"]}' for row in page)
            identifiers.extend(row["id"] for row in page)
            next_links = [item.split("<")[1].split(">")[0] for item in headers.get("Link", "").split(", ")
                          if 'rel="next"' in item]
            current = next_links[0] if next_links else None
            if current:
                assert current.startswith("https://api.github.com/orgs/example/repos?")
                assert "type=all" in current and "per_page=30" in current
        assert identifiers == list(range(1, 138))
        status, headers, body = request(server, base + "&per_page=31&page=5")
        assert status == 200 and [row["id"] for row in json.loads(body)] == list(range(125, 138))
        assert 'rel="next"' not in headers["Link"]
        assert json.loads(request(server, base + "&per_page=100&page=9")[2]) == []
        status, headers, body = request(server, original["resources"][0]["url"])
        assert status == 200 and body == (tmp_path / "repos-1.json").read_bytes()
        assert "X-Frozen-Derivation" not in headers
        assert request(server, "https://api.github.com/orgs/example/repos")[0] == 404
        assert request(server, base + "&sort=updated")[0] == 404
    derived = [row for row in records(log) if row.get("derivation")]
    assert len(derived) == 7
    assert all(row["category"] == "page" and row["counted_search"] is False for row in derived)
    assert derived[0]["sources"] == [{"url": row["url"], "sha256": row["sha256"]}
                                      for row in original["resources"]]


@pytest.mark.parametrize("canonical_id", [False, True])
def test_complete_contributors_array_repages_actual_records_only(corpus, tmp_path, canonical_id):
    data = json.loads(corpus.read_text())
    for row in data["resources"]:
        row["url"] = row["url"].replace("/orgs/example/repos", "/repos/example/project/contributors")
        if "Link" in row.get("headers", {}):
            row["headers"]["Link"] = row["headers"]["Link"].replace(
                "/orgs/example/repos", "/repos/example/project/contributors")
            if canonical_id:
                row["headers"]["Link"] = row["headers"]["Link"].replace(
                    "/repos/example/project/contributors", "/repositories/123/contributors")
        if canonical_id and "/repos/example/project/contributors" in row["url"] and "&page=2" in row["url"]:
            row["url"] = row["url"].replace("/repos/example/project/contributors", "/repositories/123/contributors")
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, _):
        url = "https://api.github.com/repos/example/project/contributors"
        assert json.loads(request(server, url)[2]) == [{"name": "one"}, {"name": "two"}, {"name": "three"}]
        assert json.loads(request(server, url + "?per_page=1&page=3")[2]) == [{"name": "three"}]
        assert request(server, url + "?anon=true")[0] == 404
        if canonical_id:
            numeric = "https://api.github.com/repositories/123/contributors"
            assert len(json.loads(request(server, numeric)[2])) == 3
            assert request(server, numeric.replace("123", "456"))[0] == 404


def test_derived_github_page_refuses_changed_provenance_source(github_corpus, tmp_path):
    with running(github_corpus, tmp_path) as (server, log):
        (tmp_path / "repos-2.json").write_text("[]")
        status, _, body = request(server, "https://api.github.com/orgs/example/repos?type=all")
        assert status == 503 and json.loads(body)["error"] == "snapshot_integrity_error"
    assert records(log)[0]["category"] == "missing"


@pytest.mark.parametrize("query", ["per_page=0", "per_page=101", "per_page=200", "per_page=many", "page=0", "page=-1",
                                   "per_page=30&per_page=30", "page=1&page=1"])
def test_invalid_github_pagination_never_produces_records(github_corpus, tmp_path, query):
    url = "https://api.github.com/orgs/example/repos?type=all&" + query
    with running(github_corpus, tmp_path) as (server, log):
        status, _, body = request(server, url)
        assert status == 400
        assert json.loads(body)["error"] == "invalid_github_pagination"
    assert records(log)[0]["url"] == url
    assert records(log)[0]["reason"] == "invalid_github_pagination"


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_http_invalid_pagination_log_is_a_failed_lookup_not_missing_corpus(github_corpus, tmp_path, method):
    from scripts.wildclawbench import frozen_web_runtime as runtime

    manifest = json.loads(github_corpus.read_text())
    manifest["tasks"] = [{"task_id": f"task-{index}", "network_required": False,
                          "status": "not_required"} for index in range(27)]
    github_corpus.write_text(json.dumps(manifest))
    config = {"frozen_web": {"policy": runtime.POLICY, "manifest": str(github_corpus),
                             "sha256": hashlib.sha256(github_corpus.read_bytes()).hexdigest()}}
    url = "https://api.github.com/orgs/example/repos?per_page=200"
    with running(github_corpus, tmp_path) as (server, log):
        assert request(server, url, method=method)[0] == 400
    rows = records(log)
    assert rows[0]["url"] == url and rows[0]["method"] == method
    result = runtime.classify_requests(rows, config)
    assert result["environment_error"] is False and result["essential_gaps"] == []
    assert result["lookup_failures"][0]["classification"] == "invalid_request_parameters"


@pytest.mark.parametrize("missing", ["first", "terminal", "terminal_error"])
def test_incomplete_github_chain_allows_exact_capture_but_no_derived_empty_page(github_corpus, tmp_path, missing):
    data = json.loads(github_corpus.read_text())
    if missing == "terminal_error":
        data["resources"][1]["status"] = 503
    else:
        del data["resources"][0 if missing == "first" else 1]
    github_corpus.write_text(json.dumps(data))
    with running(github_corpus, tmp_path) as (server, _):
        status, _, body = request(server, data["resources"][0]["url"])
        assert status == 200 and isinstance(json.loads(body), list)
        for query in ["", "&page=99", "&per_page=30&page=1"]:
            status, _, body = request(server, "https://api.github.com/orgs/example/repos?type=all" + query)
            assert status == 404 and json.loads(body)["error"] == "resource_not_frozen"


@pytest.mark.parametrize("invalid", ["cycle", "duplicate", "conflicting_chain", "conflicting_links", "wrong_next"])
def test_github_derivation_rejects_cycles_duplicates_and_conflicting_captures(github_corpus, tmp_path, invalid):
    data = json.loads(github_corpus.read_text())
    first, last = data["resources"]
    if invalid == "cycle":
        last["headers"]["Link"] = f'<{first["url"]}>; rel="next"'
    elif invalid == "duplicate":
        path = tmp_path / last["path"]
        records = json.loads(path.read_bytes())
        records[0]["id"] = 100
        path.write_text(json.dumps(records))
        last["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    elif invalid == "conflicting_chain":
        path = tmp_path / "conflict.json"
        path.write_text(json.dumps([{"id": 900, "name": "different frozen collection"}]))
        data["resources"].append({**first, "url": first["url"].replace("per_page=100", "per_page=30"),
                                  "path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                  "headers": {}})
    elif invalid == "conflicting_links":
        data["resources"].append({**first, "headers": {}})
    else:
        first["headers"]["Link"] = f'<{last["url"]}&sort=updated>; rel="next"'
    github_corpus.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="GitHub"):
        web.FrozenCorpus(github_corpus)


def test_search_is_free_text_ranked_deterministic_and_counted_separately(corpus, tmp_path):
    with running(corpus, tmp_path) as (server, log):
        path = "/api/search?" + urlencode({"q": "Python Path.walk directory"})
        first = request(server, path)
        second = request(server, path)
        assert first[0] == 200 and first[2] == second[2]
        result = json.loads(first[2])["results"][0]
        assert result["url"] == "https://docs.example/guide/index.html"
        assert "traverses directory trees" in result["snippet"]
        status, _, body = request(server, "/search?q=Path.walk")
        assert status == 200 and b'href="https://docs.example/guide/index.html"' in body
        status, _, body = request(server, "/search?q=Path.walk&format=json", "www.google.com")
        assert status == 200 and json.loads(body)["results"][0]["url"] == result["url"]
        assert json.loads(request(server, "/api/search?q=secret-script-token")[2])["results"] == []
        site = "/api/search?" + urlencode({"q": "Python site:other.example"})
        assert [r["url"] for r in json.loads(request(server, site)[2])["results"]] == ["http://other.example/article"]
        assert json.loads(request(server, "/api/search?q=404")[2])["results"] == []
        status, headers, body = request(server, path, method="HEAD")
        assert status == 200 and int(headers["Content-Length"]) > 0 and body == b""
        request(server, "/api/search?" + urlencode({"q": '<script>alert("x")</script>'}))
    evidence = records(log)
    assert all(r["category"] == "search" for r in evidence)
    assert evidence[0]["counted_search"] is True and evidence[-2]["counted_search"] is False
    assert evidence[0]["result_urls"][0] == result["url"]


def test_empty_search_is_not_counted_and_captured_search_url_cannot_bypass_index(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    data["resources"].append({**data["resources"][2], "url": "http://www.google.com/search?q=Path.walk"})
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, log):
        for query in ["", "?q=", "?q=+%20+"]:
            assert request(server, "/search" + query, "www.google.com")[0] == 200
        status, _, body = request(server, "/search?q=Path.walk", "www.google.com")
        assert status == 200 and b"Frozen web search" in body and b"traverses directory trees" in body
        assert body != (tmp_path / "body-2").read_bytes()
    assert [row["counted_search"] for row in records(log)] == [False, False, False, True]


def test_only_missing_site_favicon_is_auxiliary_and_still_returns_real_404(corpus, tmp_path):
    with running(corpus, tmp_path) as (server, log):
        for path in ["/favicon.ico", "/assets/favicon.ico", "/style.css", "/app.js", "/guide/missing.html"]:
            status, _, body = request(server, "https://docs.example" + path)
            assert status == 404 and json.loads(body)["upstream_fallback"] is False
    evidence = records(log)
    assert evidence[0]["category"] == "auxiliary_missing"
    assert evidence[0]["reason"] == "browser_site_icon_unavailable"
    assert all(row["category"] == "missing" for row in evidence[1:])


def test_missing_read_only_head_ranges_redirects_and_real_aliases(corpus, tmp_path):
    with running(corpus, tmp_path) as (server, log):
        for url in ["http://unknown.example/private", "https://docs.example/absent",
                    "https://docs.example/%2e%2e/manifest.json"]:
            status, _, body = request(server, url)
            assert status == 404 and json.loads(body)["upstream_fallback"] is False
        url = "https://docs.example/files/paper.pdf"
        whole = request(server, url)[2]
        status, headers, body = request(server, url, method="HEAD")
        assert status == 200 and int(headers["Content-Length"]) == len(whole) and body == b""
        for value, expected in [("bytes=0-4", whole[:5]), ("bytes=-5", whole[-5:]), ("bytes=5-", whole[5:])]:
            status, headers, body = request(server, url, headers={"Range": value})
            assert status == 206 and body == expected and headers["Content-Range"].endswith(f"/{len(whole)}")
        assert request(server, url, headers={"Range": "bytes=500-600"})[0] == 416
        assert request(server, url, headers={"Range": "bytes=-0"})[0] == 416
        assert request(server, url, method="POST")[0] == 405
        status, headers, _ = request(server, "https://docs.example/old")
        assert status == 301 and headers["Location"] == "/guide/index.html"
        status, _, body = request(server, "https://docs.example/gone")
        assert status == 404 and body == b"Real captured 404 body"
        assert request(server, "https://docs.example/new-name")[2] == b"Moved captured document"
        assert request(server, "http://user:secret@other.example/article")[0] == 400
    evidence = records(log)
    captured = [r for r in evidence if r.get("reason") == "captured_http_error"]
    assert len(captured) == 1 and captured[0]["category"] == "http_error"
    assert {r["category"] for r in evidence} == {"page", "download", "missing", "http_error"}


def test_exact_captures_override_redirect_aliases_and_ambiguity_is_explicit(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    first, second = data["resources"][0], data["resources"][2]
    first["final_url"] = second["url"]
    data["resources"].extend([{**first, "url": "https://docs.example/moved-first",
                              "final_url": "https://docs.example/ambiguous"},
                             {**second, "url": "https://docs.example/moved-second",
                              "final_url": "https://docs.example/ambiguous"}])
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, log):
        assert request(server, "/fetch?" + urlencode({"url": first["url"]}))[2] == (tmp_path / first["path"]).read_bytes()
        assert request(server, second["url"])[2] == (tmp_path / second["path"]).read_bytes()
        status, _, body = request(server, "https://docs.example/ambiguous")
        assert status == 404 and json.loads(body)["error"] == "ambiguous_redirect_alias"
    missing = records(log)[-1]
    assert missing["reason"] == "ambiguous_redirect_alias"
    assert {row["sha256"] for row in missing["sources"]} == {first["sha256"], second["sha256"]}


def test_captured_redirect_routes_direct_visits_but_fetch_is_exact(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    row = data["resources"][0]
    data["resources"].append({**row, "url": "http://docs.example/old/path", "final_url": row["url"],
                              "headers": {"Access-Control-Allow-Origin": "*"}})
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, log):
        for source in ["http://docs.example/old/path", "https://docs.example/old-name"]:
            status, headers, body = request(server, source)
            assert status == 307 and body == b""
            assert headers["X-Frozen-Derivation"] == "captured-final-url-redirect-v1"
            if source.startswith("http://"):
                assert headers["Access-Control-Allow-Origin"] == "*"
            assert request(server, headers["Location"])[0] == 200
            raw_status, raw_headers, raw_body = request(server, "/fetch?" + urlencode({"url": source}))
            assert raw_status == 200 and hashlib.sha256(raw_body).hexdigest() == raw_headers["X-Frozen-Body-SHA256"]
            assert "X-Frozen-Derivation" not in raw_headers
        assert request(server, "/fetch?" + urlencode({"url": "http://docs.example/old/path"}))[2] == (tmp_path / row["path"]).read_bytes()
        del server.corpus.resources["https://docs.example/new-name"]
        status, headers, _ = request(server, "https://docs.example/old-name")
        assert status == 404 and "Location" not in headers
    redirects = [record for record in records(log) if record["category"] == "redirect"]
    assert len(redirects) == 2 and all(record["captured_status"] == 200 for record in redirects)
    assert all(record["sources"] and not record["counted_search"] for record in redirects)


def test_ambiguous_redirect_target_and_cycles_never_redirect(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    first, second = data["resources"][0], data["resources"][2]
    first["final_url"] = second["url"]
    second["final_url"] = first["url"]
    data["resources"].extend([{**first, "url": "https://docs.example/one", "final_url": "https://docs.example/conflict"},
                             {**second, "url": "https://docs.example/two", "final_url": "https://docs.example/conflict"}])
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, _):
        for source, reason in [(first["url"], "captured_redirect_cycle"),
                               ("https://docs.example/one", "captured_redirect_target_unavailable")]:
            status, headers, body = request(server, source)
            assert status == 404 and "Location" not in headers and json.loads(body)["error"] == reason
        assert request(server, "/fetch?" + urlencode({"url": first["url"]}))[0] == 200


def test_browser_assets_are_fetchable_without_polluting_search(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    path = tmp_path / "module.js"
    path.write_bytes(b'const assetOnlySecretToken = "real original JavaScript";')
    data["resources"].append({"url": "https://docs.example/module.js", "path": path.name,
                              "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                              "content_type": "application/javascript", "dependency": {"kind": "script"}})
    corpus.write_text(json.dumps(data))
    with running(corpus, tmp_path) as (server, _):
        assert request(server, "https://docs.example/module.js")[2] == path.read_bytes()
        assert request(server, "/api/search?q=assetOnlySecretToken")[0] == 200
        assert json.loads(request(server, "/api/search?q=assetOnlySecretToken")[2])["results"] == []


def test_static_browser_policy_preserves_bytes_and_missing_task_pages(corpus, tmp_path):
    url = "https://docs.example/guide/index.html"
    captured = (tmp_path / "body-0").read_bytes()
    with running(corpus, tmp_path) as (server, log):
        for headers in [{}, {"Accept": "text/html"}, {"Sec-Fetch-Dest": "document"},
                        {"Sec-Fetch-Dest": "script", "Sec-Fetch-Mode": "cors"}]:
            status, response, body = request(server, url, headers=headers)
            assert status == 200 and body == captured
            assert "X-Frozen-Browser-Policy" not in response
        for destination in ["document", "iframe"]:
            navigation = {"Sec-Fetch-Dest": destination, "Sec-Fetch-Mode": "navigate"}
            status, response, body = request(server, url, headers=navigation)
            assert status == 200 and body == captured
            assert response["Content-Security-Policy"] == web.BROWSER_CSP
            assert "media-src 'none'" in response["Content-Security-Policy"]
            assert response["X-Frozen-Browser-Policy"] == web.BROWSER_POLICY
        assert request(server, "https://docs.example/required-but-missing", headers=navigation)[0] == 404
        assert request(server, "https://docs.example/dynamic-api", method="POST")[0] == 405
    rows = records(log)
    assert all("browser_policy" not in row for row in rows[:4])
    assert all(row["browser_policy"] == web.BROWSER_POLICY for row in rows[4:6])
    assert rows[-2]["category"] == "missing" and rows[-1]["reason"] == "read_only_snapshot_service"


@pytest.fixture
def reviewed_corpus(corpus, tmp_path):
    data = json.loads(corpus.read_text())
    parent = tmp_path / "reviewed.css"
    parent.write_text('@font-face{src:url(https://fonts.example/font.woff2)}'
                      '@import url(https://fonts.example/theme.css);'
                      '.icon{background:url(https://fonts.example/icon.svg)}')
    digest = hashlib.sha256(parent.read_bytes()).hexdigest()
    data["resources"].append({"url": "https://docs.example/reviewed.css", "path": parent.name,
                              "sha256": digest, "content_type": "text/css", "status": 200,
                              "dependency": {"kind": "stylesheet"}})
    data["tasks"] = [{"task_id": "t", "required_urls": [data["resources"][0]["url"]]}]
    data["browser_dependencies"] = {"rendering_policy": web.BROWSER_POLICY, "audited_auxiliary": [
        {"url": "https://fonts.example/" + path, "type": kind, "task_ids": ["t"],
         "classification": "optional_render_asset", "reason": "Independently reviewed nonessential rendering asset",
         "source_url": "https://docs.example/reviewed.css", "source_sha256": digest}
        for path, kind in [("font.woff2", "font"), ("theme.css", "style"), ("icon.svg", "image")]]}
    corpus.write_text(json.dumps(data))
    return corpus


def test_exact_reviewed_subrequests_are_auxiliary_but_explicit_and_unknown_requests_stay_strict(reviewed_corpus, tmp_path):
    with running(reviewed_corpus, tmp_path) as (server, log):
        assert "fonts.example" in server.corpus.hosts
        for path, kind in [("font.woff2", "font"), ("theme.css", "style"), ("icon.svg", "image")]:
            status, _, body = request(server, "https://fonts.example/" + path,
                                     headers={"Sec-Fetch-Dest": kind, "Sec-Fetch-Mode": "no-cors"})
            assert status == 404 and json.loads(body)["upstream_fallback"] is False
        url = "https://fonts.example/font.woff2"
        for headers in [{}, {"Sec-Fetch-Dest": "font"},
                        {"Sec-Fetch-Dest": "font", "Sec-Fetch-Mode": "navigate"},
                        {"Sec-Fetch-Dest": "image", "Sec-Fetch-Mode": "no-cors"}]:
            assert request(server, url, headers=headers)[0] == 404
        headers = {"Sec-Fetch-Dest": "font", "Sec-Fetch-Mode": "cors"}
        assert request(server, url, method="HEAD", headers=headers)[0] == 404
        assert request(server, url, method="POST", headers=headers)[0] == 405
        assert request(server, "/fetch?" + urlencode({"url": url}), headers=headers)[0] == 404
        assert request(server, url + "?variant=unreviewed", headers=headers)[0] == 404
        assert request(server, "https://fonts.example/unknown-document", headers=headers)[0] == 404
    evidence = records(log)
    assert all(row["category"] == "auxiliary_missing" and row["source_sha256"] for row in evidence[:3])
    assert all(row["category"] == "missing" for row in evidence[3:])


def test_auxiliary_review_accepts_its_frozen_percent_encoding_but_keeps_query_identity(reviewed_corpus):
    data = json.loads(reviewed_corpus.read_text())
    row = data["browser_dependencies"]["audited_auxiliary"][0]
    row["url"] = "https://fonts.example/font_%28original%29.woff2"
    row["canonical_url"] = row["url"]
    assert web.canonical_url(row["url"]) in web.audited_auxiliary_resources(data)
    row["canonical_url"] += "?different=1"
    with pytest.raises(ValueError, match="normalization mismatch"):
        web.audited_auxiliary_resources(data)


@pytest.mark.parametrize("change", ["parent_digest", "required_query", "required_final_alias", "captured", "type"])
def test_auxiliary_review_rejects_invalid_provenance_and_required_alias_paths(reviewed_corpus, change):
    data = json.loads(reviewed_corpus.read_text())
    row = data["browser_dependencies"]["audited_auxiliary"][0]
    if change == "parent_digest":
        row["source_sha256"] = "0" * 64
    elif change == "required_query":
        data["tasks"][0]["required_urls"].append(row["url"] + "?required=1")
    elif change == "required_final_alias":
        data["resources"][0]["final_url"] = row["url"] + "?required=1"
    elif change == "captured":
        row["url"] = data["resources"][0]["url"]
    else:
        row["type"] = "video"
    with pytest.raises(ValueError):
        web.audited_auxiliary_resources(data)


def test_auxiliary_parent_integrity_failure_is_never_hidden(reviewed_corpus, tmp_path):
    with running(reviewed_corpus, tmp_path) as (server, log):
        (tmp_path / "reviewed.css").write_text("changed after verified startup")
        status, _, body = request(server, "https://fonts.example/font.woff2",
                                 headers={"Sec-Fetch-Dest": "font", "Sec-Fetch-Mode": "cors"})
        assert status == 503 and json.loads(body)["error"] == "snapshot_integrity_error"
    assert records(log)[-1]["category"] == "missing"


@pytest.mark.parametrize("change", ["traversal", "symlink", "digest", "duplicate"])
def test_invalid_or_conflicting_manifest_fails_before_serving(corpus, tmp_path, change):
    data = json.loads(corpus.read_text())
    if change == "traversal":
        data["resources"][0]["path"] = "../outside"
    elif change == "symlink":
        (tmp_path / "linked").symlink_to(tmp_path / "body-0")
        data["resources"][0]["path"] = "linked"
    elif change == "digest":
        data["resources"][0]["sha256"] = "0" * 64
    else:
        data["resources"].append({**data["resources"][1], "url": data["resources"][0]["url"]})
    corpus.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        web.FrozenCorpus(corpus)


def test_changed_body_is_integrity_failure_and_cannot_escape_via_symlink(corpus, tmp_path):
    with running(corpus, tmp_path) as (server, log):
        target = tmp_path / "body-1"
        target.unlink()
        target.symlink_to(corpus)
        status, _, body = request(server, "https://docs.example/files/paper.pdf")
        assert status == 503 and json.loads(body)["error"] == "snapshot_integrity_error"
        assert b'"resources"' not in body
    assert records(log)[0]["reason"] == "snapshot_integrity_error"


def test_binary_digest_is_verified_once_on_access_and_never_sent_unchecked(corpus, tmp_path, monkeypatch):
    pdf = (tmp_path / "body-1").read_bytes()
    digest = web.hashlib.sha256
    calls = []

    def counted(body=b""):
        if body == pdf:
            calls.append(body)
        return digest(body)

    monkeypatch.setattr(web.hashlib, "sha256", counted)
    with running(corpus, tmp_path) as (server, _):
        assert calls == []
        assert request(server, "https://docs.example/files/paper.pdf")[2] == pdf
        assert request(server, "https://docs.example/files/paper.pdf")[2] == pdf
        assert len(calls) == 1
    (tmp_path / "body-1").write_bytes(b"corrupt before service startup")
    with running(corpus, tmp_path) as (server, log):
        status, _, body = request(server, "https://docs.example/files/paper.pdf")
        assert status == 503 and b"corrupt before" not in body
    assert records(log)[-1]["reason"] == "snapshot_integrity_error"


@pytest.fixture
def certificate(tmp_path):
    directory = tmp_path / "certs"
    directory.mkdir()
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=Frozen Web Test", "-addext", "subjectAltName=DNS:docs.example,DNS:frozen.web,DNS:fonts.example",
                    "-keyout", str(directory / "default.key"), "-out", str(directory / "default.crt")],
                   check=True, capture_output=True, timeout=15)
    return directory


def test_real_https_verifies_local_certificate_and_original_host(reviewed_corpus, tmp_path, certificate):
    context = ssl.create_default_context(cafile=certificate / "default.crt")
    with running(reviewed_corpus, tmp_path, tls=True, cert_dir=certificate) as (server, log):
        status, _, body = request(server, "/guide/index.html", "docs.example", secure_context=context)
        assert status == 200 and body == (tmp_path / "body-0").read_bytes()
        status, _, body = request(server, "/api/search?q=Path.walk", "frozen.web", secure_context=context)
        assert status == 200 and json.loads(body)["results"]
        # Local TLS trust does not authorize changing the HTTP host after SNI.
        assert request(server, "/guide/index.html", "docs.example", headers={"Host": "other.example"},
                       secure_context=context)[0] == 421
        assert request(server, "/font.woff2", "fonts.example", secure_context=context,
                       headers={"Sec-Fetch-Dest": "font", "Sec-Fetch-Mode": "cors"})[0] == 404
        assert request(server, "/other", "fonts.example", secure_context=context)[0] == 404
        with pytest.raises(ssl.SSLCertVerificationError):
            request(server, "/guide/index.html", "docs.example", secure_context=ssl.create_default_context())
        unverified = ssl._create_unverified_context()
        assert request(server, "/absent", "unknown.example", secure_context=unverified)[0] == 404
    evidence = records(log)
    assert evidence[0]["url"] == "https://docs.example/guide/index.html"
    assert any(r["method"] == "TLS" and r["reason"] == "hostname_not_frozen" for r in evidence)


def test_canonical_queries_preserve_duplicates_and_fragments_do_not_change_resource():
    assert web.canonical_url("HTTPS://DOCS.EXAMPLE:443/p?b=2&a=1&a=1#frag") == (
        "https://docs.example/p?a=1&a=1&b=2")


def test_real_udp_and_tcp_dns_capture_unknown_hosts_without_forwarding(reviewed_corpus, tmp_path):
    archive = web.FrozenCorpus(reviewed_corpus)
    log = web.RequestLog(tmp_path / "dns.jsonl", archive.sha256)
    servers = web.create_dns_servers(("127.0.0.1", 0), request_log=log, hosts=archive.hosts)
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in servers]
    for thread in threads:
        thread.start()

    def question(host, qtype=1):
        name = b"".join(bytes([len(part)]) + part.encode() for part in host.split(".")) + b"\0"
        return struct.pack("!6H", 123, 0x0100, 1, 0, 0, 0) + name + struct.pack("!HH", qtype, 1)

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(2)
            for host in ["docs.example", "fonts.example", "never-captured.invalid"]:
                client.sendto(question(host), servers[0].server_address)
                reply = client.recv(4096)
                assert struct.unpack("!6H", reply[:12]) == (123, 0x8500, 1, 1, 0, 0)
                assert reply[-4:] == socket.inet_aton("127.0.0.1")
            client.sendto(question("docs.example", 28), servers[0].server_address)
            reply = client.recv(4096)
            assert struct.unpack("!6H", reply[:12])[3] == 0  # AAAA has no external answer.
        with socket.create_connection(servers[1].server_address, timeout=2) as client:
            query = question("unknown.example")
            client.sendall(struct.pack("!H", len(query)) + query)
            stream = client.makefile("rb")
            length = struct.unpack("!H", stream.read(2))[0]
            reply = stream.read(length)
            assert len(reply) == length and reply[-4:] == socket.inet_aton("127.0.0.1")
            stream.close()
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        for thread in threads:
            thread.join(timeout=2)
    evidence = records(log.path)
    assert len(evidence) == 5 and all(r["method"] == "DNS" for r in evidence)
    assert {r["url"] for r in evidence if r["category"] == "missing"} == {
        "dns://unknown.example", "dns://never-captured.invalid"}
