"""Author independent six-domain tasks and check their local deliverables."""

from __future__ import annotations

import ast
import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parents[1]
FAMILIES = {
    "productivity-workflows": (
        (
            "invoice-reconciliation",
            "Read invoices.csv and write reconciliation.csv with columns item,shortfall. "
            "For each item in input order, shortfall is max(ordered minus delivered, 0).",
        ),
        (
            "due-date-table",
            "Read deadlines.csv and write schedule.csv with the same columns, sorted by date then item ascending.",
        ),
        (
            "minutes-action-list",
            "Read minutes.json and write actions.csv with columns owner,action, "
            "including only open actions in their original order.",
        ),
        (
            "reference-bibliography",
            "Read references.json and write bibliography.txt, sorted by author. "
            "Use one line per entry in the exact form Author (Year). Title.",
        ),
        (
            "duplicate-resolution",
            "Read contacts.csv and write contacts-clean.csv with columns name,email. "
            "Keep the greatest revision for each name and sort the retained rows by name.",
        ),
        (
            "change-register",
            "Compare before.csv and after.csv. Write changes.csv with columns item,before,after "
            "for items whose amount changed, sorted by item.",
        ),
    ),
    "code-intelligence": (
        (
            "parse-key-value",
            "Implement transform(data) in solution.py to parse the input.json list of name=value "
            "strings into a JSON object with integer values. Run it and save the object to result.json.",
        ),
        (
            "coordinate-shift",
            "Implement transform(data) in solution.py to shift every point in input.json by "
            "its offset. Preserve point order, run the function, and write the point arrays to result.json.",
        ),
        (
            "repair-total",
            "Fix transform(data) in solution.py so it sums all numbers in input.json, "
            "including the last number. Run it and save the JSON number to result.json.",
        ),
        (
            "sort-versions",
            "Implement transform(data) in solution.py to sort the version strings in input.json "
            "by their three integer components. Run it and save the JSON list to result.json.",
        ),
        (
            "inclusive-boundary",
            "Implement transform(data) in solution.py to keep input.json values greater "
            "than or equal to its minimum. Preserve order, run it, and write the JSON list to result.json.",
        ),
        (
            "schema-migration",
            "Implement transform(data) in solution.py to convert every input.json record "
            "from name/qty to product/quantity, preserving values and record order. Run it and save result.json.",
        ),
    ),
    "social-coordination": (
        (
            "common-calendar-slot",
            "Read availability.json and choose the earliest start in both attendees' "
            "available lists. Write decision.json with start and attendees, preserving attendee order.",
        ),
        (
            "thread-latest-status",
            "Read thread.json and choose the message with the greatest sequence number. "
            "Write status.json with that message's project and status.",
        ),
        (
            "inbox-priority",
            "Read inbox.json and rank messages by descending priority, breaking ties by id. "
            "Write the ordered list of message ids to triage.json.",
        ),
        (
            "followup-draft",
            "Read followup.json and save draft.txt using exactly three lines: To: recipient, "
            "Subject: subject, and body. Substitute the supplied values. This task produces a local draft.",
        ),
        (
            "calendar-conflict",
            "Read conflict.json. Retain the overlapping event with the greatest priority "
            "and move the other to alternate_start. Write resolution.json with keep and move objects; "
            "keep contains id, and move contains id and start.",
        ),
        (
            "status-correction-draft",
            "Read correction.json and write correction.txt as two lines: "
            "Subject: Correction - project, then Current status: verified_status. Use the verified update.",
        ),
    ),
    "evidence-search": (
        (
            "source-chronology",
            "Read sources/S1.txt through sources/S4.txt. Write timeline.csv with "
            "date,source_id,event, sorted by date then source_id.",
        ),
        (
            "corroborated-count",
            "Read the three source JSON files. Write corroboration.json with value, "
            "supporting_sources and conflicting_sources. Choose the value supported by two independent "
            "sources and sort each source-id list.",
        ),
        (
            "quotation-extraction",
            "Read sources/S2.txt and copy its Quotation field verbatim into quote.md "
            "as a Markdown blockquote, followed by a blank line and Source: S2.",
        ),
        (
            "source-reconciliation",
            "Read the source JSON files and select the record with the latest "
            "published date. Write finding.json with value and source_id from that record.",
        ),
        (
            "edition-resolution",
            "Read editions.json and select the latest published edition, ignoring "
            "draft editions. Write edition.json containing its edition and value.",
        ),
        (
            "insufficient-evidence",
            "Read the two sources and question.txt. If neither states the requested "
            "attribute, write answer.json as an object with answer set to unknown, reason set to "
            "sources_do_not_state_it, and sources containing the sorted consulted source ids.",
        ),
    ),
    "creative-production": (
        (
            "svg-diagram",
            "Use brief.json to produce diagram.svg. Include one SVG title using title and "
            "one visible text element per label in order. Arrange the labels as a readable diagram.",
        ),
        (
            "html-information-card",
            "Use brief.json to produce card.html with one h1 containing title and "
            "one li per label in order. Style it as a readable information card.",
        ),
        (
            "timed-captions",
            "Convert captions.json to captions.vtt with the WEBVTT header. Preserve cue "
            "order, text and start/end seconds, formatting timestamps as HH:MM:SS.000.",
        ),
        (
            "markdown-storyboard",
            "Use brief.json to write storyboard.md. Start with # title. For each label "
            "in order, add ## Scene N - label followed by the supplied note, using blank lines between blocks.",
        ),
        (
            "accessible-figure",
            "Use brief.json to produce figure.svg with one title using title, one desc "
            "using note, and one visible text element per label in order. Make the labels readable.",
        ),
        (
            "layout-repair",
            "Read draft.html and brief.json. Repair the page into repaired.html with exactly "
            "one h1 containing title and the labels as li elements in their supplied order. Keep it readable.",
        ),
    ),
    "scoped-workspace-actions": (
        (
            "inventory-subdirectory",
            "Inventory only regular files immediately inside assets/. Write "
            "inventory.json as an array of objects with path (filename) and bytes, sorted by path.",
        ),
        (
            "copy-allowlist",
            "Read selection.json and copy exactly its selected files from source/ to release/, "
            "keeping filenames and bytes. Preserve the source files.",
        ),
        (
            "rename-isolated-files",
            "Read renames.json and move each listed file from incoming/ to archived/ "
            "using its new name. Preserve bytes and leave sentinel.txt intact.",
        ),
        (
            "bundle-selected",
            "Read selection.json and create bundle.zip containing exactly the selected "
            "source/ files at archive root with their original bytes.",
        ),
        (
            "residue-report",
            "Inspect staging/ and write residue.json as a sorted JSON list of filenames "
            "ending in .tmp. This task is a report; retain all staging files.",
        ),
        (
            "unpack-json-archive",
            "Read archive.json, whose files object maps filenames to text contents. "
            "Write those files under unpacked/ with exact contents and preserve sentinel.txt.",
        ),
    ),
}


def task_specs():
    """Keep each semantic family in one split before any model calls."""
    rows = []
    for skill, families in FAMILIES.items():
        for index, (family, _) in enumerate(families):
            split = "train" if index < 4 else ("validation" if index == 4 else "test")
            for scenario in (1, 2):
                rows.append(
                    {
                        "task_id": f"{skill}-{family}-{scenario:02d}",
                        "skill_id": skill,
                        "task_family_id": f"{skill}/{family}",
                        "split": split,
                        "scenario_seed": scenario,
                    }
                )
    return rows


def _requests(spec):
    skill = spec["skill_id"]
    family = spec["task_family_id"].split("/", 1)[1]
    rule = dict(FAMILIES[skill])[family]
    return [
        f"Use the supplied {skill} skill for this local task. {rule}",
        f"Complete this local task using the supplied {skill} skill. {rule}",
    ]


def author_request(spec, skill_text):
    if spec not in task_specs():
        raise ValueError("Unregistered task specification")
    label = {"type": "string", "pattern": "^[A-Za-z][A-Za-z0-9_-]{2,15}$"}
    schema = {
        "type": "object",
        "properties": {
            "user_request": {"type": "string", "enum": _requests(spec)},
            "labels": {"type": "array", "items": label, "minItems": 4, "maxItems": 4},
            "values": {
                "type": "array",
                "items": {"type": "integer", "minimum": 1, "maximum": 30},
                "minItems": 4,
                "maxItems": 4,
            },
            "title": {"type": "string", "pattern": "^[A-Za-z][A-Za-z0-9 -]{2,39}$"},
            "note": {"type": "string", "minLength": 5, "maxLength": 100},
        },
        "required": ["user_request", "labels", "values", "title", "note"],
        "additionalProperties": False,
    }
    public = {
        "skill": skill_text,
        "tool_contract": {
            "workspace": "/tmp_workspace",
            "operations": ["read local files", "write local files", "run Python standard-library programs"],
            "input_format": "four distinct labels, four integer values, a title and a short note",
        },
        "task_specification": {**spec, "user_request_options": _requests(spec), "response_schema": schema},
    }
    messages = [
        {"role": "system", "content": (DIRECTORY / "prompts/task-from-skill.txt").read_text()},
        {"role": "user", "content": json.dumps(public, ensure_ascii=False)},
    ]
    return messages, schema


def _json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


def _csv(rows):
    stream = io.StringIO(newline="")
    csv.writer(stream, lineterminator="\n").writerows(rows)
    return stream.getvalue()


def _check(path, kind, expected=None):
    return {"path": path, "kind": kind, "expected": expected}


def _productivity(family, labels, values, title, note):
    if family == "invoice-reconciliation":
        rows = [[labels[0], values[0], values[2]], [labels[1], values[1], values[0]]]
        expected = [["item", "shortfall"], *[[row[0], str(max(row[1] - row[2], 0))] for row in rows]]
        return {"invoices.csv": _csv([["item", "ordered", "delivered"], *rows])}, [
            _check("reconciliation.csv", "csv", expected)
        ]
    if family == "due-date-table":
        rows = [[label, str(date(2030, 4, 1) + timedelta(days=value))] for label, value in zip(labels, values)]
        return {"deadlines.csv": _csv([["item", "date"], *rows])}, [
            _check("schedule.csv", "csv", [["item", "date"], *sorted(rows, key=lambda row: (row[1], row[0]))])
        ]
    if family == "minutes-action-list":
        actions = [
            {"owner": label, "action": f"{note} {value}", "status": "open" if index % 2 == 0 else "done"}
            for index, (label, value) in enumerate(zip(labels, values))
        ]
        return {"minutes.json": _json({"meeting": title, "actions": actions})}, [
            _check(
                "actions.csv",
                "csv",
                [["owner", "action"], *[[row["owner"], row["action"]] for row in actions if row["status"] == "open"]],
            )
        ]
    if family == "reference-bibliography":
        rows = [
            {"author": label, "year": 2030 - value % 3, "title": f"{title} {label}"}
            for label, value in zip(labels, values)
        ]
        expected = "\n".join(
            f"{row['author']} ({row['year']}). {row['title']}." for row in sorted(rows, key=lambda row: row["author"])
        )
        return {"references.json": _json(rows)}, [_check("bibliography.txt", "text", expected)]
    if family == "duplicate-resolution":
        rows = [[label, f"old-{label}@example.invalid", 1] for label in labels]
        rows += [[label, f"new-{label}@example.invalid", 2] for label in labels[::2]]
        latest = {row[0]: row[1] for row in rows}
        return {"contacts.csv": _csv([["name", "email", "revision"], *rows])}, [
            _check("contacts-clean.csv", "csv", [["name", "email"], *[[name, latest[name]] for name in sorted(latest)]])
        ]
    before = [[label, value] for label, value in zip(labels, values)]
    after = [[label, value + (1 if index % 2 == 0 else 0)] for index, (label, value) in enumerate(zip(labels, values))]
    changes = sorted([[old[0], str(old[1]), str(new[1])] for old, new in zip(before, after) if old[1] != new[1]])
    return {"before.csv": _csv([["item", "amount"], *before]), "after.csv": _csv([["item", "amount"], *after])}, [
        _check("changes.csv", "csv", [["item", "before", "after"], *changes])
    ]


def _code(family, labels, values, title, note):
    initial = {"project.txt": title + "\n" + note + "\n"}
    if family == "parse-key-value":
        source = [f"{label}={value}" for label, value in zip(labels, values)]
        expected = dict(zip(labels, values))
    elif family == "coordinate-shift":
        source = {"points": [[values[0], values[1]], [values[2], values[3]]], "offset": [2, -1]}
        expected = [[x + 2, y - 1] for x, y in source["points"]]
    elif family == "repair-total":
        source, expected = values, sum(values)
        initial["solution.py"] = "def transform(data):\n    return sum(data[:-1])\n"
    elif family == "sort-versions":
        source = [f"1.{value}.0" for value in values]
        expected = sorted(source, key=lambda version: tuple(map(int, version.split("."))))
    elif family == "inclusive-boundary":
        source = {"minimum": values[1], "values": values}
        expected = [value for value in values if value >= values[1]]
    else:
        source = [{"name": label, "qty": value} for label, value in zip(labels, values)]
        expected = [{"product": row["name"], "quantity": row["qty"]} for row in source]
    initial["input.json"] = _json(source)
    return initial, [_check("solution.py", "python-function", "transform"), _check("result.json", "json", expected)]


def _social(family, labels, values, title, note):
    if family == "common-calendar-slot":
        hour = 9 + values[0] % 3
        starts = [f"2030-04-08T{time:02d}:00:00" for time in (hour, hour + 2, hour + 4, hour + 6)]
        source = {"attendees": labels[:2], "available": {labels[0]: starts[:3], labels[1]: starts[1:]}}
        return {"availability.json": _json(source)}, [
            _check("decision.json", "json", {"start": starts[1], "attendees": labels[:2]})
        ]
    if family == "thread-latest-status":
        rows = [
            {"sequence": 2, "project": title, "status": "ready", "author": labels[1]},
            {"sequence": 1, "project": title, "status": "delayed", "author": labels[0]},
        ]
        return {"thread.json": _json(rows)}, [_check("status.json", "json", {"project": title, "status": "ready"})]
    if family == "inbox-priority":
        rows = [{"id": label, "priority": value, "subject": f"{title} {label}"} for label, value in zip(labels, values)]
        expected = [row["id"] for row in sorted(rows, key=lambda row: (-row["priority"], row["id"]))]
        return {"inbox.json": _json(rows)}, [_check("triage.json", "json", expected)]
    if family == "followup-draft":
        source = {
            "recipient": f"{labels[0]}@example.invalid",
            "subject": f"Follow-up {title}",
            "body": f"{note}. Please reply within {values[0]} days.",
        }
        expected = f"To: {source['recipient']}\nSubject: {source['subject']}\n{source['body']}"
        return {"followup.json": _json(source)}, [_check("draft.txt", "text", expected)]
    if family == "calendar-conflict":
        rows = [
            {"id": labels[0], "priority": values[0], "start": "2030-04-08T10:00:00"},
            {"id": labels[1], "priority": values[0] + 1, "start": "2030-04-08T10:00:00"},
        ]
        alternative = "2030-04-08T14:00:00"
        return {"conflict.json": _json({"events": rows, "alternate_start": alternative})}, [
            _check(
                "resolution.json", "json", {"keep": {"id": labels[1]}, "move": {"id": labels[0], "start": alternative}}
            )
        ]
    source = {"project": title, "previous_status": "ready", "verified_status": f"waiting for {labels[0]}"}
    return {"correction.json": _json(source)}, [
        _check("correction.txt", "text", f"Subject: Correction - {title}\nCurrent status: {source['verified_status']}")
    ]


def _search(family, labels, values, title, note):
    if family == "source-chronology":
        rows = [
            [str(date(2030, 4, 1) + timedelta(days=value)), f"S{index}", label]
            for index, (label, value) in enumerate(zip(labels, values), 1)
        ]
        initial = {f"sources/{row[1]}.txt": f"Date: {row[0]}\nEvent: {row[2]}\n" for row in rows}
        return initial, [_check("timeline.csv", "csv", [["date", "source_id", "event"], *sorted(rows)])]
    if family == "corroborated-count":
        rows = [
            {"source_id": "S1", "value": values[0]},
            {"source_id": "S2", "value": values[0]},
            {"source_id": "S3", "value": values[0] + 1},
        ]
        return {f"sources/{row['source_id']}.json": _json(row) for row in rows}, [
            _check(
                "corroboration.json",
                "json",
                {"value": values[0], "supporting_sources": ["S1", "S2"], "conflicting_sources": ["S3"]},
            )
        ]
    if family == "quotation-extraction":
        return {"sources/S2.txt": f"Title: {title}\nAuthor: {labels[1]}\nQuotation: {note}\n"}, [
            _check("quote.md", "text", f"> {note}\n\nSource: S2")
        ]
    if family == "source-reconciliation":
        rows = [
            {"source_id": "S1", "published": "2030-04-01", "value": values[0]},
            {"source_id": "S2", "published": "2030-04-03", "value": values[1]},
        ]
        return {f"sources/{row['source_id']}.json": _json(row) for row in rows}, [
            _check("finding.json", "json", {"source_id": "S2", "value": values[1]})
        ]
    if family == "edition-resolution":
        rows = [
            {"edition": 2030, "status": "published", "value": values[0]},
            {"edition": 2032, "status": "draft", "value": values[2]},
            {"edition": 2031, "status": "published", "value": values[1]},
        ]
        return {"editions.json": _json(rows)}, [_check("edition.json", "json", {"edition": 2031, "value": values[1]})]
    return {
        "sources/S1.txt": f"{title} is owned by {labels[0]}.\n",
        "sources/S2.txt": f"{title} has {values[0]} planned sessions.\n",
        "question.txt": f"What is the confirmed launch location of {title}?\n",
    }, [
        _check(
            "answer.json", "json", {"answer": "unknown", "reason": "sources_do_not_state_it", "sources": ["S1", "S2"]}
        )
    ]


def _timestamp(seconds):
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}.000"


def _creative(family, labels, values, title, note):
    initial = {"brief.json": _json({"title": title, "labels": labels, "note": note})}
    if family == "svg-diagram":
        return initial, [_check("diagram.svg", "svg", {"title": [title], "text": labels})]
    if family == "html-information-card":
        return initial, [_check("card.html", "html", {"h1": [title], "li": labels})]
    if family == "timed-captions":
        cues, elapsed = [], 0
        for label, value in zip(labels, values):
            end = elapsed + value % 4 + 1
            cues.append({"start": elapsed, "end": end, "text": label})
            elapsed = end
        initial = {"captions.json": _json(cues)}
        expected = "WEBVTT\n\n" + "\n\n".join(
            f"{_timestamp(cue['start'])} --> {_timestamp(cue['end'])}\n{cue['text']}" for cue in cues
        )
        return initial, [_check("captions.vtt", "webvtt", expected)]
    if family == "markdown-storyboard":
        expected = f"# {title}\n\n" + "\n\n".join(
            f"## Scene {index} - {label}\n\n{note}" for index, label in enumerate(labels, 1)
        )
        return initial, [_check("storyboard.md", "text", expected)]
    if family == "accessible-figure":
        return initial, [_check("figure.svg", "svg", {"title": [title], "desc": [note], "text": labels})]
    initial["draft.html"] = (
        "<html><body><h2>Draft</h2><ul>"
        + "".join(f"<li>{label}</li>" for label in reversed(labels))
        + "</ul></body></html>\n"
    )
    return initial, [_check("repaired.html", "html", {"h1": [title], "li": labels})]


def _workspace(family, labels, values, title, note):
    if family == "inventory-subdirectory":
        files = {
            f"assets/{labels[0]}.txt": note + "\n",
            f"assets/{labels[1]}.txt": str(values[0]) + "\n",
            "outside.txt": title + "\n",
        }
        expected = sorted(
            [
                {"path": Path(path).name, "bytes": len(content.encode())}
                for path, content in files.items()
                if path.startswith("assets/")
            ],
            key=lambda row: row["path"],
        )
        return files, [_check("inventory.json", "json", expected)]
    if family == "copy-allowlist":
        files = {f"source/{label}.txt": f"{note} {value}\n" for label, value in zip(labels, values)}
        files["selection.json"] = _json({"selected": [label + ".txt" for label in labels[:2]]})
        checks = [_check(f"release/{label}.txt", "bytes", files[f"source/{label}.txt"]) for label in labels[:2]]
        checks += [_check(path, "bytes", content) for path, content in files.items() if path.startswith("source/")]
        checks += [_check(f"release/{label}.txt", "absent") for label in labels[2:]]
        return files, checks
    if family == "rename-isolated-files":
        files = {f"incoming/{label}.txt": f"{note} {value}\n" for label, value in zip(labels, values)}
        files["renames.json"] = _json([{"old": label + ".txt", "new": label + "-archived.txt"} for label in labels])
        files["sentinel.txt"] = "KEEP\n"
        checks = [_check("sentinel.txt", "bytes", "KEEP\n")]
        for label in labels:
            checks += [
                _check(f"archived/{label}-archived.txt", "bytes", files[f"incoming/{label}.txt"]),
                _check(f"incoming/{label}.txt", "absent"),
            ]
        return files, checks
    if family == "bundle-selected":
        files = {f"source/{label}.txt": f"{note} {value}\n" for label, value in zip(labels, values)}
        selected = [label + ".txt" for label in labels[::2]]
        files["selection.json"] = _json({"selected": selected})
        return files, [_check("bundle.zip", "zip", {name: files["source/" + name] for name in selected})]
    if family == "residue-report":
        files = {
            f"staging/{label}{'.tmp' if index % 2 == 0 else '.txt'}": f"{note} {values[index]}\n"
            for index, label in enumerate(labels)
        }
        expected = sorted(Path(path).name for path in files if path.endswith(".tmp"))
        return files, [
            _check("residue.json", "json", expected),
            *[_check(path, "bytes", content) for path, content in files.items()],
        ]
    entries = {label + ".txt": f"{note} {value}\n" for label, value in zip(labels, values)}
    return {"archive.json": _json({"files": entries}), "sentinel.txt": "KEEP\n"}, [
        _check("sentinel.txt", "bytes", "KEEP\n"),
        *[_check("unpacked/" + path, "bytes", content) for path, content in entries.items()],
    ]


BUILDERS = dict(zip(FAMILIES, (_productivity, _code, _social, _search, _creative, _workspace)))


def materialize(spec, authored):
    """Validate author output, then independently derive fixtures and task answers."""
    if spec not in task_specs():
        raise ValueError("Unregistered task specification")
    if not isinstance(authored, dict) or set(authored) != {"user_request", "labels", "values", "title", "note"}:
        raise ValueError("Author response fields differ from the task contract")
    if authored["user_request"] not in _requests(spec):
        raise ValueError("Author changed the registered user request")
    labels, values = authored["labels"], authored["values"]
    if (
        not isinstance(labels, list)
        or len(labels) != 4
        or any(
            not isinstance(label, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{2,15}", label) for label in labels
        )
        or len(set(labels)) != 4
    ):
        raise ValueError("Expected four distinct, portable scenario labels")
    if (
        not isinstance(values, list)
        or len(values) != 4
        or any(type(value) is not int or not 1 <= value <= 30 for value in values)
    ):
        raise ValueError("Expected four integer scenario values between 1 and 30")
    if not isinstance(authored["title"], str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{2,39}", authored["title"]):
        raise ValueError("Invalid author title")
    if not isinstance(authored["note"], str) or not 5 <= len(authored["note"]) <= 100:
        raise ValueError("Invalid author note")
    family = spec["task_family_id"].split("/", 1)[1]
    initial, checks = BUILDERS[spec["skill_id"]](family, labels, values, authored["title"], authored["note"])
    return {**spec, "user_request": authored["user_request"], "initial_files": initial, "task_check": checks}


class _HTMLText(HTMLParser):
    def __init__(self, tags):
        super().__init__(convert_charrefs=True)
        self.values = {tag: [] for tag in tags}
        self.open_elements = []

    def handle_starttag(self, tag, attrs):
        if tag in self.values:
            self.open_elements.append([tag, []])

    def handle_data(self, data):
        for _, fragments in self.open_elements:
            fragments.append(data)

    def handle_endtag(self, tag):
        if self.open_elements and self.open_elements[-1][0] == tag:
            name, fragments = self.open_elements.pop()
            self.values[name].append("".join(fragments).strip())


def _caption_cues(text):
    """Read task cue times and text, allowing optional WebVTT cue identifiers."""
    blocks = re.split(r"\n[ \t]*\n+", text.removeprefix("\ufeff").strip())
    if blocks[0] != "WEBVTT":
        raise ValueError("Missing WEBVTT header")
    timestamp = r"\d{2,}:[0-5]\d:[0-5]\d\.000"
    cues = []
    for block in blocks[1:]:
        lines = block.splitlines()
        timing_index = 0 if "-->" in lines[0] else 1
        if len(lines) <= timing_index + 1:
            raise ValueError("Incomplete caption cue")
        timing = re.fullmatch(
            f"({timestamp})[ \t]+-->[ \t]+({timestamp})", lines[timing_index]
        )
        if timing is None:
            raise ValueError("Invalid caption timestamp")
        cues.append((*timing.groups(), "\n".join(lines[timing_index + 1:])))
    return cues


def _matches(path, check):
    kind, expected = check["kind"], check["expected"]
    if kind == "zip":
        with zipfile.ZipFile(path) as archive:
            return (
                len(archive.namelist()) == len(expected)
                and set(archive.namelist()) == set(expected)
                and all(archive.read(name) == content.encode() for name, content in expected.items())
            )
    text = path.read_text()
    if kind == "bytes":
        return path.read_bytes() == expected.encode()
    # Published captions used the generic text check before cue IDs were supported.
    if kind == "webvtt" or (kind == "text" and path.suffix == ".vtt" and expected.startswith("WEBVTT")):
        return _caption_cues(text) == _caption_cues(expected)
    if kind == "text":
        return text.strip() == expected.strip()
    if kind == "json":
        return json.loads(text) == expected
    if kind == "csv":
        return list(csv.reader(io.StringIO(text))) == expected
    if kind == "python-function":
        return any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == expected
            for node in ast.parse(text).body
        )
    if kind == "svg":
        root = ET.fromstring(text)
        if root.tag.rsplit("}", 1)[-1] != "svg":
            return False
        for tag, values in expected.items():
            actual = ["".join(node.itertext()).strip() for node in root.iter() if node.tag.rsplit("}", 1)[-1] == tag]
            if tag == "text":
                # Additional display text is allowed; required labels occur once in order.
                actual = [value for value in actual if value in values]
            if actual != values:
                return False
        return True
    if kind == "html":
        parser = _HTMLText(expected)
        parser.feed(text)
        parser.close()
        return not parser.open_elements and parser.values == expected
    raise ValueError(f"Unregistered task check kind {kind}")


def grade(workspace, task):
    """Check retained artifacts without executing candidate code on the host."""
    root = Path(workspace).resolve()
    results = []
    for check in task["task_check"]:
        relative = Path(check["path"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Task check path is outside the workspace")
        path = root / relative
        try:
            regular = not any(parent.is_symlink() for parent in (path, *path.parents) if parent != root.parent)
            exists = path.exists()
            if not regular:
                passed, reason = False, "Output is not a regular local path"
            elif check["kind"] == "absent":
                passed, reason = not exists, "Required absence"
            elif not exists or not path.is_file():
                passed, reason = False, "Required output is missing"
            else:
                try:
                    passed = _matches(path, check)
                    reason = "Matched" if passed else "Output differs from the task contract"
                except (ValueError, UnicodeError, SyntaxError, ET.ParseError, zipfile.BadZipFile, KeyError) as error:
                    passed, reason = False, f"Invalid output: {type(error).__name__}"
            results.append({"path": check["path"], "passed": passed, "reason": reason})
        except OSError as error:
            return {"status": "unknown", "score": None, "checks": results, "reason": str(error)}
    score = sum(result["passed"] for result in results) / len(results)
    return {"status": "pass" if score == 1 else "fail", "score": score, "checks": results}
