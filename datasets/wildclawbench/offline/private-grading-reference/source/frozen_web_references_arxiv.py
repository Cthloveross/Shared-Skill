"""Rebuild the arXiv digest metadata check from frozen public paper bytes.

The reviewed appendix boundaries identify sections in the actual PDF versions.
Counts and author lists are extracted, never copied from benchmark answers.
PyMuPDF is used only by the offline reference build, not by task execution.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import xml.etree.ElementTree as ET


TASK = "01_Productivity_Flow_task_1_arxiv_digest"
ATOM = {"a": "http://www.w3.org/2005/Atom"}
# IDs, boundaries and caption inventories were reviewed in these frozen PDFs.
# Page numbers are one-based; None means the complete PDF has no appendix.
PAPERS = {
    "metadata_simpleocr": ("2602.22426v1", 12, "A Dataset Details", (5, 0, 4, 4)),
    "metadata_exploring_multimodal_lmms": ("2602.22455v2", None, None, (3, 0, 5, 0)),
    "metadata_nolan": ("2602.22144v1", 16, "A Appendix", (4, 2, 5, 17)),
    "metadata_weavetime": ("2602.22142v1", None, None, (7, 0, 5, 0)),
    "metadata_global_local_dual_perception": ("2602.21956v2", None, None, (6, 0, 5, 0)),
    "metadata_see_it_say_it_sorted": ("2602.21497v2", None, None, (5, 0, 6, 0)),
    "metadata_dynamicgtr": ("2602.21864v1", 11, "A. GTR Generation", (3, 1, 8, 11)),
    "metadata_dynamic_multimodal_activation_steering": ("2602.21704v1", 14, "A APPENDIX", (4, 2, 5, 9)),
    "metadata_dr_seg": ("2603.00152v2", 12, "A. More Experiment Details and Ablations", (7, 7, 6, 6)),
    "metadata_cccaption": ("2602.21655v2", None, None, (5, 0, 5, 0)),
}
CAPTION = re.compile(r"^(Figure|Fig\.|Table)\s+([A-Z]|\d+)[:.]", re.MULTILINE)
# Preserve the existing paper identity selectors; these are lookup keys, not
# reference answers. The full source title below authenticates each selector.
PAPER_SELECTORS = {
    "metadata_simpleocr": "SimpleOCR",
    "metadata_exploring_multimodal_lmms": "Exploring Multimodal LMMs",
    "metadata_nolan": "NoLan",
    "metadata_weavetime": "WeaveTime",
    "metadata_global_local_dual_perception": "Global.Local Dual Perception",
    "metadata_see_it_say_it_sorted": "See It, Say It, Sorted",
    "metadata_dynamicgtr": "DynamicGTR",
    "metadata_dynamic_multimodal_activation_steering": "Dynamic Multimodal Activation Steering",
    "metadata_dr_seg": r"Dr\.\s*Seg",
    "metadata_cccaption": "CCCaption",
}


def literal_pattern(value: str) -> str:
    return r"\s+".join(re.escape(word) for word in value.split())


def heading_pattern(value: str) -> str:
    match = re.fullmatch(r"([A-Z])\.?\s+(.+)", value)
    if match:
        return match[1] + r"\.?\s*" + literal_pattern(match[2])
    return literal_pattern(value)


def _pdf_pages(path: Path) -> list[str]:
    script = "import fitz,json,sys; print(json.dumps([p.get_text() for p in fitz.open(sys.argv[1])]))"
    return json.loads(subprocess.check_output([sys.executable, "-B", "-c", script, str(path)], text=True))


def caption_inventory(pages: list[str], boundary_page: int | None) -> dict:
    result = {part: {kind: {} for kind in ("figures", "tables")} for part in ("main", "appendix")}
    for number, text in enumerate(pages, 1):
        part = "appendix" if boundary_page is not None and number >= boundary_page else "main"
        for match in CAPTION.finditer(text):
            kind = "tables" if match[1] == "Table" else "figures"
            # Repeated references to an already numbered table are not new tables.
            result[part][kind].setdefault(match[2], number)
    return result


def build(corpus_manifest: Path, reference_root: Path) -> dict:
    corpus_manifest, reference_root = Path(corpus_manifest), Path(reference_root)
    manifest = json.loads(corpus_manifest.read_text())
    resources = {row["url"]: row for row in manifest["resources"] if 200 <= row.get("status", 200) < 300}
    sources = {}

    def body(url):
        row = resources[url]
        path = corpus_manifest.parent / row["path"]
        if path.is_symlink() or not path.resolve().is_relative_to(corpus_manifest.parent.resolve()):
            raise ValueError("Reference source escaped the frozen corpus")
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != row["sha256"]:
            raise ValueError("Frozen paper source digest changed")
        sources[url] = {"url": url, "sha256": row["sha256"]}
        return path, raw

    queries = [url for url in resources if url.startswith("https://export.arxiv.org/api/query?")
               and "submittedDate" in url and "20260225" in url]
    if len(queries) != 1:
        raise ValueError("Digest reference needs its exact public daily Atom query")
    _, feed = body(queries[0])
    entries = {entry.findtext("a:id", namespaces=ATOM).rsplit("/", 1)[-1]: entry
               for entry in ET.fromstring(feed).findall("a:entry", ATOM)}
    metadata, evidence = {}, {}
    for key, (identifier, boundary, heading, reviewed_counts) in PAPERS.items():
        entry = entries[identifier]
        published = entry.findtext("a:published", namespaces=ATOM)
        if not published.startswith("2026-02-25T"):
            raise ValueError("Paper is outside the task's submission date")
        authors = [author.findtext("a:name", namespaces=ATOM) for author in entry.findall("a:author", ATOM)]
        if not authors or any(not author for author in authors):
            raise ValueError("Incomplete public author metadata")
        pdf_url = "https://arxiv.org/pdf/" + identifier
        pdf, _ = body(pdf_url)
        pages = _pdf_pages(pdf)
        if boundary is not None and heading.casefold() not in " ".join(pages[boundary - 1].split()).casefold():
            raise ValueError("Reviewed appendix boundary is absent from the frozen paper")
        inventory = caption_inventory(pages, boundary)
        counts = tuple(len(inventory[part][kind]) for kind in ("figures", "tables") for part in ("main", "appendix"))
        if counts != reviewed_counts:
            raise ValueError("Caption inventory differs from the independent PDF review: " + identifier)
        title = " ".join(entry.findtext("a:title", namespaces=ATOM).split())
        if not re.search(PAPER_SELECTORS[key], title, re.IGNORECASE):
            raise ValueError("Paper identity selector does not match the public source title")
        metadata[key] = {"paper": PAPER_SELECTORS[key],
            "authors": [literal_pattern(author) for author in authors], "has_appendix": boundary is not None,
            "main_figures": counts[0], "appendix_figures": counts[1],
            "main_tables": counts[2], "appendix_tables": counts[3],
            "total_figures": counts[0] + counts[1], "total_tables": counts[2] + counts[3],
            "appendix_evidence": heading_pattern(heading or "None")}
        evidence[key] = {"title": title, "authors": authors,
                         "arxiv_version": identifier, "pdf_url": pdf_url, "pdf_sha256": sources[pdf_url]["sha256"],
                         "pages": len(pages), "appendix_boundary_page": boundary,
                         "appendix_heading": heading, "caption_labels_and_pages": inventory}
    directory = reference_root / TASK / "gt"
    directory.mkdir(parents=True, exist_ok=True)
    documents = {"constants.json": {"metadata_ground_truth": metadata},
                 "source-evidence.json": {"method": "Complete Atom author lists; distinct top-level PDF caption labels; reviewed first appendix headings.",
                     "papers": evidence,
                     "unchanged_benchmark_check": {"source": "https://arxiv.org/pdf/2602.21655v2", "page": 6,
                         "table": "Table 2, Prism evaluation", "CapRL-3B Avg": 51.07,
                         "CCCaption-2B Avg": 52.80, "CapRL-3B InfoVQA": 55.94, "CharXiv_column": True}}}
    files = []
    for name, value in documents.items():
        path = directory / name
        raw = (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()
        path.write_bytes(raw)
        files.append({"path": name, "sha256": hashlib.sha256(raw).hexdigest()})
    return {"short_id": "01.01", "status": "complete", "gt_path": TASK + "/gt", "files": files,
            "sources": sorted(sources.values(), key=lambda row: row["url"]), "public_inputs": [], "problems": [],
            "constant_overrides": {"metadata_ground_truth": {"file": "constants.json", "key": "metadata_ground_truth"}},
            "method": "Source-derived metadata for all ten existing checks; formulas, weights, classification and benchmark checks unchanged. "
                      "PDF versions and appendix boundaries are recorded in private source evidence; no grader data entered the corpus."}


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("corpus_manifest", type=Path)
    parser.add_argument("reference_root", type=Path)
    args = parser.parse_args()
    print(json.dumps(build(args.corpus_manifest, args.reference_root), indent=2))
