"""A real calendar event's attendee array must satisfy authored fragments."""

from experiments.RL.editor.runtime_v2 import GRADER


def test_calendar_attendee_array_is_checked_as_text_elements():
    namespace = {"__name__": "rl_grader_test"}
    exec(GRADER, namespace)
    event = {
        "end_time": "2025-06-19T17:30:00",
        "location": "Harborlight Hall",
        "attendees": [
            "maya.chen@harborlight.org",
            "jonah.reed@harborlight.org",
            "priya.nair@harborlight.org",
        ],
    }
    fragments = {
        "end_time": ["2025-06-19T17:30:00"],
        "location": ["Harborlight Hall"],
        "attendees": [
            "maya.chen@harborlight.org",
            "jonah.reed@harborlight.org",
            "priya.nair@harborlight.org",
        ],
    }
    assert namespace["_text_contains"](event, fragments)
    assert not namespace["_text_contains"](event, {"attendees": ["nobody@example.org"]})
