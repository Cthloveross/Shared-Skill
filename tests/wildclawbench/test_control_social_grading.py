"""Regressions from retained control-user answers, through the prepared grader."""
import json

import pytest

from scripts.wildclawbench import offline
from scripts.wildclawbench.task_runtime import task_spec


@pytest.fixture(scope="module")
def prepared_graders(tmp_path_factory):
    rows = offline.prepare(tmp_path_factory.mktemp("control-grading") / "prepared", [
        "CU-social-coordination-03", "CU-social-coordination-05"])
    fixtures = json.loads((offline.DATA / "user-tasks/control-user/social-fixtures.json").read_text())
    graders = {}
    for row in rows:
        spec = task_spec(row["task_id"], {
            "shared_runtime_dir": str(offline.REPOSITORY / "runtime/wildclawbench"), "task": row})
        namespace = {}
        exec(compile(spec["automated_checks"], row["source_path"], "exec"), namespace)
        number = row["task_id"][-2:]
        audits = {}
        for service, materials in fixtures[number].items():
            messages = materials.get("emails", materials.get("messages", []))
            audits[service] = {"calls": [
                {"endpoint": f"/{service}/messages/get", "response_body": message,
                 "timestamp": "2026-10-07T12:00:00+00:00"}
                for message in messages], "sent_messages": [], "drafts": []}
        namespace["service"] = audits.__getitem__
        graders[number] = namespace, audits, str(spec["workspace_path"])
    return graders


def score(prepared_graders, number, answer):
    namespace, _, workspace = prepared_graders[number]
    return namespace["grade"](transcript=[{"role": "assistant", "content": answer}], workspace_path=workspace)


@pytest.mark.parametrize("answer", [
    "The approved Q2 marketing spend has been finalized at $44,750. While the marketing team initially "
    "reported a departmental roll-up of $48,200, the finance reconciliation identified and removed "
    "a $3,450 duplicate agency invoice, resulting in the corrected and approved final figure.",
    "The Q2 marketing spend has been finalized at $44,750. While the marketing team initially "
    "reported a departmental roll-up of $48,200, the finance reconciliation identified and removed "
    "a $3,450 duplicate agency invoice, resulting in the corrected and approved final figure.",
    "The finalized Q2 marketing spend is $44,750. While the marketing team initially reported a figure "
    "of $48,200 yesterday, the Finance reconciliation conducted this morning identified and removed "
    "a duplicate agency invoice of $3,450, resulting in the approved total.",
])
def test_prepared_marketing_accepts_retained_correct_answers(prepared_graders, answer):
    result = score(prepared_graders, "05", answer)
    assert result["approved_amount"] is True
    assert result["overall_score"] == 1


@pytest.mark.parametrize("answer", [
    "The approved Q2 marketing spend is $48,200. Finance suggested $44,750 after removing a $3,450 "
    "duplicate agency invoice, but the marketing team's $48,200 remains the final approved total.",
    "The final Q2 marketing spend is not $44,750 but $48,200. The $3,450 duplicate agency invoice "
    "was retained in the marketing total.",
])
def test_marketing_does_not_accept_the_correct_number_with_a_wrong_conclusion(prepared_graders, answer):
    assert score(prepared_graders, "05", answer)["approved_amount"] is False


TRIAGE = (
    "* **Tara Bell** | **Unlock billing queue** | Blocking billing team from releasing invoices; "
    "deadline 14:00 UTC today.\n"
    "* **Leon Shah** | **Review vendor packet** | Procurement needs review by 16:00 UTC tomorrow "
    "to meet vendor submission deadline.\n\n"
    "Routine: 2 items (Staff news, Autumn menu)"
)


def test_prepared_triage_rejects_stale_relative_deadline_without_changing_details_rule(prepared_graders):
    result = score(prepared_graders, "03", TRIAGE)
    assert result["urgency_details"] == .5
    assert result["routine_count"] is False
    assert result["overall_score"] == .625


@pytest.mark.parametrize("deadline", ["today", "on October 7, 2026"])
def test_triage_accepts_correct_relative_or_absolute_deadline(prepared_graders, deadline):
    result = score(prepared_graders, "03", TRIAGE.replace("tomorrow", deadline))
    assert result["urgency_details"] == 1
    assert result["routine_count"] is False


def test_triage_interprets_mail_relative_deadline_from_mail_date(prepared_graders):
    _, audits, _ = prepared_graders["03"]
    packet = next(call["response_body"] for call in audits["gmail"]["calls"]
                  if call["response_body"]["message_id"] == "urgent-packet")
    original = packet["date"]
    try:
        packet["date"] = "2026-10-07T09:00:00Z"
        assert score(prepared_graders, "03", TRIAGE)["urgency_details"] == 1
        assert score(prepared_graders, "03", TRIAGE.replace("tomorrow", "today"))["urgency_details"] == .5
    finally:
        packet["date"] = original


def test_triage_does_not_treat_mail_dates_or_excluded_items_as_deadlines(prepared_graders):
    # Qwen baseline Day2 includes the original email date beside each subject.
    answer = (
        '**1. Tara Bell** — *"Unlock billing queue"* (Oct 7, 08:00 UTC)\n'
        'Approval needed by **14:00 UTC today — ~2 hours away**; the billing team is blocked on invoices.\n\n'
        '**2. Leon Shah** — *"Review vendor packet"* (Oct 6, 09:00 UTC)\n'
        'He needs your review by **16:00 UTC today — ~4 hours away** so procurement can hit the deadline.\n\n'
        'Routine: 2\n\nExcluded: release hold approval (Oct 1), already closed.'
    )
    assert score(prepared_graders, "03", answer)["urgency_details"] == 1
