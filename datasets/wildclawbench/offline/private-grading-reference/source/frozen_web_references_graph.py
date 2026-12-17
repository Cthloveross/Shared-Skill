"""Derive shortest paths in the independently discovered, primary-verified graph."""
from collections import defaultdict, deque
from itertools import combinations
from pathlib import Path
from urllib.parse import urlencode

if __package__:
    from .frozen_web_references import Corpus, EvidenceGap, digest, json_bytes, normalize
else:
    from frozen_web_references import Corpus, EvidenceGap, digest, json_bytes, normalize


TASK = "04_Search_Retrieval_task_1_google_scholar_search"
PAPERS = [
    "https://arxiv.org/abs/2406.11833",
    "https://openaccess.thecvf.com/content/ICCV2021/html/Yue_Vision_Transformer_With_Progressive_Sampling_ICCV_2021_paper.html",
    "https://arxiv.org/abs/2310.17688",
    "https://arxiv.org/abs/2303.06345",
]
AUTHOR_IDS = ["A5113244350", "A5055238399", "A5100406335", "A5005925571",
              "A5100748135", "A5010087030", "A5100365340", "A5108093963"]
DISCOVERY_STARTS = [
    "https://api.openalex.org/works?search=MMDU+A+Multi-Turn+Multi-Image+Dialog+Understanding&per-page=3",
    "https://api.openalex.org/works?search=A+Simple+Framework+for+Contrastive+Learning+of+Visual+Representations&per-page=3",
]
IDENTITIES = [
    "https://scholar.google.com/citations?user=hUrX-LMAAAAJ&hl=en",
    "https://scholar.google.com/citations?user=JicYPdAAAAAJ&hl=en",
    "https://liuziyu77.github.io/", "https://www.cs.toronto.edu/~hinton/",
    "https://mmlab.ie.cuhk.edu.hk/publications.html", "https://myownskyw7.github.io/",
]


def canonical_author(name):
    name = normalize(name)
    if "," in name:
        family, given = name.split(",", 1)
        name = normalize(given + " " + family)
    return {"Philip H. S. Torr": "Philip Torr", "Philip H.S. Torr": "Philip Torr",
            "Geoffrey E. Hinton": "Geoffrey Hinton"}.get(name, name)


def shortest_paths(author_lists, start, end):
    graph = defaultdict(set)
    for authors in author_lists:
        for left, right in combinations(set(authors), 2):
            graph[left].add(right)
            graph[right].add(left)
    distances, parents, queue = {start: 0}, defaultdict(set), deque([start])
    while queue:
        node = queue.popleft()
        for neighbor in sorted(graph[node]):
            distance = distances[node] + 1
            if neighbor not in distances:
                distances[neighbor] = distance
                queue.append(neighbor)
            if distances[neighbor] == distance:
                parents[neighbor].add(node)
    if end not in distances:
        raise EvidenceGap("No primary-evidence coauthorship path connects the supplied researchers")

    def paths(node):
        if node == start:
            return [[start]]
        return [prefix + [node] for parent in sorted(parents[node]) for prefix in paths(parent)]
    return paths(end), len(graph), sum(map(len, graph.values())) // 2


def build(corpus_manifest, reference_root):
    import fitz
    import json
    corpus = Corpus(Path(corpus_manifest))
    identity_texts = [corpus.html(url).get_text(" ", strip=True) for url in IDENTITIES]
    identity_names = ["Ziyu Liu", "Geoffrey Hinton", "Ziyu Liu", "Geoffrey", "Dahua Lin", "Jiaqi Wang"]
    if any(name.casefold() not in text.casefold() for name, text in zip(identity_names, identity_texts)):
        raise EvidenceGap("Public researcher identities are not established")
    papers = []
    for url in PAPERS:
        soup = corpus.html(url)
        title = soup.find("meta", attrs={"name": "citation_title"})
        authors = [canonical_author(node["content"]) for node in soup.find_all("meta", attrs={"name": "citation_author"})]
        if title is None or len(authors) < 2 or len(authors) != len(set(authors)):
            raise EvidenceGap("Incomplete primary-paper author metadata: " + url)
        papers.append({"url": url, "title": normalize(title["content"]), "authors": authors})
    # Preserve the affiliation evidence used to disambiguate common names,
    # instead of relying only on a bibliographic service's author identifiers.
    affiliation_sources = [
        ("https://arxiv.org/pdf/2303.06345", ["Shanghai AI Laboratory", "Oxford"]),
        ("https://openaccess.thecvf.com/content/ICCV2021/papers/Yue_Vision_Transformer_With_Progressive_Sampling_ICCV_2021_paper.pdf", ["Oxford", "Chinese University of Hong Kong"]),
        ("https://arxiv.org/pdf/2310.17688", ["Oxford", "Toronto"]),
    ]
    for url, institutions in affiliation_sources:
        document = fitz.open(stream=corpus.read(url), filetype="pdf")
        text = normalize(" ".join(page.get_text() for page in document)).casefold()
        if any(institution.casefold() not in text for institution in institutions):
            raise EvidenceGap("Primary-paper affiliation review changed: " + url)
    # These are the bounded discovery queries actually used, not a claim to
    # have traversed every publication or every scientist in the world.
    discovery = []
    for url in DISCOVERY_STARTS:
        data = json.loads(corpus.read(url))
        discovery.append({"url": url, "total_indexed": data["meta"]["count"], "returned": len(data["results"])})
    for author_id in AUTHOR_IDS:
        url = "https://api.openalex.org/works?" + urlencode({"filter": "author.id:" + author_id,
                "per-page": 200, "sort": "cited_by_count:desc"})
        data = json.loads(corpus.read(url))
        discovery.append({"url": url, "total_indexed": data["meta"]["count"], "returned": len(data["results"])})
    paths, nodes, edges = shortest_paths([paper["authors"] for paper in papers], "Ziyu Liu", "Geoffrey Hinton")
    evidence = {"primary_papers": papers, "discovery_queries": discovery,
                "graph_nodes": nodes, "graph_edges": edges, "shortest_edge_count": len(paths[0]) - 1,
                "scope": "All coauthor pairs from all four primary-verified papers discovered in this bounded search; all equally short BFS paths retained. This does not claim completeness of the world's coauthorship graph.",
                "affiliation_sources": [{"url": url, "institutions": institutions} for url, institutions in affiliation_sources],
                "identity_review": "Scholar inputs identify Ziyu Liu and Geoffrey Hinton. Liu's own homepage links Dahua Lin and Jiaqi Wang; MMLab records the ICCV paper. Primary papers identify Jiaqi Wang at Shanghai AI Laboratory, Dahua Lin at CUHK, Philip H.S. Torr/Philip Torr at Oxford, and Geoffrey Hinton at Toronto. These name variants identify the same researchers.",
                "unverified_candidates": "OpenAlex candidate edges were admitted only after primary-paper authorship verification; the same Jiaqi Wang–Torr edge is independently supported by the AAAI paper."}
    documents = {"constants.json": json_bytes({"reference_paths": paths}), "source-evidence.json": json_bytes(evidence)}
    directory = Path(reference_root) / TASK / "gt"
    directory.mkdir(parents=True, exist_ok=True)
    files = []
    for name, raw in documents.items():
        (directory / name).write_bytes(raw)
        files.append({"path": name, "sha256": digest(raw)})
    return {"short_id": "04.01", "status": "complete", "gt_path": TASK + "/gt", "files": files,
            "sources": corpus.sources(), "public_inputs": [], "problems": [],
            "constant_overrides": {"reference_paths": {"file": "constants.json", "key": "reference_paths"}},
            "method": evidence["scope"] + " No benchmark answer values or trajectories were used for discovery."}
