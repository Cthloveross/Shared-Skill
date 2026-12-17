"""A requested cleanup is an observable output when its absence is graded."""

import copy

import pytest

from experiments.RL.editor.grade_contract_v3 import validate_grade_contract
from experiments.RL.editor.tasks_v3 import _response_schema, followup_slots, materialize_v3


def _task():
    requirements = [
        {
            "id": "write_report", "operation": "render",
            "text": "Write the requested result to out/report.txt using the input file.",
            "input_paths": ["data/input.txt"], "output_paths": ["out/report.txt"],
            "check_ids": ["report_check"],
            "grading_rationale": "The exact report content checks the requested result.",
        },
        {
            "id": "remove_tmp", "operation": "organize",
            "text": "Remove the temporary tmp directory and all of its contents.",
            "input_paths": ["tmp/scratch.txt"], "output_paths": ["tmp"],
            "check_ids": ["tmp_absent"],
            "grading_rationale": "The absent path check confirms cleanup actually happened.",
        },
        {
            "id": "verify_directory", "operation": "verify",
            "text": "Keep exactly the requested report in the out directory.",
            "input_paths": ["out/report.txt"], "output_paths": ["out"],
            "check_ids": ["out_exact"],
            "grading_rationale": "The directory check rejects extra delivered files.",
        },
    ]
    return {
        "title": "Scoped report and cleanup",
        "family_descriptor": {"object_kind": "file report", "workflow_kind": "render and clean"},
        "requirements": requirements,
        "initial_files": {"data/input.txt": "source record", "tmp/scratch.txt": "temporary record"},
        "grading": {
            "files": [
                {"id": "report_check", "path": "out/report.txt", "kind": "text_exact", "expected": "done\n"},
                {"id": "tmp_absent", "path": "tmp", "kind": "absent"},
                {"id": "out_exact", "path": "out", "kind": "directory_exact", "expected": ["report.txt"]},
            ],
            "python_behavior": [], "calls": [], "effects": [], "absent_effects": [],
        },
    }


def _validate(task):
    return validate_grade_contract(
        task,
        rendered_request="\n".join(item["text"] for item in task["requirements"]),
        initial_files=task["initial_files"], services=None,
    )


def test_requested_deletion_is_covered_by_absent_check():
    policy = _validate(_task())
    assert any(item["kind"] == "absent" and item["path"] == "tmp" for item in policy["files"])


def test_materialize_explicit_cleanup_of_preexisting_file():
    task = _task()
    task["requirements"][1].update(operation="update", output_paths=["tmp/scratch.txt"],
                                    text="Remove the obsolete tmp/scratch.txt file.")
    task["grading"]["files"][1]["path"] = "tmp/scratch.txt"
    result = materialize_v3(followup_slots()[0], task)
    assert result["task_check"]["files"][1] == {"path": "tmp/scratch.txt", "kind": "absent"}


def test_descriptive_workflow_family_is_not_rejected_as_missing():
    task = _task()
    workflow = "reconcile certificate revisions, correct measured drift, assemble evidence, and verify every saved deliverable against the source records"
    assert 120 < len(workflow) <= 200
    task["family_descriptor"]["workflow_kind"] = workflow
    assert _response_schema(False)["properties"]["family_descriptor"]["properties"]["workflow_kind"]["maxLength"] >= len(workflow)
    assert materialize_v3(followup_slots()[0], task)["family_descriptor"]["workflow_kind"] == workflow


def test_existing_exact_directory_check_can_bind_unchecked_verify_step():
    task = _task()
    task["requirements"][2]["check_ids"] = []
    result = materialize_v3(followup_slots()[0], task)
    assert result["authored_requirements"][2]["check_ids"] == ["out_exact"]
    assert result["task_check"]["files"][2] == {
        "path": "out", "kind": "directory_exact", "expected": ["report.txt"]
    }


def test_scoped_update_of_starting_text_file_with_exact_check():
    task = _task()
    task["requirements"][1].update(
        operation="update",
        text="Update data/input.txt in place to contain the corrected source record.",
        input_paths=["data/input.txt"], output_paths=["data/input.txt"],
    )
    task["grading"]["files"][1] = {
        "id": "tmp_absent", "path": "data/input.txt", "kind": "text_exact",
        "expected": "corrected source record\n",
    }
    result = materialize_v3(followup_slots()[0], task)
    assert result["task_check"]["files"][1]["path"] == "data/input.txt"


def test_absence_check_with_no_declared_output_is_allowed():
    task = _task()
    task["requirements"][1]["output_paths"] = []
    policy = _validate(task)
    assert any(item["kind"] == "absent" and item["path"] == "tmp" for item in policy["files"])


def test_unrequested_checked_file_is_still_rejected():
    task = copy.deepcopy(_task())
    task["requirements"][2]["check_ids"].append("extra")
    task["grading"]["files"].append({
        "id": "extra", "path": "unrequested.txt", "kind": "text_exact", "expected": "unrequested\n",
    })
    with pytest.raises(ValueError, match="Declared outputs"):
        _validate(task)


@pytest.mark.parametrize("expected,inputs,eligible", [
    ("source record", ["data/input.txt"], True),
    ("changed record", ["data/input.txt"], False),
    ("source record", ["tmp/scratch.txt"], False),
])
def test_preserved_input_grade_requires_exact_bound_initial_content(expected, inputs, eligible):
    task = _task()
    task["requirements"].append({
        "id": "preserve_original", "operation": "verify",
        "text": "Keep the specified original file exactly as provided.",
        "input_paths": inputs, "output_paths": [], "check_ids": ["input_exact"],
        "grading_rationale": "Compare the original file with its exact starting content.",
    })
    task["grading"]["files"].append({"id": "input_exact", "path": "data/input.txt",
                                     "kind": "text_exact", "expected": expected})
    if eligible:
        assert _validate(task)["files"][-1]["expected"] == expected
    else:
        with pytest.raises(ValueError, match="Declared outputs"):
            _validate(task)


@pytest.mark.parametrize("directory_clause,expected,eligible", [
    ("The out/ directory must contain only report.txt.", ["report.txt"], True),
    ("The out/ directory must contain only report.txt.", ["report.txt", "unrequested.txt"], False),
    ("Use the contents of out/report.txt.", ["report.txt"], False),
])
def test_directory_check_for_its_declared_child_outputs(directory_clause, expected, eligible):
    task = _task()
    report = task["requirements"][0]
    report["text"] += " " + directory_clause
    report["check_ids"].append("out_exact")
    task["grading"]["files"][2]["expected"] = expected
    later = task["requirements"][2]
    later.update(text="Write a verification note after reading the report.",
                 output_paths=["note.txt"], check_ids=["note_check"])
    task["grading"]["files"].append({"id":"note_check","path":"note.txt","kind":"text_exact","expected":"ok"})
    if eligible:
        assert _validate(task)["files"][2]["path"] == "out"
    else:
        with pytest.raises(ValueError, match="Declared outputs"):
            _validate(task)
