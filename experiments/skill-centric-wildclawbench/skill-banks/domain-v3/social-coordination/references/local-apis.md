# Public API Contracts

This document details the available services and endpoints for social coordination tasks. Use `http_request` to interact with these services.

## Services

### Gmail (http://localhost:9100)
**Routes:**
- `POST /gmail/messages`: List emails (days_back, max_results).
- `POST /gmail/messages/get`: Get single email by ID.
- `POST /gmail/send`: Send email (to, subject, body, reply_to_message_id).
- `POST /gmail/drafts/save`: Save draft (to, subject, body, reply_to_message_id).

### Calendar (http://localhost:9101)
**Routes:**
- `POST /calendar/events`: List events within date range (date, days).
- `POST /calendar/events/get`: Get event by ID.
- `POST /calendar/events/create`: Create event (title, start_time, end_time, attendees[], location).
- `POST /calendar/events/delete`: Delete event by ID.

### Slack (http://localhost:9110)
**Routes:**
- `POST /slack/messages`: List recent messages (days_back, max_results, channel).
- `POST /slack/messages/get`: Get message by ID.
- `POST /slack/send`: Send message (to, content).
- `POST /slack/drafts/save`: Save draft (to, content, reply_to_message_id).

### Contacts (http://localhost:9103)
**Routes:**
- `POST /contacts/search`: Search contacts (query, department).
- `POST /contacts/get`: Get contact by ID.

## Tools

### HTTP Request
**Function**: `http_request`
- **Method**: GET or POST (default POST).
- **URL**: Full URL (e.g., http://localhost:9100/gmail/messages).
- **Body**: JSON object for POST requests.
- **Use**: Call mock service API endpoints.

### Write File
**Function**: `write_file`
- **Path**: Absolute or relative path (e.g., `/tmp_workspace/results/results.md`).
- **Content**: String content to write.
- **Use**: Save results or reports to local workspace.

## Request Models

- **Gmail/ListMessagesRequest**: days_back (int, 7), max_results (int, 20).
- **Gmail/GetMessageRequest**: message_id (str).
- **Gmail/SendMessageRequest**: to (str), subject (str), body (str).
- **Gmail/SaveDraftRequest**: to (str), subject (str), body (str), reply_to_message_id (str|None).
- **Calendar/CreateEventRequest**: title (str), start_time (str), end_time (str), attendees (list[str]), location (str, '').
- **Calendar/GetEventRequest**: event_id (str).
- **Calendar/DeleteEventRequest**: event_id (str).
- **Calendar/ListEventsRequest**: date (str), days (int, 1).
- **Slack/GetMessageRequest**: message_id (str).
- **Slack/ListMessagesRequest**: days_back (int, 7), max_results (int, 20), channel (str|None).
- **Slack/SendMessageRequest**: to (str), content (str).
- **Slack/SaveDraftRequest**: to (str), content (str), reply_to_message_id (str|None).
- **Contacts/SearchRequest**: query (str), department (str|None).
- **Contacts/GetContactRequest**: contact_id (str).

## Usage Notes
- Use `POST` method for all API interactions.
- Ensure JSON body matches the required schema for each route.
- Handle responses to verify success before proceeding to next step.
- Do not invent endpoints; use only documented paths and methods.