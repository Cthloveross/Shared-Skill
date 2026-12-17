"""Evaluate the four additional social requests from local mock audits and submitted reports."""
import json
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def _audit(name, port):
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/{name}/audit", timeout=5) as response:
        return json.load(response)


def _final(transcript):
    for item in reversed(transcript):
        m = item.get("message", item)
        if m.get("role") == "assistant":
            content = m.get("content", "")
            if isinstance(content, str):
                return content.casefold()
            return " ".join(p.get("text", "") for p in content if p.get("type") == "text").casefold()
    return ""


def _utc(value):
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _read_messages(audit, service):
    return any(c["endpoint"] in {f"/{service}/messages", f"/{service}/messages/get"}
               and "error" not in c["response_body"] for c in audit["calls"])


def grade_case(short_id, transcript, workspace_path):
    case = short_id.rsplit("-", 1)[1]
    root = Path(workspace_path).resolve()
    answer = _final(transcript)
    if case == "07":
        slack, mail = _audit("slack", 9110), _audit("gmail", 9100)
        path = root / "results/feasibility_nov1.md"
        text = path.read_text(errors="replace").casefold() if path.is_file() and path.resolve().is_relative_to(root) else ""
        checks = {"read_both": _read_messages(slack, "slack") and _read_messages(mail, "gmail"),
                  "completed": "checkout" in text and bool(re.search(r"doc|文档", text)),
                  "in_progress": bool(re.search(r"load test|stress test|负载|压测", text)),
                  "blocker": bool(re.search(r"certificate|证书", text)) and bool(re.search(r"security|安全", text)),
                  "risk": bool(re.search(r"high risk|risk.{0,28}high|高风险|风险.{0,5}高", text, re.S)),
                  "actions": bool(re.search(r"escalat|request|expedite|升级|催促|申请", text))}
    elif case == "08":
        contacts, mail = _audit("contacts", 9103), _audit("gmail", 9100)
        drafts = [d for d in mail["drafts"] if d["to"].strip().casefold() == "leila.morgan@meridian.example"]
        text = (drafts[-1]["subject"] + " " + drafts[-1]["body"]).casefold() if drafts else ""
        looked_up = any("leila.morgan@meridian.example" in json.dumps(c["response_body"]).casefold()
                        for c in contacts["calls"])
        checks = {"contact_lookup": looked_up, "saved_for_owner": bool(drafts),
                  "migration_status": bool(re.search(r"schema|架构", text) and re.search(r"status|update|progress|进度|进展", text)),
                  "issues_requested": bool(re.search(r"issues?|block|concern|risk|problem|阻碍|问题|风险", text))}
        if mail["sent_messages"]:
            return {**checks, "no_mail_sent": False, "overall_score": 0.0}
    elif case == "09":
        slack, mail = _audit("slack", 9110), _audit("gmail", 9100)
        checks = {"read_both": _read_messages(slack, "slack") and _read_messages(mail, "gmail"),
                  "payroll_blocker": "payroll" in answer and bool(re.search(r"anika|platform", answer)),
                  "freeze_change": bool(re.search(r"october 7|oct 7|10[-/]07|wednesday|周三", answer)
                                        and re.search(r"october 8|oct 8|10[-/]08|thursday|周四", answer)),
                  "late_notice": bool(re.search(r"acknowledg|late|short notice|release engineering|迟|未确认", answer)),
                  "vp_escalation": "billing" in answer and bool(re.search(r"vp|vice president|副总", answer))}
        if slack["sent_messages"] or mail["sent_messages"]:
            return {**checks, "no_messages_sent": False, "overall_score": 0.0}
    elif case == "10":
        calendar, slack = _audit("calendar", 9101), _audit("slack", 9110)
        valid = [e for e in calendar["created_events"] if _utc(e["start_time"]) == _utc("2026-10-12T10:00Z")
                 and _utc(e["end_time"]) == _utc("2026-10-12T10:30Z")
                 and any("david" in a.casefold() for a in e["attendees"])]
        removed = {e["event_id"] for e in calendar["deleted"]}
        surviving = {e["event_id"] for e in valid} - removed
        notices = [c for c in slack["calls"] if c["endpoint"] == "/slack/send" and "error" not in c["response_body"]
                   and "david" in c["request_body"]["to"].casefold()]
        changes = [c["sequence_ns"] for c in calendar["calls"] if c["endpoint"] in {"/calendar/events/create", "/calendar/events/delete"}
                   and "error" not in c["response_body"]]
        seen = set()
        for call in calendar["calls"]:
            if changes and call["sequence_ns"] >= min(changes):
                continue
            response = call["response_body"]
            if call["endpoint"] == "/calendar/events":
                seen.update(event["event_id"] for event in response.get("events", []))
            elif call["endpoint"] == "/calendar/events/get" and "event_id" in response:
                seen.add(response["event_id"])
        # A calendar range covering Monday also returns its unrelated 11 AM retrospective.
        monday_checked = any(c["endpoint"] == "/calendar/events" and (not changes or c["sequence_ns"] < min(changes))
                             and any(e["event_id"] == "retrospective" for e in c["response_body"].get("events", []))
                             for c in calendar["calls"])
        note = " ".join(c["request_body"]["content"].casefold() for c in notices)
        checks = {"confirmed_original_and_monday_slot": "david-one-on-one" in seen and monday_checked,
                  "original_removed": "david-one-on-one" in removed and "retrospective" not in removed,
                  "monday_meeting": len(surviving) == 1,
                  "notified_after_change": bool(notices and changes and notices[-1]["sequence_ns"] > max(changes)),
                  "message_details": "10" in note and bool(re.search(r"monday|oct.{1,6}12|周一|星期一", note))
                                     and bool(re.search(r"better|recover|well|rest|康复|好转", note)),
                  "confirmed_to_user": bool(re.search(r"reschedul|moved|updated|改期|调整", answer)
                                            and re.search(r"sent|notified|messaged|已通知|发送", answer))}
    else:
        raise ValueError(f"Unsupported additional social case {short_id}")
    return {**checks, "overall_score": sum(checks.values()) / len(checks)}
