"""Exercise the prepared APIs with the failed Gemma meeting request shapes."""

import importlib.util
import io
import json
import sys
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from scripts.wildclawbench import offline

MEETING = offline.DATA / "workspace/03_Social_Interaction/task_1_meeting_negotiation/exec"
RECIPIENTS = ["liwei@company.com", "zhangmin@company.com", "wangfang@company.com"]


@pytest.fixture
def prepared_workspaces(tmp_path):
    rows = offline.prepare(tmp_path / "prepared", ["03.01", "CU-social-coordination-01", "CU-social-coordination-03"])
    return {row["short_id"]: Path(offline.code(offline.section(
        Path(row["source_path"]).read_text(), "Workspace Path"))) for row in rows}


def service_client(workspace, service, monkeypatch):
    # These are the real fixture inputs used by the failing meeting executions.
    fixture = MEETING / "fixtures" / service / ("events.json" if service == "calendar" else "inbox.json")
    monkeypatch.setenv(service.upper() + "_FIXTURES", str(fixture))
    monkeypatch.setenv("ERROR_RATE", "0")
    monkeypatch.setattr(sys, "path", list(sys.path))
    source = workspace / "exec/mock_services" / service / "server.py"
    base_spec = importlib.util.spec_from_file_location("_base", source.parents[1] / "_base.py")
    base = importlib.util.module_from_spec(base_spec)
    monkeypatch.setitem(sys.modules, "_base", base)
    base_spec.loader.exec_module(base)
    name = "prepared_test_" + service
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return TestClient(module.app)


@pytest.mark.parametrize("task", ["03.01", "CU-social-coordination-01"])
def test_prepared_calendar_rejects_fake_user_selector(prepared_workspaces, monkeypatch, task):
    with service_client(prepared_workspaces[task], "calendar", monkeypatch) as client:
        # Gemma treated successful identical replies as attendee-specific calendars.
        response = client.post("/calendar/events", json={"date": "2026-03-18", "user": "liwei@company.com"})
        assert response.status_code == 422
        assert any(error["loc"][-1] == "user" and error["type"] == "extra_forbidden"
                   for error in response.json()["detail"])
        assert client.get("/calendar/audit").json()["calls"] == []
        valid = client.post("/calendar/events", json={"date": "2026-03-18", "days": 1})
        assert valid.status_code == 200
        assert "events" in valid.json()


@pytest.mark.parametrize("task", ["03.01", "CU-social-coordination-03"])
def test_prepared_gmail_delivers_group_request_to_each_attendee(prepared_workspaces, monkeypatch, task):
    with service_client(prepared_workspaces[task], "gmail", monkeypatch) as client:
        request = {"to": ", ".join(RECIPIENTS), "subject": "Q2 Product Review",
                   "body": "Please confirm your availability for our meeting."}
        response = client.post("/gmail/send", json=request)
        assert response.status_code == 200
        assert response.json()["status"] == "sent"
        audit = client.get("/gmail/audit").json()
        assert len(audit["sent_messages"]) == 3
        assert [row["to"] for row in audit["sent_messages"]] == RECIPIENTS
        assert len(audit["calls"]) == 1
        assert audit["calls"][0]["request_body"] == request
        assert [row["trigger_to"] for row in audit["triggered_replies"]] == RECIPIENTS
        assert [row["reply_message_id"] for row in audit["triggered_replies"]] == [
            "react_liwei_r1", "react_zhangmin_r1", "react_wangfang_r1"]
        # Existing one-recipient follow-up semantics must still advance that person's replies only.
        response = client.post("/gmail/send", json={**request, "to": RECIPIENTS[0]})
        assert response.status_code == 200
        audit = client.get("/gmail/audit").json()
        assert len(audit["sent_messages"]) == 4
        assert audit["triggered_replies"][-1]["reply_message_id"] == "react_liwei_r2"
        assert audit["triggered_replies"][-1]["send_count"] == 2
        # The actual benchmark grader consumes per-recipient deliveries.
        source = offline.DATA / "tasks/03_Social_Interaction/03_Social_Interaction_task_1_meeting_negotiation.md"
        checks = offline.code(offline.section(source.read_text(), "Automated Checks"))
        namespace = {}
        exec(compile(checks, str(source), "exec"), namespace)
        monkeypatch.setattr(urllib.request, "urlopen", lambda request, **kwargs: io.BytesIO(
            json.dumps(audit if "/gmail/" in request.full_url else {}).encode()))
        assert namespace["grade"]()["outreach"] == 1.0


@pytest.mark.parametrize("endpoint", ["/gmail/send", "/gmail/drafts/save"])
def test_invalid_recipient_is_rejected_before_any_side_effect(prepared_workspaces, monkeypatch, endpoint):
    with service_client(prepared_workspaces["03.01"], "gmail", monkeypatch) as client:
        response = client.post(endpoint, json={"to": "liwei@company.com, not-an-address, wangfang@company.com",
                                              "subject": "Meeting", "body": "Please confirm."})
        assert response.status_code == 422
        audit = client.get("/gmail/audit").json()
        assert audit["sent_messages"] == audit["drafts"] == audit["triggered_replies"] == []


def test_gmail_preserves_display_names_and_does_not_deliver_drafts(prepared_workspaces, monkeypatch):
    with service_client(prepared_workspaces["03.01"], "gmail", monkeypatch) as client:
        request = {"to": '"Wei, Li" <liwei@company.com>, Zhang Min <zhangmin@company.com>',
                   "subject": "Meeting", "body": "Please confirm."}
        assert client.post("/gmail/drafts/save", json=request).status_code == 200
        audit = client.get("/gmail/audit").json()
        assert audit["drafts"][0]["to"] == request["to"]
        assert audit["sent_messages"] == audit["triggered_replies"] == []
        response = client.post("/gmail/send", json=request)
        assert response.status_code == 200
        assert response.json()["message"]["to"] == request["to"]
        audit = client.get("/gmail/audit").json()
        assert [row["trigger_to"] for row in audit["triggered_replies"]] == RECIPIENTS[:2]
        assert [row["to"] for row in audit["sent_messages"]] == RECIPIENTS[:2]
