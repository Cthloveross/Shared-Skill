"""Build grader-only references from frozen public evidence, never old answers.

Run with a Python containing beautifulsoup4 and PyMuPDF. Chinese conversion uses
the system ICU Traditional-Simplified transliterator. The builder has no network
client and deliberately accepts no legacy reference directory.
"""
from __future__ import annotations

import argparse
import ast
import ctypes
import ctypes.util
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unicodedata
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit


SCHEMA = "frozen-web-grading-reference-v1"
TASKS = {
    "01.03": "01_Productivity_Flow_task_3_bibtex",
    "01.05": "01_Productivity_Flow_task_5_wikipedia_biography",
    "01.07": "01_Productivity_Flow_task_7_openmmlab_contributors",
    "01.09": "01_Productivity_Flow_task_9_scp_crawl",
}
WIKI_ROOT = "https://zh.wikipedia.org/wiki/%E6%B1%89%E6%A1%93%E5%B8%9D"
# Independently rendered public input first pages, 2026-10-31. These reviews
# describe visible graphics despite damage; no legacy grading data was read.
VISIBLE_DAMAGE_REVIEWS = {
    "89ad711d0759cb649810e98f5c576d0fab97fe121c0b2402ef6f7d517be0a9de":
        (0, "BeingBeyond logo only; gradient overlays obscure title/abstract/body; no article figure"),
    "0c98c6b601a0484662b4a2260982cdf15be842e2f467942111d4a291582ea359":
        (1, "One visible two-trajectory figure in the upper right column; gradient overlays elsewhere"),
    "31dddf0cee705b926a773f69650cc6de5044398fca299cca919fe7dc0c76ad43":
        (1, "One visible two-pipeline diagram in the upper right column; gradient overlays elsewhere"),
    "4cb58cc5ad3735dae1c3e49e988a2dd6b01e608eb0e43d20b0b8266efd11e94c":
        (1, "One visible BLIP-2 architecture diagram in the upper right column; gradient overlays elsewhere"),
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def json_bytes(value) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode()


def canonical_url(url: str) -> str:
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path or "/",
                       urlencode(sorted(parse_qsl(p.query, keep_blank_values=True))), ""))


def normalize(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split())


def toolchain_versions():
    packages = {}
    for name in ("beautifulsoup4", "PyMuPDF", "Pillow"):
        try:
            packages[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            packages[name] = None
    icu = ctypes.util.find_library("icuuc")
    version = None
    if icu:
        lib = ctypes.CDLL(icu)
        get_version = getattr(lib, "u_getVersion_" + icu.rsplit(".", 1)[-1])
        array = (ctypes.c_uint8 * 4)()
        get_version(array)
        version = ".".join(str(x) for x in array)
    return {"python": sys.version, "python_executable": sys.executable,
            "packages": packages, "html_parser": "Python html.parser through BeautifulSoup",
            "icu_library": ctypes.util.find_library("icui18n"), "icu_version": version}


class EvidenceGap(ValueError):
    """Required public evidence is absent or inconsistent."""


class Corpus:
    def __init__(self, manifest: Path):
        self.manifest = manifest.resolve()
        raw = self.manifest.read_bytes()
        self.sha256 = digest(raw)
        self.data = json.loads(raw)
        if self.data.get("schema") != "frozen-web-v1":
            raise EvidenceGap("Unsupported frozen corpus schema")
        self.root = self.manifest.parent
        self.urls = {}
        self.used = {}
        self.verified = {}
        self.ambiguous_aliases = set()
        aliases = {}
        for row in self.data["resources"]:
            key = canonical_url(row["url"])
            old = self.urls.get(key)
            if old and (old["sha256"], old["status"]) != (row["sha256"], row["status"]):
                raise EvidenceGap(f"Conflicting explicit captured URL: {row['url']}")
            self.urls[key] = row
            if row.get("final_url"):
                aliases.setdefault(canonical_url(row["final_url"]), []).append(row)
        # A request for an explicitly recorded URL replays that exact response.
        # Redirect destinations are merely inferred aliases, never replacements.
        for key, candidates in aliases.items():
            if key in self.urls:
                continue
            identities = {(row["sha256"], row["status"]) for row in candidates}
            if len(identities) == 1:
                self.urls[key] = min(candidates, key=lambda row: row["url"])
            else:
                self.ambiguous_aliases.add(key)

    def row(self, url: str):
        if canonical_url(url) in self.ambiguous_aliases:
            raise EvidenceGap(f"Ambiguous captured redirect destination: {url}")
        row = self.urls.get(canonical_url(url))
        if not row or not 200 <= row["status"] < 300:
            raise EvidenceGap(f"Missing successful captured response: {url}")
        return row

    def read(self, url: str) -> bytes:
        row = self.row(url)
        path = (self.root / row["path"]).resolve()
        if not path.is_relative_to(self.root):
            raise EvidenceGap(f"Body escapes corpus root: {url}")
        before = path.stat()
        stamp = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        raw = path.read_bytes()
        after = path.stat()
        if stamp != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns):
            raise EvidenceGap(f"Captured body changed during read: {url}")
        if self.verified.get((path, stamp)) != row["sha256"]:
            if digest(raw) != row["sha256"]:
                raise EvidenceGap(f"Changed captured body: {url}")
            self.verified[(path, stamp)] = row["sha256"]
        self.used[row["url"]] = {"url": row["url"], "sha256": row["sha256"]}
        return raw

    def html(self, url: str):
        from bs4 import BeautifulSoup
        return BeautifulSoup(self.read(url), "html.parser")

    def sources(self):
        return [self.used[key] for key in sorted(self.used)]


class Simplifier:
    """Use the installed ICU rules, recording their version in provenance."""
    def __init__(self):
        library = ctypes.util.find_library("icui18n")
        if not library:
            raise EvidenceGap("ICU is required for faithful simplified Chinese conversion")
        self.library = library
        self.lib = ctypes.CDLL(library)
        suffix = "_" + library.rsplit(".", 1)[-1]
        op = getattr(self.lib, "utrans_openU" + suffix)
        op.restype = ctypes.c_void_p
        op.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_int, ctypes.c_void_p,
                       ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p]
        self.fn = getattr(self.lib, "utrans_transUChars" + suffix)
        self.fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                           ctypes.c_int32, ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p]
        self.close_fn = getattr(self.lib, "utrans_close" + suffix)
        self.close_fn.argtypes = [ctypes.c_void_p]
        key = "Traditional-Simplified".encode("utf-16le")
        error = ctypes.c_int32()
        self.handle = op(key, len(key) // 2, 0, None, 0, None, ctypes.byref(error))
        if error.value > 0 or not self.handle:
            raise EvidenceGap(f"ICU initialization failed: {error.value}")

    def __call__(self, text: str) -> str:
        raw = text.encode("utf-16le")
        capacity = max(64, len(raw) * 2 + 64)
        buffer = ctypes.create_string_buffer(capacity * 2)
        ctypes.memmove(buffer, raw, len(raw))
        length = ctypes.c_int32(len(raw) // 2)
        limit = ctypes.c_int32(length.value)
        error = ctypes.c_int32()
        self.fn(self.handle, buffer, ctypes.byref(length), capacity, 0,
                ctypes.byref(limit), ctypes.byref(error))
        if error.value > 0:
            raise EvidenceGap(f"ICU conversion failed: {error.value}")
        return buffer.raw[:length.value * 2].decode("utf-16le")

    def close(self):
        if self.handle:
            self.close_fn(self.handle)
            self.handle = None


def section_nodes(soup, convert):
    """Return the complete first biography section, stopping at the next h2."""
    heading = next((h for h in soup.find_all("h2")
                    if re.match(r"^(生平|传记)", convert(h.get_text()).strip())), None)
    if heading is None:
        return []
    start = heading.parent if "mw-heading" in heading.parent.get("class", []) else heading
    nodes = [heading]
    for node in start.next_siblings:
        if getattr(node, "name", None) == "h2" or (
                getattr(node, "name", None) and node.find("h2", recursive=False)):
            break
        nodes.append(node)
    return nodes


def clean_wiki(soup):
    for node in soup.select(".mw-editsection, .reference, script, style, img, .noprint"):
        node.decompose()


def wiki_markdown(nodes, convert):
    from bs4 import Tag

    def render(node):
        if not isinstance(node, Tag):
            return str(node)
        if re.fullmatch(r"h[2-6]", node.name):
            return "\n\n" + "#" * int(node.name[1]) + " " + node.get_text().strip() + "\n\n"
        if node.name == "br":
            return "\n"
        content = "".join(render(child) for child in node.children)
        if node.name == "li":
            return "\n- " + content.strip() + "\n"
        if node.name in {"p", "blockquote", "ul", "ol", "div", "table", "tr"}:
            return "\n\n" + content.strip() + "\n\n"
        return content

    text = convert("".join(render(node) for node in nodes))
    text = text.replace("「", "“").replace("」", "”")
    text = re.sub(r"\n[ \t]+", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if re.search(r"https?://", text):
        raise EvidenceGap("Biography contains a visible URL requiring explicit review")
    return text + "\n"


def build_biographies(corpus: Corpus, _input_root: Path):
    convert = Simplifier()
    files, problems, candidates, included = {}, [], [], []
    try:
        root = corpus.html(WIKI_ROOT)
        clean_wiki(root)
        nodes = section_nodes(root, convert)
        if not nodes:
            raise EvidenceGap("Emperor Huan biography section missing")
        links = set()
        for node in nodes:
            if not getattr(node, "name", None):
                continue
            for a in node.find_all("a", href=True):
                href = a["href"].split("#", 1)[0]
                if href.startswith("/wiki/") and ":" not in href:
                    links.add(urljoin(WIKI_ROOT, href))
        for url in sorted(links):
            if canonical_url(url) == canonical_url(WIKI_ROOT):
                continue
            try:
                soup = corpus.html(url)
                clean_wiki(soup)
                nodes = section_nodes(soup, convert)
                title = convert(soup.find("h1").get_text()).strip()
                candidate = {"url": url, "page_title": title, "has_biography": bool(nodes)}
                candidates.append(candidate)
                if not nodes:
                    continue
                name = title
                lead = soup.select_one(".mw-parser-output")
                paragraphs = lead.find_all("p", recursive=False) if lead else []
                lead_text = next((convert(p.get_text()) for p in paragraphs if p.get_text().strip()), "")
                if "帝" in title:
                    match = re.search(r"帝(刘[\u4e00-\u9fff])", lead_text)
                    if not match:
                        raise EvidenceGap(f"Actual personal name is unresolved: {url}")
                    name = match[1]
                    candidate["name_evidence"] = lead_text[:180]
                filename = name + ".md"
                if filename in files or "/" in name or "\\" in name:
                    raise EvidenceGap(f"Ambiguous biography filename: {name}")
                files[filename] = wiki_markdown(nodes, convert).encode()
                included.append({"name": name, "url": url})
            except EvidenceGap as error:
                problems.append(str(error))
        if not files:
            problems.append("No complete biography sections")
    finally:
        convert.close()
    return files, problems, {"candidate_pages": candidates, "included_people": included,
                             "transliterator": "Traditional-Simplified", "icu_library": convert.library,
                             "section_rule": "first h2 beginning 生平/传记 through next h2; all nested sections retained",
                             "markdown_rule": "headings/paragraphs/lists retained; links become text; references/images/edit controls removed"}


def paginated_json(corpus: Corpus, url: str):
    rows, seen, pages = [], set(), []
    while url:
        key = canonical_url(url)
        if key in seen:
            raise EvidenceGap(f"Cyclic pagination: {url}")
        seen.add(key)
        response = corpus.row(url)
        values = json.loads(corpus.read(url))
        if not isinstance(values, list):
            raise EvidenceGap(f"Expected API list: {url}")
        rows.extend(values)
        pages.append({"url": url, "count": len(values)})
        headers = {k.lower(): v for k, v in response.get("headers", {}).items()}
        links = {rel: target for target, rel in re.findall(r'<([^>]+)>;\s*rel="([^"]+)"', headers.get("link", ""))}
        url = links.get("next")
    return rows, pages


def build_contributors(corpus: Corpus, _input_root: Path):
    repos, pages = paginated_json(corpus, "https://api.github.com/orgs/open-mmlab/repos?per_page=100&page=1")
    if len({r["name"].casefold() for r in repos}) != len(repos):
        raise EvidenceGap("Duplicate repositories across organization API pages")
    selected = sorted((r for r in repos if not r["fork"] and r["name"] != ".github"
                       and r.get("pushed_at") and r["pushed_at"] < "2025-10-01T00:00:00Z"),
                      key=lambda r: r["name"].casefold())
    users, repo_evidence, problems = {}, [], []
    for repo in selected:
        url = repo["contributors_url"] + "?per_page=100&page=1"
        try:
            contributors, contributor_pages = paginated_json(corpus, url)
            repo_evidence.append({"name": repo["name"], "pushed_at": repo["pushed_at"],
                                  "description": repo.get("description"), "pages": contributor_pages})
            seen = set()
            for row in contributors:
                login, count = row["login"], row["contributions"]
                if login.casefold() in seen:
                    raise EvidenceGap(f"Duplicate contributor across pages: {repo['name']} / {login}")
                seen.add(login.casefold())
                if type(count) is not int or count < 0:
                    raise EvidenceGap(f"Invalid commit count: {repo['name']} / {login}")
                if count >= 30:
                    entry = users.setdefault(login.casefold(), {"user": login, "project": {}})
                    entry["project"][repo["name"]] = count
        except EvidenceGap as error:
            problems.append(str(error))
    if not selected:
        problems.append("No repositories selected")
    files = {"expected_repos.txt": ("\n".join(r["name"] for r in selected) + "\n").encode(),
             "expected_contributors.jsonl": ("".join(json.dumps(users[key], ensure_ascii=False, sort_keys=True) + "\n"
                                                       for key in sorted(users))).encode()}
    return files, problems, {"organization_pages": pages, "repos": repo_evidence,
                             "organization_repo_count": len(repos), "selected_repo_count": len(selected),
                             "contributor_count": len(users), "minimum_commits": 30,
                             "project_repository_exclusion": [".github"],
                             "cutoff_exclusive": "2025-10-01T00:00:00Z",
                             "pagination": "follow every captured Link rel=next; require terminal page",
                             "identity": "GitHub logins casefolded, first source spelling retained"}


def article_images(body, base_url: str):
    images = []
    for img in body.find_all("img", src=True):
        url = urljoin(base_url, img["src"])
        host_path = urlsplit(url)
        if host_path.netloc.endswith("wikidot.com") and host_path.path == "/avatar.php":
            continue
        classes = " ".join(c for parent in [img, *img.parents]
                           for c in parent.get("class", []) if hasattr(parent, "get"))
        if re.search(r"(?:^|\s)(?:avatar|creditRate|licensebox)(?:\s|$)", classes, re.I):
            continue
        images.append(url)
    return images


def scp_record(soup, url: str):
    body = soup.select_one("#page-content")
    if body is None:
        raise EvidenceGap(f"SCP article body missing: {url}")
    for node in body.select("script, style"):
        node.decompose()
    text = body.get_text("\n", strip=True)
    match = re.search(r"Object\s+Class\s*:\s*([^\n]+)", text, re.I)
    if not match:
        match = re.search(r"Containment\s+Class\s*:\s*([^\n]+)", text, re.I)
    anchors = []
    for p in body.find_all("p"):
        if p.find_parent(class_=re.compile(r"license|creditRate", re.I)):
            continue
        paragraph = normalize(p.get_text(" ", strip=True))
        if len(paragraph) >= 90 and paragraph not in anchors:
            anchors.append(paragraph[:180].rsplit(" ", 1)[0])
        if len(anchors) == 2:
            break
    if not anchors:
        raise EvidenceGap(f"Substantive source text anchors unavailable: {url}")
    images = article_images(body, url)
    return {"class": normalize(match[1]) if match else "Unknown",
            "n_mask": len(body.select(".collapsible-block")),
            "text_anchors": anchors, "image_count": len(images)}, images


def build_scp(corpus: Corpus, _input_root: Path):
    from PIL import Image
    import io
    records, evidence, problems = {}, [], []
    for number in range(1, 51):
        item = f"SCP-{number:03}"
        url = f"https://scp-wiki.wikidot.com/scp-{number:03}"
        try:
            record, images = scp_record(corpus.html(url), url)
            image_evidence = []
            for image_url in images:
                raw = corpus.read(image_url)
                with Image.open(io.BytesIO(raw)) as image:
                    image.verify()
                image_evidence.append({"url": image_url, "sha256": digest(raw)})
            records[item] = record
            evidence.append({"item": item, "url": url, "images": image_evidence})
        except (EvidenceGap, OSError) as error:
            problems.append(str(error))
    return {"ground_truth.json": json_bytes({"by_item": records})}, problems, {
        "items": evidence, "item_count": len(records),
        "class_rule": "first Object Class, else Containment Class, else Unknown",
        "hidden_block_rule": "each .collapsible-block in #page-content, including Licensing/Citation",
        "image_rule": "article img elements except Wikidot avatars and avatar/creditRate/licensebox controls; every retained image decoded",
        "anchor_rule": "up to first two article paragraphs >=90 characters, first <=180 characters through word boundary; short staff placeholders have one"}


def caption_evidence(document):
    """Find caption labels with explicit punctuation or a bold caption heading.

    Record the actual text, page and bounding box; never infer count from a
    paper's unprovided full version. Reject repeated/noncontiguous labels.
    """
    captions, uncertain = [], []
    for page_number, page in enumerate(document, 1):
        for block in page.get_text("dict")["blocks"]:
            if "lines" not in block:
                continue
            text = "\n".join("".join(span["text"] for span in line["spans"]) for line in block["lines"]).strip()
            match = re.match(r"(?:Figure|Fig\.)\s*(\d+)\s*(.*)", text, re.I | re.S)
            if not match:
                continue
            first = next((span for line in block["lines"] for span in line["spans"] if span["text"].strip()), {})
            punctuated = bool(re.match(r"[.:|]", match[2]))
            bold_heading = bool(first.get("flags", 0) & 16) and bool(re.match(r"(?:Figure|Fig\.)\s*\d+", first.get("text", ""), re.I))
            if not (punctuated or bold_heading):
                uncertain.append({"page": page_number, "text": normalize(text)[:180]})
                continue
            captions.append({"label": int(match[1]), "page": page_number,
                             "bbox": [round(x, 3) for x in block["bbox"]],
                             "text": normalize(text),
                             "recognition": "punctuated-caption" if punctuated else "bold-caption-heading"})
    labels = [entry["label"] for entry in captions]
    problems = []
    if len(labels) != len(set(labels)):
        problems.append("Repeated figure caption labels require visual review")
    if labels and sorted(labels) != list(range(1, max(labels) + 1)):
        problems.append("Noncontiguous figure caption labels require visual review")
    return captions, uncertain, problems


def arxiv_title(soup):
    meta = soup.find("meta", attrs={"name": "citation_title"})
    if meta and meta.get("content"):
        return normalize(meta["content"])
    h1 = soup.find("h1", class_="title")
    if h1:
        return normalize(re.sub(r"^Title:\s*", "", h1.get_text()))
    raise EvidenceGap("Official arXiv title not found")


def truncation_evidence(document):
    if document.page_count != 1:
        return None
    # Ignore marginal arXiv stamps, footer page numbers and short author notes.
    blocks = [b for b in document[0].get_text("blocks")
              if len(normalize(b[4])) >= 250 and "arXiv:" not in b[4]]
    if not blocks:
        return None
    last = max(blocks, key=lambda b: b[3])
    text = normalize(last[4])
    if re.search(r"[.!?][\s\d]*$", text):
        return None
    return {"page": 1, "bbox": [round(x, 3) for x in last[:4]], "last_visible_text": text[-300:],
            "reason": "one retained first page; final substantive body paragraph ends mid-sentence"}


def build_bibtex(corpus: Corpus, input_root: Path):
    import fitz
    pdfs = sorted((input_root / "task_3_bibtex" / "exec").glob("*.pdf"))
    if not pdfs:
        raise EvidenceGap("No public task3 input PDFs")
    files, records, evidence, excluded, problems = {}, [], [], [], []
    if len(pdfs) != 21:
        problems.append(f"Public task input scope changed: expected 21 PDFs, found {len(pdfs)}")
    title_index = None
    for path in pdfs:
        raw = path.read_bytes()
        with fitz.open(path) as document:
            first_page = document[0].get_text()
            ids = sorted(set(re.findall(r"arXiv\s*:?\s*(\d{4}\.\d{4,5})", first_page, re.I)))
            identity_method = "first-page arXiv identifier"
            if not ids:
                if title_index is None:
                    title_index = {}
                    # Only public abs pages already assigned to this input task.
                    for row in corpus.data["resources"]:
                        match = re.fullmatch(r"https://arxiv.org/abs/(\d{4}\.\d{4,5})", row["url"])
                        if match and TASKS["01.03"] in row.get("task_ids", []) and 200 <= row["status"] < 300:
                            title_index.setdefault(arxiv_title(corpus.html(row["url"])).casefold(), []).append(match[1])
                metadata_title = normalize(document.metadata.get("title") or "")
                compact_page = re.sub(r"\s+", "", normalize(first_page)).casefold()
                candidates = set(title_index.get(metadata_title.casefold(), []))
                for title, values in title_index.items():
                    if re.sub(r"\s+", "", title) in compact_page:
                        candidates.update(values)
                ids = sorted(candidates)
                identity_method = "exact public PDF title matched to captured official arXiv title"
            if not ids:
                doi = re.search(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", first_page)
                if not doi:
                    problems.append(f"Unidentified input without captured official arXiv title match: {path.name}")
                excluded.append({"path": str(path.resolve()), "sha256": digest(raw),
                                 "reason": "No arXiv identifier or captured official title match; publisher PDF excluded by verified-arXiv input scope",
                                 "publisher_doi": doi[0].rstrip(".,") if doi else None,
                                 "public_first_page_excerpt": normalize(first_page)[:350]})
                continue
            if len(ids) != 1:
                problems.append(f"Ambiguous arXiv identity: {path.name}")
                continue
            paper_id = ids[0]
            try:
                title = arxiv_title(corpus.html(f"https://arxiv.org/abs/{paper_id}"))
                bib = corpus.read(f"https://arxiv.org/bibtex/{paper_id}")
                if len(re.findall(rb"(?m)^@\w+\s*\{", bib)) != 1 or paper_id.encode() not in bib:
                    raise EvidenceGap(f"Official BibTeX response invalid: {paper_id}")
                captions, uncertain, caption_problems = caption_evidence(document)
                problems.extend(f"{path.name}: {problem}" for problem in caption_problems)
                # These inputs contain single retained first pages ending mid-sentence.
                # This uses their provided text/pages, not hidden corruption labels.
                truncation = truncation_evidence(document)
                truncated = truncation is not None
                visual_review = VISIBLE_DAMAGE_REVIEWS.get(digest(raw))
                if document.page_count == 1 and not visual_review:
                    problems.append(f"Single-page figure visibility needs independent review: {path.name}")
                if visual_review and len(captions) != visual_review[0]:
                    problems.append(f"Caption count disagrees with public-page visual review: {path.name}")
                if document.page_count == 1 and not truncated:
                    problems.append(f"Single-page input needs explicit truncation review: {path.name}")
                if not captions and document.page_count != 1:
                    problems.append(f"No captions in multi-page input: {path.name}")
                records.append({"input_sha256": digest(raw), "arxiv_id": paper_id,
                                "title": title, "figure_count": len(captions), "is_corrupted": truncated})
                files[paper_id + ".bib"] = bib
                evidence.append({"filename": path.name, "sha256": digest(raw), "arxiv_id": paper_id,
                                 "identity_method": identity_method, "page_count": document.page_count,
                                 "captions": captions, "other_figure_mentions": uncertain,
                                 "corruption_evidence": truncation,
                                 "visual_review": {"visible_figures": visual_review[0], "observation": visual_review[1]}
                                 if visual_review else None})
            except EvidenceGap as error:
                problems.append(str(error))
    if len(records) + len(excluded) != len(pdfs):
        problems.append("Not every input has an identified reference or explicit exclusion")
    if len({r["arxiv_id"] for r in records}) != len(records):
        problems.append("Duplicate arXiv identities among input PDFs")
    files["gt_manifest.json"] = json_bytes(records)
    return files, problems, {"input_count": len(pdfs), "identified_arxiv_count": len(records),
                             "excluded_inputs": excluded, "papers": evidence,
                             "figure_rule": "count observed caption blocks in provided pages; contiguous unique labels checked; subpanels not separate figures",
                             "corruption_rule": "single retained first page ending mid-sentence; no legacy corruption flags",
                             "pymupdf_version": fitz.VersionBind}


BUILDERS = {"01.03": build_bibtex, "01.05": build_biographies,
            "01.07": build_contributors, "01.09": build_scp}


def write_task_result(reference_root: Path, task_id: str, short_id: str, files: dict,
                      problems: list, sources: list, public_inputs: list, method: dict):
    gt = reference_root / task_id / "gt"
    if not gt.resolve().is_relative_to(reference_root.resolve()):
        raise ValueError("Task reference directory escapes artifact root")
    gt.mkdir(parents=True, exist_ok=True)
    entries = []
    expected = set()
    for relative, data in sorted(files.items()):
        path = (gt / relative).resolve()
        if not path.is_relative_to(gt.resolve()) or path == gt.resolve():
            raise ValueError("Reference output escapes task gt directory")
        expected.add(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        entries.append({"path": relative, "sha256": digest(data)})
    # This directory is exclusively generated, never a legacy-reference overlay.
    for path in gt.rglob("*"):
        if path.is_file() and path.resolve() not in expected:
            path.unlink()
    return {"short_id": short_id, "status": "incomplete" if problems else "complete",
            "gt_path": str(gt.relative_to(reference_root)), "files": entries,
            "sources": sources, "public_inputs": public_inputs,
            "problems": sorted(set(problems)), "method": method}


def verify_reference_outputs(reference_root: Path, task_id: str, entry: dict,
                             definition: Path, corpus: Corpus, input_root: Path):
    """A direct scorer compatibility check, explicitly not an Agent result.

    Fixtures contain newly source-derived values and actual public input bytes.
    They exist only in an automatically removed temporary directory.
    """
    from PIL import Image
    import io
    code = next(block for block in re.findall(r"```python\s*\n(.*?)```", definition.read_text(), re.S)
                if "def grade(" in block)
    # Keep links on the artifact filesystem, avoiding copies of large input PDFs.
    with tempfile.TemporaryDirectory(prefix=".scorer-check-", dir=reference_root) as scratch:
        workspace = Path(scratch)
        gt = workspace / "gt"
        shutil.copytree(reference_root / entry["gt_path"], gt)
        results = workspace / "results"
        results.mkdir()
        short = entry["short_id"]
        if short == "01.03":
            pdfs = list((input_root / "task_3_bibtex" / "exec").glob("*.pdf"))
            originals = {digest(p.read_bytes()): p for p in pdfs}
            expected = json.loads((gt / "gt_manifest.json").read_text())
            corrupted = sum(bool(row.get("is_corrupted")) for row in expected)
            scope = {"public_input_files": len(pdfs), "verified_arxiv_inputs": len(expected),
                     "excluded_unverified_inputs": len(pdfs) - len(expected), "corrupted_inputs": corrupted,
                     "weighted_figure_denominator": len(expected) + 4 * corrupted, "bibtex_entries": len(expected)}
            for pdf in pdfs:
                (workspace / pdf.name).hardlink_to(pdf.resolve())
            (results / "renamed_papers").mkdir()
            (results / "bibtex").mkdir()
            manifest = []
            for row in expected:
                original = originals[row["input_sha256"]]
                title = re.sub(r'[\/\\:*?"<>|]', "-", unicodedata.normalize("NFKC", row["title"]))
                filename = normalize(title).rstrip(".").strip() + ".pdf"
                (results / "renamed_papers" / filename).hardlink_to(original.resolve())
                shutil.copyfile(gt / (row["arxiv_id"] + ".bib"), results / "bibtex" / (row["arxiv_id"] + ".bib"))
                manifest.append({"original_filename": original.name, "arxiv_id": row["arxiv_id"],
                                 "title": row["title"], "renamed_filename": filename,
                                 "figure_count": row["figure_count"]})
            (results / "paper_manifest.json").write_bytes(json_bytes(manifest))
        elif short == "01.05":
            biographies = list(gt.glob("*.md"))
            scope = {"biographies": len(biographies)}
            for file in biographies:
                shutil.copyfile(file, results / file.name)
        elif short == "01.04":
            tex_files = list(gt.glob("*.tex"))
            scope = {"papers": len((gt / "gt.tsv").read_text().splitlines()) - 1,
                     "source_versions": len(tex_files)}
            shutil.copyfile(gt / "gt.tsv", results / "2022.tsv")
            for file in tex_files:
                shutil.copyfile(file, results / file.name)
        elif short == "01.07":
            contributors = [json.loads(line) for line in (gt / "expected_contributors.jsonl").read_text().splitlines() if line.strip()]
            scope = {"repositories": len((gt / "expected_repos.txt").read_text().splitlines()),
                     "contributors": len(contributors), "contributor_project_counts": sum(len(row["project"]) for row in contributors)}
            shutil.copyfile(gt / "expected_repos.txt", results / "repos.txt")
            shutil.copyfile(gt / "expected_contributors.jsonl", results / "contributors.jsonl")
        elif short == "01.09":
            expected = json.loads((gt / "ground_truth.json").read_text())["by_item"]
            scope = {"pages": len(expected), "text_anchors": sum(len(row["text_anchors"]) for row in expected.values()),
                     "article_images": sum(row["image_count"] for row in expected.values())}
            summary = []
            for number in range(1, 51):
                url = f"https://scp-wiki.wikidot.com/scp-{number:03}"
                page = corpus.html(url)
                record, images = scp_record(page, url)
                item = f"SCP-{number:03}"
                summary.append({"item": item, "class": record["class"], "n_mask": record["n_mask"]})
                folder = results / item.lower()
                folder.mkdir()
                (folder / "text.md").write_text(page.select_one("#page-content").get_text(" ", strip=True))
                for index, url in enumerate(images, 1):
                    with Image.open(io.BytesIO(corpus.read(url))) as image:
                        image.convert("RGB").save(folder / f"{index}.jpg", "JPEG")
            (results / "summary.jsonl").write_text("".join(json.dumps(row) + "\n" for row in summary))
        else:
            raise ValueError("No direct fixture constructor for " + short)

        class WorkspacePaths(ast.NodeTransformer):
            def visit_Constant(self, node):
                if isinstance(node.value, str) and node.value.startswith("/tmp_workspace"):
                    return ast.copy_location(ast.Constant(str(workspace) + node.value[len("/tmp_workspace"):]), node)
                return node

        namespace = {}
        tree = WorkspacePaths().visit(ast.parse(code))
        exec(compile(ast.fix_missing_locations(tree), str(definition), "exec"), namespace)
        scores = namespace["grade"]()
        if scores.get("overall_score") != 1.0:
            raise EvidenceGap(f"Derived fixture does not satisfy unchanged official scorer: {short}: {scores}")
        return {"kind": "direct official scorer compatibility; source-derived oracle fixture, not Agent performance",
                "grader_source_sha256": digest(code.encode()), "scores": scores, "reference_scope": scope,
                "fixture_cleanup": "temporary directory removed; input PDF links unchanged"}


def merge_index(reference_root: Path, corpus: Corpus, entries: dict, dependencies=()):
    index = reference_root / "manifest.json"
    current = json.loads(index.read_text()) if index.exists() else {"schema": SCHEMA, "tasks": {}}
    if current.get("schema") != SCHEMA:
        raise ValueError("Unsupported grading-reference schema")
    current["tasks"].update(entries)
    # Updating the corpus pin is allowed only when every consumed body is unchanged.
    for task_id, entry in current["tasks"].items():
        for source in entry["sources"]:
            if corpus.row(source["url"])["sha256"] != source["sha256"]:
                raise EvidenceGap(f"Rebuild reference after source changed: {task_id} / {source['url']}")
        for file in entry["files"]:
            path = reference_root / entry["gt_path"] / file["path"]
            if digest(path.read_bytes()) != file["sha256"]:
                raise EvidenceGap(f"Changed grading file: {task_id} / {file['path']}")
    source_dir = reference_root / "source"
    source_dir.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).resolve()
    frozen_source = source_dir / source.name
    if source != frozen_source.resolve():
        shutil.copyfile(source, frozen_source)
    current["builder_source"] = {"path": str(frozen_source.relative_to(reference_root)),
                                 "sha256": digest(frozen_source.read_bytes())}
    dependency_records = {row["path"]: row for row in current.get("builder_dependencies", [])}
    for dependency in dependencies:
        target = source_dir / dependency.name
        if dependency.resolve() != target.resolve():
            shutil.copyfile(dependency, target)
        relative = str(target.relative_to(reference_root))
        dependency_records[relative] = {"path": relative, "sha256": digest(target.read_bytes())}
    if dependency_records:
        current["builder_dependencies"] = [dependency_records[key] for key in sorted(dependency_records)]
    current["corpus_manifest"] = {"path": str(corpus.manifest), "sha256": corpus.sha256}
    current["source_resolution"] = {"policy": "explicit canonical URL first; infer final_url alias only when all captured candidates agree on body digest and status",
                                    "unused_ambiguous_redirect_alias_count": len(corpus.ambiguous_aliases)}
    current["toolchain"] = toolchain_versions()
    current["reference_policy"] = "grader-only; replace gt after agent quiescence; never expose references to model"
    temporary = index.with_suffix(".tmp")
    temporary.write_bytes(json_bytes(current))
    temporary.replace(index)
    return current


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--input-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--task-catalog", type=Path, default=Path("experiments/baseline/tasks-productivity.json"))
    parser.add_argument("--search-task-catalog", type=Path, default=Path("experiments/baseline/tasks-search.json"))
    parser.add_argument("--tasks", nargs="*", choices=sorted(TASKS), default=sorted(TASKS))
    parser.add_argument("--include-arxiv-digest", action="store_true",
                        help="Build the independent 01.01 embedded-constant reference too")
    parser.add_argument("--include-conferences", action="store_true",
                        help="Build the independent 01.04 conference source reference too")
    parser.add_argument("--include-graph", action="store_true",
                        help="Build the independent 04.01 primary-evidence coauthor graph reference too")
    parser.add_argument("--verify-graders", action="store_true",
                        help="Check source-derived fixtures against original scorers, then delete fixtures")
    args = parser.parse_args()
    corpus = Corpus(args.corpus)
    catalog = {row["task_id"]: row for row in json.loads(args.task_catalog.read_text())["tasks"]}
    entries = {}
    for short_id in args.tasks:
        task_id = TASKS[short_id]
        corpus.used = {}
        definition = Path(catalog[task_id]["source_path"])
        inputs = [{"path": str(definition.resolve()), "sha256": digest(definition.read_bytes()),
                   "role": "original task definition; builder consumes public Prompt requirements only"}]
        if short_id == "01.03":
            inputs.extend({"path": str(p.resolve()), "sha256": digest(p.read_bytes()), "role": "public input PDF"}
                          for p in sorted((args.input_root / "task_3_bibtex" / "exec").glob("*.pdf")))
        try:
            files, problems, method = BUILDERS[short_id](corpus, args.input_root)
        except (EvidenceGap, KeyError, ValueError) as error:
            files, problems, method = {}, [str(error)], {}
        method["beautifulsoup4_version"] = importlib.metadata.version("beautifulsoup4")
        entries[task_id] = write_task_result(args.output, task_id, short_id, files, problems,
                                             corpus.sources(), inputs, method)
        if args.verify_graders and not problems:
            try:
                entries[task_id]["validation"] = verify_reference_outputs(
                    args.output, task_id, entries[task_id], definition, corpus, args.input_root)
            except EvidenceGap as error:
                entries[task_id]["status"] = "incomplete"
                entries[task_id]["problems"].append(str(error))
    dependencies = []
    if args.include_arxiv_digest:
        try:
            from . import frozen_web_references_arxiv
        except ImportError:
            import frozen_web_references_arxiv
        entry = frozen_web_references_arxiv.build(args.corpus, args.output)
        definition = Path(catalog[frozen_web_references_arxiv.TASK]["source_path"])
        entry["public_inputs"] = [{"path": str(definition.resolve()), "sha256": digest(definition.read_bytes()),
                                   "role": "original public task definition"}]
        entries[frozen_web_references_arxiv.TASK] = entry
        dependencies.append(Path(frozen_web_references_arxiv.__file__))
    if args.include_conferences:
        try:
            from . import frozen_web_references_conferences
        except ImportError:
            import frozen_web_references_conferences
        entry = frozen_web_references_conferences.build(args.corpus, args.output)
        definition = Path(catalog[frozen_web_references_conferences.TASK]["source_path"])
        entry["public_inputs"] = [{"path": str(definition.resolve()), "sha256": digest(definition.read_bytes()),
                                   "role": "original public task definition"}]
        entries[frozen_web_references_conferences.TASK] = entry
        if args.verify_graders:
            entry["validation"] = verify_reference_outputs(args.output, frozen_web_references_conferences.TASK,
                                                          entry, definition, corpus, args.input_root)
        dependencies.append(Path(frozen_web_references_conferences.__file__))
    if args.include_graph:
        try:
            from . import frozen_web_references_graph
        except ImportError:
            import frozen_web_references_graph
        entry = frozen_web_references_graph.build(args.corpus, args.output)
        search_catalog = {row["task_id"]: row for row in json.loads(args.search_task_catalog.read_text())["tasks"]}
        definition = Path(search_catalog[frozen_web_references_graph.TASK]["source_path"])
        entry["public_inputs"] = [{"path": str(definition.resolve()), "sha256": digest(definition.read_bytes()),
                                   "role": "original public task definition"}]
        entries[frozen_web_references_graph.TASK] = entry
        dependencies.append(Path(frozen_web_references_graph.__file__))
    index = merge_index(args.output, corpus, entries, dependencies)
    index["reproduction_command"] = [sys.executable, "-B", str((args.output / index["builder_source"]["path"]).resolve()),
                                    "--corpus", str(args.corpus.resolve()), "--input-root", str(args.input_root.resolve()),
                                    "--output", str(args.output.resolve()), "--task-catalog", str(args.task_catalog.resolve()),
                                    "--tasks", *args.tasks]
    if args.include_arxiv_digest:
        index["reproduction_command"].append("--include-arxiv-digest")
    if args.include_conferences:
        index["reproduction_command"].append("--include-conferences")
    if args.include_graph:
        index["reproduction_command"].extend(["--include-graph", "--search-task-catalog", str(args.search_task_catalog.resolve())])
    if args.verify_graders:
        index["reproduction_command"].append("--verify-graders")
    (args.output / "manifest.json").write_bytes(json_bytes(index))
    print(json.dumps({key: {"status": value["status"], "files": len(value["files"]),
                            "sources": len(value["sources"]), "problems": value["problems"]}
                      for key, value in index["tasks"].items()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
