"""Catch split leakage and incorrect grading of actual local deliverables."""

import json
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

import pytest

from experiments.RL.editor.tasks import author_request, grade, materialize, task_specs


def authored(spec):
    messages, schema = author_request(spec, "Example skill")
    return {
        "user_request": schema["properties"]["user_request"]["enum"][0],
        "labels": ["Aster", "Birch", "Cedar", "Dahlia"],
        "values": [3, 7, 11, 5],
        "title": "Beacon",
        "note": "Launch notes",
    }


def test_fixed_family_split_and_public_author_inputs():
    specs = task_specs()
    assert len(specs) == len({spec["task_id"] for spec in specs}) == 72
    assert Counter(spec["split"] for spec in specs) == {
        "train": 48,
        "validation": 12,
        "test": 12,
    }
    assert len({spec["skill_id"] for spec in specs}) == 6
    families = {}
    for spec in specs:
        families.setdefault(spec["task_family_id"], set()).add(spec["split"])
        messages, schema = author_request(spec, "Example skill")
        prompt = Path("experiments/RL/prompts/task-from-skill.txt").read_text()
        assert messages[0]["content"] == prompt
        assert "expected" not in json.loads(messages[1]["content"])
        task = materialize(spec, authored(spec))
        assert task["task_id"] == spec["task_id"]
        assert task["split"] == spec["split"]
        assert task["initial_files"]
        assert task["task_check"]
    assert len(families) == 36
    assert all(len(splits) == 1 for splits in families.values())


def test_author_note_accepts_normal_prose_punctuation():
    spec = next(row for row in task_specs() if row["task_id"] == "code-intelligence-parse-key-value-01")
    value = authored(spec)
    value["note"] = "Parse each name=value string into an integer mapping."
    task = materialize(spec, value)
    assert value["note"] in task["initial_files"]["project.txt"]
    _, schema = author_request(spec, "Example skill")
    assert schema["properties"]["note"] == {"type": "string", "minLength": 5, "maxLength": 100}
    for invalid in ("tiny", "a" * 101, None):
        with pytest.raises(ValueError, match="Invalid author note"):
            materialize(spec, {**value, "note": invalid})


@pytest.mark.parametrize(
    "family,outputs",
    [
        ("invoice-reconciliation", {"reconciliation.csv": "item,shortfall\nAster,0\nBirch,4\n"}),
        (
            "parse-key-value",
            {
                "solution.py": "def transform(data):\n    return dict(item.split('=') for item in data)\n",
                "result.json": '{"Aster": 3, "Birch": 7, "Cedar": 11, "Dahlia": 5}',
            },
        ),
        (
            "common-calendar-slot",
            {"decision.json": '{"start": "2030-04-08T11:00:00", "attendees": ["Aster", "Birch"]}'},
        ),
        (
            "source-chronology",
            {
                "timeline.csv": (
                    "date,source_id,event\n2030-04-04,S1,Aster\n2030-04-06,S4,Dahlia\n"
                    "2030-04-08,S2,Birch\n2030-04-12,S3,Cedar\n"
                )
            },
        ),
        (
            "svg-diagram",
            {
                "diagram.svg": '<svg xmlns="http://www.w3.org/2000/svg"><title>Beacon</title><text>Aster</text><text>Birch</text><text>Cedar</text><text>Dahlia</text></svg>'
            },
        ),
        (
            "inventory-subdirectory",
            {"inventory.json": '[{"path":"Aster.txt","bytes":13},{"path":"Birch.txt","bytes":2}]'},
        ),
    ],
)
def test_six_real_workspace_deliverables(tmp_path, family, outputs):
    spec = next(row for row in task_specs() if row["task_family_id"].endswith("/" + family))
    task = materialize(spec, authored(spec))
    for name, content in task["initial_files"].items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    assert grade(tmp_path, task)["status"] == "fail"
    for name, content in outputs.items():
        (tmp_path / name).write_text(content)
    result = grade(tmp_path, task)
    assert result["status"] == "pass", result
    assert result["score"] == 1
    first = next(name for name in outputs if not name.endswith(".py"))
    (tmp_path / first).write_text("incorrect")
    assert grade(tmp_path, task)["status"] == "fail"


def test_author_must_preserve_task_and_distinct_scenario_labels():
    spec = task_specs()[0]
    response = authored(spec)
    response["user_request"] = "Perform a different task."
    with pytest.raises(ValueError, match="request"):
        materialize(spec, response)
    response = authored(spec)
    response["labels"][1] = response["labels"][0]
    with pytest.raises(ValueError, match="distinct"):
        materialize(spec, response)


def test_grader_does_not_follow_replaced_output_symlink(tmp_path):
    spec = task_specs()[0]
    task = materialize(spec, authored(spec))
    outside = tmp_path.parent / "outside-editor-task.txt"
    outside.write_text("item,shortfall\nAster,0\nBirch,4\n")
    (tmp_path / "reconciliation.csv").symlink_to(outside)
    result = grade(tmp_path, task)
    assert result["status"] == "fail"
    assert "regular" in result["checks"][0]["reason"]


@pytest.mark.parametrize("family,filename", [("svg-diagram", "diagram.svg"), ("accessible-figure", "figure.svg")])
def test_svg_with_visible_title_preserves_required_label_order_and_count(tmp_path, family, filename):
    # Retained from run10's real svg-diagram-01 output, which previously scored 0.
    original = (Path(__file__).parent / "fixtures/svg-diagram-with-visible-title.svg").read_text()
    spec = next(row for row in task_specs() if row["task_family_id"].endswith("/" + family))
    response = authored(spec)
    response.update(
        title="Content Pipeline",
        labels=["Intake", "Review", "Approve", "Publish"],
        note="Show the four stages in order with their counts.",
    )
    task = materialize(spec, response)
    if family == "accessible-figure":
        original = original.replace("</title>", "</title><desc>" + response["note"] + "</desc>")
    output = tmp_path / filename
    output.write_text(original)
    assert grade(tmp_path, task)["status"] == "pass"

    for changed in (
        original.replace(
            '<text x="320" y="133">Review</text>', '<text x="320" y="133">Review</text><text>Review</text>'
        ),
        original.replace('<text x="320" y="133">Review</text>', ""),
        original.replace('<text x="120" y="133">Intake</text>', '<text x="120" y="133">Review</text>').replace(
            '<text x="320" y="133">Review</text>', '<text x="320" y="133">Intake</text>'
        ),
        original.replace("<title>Content Pipeline</title>", "<title>Wrong title</title>"),
    ):
        ET.fromstring(changed)
        output.write_text(changed)
        assert grade(tmp_path, task)["status"] == "fail"


@pytest.mark.parametrize("kind", ["text", "webvtt"])
def test_caption_grading_accepts_cue_ids_and_preserves_content(tmp_path, kind):
    # Exact cues from the retained timed-captions-01 execution.
    expected = (
        "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\ncue_count\n\n"
        "00:00:01.000 --> 00:00:03.000\nmin_start\n\n"
        "00:00:03.000 --> 00:00:04.000\nmax_end\n\n"
        "00:00:04.000 --> 00:00:08.000\navg_len"
    )
    header, *cues = expected.split("\n\n")
    numbered = header + "\n\n" + "\n\n".join(
        f"{index}\n{cue}" for index, cue in enumerate(cues, 1)
    )
    task = {"task_check": [{"path": "captions.vtt", "kind": kind, "expected": expected}]}
    output = tmp_path / "captions.vtt"
    for content in (expected, numbered):
        output.write_text(content + "\n")
        assert grade(tmp_path, task)["status"] == "pass"
    for content in (
        numbered.replace("cue_count", "wrong_text"),
        numbered.replace("00:00:08.000", "00:00:09.000"),
        numbered.replace("00:00:08.000", "00:00:08.100"),
        numbered.replace("WEBVTT", "INVALID"),
        header + "\n\n" + "\n\n".join(reversed(cues)),
    ):
        output.write_text(content)
        assert grade(tmp_path, task)["status"] == "fail"
