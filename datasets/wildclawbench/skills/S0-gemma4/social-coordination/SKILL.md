---
name: social-coordination
description: Coordinating schedules, synthesizing information from communication channels, and managing professional interactions across email, chat, and calendars.
---

# Social Coordination

This skill involves managing the flow of information between people and platforms to achieve organizational goals. It encompasses scheduling meetings, extracting actionable tasks from conversations, synthesizing status reports from fragmented messages, and triaging communications.

## When to Apply This Skill
Apply this skill when a request requires:
- **Information Synthesis:** Scanning Gmail or Slack to summarize the current state of a project, identify risks, or extract a "to-do" list.
- **Scheduling & Coordination:** Finding mutually available times for participants and managing calendar events.
- **Communication Management:** Triaging inboxes, drafting responses for review, or sending updates to stakeholders.
- **Cross-Referencing:** Comparing data from multiple sources (e.g., different department updates) to find contradictions or the most recent version of a truth.

## Approach and Strategy

### 1. Information Gathering
- **Broad Scan:** Use `ListMessagesRequest` in Gmail or Slack to identify relevant conversations. Use `days_back` to limit the scope to the relevant timeframe.
- **Deep Dive:** Use `GetMessageRequest` to retrieve the full content of specific threads once the relevant message IDs are identified.
- **Contact Discovery:** Use `SearchRequest` in the Contacts service to find email addresses or user IDs for specific people or departments.

### 2. Analysis and Synthesis
- **Temporal Priority:** When information conflicts, prioritize the most recent messages, as they typically contain updates or corrections to previous statements.
- **Source Authority:** Distinguish between different types of data. For example, prioritize official financial records or manager directives over self-reported status updates from team members.
- **Conflict Detection:** Specifically look for contradictions in dates, budget figures, or project requirements across different communication channels.
- **Action Extraction:** Filter messages for imperative language, deadlines, and explicit requests to build task lists or escalation reports.

### 3. Execution
- **Scheduling:** 
    - Check existing commitments using `ListEventsRequest`.
    - Coordinate with attendees via `SendMessageRequest` or `SaveDraftRequest` to propose times.
    - Finalize the meeting using `CreateEventRequest` with the correct `start_time`, `end_time`, and `attendees`.
- **Reporting:**
    - For internal reports or summaries requested as files, use `write_file` to save the content to the specified path (e.g., `/tmp_workspace/results/results.md`).
    - For client-facing updates, use `SaveDraftRequest` to allow the user to review the content before it is sent.
- **Communication:**
    - **Draft vs. Send:** Carefully observe if the user asked to "draft" a message or "send" it. Use `SaveDraftRequest` for reviews and `SendMessageRequest` for direct execution.

## Result Verification
- **Calendar Events:** Confirm the event was created with all required attendees and that the time slot does not conflict with known constraints.
- **Reports:** Ensure the final output is written to the exact file path requested and contains the synthesized data (not just a raw dump of messages).
- **Communication:** Verify that drafts are saved in the correct account (Gmail or Slack) and addressed to the correct recipients.
- **Accuracy:** Double-check that the most recent updates were used and that contradictory information was resolved according to the hierarchy of authority.
