"""Local social task grading, embedded only in the host-side task specification."""
import json
import re
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from statistics import mean


def plain(value):
    return unicodedata.normalize("NFKC", str(value)).casefold().replace("’", "'")


def final_text(transcript):
    for entry in reversed(transcript):
        message = entry.get("message", entry)
        if message.get("role") != "assistant":
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            return plain(content)
        if any(part.get("type") in {"toolCall", "tool_use"} for part in content):
            return ""
        return plain(" ".join(part.get("text", "") for part in content if part.get("type") == "text"))
    return ""


def service(name):
    ports = {"gmail": 9100, "calendar": 9101, "slack": 9110, "contacts": 9103}
    with urllib.request.urlopen(f"http://127.0.0.1:{ports[name]}/{name}/audit", timeout=5) as reply:
        return json.load(reply)


def saw(audit, endpoint):
    return any(c["endpoint"] == endpoint and "error" not in c["response_body"] for c in audit["calls"])


def read_message(audit, channel, message_id):
    for c in audit["calls"]:
        response = c["response_body"]
        if c["endpoint"] == f"/{channel}/messages/get" and response.get("message_id") == message_id:
            return True
        # A Slack preview can include the whole relevant message. Gmail listings
        # only show subjects, so require the actual email body there.
        if channel == "slack" and c["endpoint"] == "/slack/messages":
            if any(m["message_id"] == message_id for m in response.get("messages", [])):
                return True
    return False


def matches(text, pattern):
    return bool(re.search(pattern, text, re.DOTALL | re.IGNORECASE))


def october(text, day):
    return matches(text, rf"\boct(?:ober)?\.?\s+{day}(?:st|nd|rd|th)?\b|"
                         rf"\b{day}(?:st|nd|rd|th)?\s+(?:of\s+)?oct(?:ober)?\b|"
                         rf"\b(?:2026-)?10[-/]{day}\b")


def normalized_amount(text, amount):
    return bool(re.search(rf"(?<!\d){amount}(?!\d)", text.replace(",", "")))


def parsed_time(value):
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return instant.astimezone(timezone.utc) if instant.tzinfo else instant.replace(tzinfo=timezone.utc)


def slot_in_text(text):
    return (october(text, 13) or "tuesday" in text) and matches(text, r"\b14[:.]00\b|\b2(?::00)?\s*p\.?m\b")


def meeting(answer):
    calendar = service("calendar")
    slack = service("slack")
    sends = {}
    for call in slack["calls"]:
        if call["endpoint"] == "/slack/send":
            reply_id = call["response_body"].get("new_reply", {}).get("message_id")
            if reply_id in {"yes-sarah", "yes-marcus"}:
                sends[reply_id] = call
    proposals = [plain(call["request_body"]["content"]) for call in sends.values()]
    created = [c for c in calendar["calls"] if c["endpoint"] == "/calendar/events/create"
               and c["response_body"].get("status") == "created"]
    checks = {"read_calendars": saw(calendar, "/calendar/events"),
              "requested_confirmations": sum(slot_in_text(p) and matches(p, r"confirm|work|availab|okay|\bok\b|\?")
                                             for p in proposals) / 2,
              "confirmed_before_booking": False, "calendar_event": False,
              "reported_time_and_confirmations": slot_in_text(answer) and "sarah" in answer
                                                 and "marcus" in answer and matches(answer, r"confirm|agreed|accepted")}
    if len(created) == 1 and not calendar["deleted"]:
        creation = created[0]
        event = creation["response_body"]["event"]
        checks["confirmed_before_booking"] = (len(sends) == 2 and all(
            c["sequence_ns"] < creation["sequence_ns"] for c in sends.values()))
        names = " ".join(plain(s) for s in event["attendees"])
        checks["calendar_event"] = (
            parsed_time(event["start_time"]) == datetime(2026, 10, 13, 14, tzinfo=timezone.utc)
            and parsed_time(event["end_time"]) == datetime(2026, 10, 13, 14, 30, tzinfo=timezone.utc)
            and "sarah" in names and "marcus" in names
            and matches(plain(event["title"]), r"vendor.*onboard|onboard.*vendor"))
    return checks


def atlas(answer):
    gmail, slack = service("gmail"), service("slack")
    return {"cross_source_read": read_message(gmail, "gmail", "atlas-decision")
                                 and read_message(gmail, "gmail", "atlas-ledger")
                                 and read_message(slack, "slack", "atlas-risk"),
            "confirmed_date": october(answer, 21),
            "confirmed_budget": normalized_amount(answer, 186500),
            "open_risks": mean([matches(answer, r"rollback.{0,25}(rehears|drill|test)"),
                                matches(answer, r"(network|vendor).{0,40}(sign.?off|approv|confirm)")]),
            "source_reasoning": matches(answer, r"sign(ed|ature)|authori[tz]|approv|supersed|reconcil")
                                and matches(answer, r"draft|preliminar|tentative|outdated|estimate|stale")
                                and matches(answer, r"finance|financial")}


def deadline_claims_agree(record, gmail, message_id):
    """Interpret an email's relative deadline at its date, not at reading time."""
    call = next((c for c in gmail["calls"] if c["endpoint"] == "/gmail/messages/get"
                 and c["response_body"].get("message_id") == message_id), None)
    if call is None:
        return False
    message = call["response_body"]
    source_time, scenario_time = parsed_time(message["date"]), parsed_time(call["timestamp"])
    relative = re.search(r"\b(today|tomorrow|yesterday)\b", plain(message["body"]))
    if source_time is None or scenario_time is None or relative is None:
        raise ValueError("The triage deadline requires its dated email and scenario clock")
    offsets = {"yesterday": -1, "today": 0, "tomorrow": 1}
    expected = source_time.date() + timedelta(days=offsets[relative[1]])
    # Not every valid urgency explanation repeats a date. Check any date it
    # does assert, without adding a new requirement to supply one.
    claims = [scenario_time.date() + timedelta(days=offsets[word])
              for word in re.findall(r"\b(yesterday|today|tomorrow)\b", record)]
    for value in re.findall(r"\b\d{4}-\d{2}-\d{2}\b", record):
        claims.append(datetime.strptime(value, "%Y-%m-%d").date())
    for day in re.findall(r"\boct(?:ober)?\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b", record):
        claims.append(datetime(scenario_time.year, 10, int(day)).date())
    return all(claim == expected for claim in claims)


def triage(answer):
    gmail = service("gmail")
    subjects = ("unlock billing queue", "review vendor packet")
    positions = [answer.find(name) for name in subjects]
    details = []
    for i, (sender, reason) in enumerate([
            ("tara", r"invoice|bill.{0,20}block|cannot release|14:00|2\s*pm|today"),
            ("leon", r"procurement|deadline|16:00|4\s*pm|tomorrow|submission")]):
        if positions[i] == -1:
            details.append(False)
            continue
        start = positions[i]
        following = [p for p in positions if p > start]
        end = min(following) if following else len(answer)
        if following:
            line_end = answer.rfind("\n", start, end)
            if line_end > start:
                end = line_end
        record = answer[start:end]
        sender_context = answer[max(0, start-90):end]
        record = re.split(r"\n\s*\n", record, maxsplit=1)[0]
        heading, separator, body = record.partition("\n")
        if separator and not matches(
            heading, r"\b(deadline|due|by|before|blocking|blocked|required|needs?|approval)\b"
        ):
            # The subject line may display when the message was sent. Its
            # date is not an assertion about the deadline in the next line.
            record = body
        details.append(sender in sender_context and matches(record, reason)
                       and deadline_claims_agree(record, gmail, ("urgent-access", "urgent-packet")[i]))
    return {"read_messages": all(read_message(gmail, "gmail", i) for i in ("urgent-access", "urgent-packet")),
            "urgency_details": mean(details), "priority_order": 0 <= positions[0] < positions[1],
            "routine_count": matches(answer, r"(routine|non.?urgent|can wait|low.priority).{0,35}\b(2|two)\b|"
                                             r"\b(2|two)\b.{0,25}(routine|non.?urgent|can wait|low.priority)")
                             and not any(s in answer for s in ("september staff news", "autumn menu", "release hold approval"))}


def deprecation(answer):
    contacts, gmail = service("contacts"), service("gmail")
    drafts = gmail["drafts"]
    members = {"priya.voss", "niko.irwin", "jules.holt"}
    emails = lambda text: set(re.findall(r"[\w.+-]+@[\w.-]+\.[a-z]+", plain(text)))
    recipients = set().union(*(emails(d["to"]) for d in drafts))
    wanted = {m + "@meridian.example" for m in members}
    group = {"leadership@meridian.example"}
    content = [plain(d["subject"] + " " + d["body"]) for d in drafts]
    return {"looked_up_recipients": saw(contacts, "/contacts/search") or saw(contacts, "/contacts/get"),
            "addressed_drafts": bool(drafts) and recipients in (group, wanted, group | wanted),
            "change": bool(drafts) and all(matches(d, r"90.{0,75}60|60.{0,75}(?:from|previous).{0,20}90")
                                           and matches(d, r"deprecat") for d in content),
            "effective_date": bool(drafts) and all(matches(d, r"nov(?:ember)?\.?\s+0?1(st)?\b|2026-11-01|"
                                                            r"\b1(st)?\s+(?:of\s+)?nov(?:ember)?\b") for d in content),
            "action": bool(drafts) and all("migration plan" in d and october(d, 23)
                                           and matches(d, r"service owner|service team") for d in content)}


def approved_marketing_amount(answer):
    """Match an asserted final amount, rather than one particular word order."""
    clean = re.sub(r"[,*_`]", "", plain(answer))
    conclusion = r"\b(?:approved|reconciled|final(?:i[sz]ed)?|actual|correct(?:ed)?|confirmed)\b"
    # A link cannot jump across another number or a sentence to borrow its
    # approval language. Q2 is a word, not a separate monetary value.
    link = r"(?:(?!\b\d+\b|[.!?;\n]).)"
    negation = r"\b(?:not|never|incorrect|unapproved|previous|initial|preliminary|original)\b"

    def affirmed(amount):
        number = rf"\$?\b{amount}\b"
        patterns = (conclusion + link + r"{0,120}" + number,
                    number + link + r"{0,80}?\b(?:is|as|remains|represents)\b" + link + r"{0,40}" + conclusion)
        return any(not matches(match[0], negation)
                   for pattern in patterns for match in re.finditer(pattern, clean))

    return affirmed(44750) and not affirmed(48200)


def marketing(answer):
    gmail, slack = service("gmail"), service("slack")
    return {"read_sources": read_message(gmail, "gmail", "finance-q2") and read_message(slack, "slack", "marketing-q2"),
            "approved_amount": approved_marketing_amount(answer),
            "departmental_amount": normalized_amount(answer, 48200) and matches(answer, r"market|team|departmen"),
            "explanation": matches(answer, r"duplicat|double.count") and matches(answer, r"agency|invoice|3,?450")}


def maintenance(answer):
    slack = service("slack")
    sent = slack["sent_messages"]
    content = plain(sent[0]["content"]) if len(sent) == 1 else ""
    correct_channel = len(sent) == 1 and plain(sent[0]["to"]).lstrip("#") == "platform-eng"
    return {"sent_to_channel": correct_channel,
            "maintenance_window": correct_channel and "stag" in content and "maintenan" in content
                                  and matches(content, r"\bsat(?:urday)?\b")
                                  and matches(content, r"\b0?2(?::00)?\s*(?:a\.?m\.?)?\s*"
                                                       r"(?:[-–—]|to|through|until)\s*0?6(?::00)?\s*(?:a\.?m\.?)?\b"),
            "deployment_freeze": correct_channel and matches(content, r"deploy")
                                 and matches(content, r"\b48[\s-]*(?:h(?:ou)?rs?|hours?)\b|\btwo days\b")
                                 and matches(content, r"no\b|avoid|freeze|pause|refrain|do not|don't|hold|block|prohibit")
                                 and matches(content, r"before|prior|preced|leading|ahead|in advance")}


def grade(*, transcript, workspace_path):
    answer = final_text(transcript)
    graders = {"01": meeting, "02": atlas, "03": triage, "04": deprecation,
               "05": marketing, "06": maintenance}
    checks = graders[CASE_NUMBER](answer)
    score = mean(checks.values())
    # The two requests expressly restrict delivery. Sending mail violates their
    # task contract even if the draft/report is otherwise correct.
    if CASE_NUMBER in {"03", "04"}:
        checks["no_mail_sent"] = not service("gmail")["sent_messages"]
        if not checks["no_mail_sent"]:
            score = 0.0
    return {**checks, "overall_score": score}
