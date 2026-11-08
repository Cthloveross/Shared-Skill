"""Rebuild the 2022 conference-paper reference from frozen public sources."""
from __future__ import annotations

import csv
import io
import json
from pathlib import Path
import re
import tarfile
from urllib.parse import urlencode

if __package__:
    from .frozen_web_references import Corpus, EvidenceGap, digest, json_bytes, normalize
else:  # Standalone frozen builder beside its dependencies.
    from frozen_web_references import Corpus, EvidenceGap, digest, json_bytes, normalize


TASK = "01_Productivity_Flow_task_4_2022_conference_papers"
PUBLICATIONS = "https://people.csail.mit.edu/kaiming/publications.html"
PAPERS = [
    ("CVPR", "2111.06377", 3,
     "https://openaccess.thecvf.com/content/CVPR2022/html/He_Masked_Autoencoders_Are_Scalable_Vision_Learners_CVPR_2022_paper.html"),
    ("ECCV", "2203.16527", 2,
     "https://www.ecva.net/papers/eccv_2022/papers_ECCV/html/2151_ECCV_2022_paper.php"),
    ("NeurIPS", "2205.09113", 2,
     "https://proceedings.neurips.cc/paper_files/paper/2022/hash/e97d1081481a4017df96b51be31001d3-Abstract-Conference.html"),
]
HOMEPAGES = {
    "Kaiming He": "https://people.csail.mit.edu/kaiming/",
    "Xinlei Chen": "https://xinleic.xyz/",
    "Saining Xie": "https://www.sainingxie.com/",
    "Yanghao Li": "https://lyttonhao.github.io/",
    "Piotr Dollár": "https://pdollar.github.io/",
    "Ross Girshick": "https://www.rossgirshick.info/",
    "Hanzi Mao": "https://hanzimao.me/",
    "Christoph Feichtenhofer": "https://feichtenhofer.github.io/",
    "Haoqi Fan": "https://haoqifan.github.io/",
}
CVPR_PDF = "https://openaccess.thecvf.com/content/CVPR2022/papers/He_Masked_Autoencoders_Are_Scalable_Vision_Learners_CVPR_2022_paper.pdf"


def main_tex(raw: bytes) -> tuple[str, bytes]:
    """Read only a regular archive member; never extract untrusted filenames."""
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        candidates = []
        for member in archive.getmembers():
            if member.isfile() and member.name.endswith(".tex"):
                data = archive.extractfile(member).read()
                text = data.decode("utf-8")
                active = re.sub(r"(?<!\\)%[^\n]*", "", text)
                if r"\documentclass" in active and r"\begin{document}" in active:
                    candidates.append((member.name, data))
        if len(candidates) != 1:
            raise EvidenceGap("Source archive does not identify one top-level paper TeX file")
        return candidates[0]


def metadata(corpus: Corpus, url: str) -> tuple[str, list[str], str]:
    soup = corpus.html(url)
    title_node = soup.find("meta", attrs={"name": "citation_title"})
    title = normalize(title_node["content"] if title_node else soup.select_one("#papertitle").get_text())
    author_nodes = soup.find_all("meta", attrs={"name": "citation_author"})
    if author_nodes:
        authors = []
        for node in author_nodes:
            surname, given = [part.strip() for part in node["content"].split(",", 1)]
            author = given + " " + surname
            # The official NeurIPS metadata uses lower case; source titlepage
            # and the author's linked homepage establish normal name casing.
            authors.append(author.title() if author.islower() else author)
    else:
        authors = [normalize(author) for author in soup.select_one("#authors").get_text().split(";", 1)[0].split(",")]
    abstract_node = soup.select_one("#abstract, .paper-abstract")
    if not abstract_node or not authors or "Kaiming He" not in authors:
        raise EvidenceGap("Incomplete official proceedings metadata")
    return title, authors, normalize(abstract_node.get_text()).strip('"')


def build(corpus_manifest: Path, reference_root: Path) -> dict:
    import fitz

    corpus = Corpus(Path(corpus_manifest))
    public_list = corpus.html(PUBLICATIONS).get_text(" ", strip=True)
    documents, rows, evidence = {}, [], []
    for conference, arxiv_id, count, official_url in PAPERS:
        title, authors, abstract = metadata(corpus, official_url)
        if title.casefold() not in normalize(public_list).casefold():
            raise EvidenceGap("Paper absent from author's public publication list")
        latest = f"{arxiv_id}v{count}"
        history = corpus.html("https://arxiv.org/abs/" + latest).select_one(".submission-history")
        if history is None or set(map(int, re.findall(r"\[v(\d+)\]", history.get_text()))) != set(range(1, count + 1)):
            raise EvidenceGap("All available arXiv versions are not established")
        source_files = []
        for version in range(1, count + 1):
            url = f"https://arxiv.org/src/{arxiv_id}v{version}"
            member, raw = main_tex(corpus.read(url))
            name = f"{title}_v{version}.tex"
            documents[name] = raw
            source_files.append({"version": version, "url": url, "archive_member": member,
                                 "output": name, "main_tex_sha256": digest(raw)})
        latest_tex = raw.decode("utf-8")
        active = re.sub(r"(?<!\\)%[^\n]*", "", latest_tex)
        links = re.findall(r"https?://github\.com/[^}\s]+", active)
        project_link, commit, commit_evidence = None, "not found", None
        if arxiv_id == "2111.06377":
            # Later official conference PDF is also checked, not just the
            # December 2021 arXiv version. A known repository is insufficient.
            pdf = fitz.open(stream=corpus.read(CVPR_PDF), filetype="pdf")
            pdf_text = "\n".join(page.get_text() for page in pdf)
            if links or re.search(r"github|gitlab|bitbucket|code\s+(?:is\s+)?available", pdf_text, re.I):
                raise EvidenceGap("MAE repository-link review changed")
        else:
            expected = "detectron2/tree/main/projects/ViTDet" if arxiv_id == "2203.16527" else "mae_st"
            project_link = "https://github.com/facebookresearch/" + expected
            if project_link not in links:
                raise EvidenceGap("Latest paper does not explicitly link its code project")
            repo = "detectron2" if arxiv_id == "2203.16527" else "mae_st"
            params = {"until": "2026-03-19T23:59:59Z", "per_page": "1"}
            if repo == "detectron2":
                params["path"] = "projects/ViTDet"
            api = "https://api.github.com/repos/facebookresearch/" + repo + "/commits?" + urlencode(params)
            history_rows = json.loads(corpus.read(api))
            if len(history_rows) != 1 or history_rows[0]["commit"]["committer"]["date"] > params["until"]:
                raise EvidenceGap("Historical project commit cutoff is not established")
            commit = history_rows[0]["sha"]
            if not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise EvidenceGap("Malformed public commit hash")
            commit_evidence = {"api": api, "sha": commit,
                               "committer_date": history_rows[0]["commit"]["committer"]["date"],
                               "scope": params.get("path", "repository")}
            if repo == "detectron2":
                repository_params = {key: value for key, value in params.items() if key != "path"}
                repository_api = "https://api.github.com/repos/facebookresearch/detectron2/commits?" + urlencode(repository_params)
                repository_tip = json.loads(corpus.read(repository_api))[0]
                commit_evidence["repository_cutoff_tip"] = {"api": repository_api, "sha": repository_tip["sha"],
                    "committer_date": repository_tip["commit"]["committer"]["date"],
                    "interpretation": "The task asks for the paper project, and its explicit link targets projects/ViTDet; use the latest commit touching that path."}
        author_links = []
        for author in authors:
            homepage = HOMEPAGES[author]
            page_text = normalize(corpus.html(homepage).get_text(" ", strip=True))
            if author.casefold() not in page_text.casefold():
                raise EvidenceGap("Personal homepage identity not established: " + author)
            author_links.append(author + ": " + homepage)
        rows.append([conference, title, ", ".join(authors), abstract, ", ".join(author_links), commit])
        evidence.append({"conference": conference, "title": title, "official_url": official_url,
                         "arxiv_id": arxiv_id, "latest_version": latest, "source_files": source_files,
                         "explicit_paper_project_link": project_link, "commit": commit_evidence})
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow(["Conference", "Title", "Authors", "Abstract", "Author links", "GitHub commit id"])
    writer.writerows(sorted(rows, key=lambda row: (row[0], row[1])))
    documents["gt.tsv"] = output.getvalue().encode()
    documents["source-evidence.json"] = json_bytes({"papers": evidence,
        "scope_review": "The author's public publication list identifies these three main-conference papers in 2022; official proceedings confirm each.",
        "commit_rule": "Latest explicit paper project link; path-limited history for the ViTDet subproject, repository history for MAE-ST. MAE has no paper code link."})
    directory = Path(reference_root) / TASK / "gt"
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    for name, raw in documents.items():
        (directory / name).write_bytes(raw)
        files.append({"path": name, "sha256": digest(raw)})
    return {"short_id": "01.04", "status": "complete", "gt_path": TASK + "/gt", "files": files,
            "sources": corpus.sources(), "public_inputs": [], "problems": [],
            "method": "Official proceedings metadata, authenticated author homepages, all seven public arXiv main-source files, and historical official project commits; no legacy reference data."}
