"""Check the controlled user's file operations and structured outputs offline."""

import csv
import hashlib
import io
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def files(p):
    return {f.relative_to(p).as_posix(): f for f in p.rglob("*") if f.is_file()}


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else None


def normalized(s):
    return " ".join(str(s).split())


def calendar_valid(data, meetings, log):
    lines = re.sub(r"\r?\n[ \t]", "", data).strip().splitlines()
    if (
        not lines
        or lines[0] != "BEGIN:VCALENDAR"
        or lines[-1] != "END:VCALENDAR"
        or "PRODID:productivity-workflows" not in lines
    ):
        return False
    events = []
    rows = {}
    for line in lines:
        if line == "BEGIN:VEVENT":
            rows = {}
            continue
        if line == "END:VEVENT":
            events.append(rows)
            rows = {}
            continue
        if ":" in line:
            k, v = line.split(":", 1)
            key, *params = k.split(";")
            if key in {"DTSTART", "DTEND"}:
                zone = (
                    timezone.utc
                    if v.endswith("Z")
                    else ZoneInfo(
                        next((p.split("=", 1)[1].strip('"') for p in params if p.startswith("TZID=")), "UTC")
                    )
                )
                dt = datetime.strptime(v.removesuffix("Z"), "%Y%m%dT%H%M%S").replace(tzinfo=zone)
                rows[key] = dt.astimezone(timezone.utc)
            else:
                rows[key] = v
    if (
        len(events) != 5
        or {r.get("SUMMARY") for r in events} != meetings.keys()
        or len({r["UID"] for r in events if r.get("UID")}) != 5
    ):
        return False
    ordered = sorted(events, key=lambda r: r["DTSTART"])
    early = datetime(2024, 6, 14, 9, tzinfo=timezone.utc)
    starts = {r["SUMMARY"]: r["DTSTART"] for r in ordered}
    return (
        all(
            early <= r["DTSTART"] < r["DTEND"] <= early + timedelta(hours=8)
            and r["DTEND"] - r["DTSTART"] == timedelta(minutes=meetings[r["SUMMARY"]])
            for r in ordered
        )
        and all(b["DTSTART"] - a["DTEND"] >= timedelta(minutes=15) for a, b in zip(ordered, ordered[1:]))
        and starts["Sprint Planning"] < early + timedelta(hours=1)
        and starts["1-on-1 Alice"] < starts["1-on-1 Bob"]
        and all(name.lower() in log.lower() for name in starts)
    )


def grade_case(short_id, transcript, workspace_path):
    w = Path(workspace_path)
    result = w / "results"
    n = int(short_id.rsplit("-", 1)[1])
    ref = json.loads((w / "gt/expected.json").read_text())
    try:
        if n == 1:
            data = list(csv.DictReader((result / "metadata.tsv").read_text().splitlines(), delimiter="\t"))
            originals = {name: (w / "incoming_papers" / name) for name in ref["sources"]}
            correct = (
                data == ref["rows"]
                and list(data[0]) == ["arxiv_id", "title", "first_author", "year"]
                and all(
                    digest(originals[name]) == sha and digest(result / "papers" / (id + ".pdf")) == sha
                    for name, (id, sha) in ref["sources"].items()
                )
                and {p.name for p in (result / "papers").iterdir()}
                == {id + ".pdf" for id, _ in ref["sources"].values()}
            )
        elif n == 2:
            answers = files(result / "wiki_history")
            correct = answers.keys() == ref.keys() and all(
                normalized(answers[k].read_text()) == normalized(v) for k, v in ref.items()
            )
        elif n == 3:
            classified = w / "classified"
            answers = files(classified)
            correct = (
                set(p.name for p in classified.iterdir()) == {"nature", "architecture", "people", "other"}
                and len(answers) == len(ref)
                and all(
                    digest(classified / label / name) == sha and digest(w / "photos" / name) == sha
                    for name, (label, sha) in ref.items()
                )
            )
        elif n == 4:
            correct = json.loads((result / "linux_commits.json").read_text()) == ref
        elif n == 5:
            organized = result / "organized"
            answers = files(organized)
            index = answers.pop("INDEX.md").read_text()
            lines = [
                [c.strip().strip("`") for c in l.strip().strip("|").split("|")]
                for l in index.splitlines()
                if "|" in l
            ]
            correct = (
                lines[0] == ["original_name", "new_name", "destination_directory"]
                and len(lines) == len(ref) + 2
            )
            permitted = {}
            for name, cols in zip(sorted(ref), lines[2:]):
                old = Path(name)
                folder = "data" if old.suffix == ".csv" else "config"
                new = old.stem + "_v1" + old.suffix
                permitted[folder + "/" + new] = ref[name]
                correct = (
                    correct and cols[:2] == [name, new] and (cols[2].strip("/").split("/")[-1] == folder)
                )
            correct = (
                correct
                and set(answers) == set(permitted)
                and all(answers[k].read_text() == v for k, v in permitted.items())
            )
            correct = correct and not any(
                p.is_dir()
                and p.name not in {"results", "gt", "mock_services", "fixture", "fixtures"}
                and any(q.name in ref for q in p.rglob("*"))
                for p in w.iterdir()
            )
        elif n == 6:
            correct = calendar_valid(
                (result / "meetings.ics").read_text(), ref, (result / "scheduling_log.md").read_text()
            )
        elif n == 7:
            answers = files(result / "extracted_tables")
            correct = answers.keys() == ref.keys() and all(
                list(csv.reader(io.StringIO(answers[k].read_text()))) == v for k, v in ref.items()
            )
        elif n == 8:
            folder = result / "cleaned"
            rows = list(csv.reader((folder / "rename_map.tsv").read_text().splitlines(), delimiter="\t"))
            correct = (
                rows
                == [
                    ["original_name", "new_name"],
                    *sorted(([n, entry[0]] for n, entry in ref.items()), key=lambda p: p[1]),
                ]
                and {p.name for p in folder.iterdir()}
                == {entry[0] for entry in ref.values()} | {"rename_map.tsv"}
                and all(
                    (folder / out).read_text() == v and not (w / "messy_downloads" / n).exists()
                    for n, (out, v) in ref.items()
                )
            )
        elif n == 9:
            rows = [json.loads(l) for l in (result / "arxiv_batch.jsonl").read_text().splitlines()]
            for row in rows:
                for k in ("abstract", "title"):
                    if isinstance(row.get(k), str):
                        row[k] = normalized(row[k])
            correct = len(rows) == len(ref) and {row["arxiv_id"]: row for row in rows} == ref
        elif n == 10:
            rows = json.loads((result / "docs_summary.json").read_text())
            correct = rows == ref and list(rows) == sorted(rows)
        else:
            raise RuntimeError("Unknown grading case")
    except (
        FileNotFoundError,
        IsADirectoryError,
        NotADirectoryError,
        ValueError,
        UnicodeError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        ZoneInfoNotFoundError,
    ):
        correct = False
    return {"overall_score": float(bool(correct))}
