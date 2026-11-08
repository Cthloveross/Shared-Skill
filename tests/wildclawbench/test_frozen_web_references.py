"""Source derivation, missing-evidence gates and artifact isolation."""
import json
from pathlib import Path

import pytest

from scripts.wildclawbench.frozen_web_references import (
    Corpus, EvidenceGap, TASKS, build_contributors, caption_evidence, clean_wiki,
    digest, json_bytes, merge_index, paginated_json, scp_record, section_nodes,
    truncation_evidence, wiki_markdown, write_task_result,
)


def make_corpus(tmp_path, responses):
    root = tmp_path / "corpus"
    root.mkdir()
    resources = []
    for number, (url, value, headers) in enumerate(responses):
        raw = value if isinstance(value, bytes) else json_bytes(value)
        path = root / f"{number}.body"
        path.write_bytes(raw)
        resources.append({"url": url, "path": path.name, "sha256": digest(raw),
                          "status": 200, "headers": headers})
    manifest = root / "manifest.json"
    manifest.write_bytes(json_bytes({"schema": "frozen-web-v1", "resources": resources}))
    return Corpus(manifest)


def soup(text):
    return pytest.importorskip("bs4").BeautifulSoup(text, "html.parser")


def test_corpus_verifies_source_bytes_and_preserves_query_values(tmp_path):
    c = make_corpus(tmp_path, [("https://example.org/a?z=2&a=x&a=y", b"actual public text", {})])
    assert c.read("https://example.org/a?a=y&z=2&a=x") == b"actual public text"
    assert len(c.sources()) == 1
    (c.root / "0.body").write_bytes(b"changed source")
    with pytest.raises(EvidenceGap, match="Changed captured body"):
        c.read("https://example.org/a?z=2&a=x&a=y")


def test_required_pagination_may_not_silently_stop(tmp_path):
    c = make_corpus(tmp_path, [("https://api.example.org/p?page=1", [{"a": 1}],
                              {"Link": '<https://api.example.org/p?page=2>; rel="next"'})])
    with pytest.raises(EvidenceGap, match="Missing successful"):
        paginated_json(c, "https://api.example.org/p?page=1")


def test_explicit_url_preserves_its_body_over_changed_redirect_capture(tmp_path):
    c = make_corpus(tmp_path, [("http://example.org/a", b"later redirected response", {}),
                              ("https://example.org/a", b"original explicit response", {})])
    data = json.loads(c.manifest.read_text())
    data["resources"][0]["final_url"] = "https://example.org/a"
    c.manifest.write_bytes(json_bytes(data))
    c = Corpus(c.manifest)
    assert c.read("http://example.org/a") == b"later redirected response"
    assert c.read("https://example.org/a") == b"original explicit response"


def test_ambiguous_inferred_alias_cannot_be_used_as_evidence(tmp_path):
    c = make_corpus(tmp_path, [("https://example.org/old-a", b"one", {}),
                              ("https://example.org/old-b", b"two", {})])
    data = json.loads(c.manifest.read_text())
    for row in data["resources"]:
        row["final_url"] = "https://example.org/target"
    c.manifest.write_bytes(json_bytes(data))
    c = Corpus(c.manifest)
    assert c.read("https://example.org/old-a") == b"one"
    with pytest.raises(EvidenceGap, match="Ambiguous captured redirect"):
        c.read("https://example.org/target")


def test_pagination_cycle_rejected(tmp_path):
    c = make_corpus(tmp_path, [("https://api.example.org/p", [],
                              {"link": '<https://api.example.org/p>; rel="next"'})])
    with pytest.raises(EvidenceGap, match="Cyclic pagination"):
        paginated_json(c, "https://api.example.org/p")


def test_contributors_use_current_cutoff_counts_and_all_pages(tmp_path):
    base = "https://api.github.com"
    repos = [{"name": name, "fork": fork, "pushed_at": date,
              "contributors_url": base + "/repos/open-mmlab/" + name + "/contributors"}
             for name, fork, date in [("project", False, "2025-09-30T23:59:59Z"),
                                      ("second", False, "2024-01-01T00:00:00Z"),
                                      ("fork", True, "2024-01-01T00:00:00Z"),
                                      (".github", False, "2024-01-01T00:00:00Z"),
                                      ("current", False, "2025-10-01T00:00:00Z")]]
    first = base + "/repos/open-mmlab/project/contributors?per_page=100&page=1"
    second = base + "/repos/open-mmlab/project/contributors?per_page=100&page=2"
    c = make_corpus(tmp_path, [
        (base + "/orgs/open-mmlab/repos?per_page=100&page=1", repos, {}),
        (first, [{"login": "MixedCase", "contributions": 30}], {"link": f'<{second}>; rel="next"'}),
        (second, [{"login": "below", "contributions": 29}, {"login": "Another", "contributions": 99}], {}),
        (base + "/repos/open-mmlab/second/contributors?per_page=100&page=1",
         [{"login": "mixedcase", "contributions": 42}], {}),
    ])
    files, problems, method = build_contributors(c, Path("unused"))
    assert not problems
    assert files["expected_repos.txt"] == b"project\nsecond\n"
    rows = [json.loads(line) for line in files["expected_contributors.jsonl"].splitlines()]
    assert rows == [{"user": "Another", "project": {"project": 99}},
                    {"user": "MixedCase", "project": {"project": 30, "second": 42}}]
    assert method["selected_repo_count"] == 2
    assert len(c.sources()) == 4


def test_wiki_full_section_preserves_inline_chinese_and_nested_headings():
    page = soup('<div class="mw-heading"><h2>生平<span class="mw-editsection">编辑</span></h2></div>'
                '<p>甲与<a href="/wiki/乙">乙</a>交谈。<sup class="reference">[1]</sup></p>'
                '<div class="mw-heading"><h3>早年</h3></div><p>早年事迹。</p>'
                '<div class="mw-heading"><h2>家庭</h2></div><p>不属于生平。</p>')
    clean_wiki(page)
    result = wiki_markdown(section_nodes(page, lambda s: s), lambda s: s)
    assert "甲与乙交谈。" in result
    assert "### 早年" in result
    assert "早年事迹。" in result
    assert "家庭" not in result and "编辑" not in result
    assert "/wiki/" not in result and "[1]" not in result


def test_scp_counts_nested_blocks_and_article_images_without_avatars():
    paragraph = "A substantive public article paragraph describes the containment procedures and the observed anomalous behavior in sufficient detail."
    page = soup('<div id="page-content"><p><b>Object Class:</b> Euclid</p>'
                f'<p>{paragraph}</p><p>{paragraph} Additional observation.</p>'
                '<div class="collapsible-block"><div class="collapsible-block">nested</div></div>'
                '<div class="licensebox"><div class="collapsible-block">Licensing</div>'
                '<img src="https://www.wikidot.com/avatar.php?userid=42"></div>'
                '<img src="/article.jpg"><img src="/second.png"></div>')
    record, images = scp_record(page, "https://scp-wiki.wikidot.com/scp-002")
    assert record["class"] == "Euclid"
    assert record["n_mask"] == 3
    assert record["image_count"] == 2
    assert len(record["text_anchors"]) == 2
    assert images == ["https://scp-wiki.wikidot.com/article.jpg", "https://scp-wiki.wikidot.com/second.png"]


def test_scp_current_staff_placeholder_is_not_fabricated_into_an_article():
    paragraph = "The following page has been created as a staff placeholder, as a part of the ongoing Bright Works Project, and the selected proposal."
    record, images = scp_record(soup(f'<div id="page-content"><p>{paragraph}</p></div>'), "https://example.org/scp")
    assert record["class"] == "Unknown"
    assert record["n_mask"] == 0 and record["image_count"] == 0 and images == []
    assert len(record["text_anchors"]) == 1


class FakePage:
    def __init__(self, blocks):
        self.blocks = blocks

    def get_text(self, kind):
        if kind == "dict":
            return {"blocks": self.blocks}
        raise AssertionError(kind)


def block(text, bold=False):
    return {"bbox": [1, 2, 30, 40], "lines": [{"spans": [{"text": text, "flags": 16 if bold else 0}]}]}


def test_caption_evidence_distinguishes_prose_from_bold_unpunctuated_caption():
    pages = [FakePage([block("Figure 1: An actual caption."), block("Figure 2 shows the result in the next section."),
                       block("Figure 2 The second caption without punctuation.", bold=True)])]
    captions, other, problems = caption_evidence(pages)
    assert not problems
    assert [c["label"] for c in captions] == [1, 2]
    assert captions[1]["recognition"] == "bold-caption-heading"
    assert len(other) == 1
    assert captions[0]["page"] == 1 and captions[0]["bbox"] == [1, 2, 30, 40]


def test_caption_sequence_gaps_and_duplicates_require_review():
    captions, _, problems = caption_evidence([FakePage([block("Figure 1. First"), block("Figure 3. Third"), block("Figure 3. Again")])])
    assert len(captions) == 3
    assert len(problems) == 2


def test_reference_write_replaces_old_generated_files_and_is_deterministic(tmp_path):
    root = tmp_path / "refs"
    gt = root / "task" / "gt"
    gt.mkdir(parents=True)
    (gt / "stale-reference.txt").write_text("must not survive")
    args = (root, "task", "01.07", {"expected.txt": b"derived source content\n"}, [], [], [], {"version": 1})
    first = write_task_result(*args)
    assert first == write_task_result(*args)
    assert first["status"] == "complete"
    assert list(gt.iterdir()) == [gt / "expected.txt"]
    bad = write_task_result(root, "other", "01.03", {}, ["missing source"], [], [], {})
    assert bad["status"] == "incomplete"


def test_reference_manifest_merge_preserves_other_tasks_and_rejects_source_changes(tmp_path):
    corpus = make_corpus(tmp_path, [("https://example.org/page", b"original", {})])
    corpus.read("https://example.org/page")
    root = tmp_path / "refs"
    a = write_task_result(root, "task-a", "01.07", {"ref": b"one"}, [], corpus.sources(), [], {})
    merge_index(root, corpus, {"task-a": a})
    b = write_task_result(root, "task-b", "01.05", {"ref": b"two"}, [], [], [], {})
    result = merge_index(root, corpus, {"task-b": b})
    assert set(result["tasks"]) == {"task-a", "task-b"}
    corpus.urls["https://example.org/page"]["sha256"] = "0" * 64
    with pytest.raises(EvidenceGap, match="Rebuild reference"):
        merge_index(root, corpus, {})


def test_public_pdf_truncation_evidence_ignores_short_footnotes():
    class Page:
        def get_text(self, kind):
            assert kind == "blocks"
            return [(0, 0, 100, 700, "A long body paragraph " * 20 + "with unfinished"),
                    (0, 700, 100, 760, "Accepted by a conference.")]

    class Document(list):
        page_count = 1

    result = truncation_evidence(Document([Page()]))
    assert result["last_visible_text"].endswith("with unfinished")
    assert result["bbox"] == [0, 0, 100, 700]
