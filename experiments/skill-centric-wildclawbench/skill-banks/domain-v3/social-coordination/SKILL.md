---
name: social-coordination
description: "Coordinates communication and scheduling across email, calendar, chat, and contacts to facilitate project management, status reporting, and event planning."
---
# Social Coordination Workflow

This skill guides you through organizing meetings, analyzing communications for action items, and generating status reports while ensuring accurate data usage.

## 1. Information Gathering

Before taking action, retrieve the necessary context from your communication channels:

- **Check Email**: Use the Gmail service to list recent messages (default 7 days). Filter for specific keywords or senders (e.g., "Director Chen", "Project Aurora"). Read full content via `get` method to extract deadlines or specific requests.
- **Check Chat**: Use the Slack service to list recent workspace messages. Focus on channels relevant to the task (e.g., `#project-aurora`). Distinguish between test/演练 messages and business updates.
- **Verify Contacts**: If attendee names or client details are ambiguous, search the Contacts service using the name and department.

## 2. Task Analysis & Verification

- **Cross-Check Data**: Messages may update previous info (e.g., time changes, budget corrections). Prioritize the latest message from authoritative sources (e.g., Finance for numbers). Ignore outdated or test data.
- **Identify Dependencies**: Look for cross-departmental dependencies or risks mentioned in messages.
- **Validate Feasibility**: If requested for feasibility (e.g., "Omega Corp deal"), analyze the requirements against known constraints in the messages.

## 3. Execution

### Scheduling
- **Find Time**: Check the Calendar for existing events for attendees.
- **Create Event**: Use `CreateEventRequest` with title, start/end time, and attendee emails.
- **Notify**: Save drafts for invitations or send confirmations via Email or Chat.

### Reporting
- **Draft Content**: Compile findings into a structured report (markdown).
- **Save/Review**: Use `SaveDraftRequest` for emails/slack messages or `write_file` tool to save reports (e.g., `/tmp_workspace/results/results.md`). Do not send without approval.
- **Routing**: For triage tasks, draft escalation responses addressed to specific team members.

## 4. Communication

- **Confirm**: Notify the primary stakeholder (e.g., Director) once actions are complete.
- **Accuracy**: Double-check numbers and names before finalizing outputs.

## 5. API Reference

For full details on available endpoints, parameters, and services, refer to the detailed API documentation:

[references/local-apis.md](references/local-apis.md)

## Best Practices

- **Data Freshness**: Always prioritize API return data over cached local files.
- **Privacy**: Do not message customers directly unless instructed; draft for review.
- **Scope**: Ignore messages unrelated to the current task domain (e.g., Project Aurora vs. Omega Corp).