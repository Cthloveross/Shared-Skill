"""Frozen 04.01 verification with fake judge responses; no model/public calls."""
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
import urllib.request

import pytest

from scripts.wildclawbench import grader_corrections, task_runtime
from scripts.wildclawbench.frozen_web_coauthor_judge import _frozen_verify_coauthor_paths


TASK = "04_Search_Retrieval_task_1_google_scholar_search"
PATH = ["Ziyu Liu", "Test Alpha", "Test Beta", "Geoffrey Hinton"]
MANIFEST = "a" * 64


class Response:
    status = 200

    def __init__(self, body, content_type, *, sha=None, manifest=MANIFEST):
        self.body = body
        self.headers = {"Content-Type": content_type, "X-Frozen-Manifest-SHA256": manifest}
        if sha:
            self.headers["X-Frozen-Body-SHA256"] = sha

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _):
        return self.body


@pytest.fixture
def local_web(monkeypatch):
    papers, requests = {}, []
    for index, pair in enumerate(zip(PATH, PATH[1:])):
        url, title = f"https://papers.example/paper-{index}", f"Primary paper {index}"
        body = ('<meta name="citation_title" content="' + title + '">'
                + "".join('<meta name="citation_author" content="' + author + '">' for author in pair)
                + "<p>Actual captured affiliations and identity evidence.</p>").encode()
        papers[url] = {"url": url, "title": title, "body": body,
                       "sha256": hashlib.sha256(body).hexdigest()}

    state = {"empty": False, "bad_hash": False, "bad_manifest": False, "fetch_errors": {}}

    def open_local(url, timeout):
        parsed = urlsplit(url)
        assert parsed.scheme == "http" and parsed.netloc == "frozen.web"
        assert timeout == 15
        args = parse_qs(parsed.query)
        requests.append((parsed.path, args))
        if parsed.path == "/api/search":
            rows = [] if state["empty"] else [{k: p[k] for k in ("url", "title", "sha256")} for p in papers.values()]
            return Response(json.dumps({"query": args["q"][0], "results": rows,
                             "manifest_sha256": MANIFEST}).encode(), "application/json")
        assert parsed.path == "/fetch"
        paper = papers[args["url"][0]]
        if paper["url"] in state["fetch_errors"]:
            raise HTTPError(url, state["fetch_errors"][paper["url"]], "source unavailable", {}, None)
        return Response(paper["body"] + (b"changed" if state["bad_hash"] else b""), paper.get("type", "text/html"),
                        sha=paper["sha256"], manifest="b" * 64 if state["bad_manifest"] else MANIFEST)

    def opener(*handlers):
        assert any(isinstance(h, urllib.request.ProxyHandler) and h.proxies == {} for h in handlers)
        redirects = next(h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler))
        assert redirects.redirect_request(None, None, None, None, None, None) is None
        return SimpleNamespace(open=open_local)

    monkeypatch.setattr(urllib.request, "build_opener", opener)
    return SimpleNamespace(papers=papers, requests=requests, state=state)


def verdict():
    return {"score": 1, "reason": "All three captured primary papers support the path.",
            "verified_path": PATH,
            "edge_evidence": [{"authors": list(pair), "paper": f"Primary paper {index}",
                               "url": f"https://papers.example/paper-{index}"}
                              for index, pair in enumerate(zip(PATH, PATH[1:]))]}


def test_reads_actual_bytes_searches_every_pair_and_never_passes_tools(local_web):
    calls = []

    def judge(messages, **kwargs):
        calls.append((messages, kwargs))
        return verdict()

    assert _frozen_verify_coauthor_paths([PATH], judge, "Original binary rubric") == verdict()
    assert len(calls) == 1 and "tools" not in calls[0][1]
    assert "Actual captured affiliations" in calls[0][0][1]["content"]
    assert "Original binary rubric" in calls[0][0][1]["content"]
    assert [args["q"][0] for route, args in local_web.requests if route == "/api/search"] == [
        '"' + left + '" "' + right + '"' for left, right in zip(PATH, PATH[1:])]
    assert len([route for route, _ in local_web.requests if route == "/fetch"]) == 3


@pytest.mark.parametrize("fault", ["url", "authors", "paper", "unfetched_pair", "path", "missing_edges", "score"])
def test_invented_or_malformed_success_evidence_is_unknown(local_web, fault):
    result = verdict()
    if fault == "url":
        result["edge_evidence"][0]["url"] = "https://invented.example/claim"
    elif fault == "authors":
        result["edge_evidence"][0]["authors"] = ["Different Scholar", "Test Alpha"]
    elif fault == "paper":
        result["edge_evidence"][0]["paper"] = "Invented publication"
    elif fault == "unfetched_pair":
        result["edge_evidence"][0]["url"] = "https://papers.example/paper-1"
        result["edge_evidence"][0]["paper"] = "Primary paper 1"
    elif fault == "path":
        result["verified_path"] = list(reversed(PATH))
    elif fault == "missing_edges":
        result["edge_evidence"].pop()
    else:
        result["score"] = 0.5
    with pytest.raises(RuntimeError, match="frozen_web_verification_environment_error"):
        _frozen_verify_coauthor_paths([PATH], lambda *args, **kwargs: result, "rubric")


@pytest.mark.parametrize("fault", ["empty", "bad_hash", "bad_manifest", "unsupported_paper"])
def test_source_gaps_fail_before_verification_judge(local_web, fault):
    if fault == "unsupported_paper":
        for paper in local_web.papers.values():
            paper["body"] = b"<p>Search mentions both names, but provides no paper authorship metadata.</p>"
            paper["sha256"] = hashlib.sha256(paper["body"]).hexdigest()
    else:
        local_web.state[fault] = True
    with pytest.raises(RuntimeError, match="frozen_web_verification_environment_error"):
        _frozen_verify_coauthor_paths([PATH], lambda *args, **kwargs: pytest.fail("must not call judge"), "rubric")


def test_primary_supported_but_identity_invalid_verdict_is_real_zero(local_web):
    result = {"score": 0, "reason": "Captured affiliation identifies a different researcher of the same name."}
    assert _frozen_verify_coauthor_paths([PATH], lambda *args, **kwargs: result, "rubric") == result


@pytest.mark.parametrize("kind", ["large_pdf", "large_html", "missing", "transient"])
def test_unsupported_or_failed_hit_does_not_hide_available_primary_pages(local_web, monkeypatch, kind):
    url = "https://papers.example/extra.pdf"
    raw = b"x" * (3 * 1024 * 1024)
    extras = {url: {"url": url, "title": "Extra source", "body": raw,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "type": "text/html" if kind == "large_html" else "application/pdf"}}
    extras.update(local_web.papers)
    local_web.papers.clear()
    local_web.papers.update(extras)
    if kind == "large_pdf":
        original_read = Response.read
        def checked_read(response, limit):
            assert response.headers["Content-Type"] != "application/pdf", "PDF body must not be read"
            return original_read(response, limit)
        monkeypatch.setattr(Response, "read", checked_read)
    elif kind != "large_html":
        local_web.state["fetch_errors"][url] = 404 if kind == "missing" else 502
    calls = []
    def judge(messages, **kwargs):
        calls.append(messages)
        return verdict()
    assert _frozen_verify_coauthor_paths([PATH], judge, "rubric")["score"] == 1
    assert "skipped" in calls[0][1]["content"]


def test_uncovered_alternative_cannot_be_rejected_using_model_memory(local_web):
    other = ["Ziyu Liu", "Uncaptured Author", "Test Beta", "Geoffrey Hinton"]
    with pytest.raises(RuntimeError, match="other candidate paths lack primary evidence"):
        _frozen_verify_coauthor_paths([PATH, other], lambda *args, **kwargs: {"score": 0}, "rubric")


def original_code():
    root = Path(__file__).resolve().parents[2]
    task = root / "runtime/wildclawbench/upstream/WildClawBench/tasks/04_Search_Retrieval" / (TASK + ".md")
    if not task.exists():
        pytest.skip("Pinned task corpus not installed")
    section = task.read_text().split("## Automated Checks", 1)[1]
    return section.split("```python", 1)[1].split("\n```", 1)[0].strip()


@pytest.mark.parametrize("scenario", ["fallback", "source_gap", "known_reference", "ineligible", "wrong_identity"])
def test_actual_pinned_grader_keeps_fast_path_and_unknown_classification(tmp_path, monkeypatch, local_web, scenario):
    original = original_code()
    code = grader_corrections.frozen_web_search_checks(TASK, original)
    assert "openrouter:web_search" not in code
    assert grader_corrections.apply_task_corrections({"task_id": TASK, "automated_checks": original}, {})[0]["automated_checks"] == original
    report = tmp_path / "results/results.md"
    report.parent.mkdir()
    report.write_text("Submitted candidate path")
    screen = {"score": 0, "needs_path_verification": True, "candidate_paths": [PATH]}
    if scenario == "known_reference":
        screen = {"score": 1}
    elif scenario == "ineligible":
        screen = {"score": 0, "needs_path_verification": False, "candidate_paths": []}
    elif scenario == "source_gap":
        local_web.state["empty"] = True
    final = verdict() if scenario != "wrong_identity" else {"score": 0, "reason": "Wrong scholarly identity."}
    calls = []

    def create(**kwargs):
        assert "tools" not in kwargs
        calls.append(kwargs)
        response = screen if len(calls) == 1 else final
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(response)))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kwargs: client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "unused-local-test")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://unused.invalid/v1")
    namespace = {}
    exec(code.replace("/tmp_workspace", str(tmp_path)), namespace)
    scores = namespace["grade"]()
    issues = task_runtime._judge_diagnostics(scores, [{"kind": "model_api"}])
    if scenario == "source_gap":
        assert issues and "frozen_web_verification_environment_error" in scores["judge_error"]
        assert len(calls) == 1
    else:
        assert not issues
        assert scores["overall_score"] == (1 if scenario in {"fallback", "known_reference"} else 0)
    if scenario in {"known_reference", "ineligible"}:
        assert not local_web.requests and len(calls) == 1
    if scenario in {"fallback", "wrong_identity"}:
        assert len(calls) == 2


def test_source_drift_and_unrelated_tasks():
    assert grader_corrections.frozen_web_search_checks("other", "unchanged") == "unchanged"
    with pytest.raises(ValueError, match="coauthor web-verification grader changed"):
        grader_corrections.frozen_web_search_checks(TASK, "def grade(): return {}")
