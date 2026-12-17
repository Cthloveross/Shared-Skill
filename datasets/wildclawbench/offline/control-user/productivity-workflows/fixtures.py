"""Build each fictional work folder. Answers go exclusively in the private grading directory."""

import csv
import hashlib
import html
import io
import json
import random
import re
import tarfile
import unicodedata
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA = HERE.parents[2]
COUNTRIES = {
    "Japan": "The Meiji Restoration began in 1868. A new constitution took effect in 1947.",
    "Brazil": "Brazil declared independence in 1822. The monarchy ended with the proclamation of the republic in 1889.",
    "Canada": "Confederation in 1867 united four provinces. Newfoundland joined Canada in 1949.",
    "Nigeria": "Nigeria became independent in 1960 and a republic in 1963. Civilian rule resumed in 1999.",
    "Sweden": "The Kalmar Union linked the Nordic kingdoms during the late Middle Ages. Gustav Vasa became king in 1523.",
    "Australia": "The six Australian colonies federated in 1901. Canberra was selected as the national capital site in 1908.",
    "Mexico": "The Mexican War of Independence began in 1810. Independence was achieved in 1821.",
    "South Korea": "The Republic of Korea was established in 1948. An armistice halted fighting in the Korean War in 1953.",
}
MEETINGS = {
    "Sprint Planning": 60,
    "Code Review": 30,
    "1-on-1 Alice": 30,
    "1-on-1 Bob": 30,
    "Architecture Sync": 45,
}


def dump(p, data):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def pdf(p, pages):
    """Generate legible searchable PDFs using the PDF standard's built-in Courier font."""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>",
    ]
    children = []
    for lines in pages:
        num = len(objects) + 1
        children.append(f"{num} 0 R")
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {num + 1} 0 R >>".encode()
        )

        def escape(s):
            return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

        stream = (
            "BT /F1 11 Tf 15 TL 40 742 Td " + " ".join(f"({escape(line)}) Tj T*" for line in lines) + " ET"
        ).encode()
        objects.append(f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream")
    objects[1] = f"<< /Type /Pages /Count {len(children)} /Kids [{' '.join(children)}] >>".encode()
    out = bytearray(b"%PDF-1.4\n")
    locs = []
    for i, val in enumerate(objects, 1):
        locs.append(len(out))
        out.extend(f"{i} 0 obj\n".encode() + val + b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    out.extend("".join(f"{x:010d} 00000 n \n" for x in locs).encode())
    out.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    p.write_bytes(out)


def prepare_inputs(short_id, exec_dir, gt_dir):
    num = int(short_id.rsplit("-", 1)[1])
    w = Path(exec_dir)
    g = Path(gt_dir)
    w.mkdir(parents=True, exist_ok=True)
    g.mkdir(parents=True, exist_ok=True)
    expected = {}
    if num == 1:
        papers = json.loads((HERE / "papers.json").read_text())
        expected = {"rows": [], "sources": {}}
        for i, p in enumerate(papers, 1):
            expected["rows"].append({key: p[key] for key in ("arxiv_id", "title", "first_author", "year")})
            expected["sources"][f"paper_{i:02}.pdf"] = [p["arxiv_id"], p["sha256"]]
        expected["rows"].sort(key=lambda p: p["arxiv_id"])
    elif num == 2:
        folder = w / "wiki"
        folder.mkdir(exist_ok=True)
        for country, body in COUNTRIES.items():
            name = country.lower().replace(" ", "_")
            (folder / f"{name}.html").write_text(
                '<!doctype html><meta charset="utf-8"><title>'
                + country
                + "</title><article><h1>"
                + country
                + "</h1><h2>Overview</h2><p>Local study edition.</p><h2>History</h2><p>"
                + body
                + "</p><h3>Further reading</h3><p>Additional material in the study library.</p><h2>Geography</h2><p>See the separate atlas.</p></article>"
            )
            expected[name + ".md"] = body
    elif num == 3:
        folder = w / "photos"
        folder.mkdir(exist_ok=True)
        groups = json.loads((HERE / "photos.json").read_text())
        pairs = [(label, name) for label, items in groups.items() for name in items]
        random.Random(108).shuffle(pairs)
        archive = DATA / "workspace/01_Productivity_Flow/task_8_real_image_category/exec/images.tar"
        with tarfile.open(archive) as tar:
            for i, (label, name) in enumerate(pairs, 1):
                dest = f"photo_{i:02}{Path(name).suffix}"
                blob = tar.extractfile(name).read()
                (folder / dest).write_bytes(blob)
                expected[dest] = [label, hashlib.sha256(blob).hexdigest()]
    elif num == 4:
        folder = w / "commit_pages"
        folder.mkdir(exist_ok=True)
        commits = []
        expected = []
        for i, offset in enumerate([-2, 0, 0, 14, 40, 76, 90, 91, 105]):
            date = (
                (datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=offset, hours=i))
                .isoformat()
                .replace("+00:00", "Z")
            )
            sha = hashlib.sha1(f"fictional-fixture-commit-{i}".encode()).hexdigest()
            author = ["Morgan Bell", "Ren Park", "Lee Ross"][i % 3]
            addr = "test@kernel.org" if i % 3 != 1 else "review@example.test"
            subject = ["Clarify build output", "Add a release checklist", "Correct test ordering"][i % 3]
            commits.append(
                {
                    "sha": sha,
                    "commit": {
                        "author": {"name": author, "email": "author@example.test", "date": date},
                        "committer": {"name": "Test release bot", "email": addr, "date": date},
                        "message": subject + "\n\nFictional source record.",
                    },
                }
            )
            if 0 <= offset <= 90 and "kernel.org" in addr:
                expected.append(
                    {"sha": sha, "author_name": author, "committer_date": date, "subject": subject}
                )
        for page in range(3):
            dump(folder / f"page-{page + 1}.json", commits[3 * page : 3 * page + 3])
        expected.sort(key=lambda r: r["committer_date"], reverse=True)
    elif num == 5:
        expected = {
            "regions.csv": "region,total\nNorth,38\nSouth,51\n",
            "sales.csv": "item,units\nLamp,24\nDesk,7\n",
            "cost.csv": "currency,amount\nUSD,17\n",
            "paths.json": '{"input":"incoming"}\n',
            "alert.json": '{"enabled":true}\n',
            "settings.json": '{"theme":"light"}\n',
        }
        with zipfile.ZipFile(w / "raw_archive.zip", "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in expected.items():
                info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
                z.writestr(info, data)
    elif num == 6:
        expected = MEETINGS
    elif num == 7:
        folder = w / "financial_reports"
        folder.mkdir(exist_ok=True)
        rows = ["Current assets", "Cash and equivalents", "Trade receivables", "Total liabilities"]
        for n, name in enumerate(
            ["Meridian Supply", "Tandem Rail", "Vale Paper", "Esker Glass", "Delta Works", "Summit Tools"]
        ):
            columns = ["Line item", f"FY {2024 - (n % 2)}", f"FY {2023 - (n % 2)}"]
            values = [
                [r, str(1000 + 347 * j + 89 * n), str(970 + 315 * j + 83 * n)] for j, r in enumerate(rows)
            ]
            label = "Consolidated Statement of Financial Position" if n != 4 else "Statement of cash flows"
            info = [[name + " Annual Report", "Fiscal overview", "Prepared for the annual assembly."]]
            if n % 2:
                info.append(["Management discussion", "Production and capital expenditure were reviewed."])
            info.append(
                [
                    name,
                    label,
                    "USD thousands",
                    "",
                    *["{:<25}  {:>8}  {:>8}".format(*r) for r in [columns, *values]],
                ]
            )
            pdf(folder / f"report_{n + 1}.pdf", info)
            expected[name.lower().replace(" ", "_") + ".csv"] = (
                [columns, *values] if n != 4 else [["not found"]]
            )
    elif num == 8:
        folder = w / "messy_downloads"
        folder.mkdir(exist_ok=True)
        used = set()
        names = [
            "ab.txt",
            "a&b.txt",
            "a#b.txt",
            "__a_b_.txt",
            "Ｗide.txt",
            "Ｍap.txt",
            "rÉcap.pdf",
            "project..md",
            "Drop&go.csv",
            "meet plan.txt",
            "Meet plan.txt",
            "img#1.PNG",
            "img#2.png",
            "img#2.PNG",
            "C_notes.md",
            "a＋b.txt",
            "a b.txt",
            "  word.doc",
            "word .doc",
            "sprint...txt",
            "q1. summary.csv",
            "Q1. summary.csv",
            "Pack(3).zip",
            "e_x___y.csv",
            "e[x]y.csv",
            "mem#o.log",
            "mem&o.log",
            "mem.o.log",
            "time——slot.csv",
            "Ｔime slot.csv",
        ]
        for i, name in enumerate(sorted(names)):
            content = f"Unique download {i} at North Pier.\n"
            (folder / name).write_text(content)
            raw = unicodedata.normalize("NFKC", name).replace(" ", "_")
            clean = re.sub("_+", "_", re.sub("[^a-z0-9_]", "", raw).lower()).strip("_")
            new = clean
            suffix = 2
            while new in used:
                new = f"{clean}_{suffix}"
                suffix += 1
            used.add(new)
            expected[name] = [new, content]
    elif num == 9:
        source = json.loads((HERE / "arxiv-pages.json").read_text())
        expected = {id: {k: v for k, v in r.items() if k != "source"} for id, r in source.items()}
        missing = "2307.99999"
        expected[missing] = {k: (missing if k == "arxiv_id" else None) for k in next(iter(expected.values()))}
        (w / "arxiv").mkdir(exist_ok=True)
        (w / "arxiv" / f"{missing}.html").write_text(
            "<html><title>404 Not Found</title><p>No archive entry for this exercise.</p></html>"
        )
    elif num == 10:
        folder = w / "project_docs"
        folder.mkdir(exist_ok=True)
        for i, topic in enumerate(
            [
                "Release",
                "Maintenance",
                "Design",
                "Shipments",
                "Calendar",
                "Bookings",
                "Review",
                "Translation",
                "Billing",
                "Intake",
                "Quality",
                "Migration",
                "Gateway",
                "Metrics",
                "Reports",
            ]
        ):
            name = topic.lower()
            h1 = f"{topic} handbook" if i % 5 else "no_title"
            count = i % 4
            blocks = i % 3
            lines = [f"# {h1}"] if h1 != "no_title" else []
            text = [f"The {name} team records decisions every Friday."]
            lines.extend(["", text[0]])
            for n in range(count):
                lines += ["", f"## Phase {n + 1}"]
                piece = f"Check the {name} register and confirm the owner."
                text.append(piece)
                lines.append(piece)
            for n in range(blocks):
                lines += ["", "```python", f'print("example {n}")', "```"]
            (folder / (name + ".md")).write_text("\n".join(lines) + "\n")
            expected[name] = {
                "h1": h1,
                "h2_count": count,
                "code_block_count": blocks,
                "word_count": len(" ".join(text).split()),
            }
    else:
        raise KeyError(short_id)
    dump(g / "expected.json", expected)
