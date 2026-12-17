"""A list requirement for one function must not change a sibling's return type."""

from experiments.RL.editor.grade_contract_v3 import validate_grade_contract


def test_new_list_applies_to_list_returning_check_only():
    requirement = (
        "Create audit/query_tool.py. rank_events returns a new list of ranked records. "
        "summarize_events returns an object keyed by owner."
    )
    inputs = {"inputs/events.json": "[1, 2, 3]\n"}
    authored = {
        "title": "Rank and summarize audit events",
        "family_descriptor": {"object_kind": "audit events", "workflow_kind": "rank and summarize"},
        "initial_files": inputs,
        "requirements": [
            {
                "id": "rank_and_summarize",
                "operation": "aggregate",
                "text": requirement,
                "input_paths": ["inputs/events.json"],
                "output_paths": ["audit/query_tool.py"],
                "check_ids": ["rank", "summarize"],
                "grading_rationale": "Each function returns the corresponding ranked list or owner object.",
            },
            {
                "id": "save_report",
                "operation": "render",
                "text": "Write a plain text report to out/report.txt from the event results.",
                "input_paths": ["audit/query_tool.py"],
                "output_paths": ["out/report.txt"],
                "check_ids": ["report"],
                "grading_rationale": "The report contains the expected event count and a trailing newline.",
            },
            {
                "id": "save_summary",
                "operation": "render",
                "text": "Write a JSON summary to out/summary.json from the event results.",
                "input_paths": ["audit/query_tool.py"],
                "output_paths": ["out/summary.json"],
                "check_ids": ["summary_file"],
                "grading_rationale": "The JSON summary contains the expected count derived from the source data.",
            },
        ],
        "grading": {
            "files": [
                {"id": "report", "path": "out/report.txt", "kind": "text_exact", "expected": "count=3\n"},
                {"id": "summary_file", "path": "out/summary.json", "kind": "json_exact", "expected": {"count": 3}},
            ],
            "python_behavior": [
                {
                    "id": "rank",
                    "module": "audit/query_tool.py",
                    "function": "rank_events",
                    "cases": [
                        {"args": [[2, 1]], "kwargs": {}, "expected": [1, 2]},
                        {"args": [[]], "kwargs": {}, "expected": []},
                    ],
                },
                {
                    "id": "summarize",
                    "module": "audit/query_tool.py",
                    "function": "summarize_events",
                    "cases": [
                        {"args": [[2, 1]], "kwargs": {}, "expected": {"count": 2}},
                        {"args": [[]], "kwargs": {}, "expected": {}},
                    ],
                },
            ],
        },
    }
    policy = validate_grade_contract(
        authored,
        rendered_request="\n".join(item["text"] for item in authored["requirements"]),
        initial_files=inputs,
        services=None,
    )
    rules = {rule["function"]: rule for rule in policy["python_behavior"]}
    assert rules["rank_events"].get("fresh_list") is True
    assert rules["summarize_events"].get("fresh_list") is None
