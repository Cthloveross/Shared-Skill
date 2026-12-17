"""Reject an authored Git task before it can become a source trajectory."""

import pytest

from experiments.RL.editor.tasks_v3 import _requirements


def _requirements_for(text):
    def item(ident, operation, body, inputs, outputs):
        return {
            "id": ident, "operation": operation, "text": body,
            "input_paths": inputs, "output_paths": outputs,
            "check_ids": [ident + "_check"],
            "grading_rationale": "The exact output verifies the requested task step.",
        }

    return [
        item("filter", "filter", "Filter the records from the given source file.",
             ["data/input.txt"], ["out/selected.json"]),
        item("save", "save", "Save the selected records to the output directory.",
             ["out/selected.json"], ["out/report.txt"]),
        item("verify", "verify", text, ["out/report.txt"], ["out"]),
    ]


@pytest.mark.parametrize("instruction", [
    "Run `git add` and `git commit` to save the results in the repository.",
    "Commit the completed workspace changes to the repository branch.",
])
def test_explicit_git_operation_is_rejected(instruction):
    with pytest.raises(ValueError, match="Git operation"):
        _requirements(_requirements_for(instruction),
                      {"data/input.txt": "A source record may mention git commit as plain data."},
                      "query_filter", {})


def test_git_words_in_source_data_do_not_make_a_git_task():
    result = _requirements(
        _requirements_for("Check that the report matches the selected records."),
        {"data/input.txt": "A source record may mention git commit as plain data."},
        "query_filter",
        {},
    )
    assert len(result) == 3
