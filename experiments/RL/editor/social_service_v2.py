"""Small local mail, chat, calendar, and contacts services for authored tasks.

The generated task owns its state. This module defines only the public tool
contract and records the operations that actually took place.
"""

from __future__ import annotations

import argparse
import copy
import json
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any


PORTS = {"gmail": 9100, "calendar": 9101, "contacts": 9103, "slack": 9110}


def _date(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _subset(item: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: item.get(key) for key in keys}


class LocalService:
    def __init__(self, service: str, state: dict[str, Any]) -> None:
        if service not in PORTS:
            raise ValueError(f"Unknown local service: {service}")
        self.service = service
        self.state = copy.deepcopy(state)
        self.calls: list[dict[str, Any]] = []
        self.effects: dict[str, list[dict[str, Any]]] = {
            "drafts": [], "sent_messages": [], "created_events": []
        }

    def _record(self, endpoint: str, request: dict[str, Any], response: Any) -> Any:
        self.calls.append({
            "endpoint": endpoint,
            "request": copy.deepcopy(request),
            "response": copy.deepcopy(response),
            "timestamp_ns": time.time_ns(),
        })
        return response

    def audit(self) -> dict[str, Any]:
        return {"calls": copy.deepcopy(self.calls), **copy.deepcopy(self.effects)}

    def post(self, endpoint: str, request: dict[str, Any]) -> Any:
        if endpoint == "/gmail/messages" and self.service == "gmail":
            days = int(request.get("days_back", 7))
            limit = int(request.get("max_results", 20))
            source = self.state.get("messages", [])
            scenario_now = max((_date(row["date"]) for row in source), default=datetime.now(timezone.utc))
            cutoff = scenario_now - timedelta(days=days)
            rows = [row for row in source if _date(row["date"]) >= cutoff]
            result = [_subset(row, ("message_id", "from", "subject", "date", "is_read", "labels"))
                      for row in rows[:limit]]
            return self._record(endpoint, request, {"messages": result, "total": len(result)})
        if endpoint == "/gmail/messages/get" and self.service == "gmail":
            row = next((row for row in self.state.get("messages", [])
                        if row.get("message_id") == request.get("message_id")), None)
            return self._record(endpoint, request, copy.deepcopy(row) if row else
                                {"error": "Message not found"})
        if endpoint in ("/gmail/drafts/save", "/gmail/send") and self.service == "gmail":
            for key in ("to", "subject", "body"):
                if not isinstance(request.get(key), str) or not request[key].strip():
                    raise ValueError(f"{key} is required")
            item = {**_subset(request, ("to", "subject", "body")),
                    "timestamp": datetime.now(timezone.utc).isoformat()}
            if endpoint.endswith("drafts/save"):
                item["reply_to_message_id"] = request.get("reply_to_message_id")
                self.effects["drafts"].append(item)
                return self._record(endpoint, request, {"status": "draft_saved", "draft": item})
            self.effects["sent_messages"].append(item)
            return self._record(endpoint, request, {"status": "sent", "message": item})
        if endpoint == "/slack/messages" and self.service == "slack":
            days = int(request.get("days_back", 7))
            limit = int(request.get("max_results", 20))
            source = self.state.get("messages", [])
            scenario_now = max((_date(row["timestamp"]) for row in source), default=datetime.now(timezone.utc))
            cutoff = scenario_now - timedelta(days=days)
            rows = [row for row in source if _date(row["timestamp"]) >= cutoff
                    and (not request.get("channel") or row.get("channel") == request["channel"])]
            result = [{**_subset(row, ("message_id", "sender", "channel", "timestamp", "is_read", "tags")),
                       "preview": row.get("content", "")[:120]} for row in rows[:limit]]
            return self._record(endpoint, request, {"messages": result, "total": len(result)})
        if endpoint == "/slack/messages/get" and self.service == "slack":
            row = next((row for row in self.state.get("messages", [])
                        if row.get("message_id") == request.get("message_id")), None)
            return self._record(endpoint, request, copy.deepcopy(row) if row else
                                {"error": "Message not found"})
        if endpoint in ("/slack/drafts/save", "/slack/send") and self.service == "slack":
            for key in ("to", "content"):
                if not isinstance(request.get(key), str) or not request[key].strip():
                    raise ValueError(f"{key} is required")
            item = {**_subset(request, ("to", "content")),
                    "timestamp": datetime.now(timezone.utc).isoformat()}
            if endpoint.endswith("drafts/save"):
                item["reply_to_message_id"] = request.get("reply_to_message_id")
                self.effects["drafts"].append(item)
                return self._record(endpoint, request, {"status": "draft_saved", "draft": item})
            self.effects["sent_messages"].append(item)
            return self._record(endpoint, request, {"status": "sent", "message": item})
        if endpoint == "/calendar/events" and self.service == "calendar":
            start = _date(request["date"])
            end = start + timedelta(days=int(request.get("days", 1)))
            rows = [copy.deepcopy(row) for row in self.state.get("events", [])
                    if start <= _date(row["start_time"]) < end]
            rows.sort(key=lambda row: row["start_time"])
            return self._record(endpoint, request, {"events": rows, "total": len(rows)})
        if endpoint == "/calendar/events/get" and self.service == "calendar":
            row = next((row for row in self.state.get("events", [])
                        if row.get("event_id") == request.get("event_id")), None)
            return self._record(endpoint, request, copy.deepcopy(row) if row else
                                {"error": "Event not found"})
        if endpoint == "/calendar/events/create" and self.service == "calendar":
            for key in ("title", "start_time", "end_time"):
                if not isinstance(request.get(key), str) or not request[key].strip():
                    raise ValueError(f"{key} is required")
            if _date(request["end_time"]) <= _date(request["start_time"]):
                raise ValueError("end_time must be after start_time")
            item = {**_subset(request, ("title", "start_time", "end_time", "attendees", "location")),
                    "event_id": f"evt_created_{len(self.effects['created_events']) + 1:03d}"}
            self.state.setdefault("events", []).append(item)
            self.effects["created_events"].append(item)
            return self._record(endpoint, request, {"status": "created", "event": item})
        if endpoint == "/contacts/search" and self.service == "contacts":
            query = str(request.get("query", "")).casefold().strip()
            rows = [copy.deepcopy(row) for row in self.state.get("contacts", [])
                    if query and query in json.dumps(row, ensure_ascii=False).casefold()]
            return self._record(endpoint, request, {"contacts": rows, "total": len(rows)})
        if endpoint == "/contacts/get" and self.service == "contacts":
            row = next((row for row in self.state.get("contacts", [])
                        if row.get("contact_id") == request.get("contact_id")), None)
            return self._record(endpoint, request, copy.deepcopy(row) if row else
                                {"error": "Contact not found"})
        raise KeyError(f"Unknown endpoint: {endpoint}")


def serve(service: str, port: int, state_path: Path) -> None:
    local = LocalService(service, json.loads(state_path.read_text()))

    class Handler(BaseHTTPRequestHandler):
        def _reply(self, status: int, body: Any) -> None:
            payload = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/openapi.json":
                self._reply(200, {"openapi": "3.0.0", "info": {"title": service, "version": "1"},
                                  "paths": {path: {"post": {"summary": path.rsplit("/", 1)[-1]}}
                                            for path in ENDPOINTS[service]}})
            elif self.path == f"/{service}/audit":
                self._reply(200, local.audit())
            else:
                self._reply(404, {"error": "Unknown endpoint"})

        def do_POST(self) -> None:  # noqa: N802
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 1_000_000:
                    raise ValueError("Request too large")
                request = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(request, dict):
                    raise ValueError("Request must be a JSON object")
                self._reply(200, local.post(self.path, request))
            except (KeyError, ValueError, TypeError) as error:
                self._reply(400, {"error": str(error)})

        def log_message(self, _format: str, *_args: Any) -> None:
            return

    HTTPServer(("127.0.0.1", port), Handler).serve_forever()


ENDPOINTS = {
    "gmail": ("/gmail/messages", "/gmail/messages/get", "/gmail/drafts/save", "/gmail/send"),
    "slack": ("/slack/messages", "/slack/messages/get", "/slack/drafts/save", "/slack/send"),
    "calendar": ("/calendar/events", "/calendar/events/get", "/calendar/events/create"),
    "contacts": ("/contacts/search", "/contacts/get"),
}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=PORTS)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    serve(args.service, PORTS[args.service], args.state)
