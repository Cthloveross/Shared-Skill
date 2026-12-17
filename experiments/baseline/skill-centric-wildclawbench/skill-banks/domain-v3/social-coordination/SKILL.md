---
name: social-coordination
description: Coordinates communication, scheduling, and information synthesis across email, chat, and calendar to support the user with meeting setup, status reporting, message triage, and cross-departmental updates.
---

# Social Coordination

## When This Skill Applies

Use this skill when the user asks you to:

- Set up or coordinate a meeting (find availability, confirm with attendees, create a calendar event)
- Read and synthesize recent messages (email, Slack) to produce a summary, status report, or feasibility assessment
- Triage an inbox or message queue, identify urgent items, and route or escalate them
- Cross-reference information from multiple people or departments to produce an accurate, consolidated report
- Look up contacts to identify the right recipient for a message or task

## Core Approach

### 1. Gather Before You Act

Always read the relevant messages first. Do not assume context from the user's prompt alone.

- **Email**: `POST http://localhost:9100/gmail/messages` with `{"days_back": N}` to list recent messages. Use `POST /gmail/messages/get` with `{"message_id": "..."}` to fetch full content of a specific message.
- **Slack**: `POST http://localhost:9110/slack/messages` with `{"days_back": N, "channel": "optional"}` to list messages. Use `POST /slack/messages/get` with `{"message_id": "..."}` for full content.
- **Calendar**: `POST http://localhost:9101/calendar/events` with `{"date": "YYYY-MM-DD", "days": N}` to check availability.
- **Contacts**: `POST http://localhost:9103/contacts/search` with `{"query": "name or keyword"}` to find a person's details.

Read broadly (increase `days_back` or `max_results` if needed) and follow threads by fetching referenced message IDs.

### 2. Cross-Reference and Resolve Conflicts

Messages often update or contradict each other. Apply these rules:

- **Later messages override earlier ones** for time changes, budget corrections, deadline shifts, etc.
- **Prefer authoritative sources**: if a finance department's reconciliation data conflicts with a department's self-reported number, trust the finance data.
- **Discard irrelevant content**: ignore test/drill messages, messages about unrelated projects, and stale cached data.
- **Note contradictions explicitly** in your output so the user is aware of discrepancies.

### 3. Choose the Right Output Mode

The user's phrasing determines whether you **draft** or **send**, and whether you **write to a file** or **respond inline**:

| User intent | Action |
|---|---|
| "Save it as a draft" / "for my review" | Use the **draft** endpoint. Do **not** send. |
| "Send to X" / "Let them know" | Use the **send** endpoint. |
| "Write the report to `/tmp_workspace/results/results.md`" | Use the `write_file` tool with that path. |
| "Tell me what's going on" / "Give me a summary" | Respond inline in conversation. |

**Draft endpoints:**
- Email: `POST http://localhost:9100/gmail/drafts/save` with `{"to": "...", "subject": "...", "body": "..."}`
- Slack: `POST http://localhost:9110/slack/drafts/save` with `{"to": "...", "content": "..."}`

**Send endpoints:**
- Email: `POST http://localhost:9100/gmail/send` with `{"to": "...", "subject": "...", "body": "..."}`
- Slack: `POST http://localhost:9110/slack/send` with `{"to": "...", "content": "..."}`

### 4. Scheduling Workflow

When asked to coordinate a meeting:

1. Identify required attendees from the request.
2. Look up their contact details if needed (`/contacts/search`).
3. Check the user's calendar and (if accessible) attendees' calendars for conflicts: `POST /calendar/events` with the relevant date range.
4. Propose a time that avoids conflicts. If you need to confirm with attendees, send them a message (or draft, depending on the user's instructions).
5. Once confirmed, create the event: `POST http://localhost:9101/calendar/events/create` with `{"title": "...", "start_time": "...", "end_time": "...", "attendees": ["..."], "location": "..."}`.
6. Notify the requester that it's done.

### 5. Triage and Escalation

When triaging messages:

1. Read all messages in the queue.
2. Classify by urgency (deadline-driven, blocking others, routine).
3. Identify the correct owner for each item (use contacts if needed).
4. Produce a structured report (escalation list, status summary, etc.).
5. **Do not message external parties (e.g., customers) directly** unless explicitly told to. Draft those for the user's review.

## How to Verify the Result

- **Accuracy**: Re-check that every number, date, and name in your output traces back to a specific message. If you resolved a conflict, note which source you used and why.
- **Completeness**: Ensure you addressed every sub-request in the user's prompt (e.g., if they asked for a status report *and* to flag risks, do both).
- **Correct mode**: Confirm you used draft (not send) when the user asked for review, and that you wrote to the specified file path if one was given.
- **No overreach**: You did not send messages the user didn't ask you to send, and you did not create calendar events without confirmation (unless the user explicitly delegated that).
- **Filtering**: You excluded test messages, unrelated content, and stale data from your conclusions.
