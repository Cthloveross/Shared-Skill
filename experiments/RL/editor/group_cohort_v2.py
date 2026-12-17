"""Author six independent social validation tasks with the existing DS prompt.

This cohort is for group-level publication. It never reads controlled-user
benchmark cases, and it does not change the source-task or writer prompts.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import time
from datetime import timedelta
from pathlib import Path, PurePosixPath

from experiments.RL.common.runtime import ROOT, runtime, save
from scripts.wildclawbench.paid_judge import credential

from . import tasks_v2 as tasks
from .deepseek_source import source_service
from .runtime_v2 import execute_v2
from .train import wall_budget

SKILL = "social-coordination"
SOURCE_CONFIG = ROOT / "experiments/RL/configs/legacy/source-config-v2.json"
WALL_SECONDS = 14_400
GOALS = (
    ("channel-owner-divergence", "Compare the latest relevant Gmail and Slack owners and report whether they agree.",
     ("read_channels", "select_latest_per_channel", "compare_owners", "report_divergence")),
    ("approval-sequence-audit", "Identify the latest role request and approval across channels, check their time order and the approver's contact role.",
     ("read_channels", "select_request_and_approval", "verify_order_and_role", "report_authorization")),
    ("reminder-window-conflicts", "Check whether existing calendar events for the current owner overlap the case reminder window.",
     ("resolve_current_owner", "derive_reminder_window", "compare_calendar_events", "report_conflicts")),
    ("coordinator-handoff-draft", "Resolve the current case owner and save a Gmail handoff draft to the case coordinator.",
     ("resolve_current_owner", "lookup_coordinator", "draft_coordinator_handoff", "record_delivery")),
    ("pending-approval-draft", "If the latest case approval is not granted, find the required approver by contact role and save a request draft.",
     ("select_latest_approval", "find_required_approver", "draft_approval_request", "record_pending_state")),
    ("cross-channel-lag", "Compare the latest relevant Gmail and Slack timestamps and report the update lag and older channel.",
     ("select_latest_per_channel", "compare_timestamps", "compute_lag_minutes", "report_lag")),
)


def specs() -> list[dict]:
    result = []
    for number, (goal, _, steps) in enumerate(GOALS, 1):
        inputs = ["gmail.list_messages", "gmail.get_message", "slack.list_messages",
                  "slack.get_message", "contacts.search"]
        if number == 3:
            inputs.append("calendar.list_events")
        actions = ["gmail.save_draft"] if number in {4, 5} else []
        output = f"file.write:deliverables/{goal}.json"
        derives = [f"derive.{step}" for step in steps]
        nodes = [*inputs, *derives, *actions, output]
        edges = [[node, derives[0]] for node in inputs]
        edges += [[left, right] for left, right in zip(derives, derives[1:])]
        edges += [[derives[-1], node] for node in actions or [output]]
        edges += [[node, output] for node in actions]
        edges += [["gmail.list_messages", "gmail.get_message"],
                  ["slack.list_messages", "slack.get_message"]]
        result.append({"task_id": f"social-group-validation-{number:02d}",
                       "skill_id": SKILL, "task_family_id": f"{SKILL}/{goal}",
                       "split": "validation", "goal_id": goal,
                       "tool_dependencies": {"nodes": nodes, "edges": edges},
                       "scenario_seed": 100 + number})
    return result


def author_request(spec: dict, skill_text: str) -> tuple[list[dict], dict]:
    """Reuse the exact existing prompt/schema and substitute only this task spec."""
    if spec not in specs():
        raise ValueError("Unknown group validation task specification")
    base = next(row for row in tasks.followup_specs()
                if row["skill_id"] == SKILL and row["split"] == "validation")
    messages, schema = tasks.author_request_v2(base, skill_text)
    public = json.loads(messages[1]["content"])
    task_spec = public["task_specification"]
    number = spec["scenario_seed"] - 100
    task_spec.update(goal_id=spec["goal_id"], goal_description=GOALS[number - 1][1],
                     tool_dependencies=spec["tool_dependencies"],
                     scenario_seed=spec["scenario_seed"],
                     deliverables=[f"deliverables/{spec['goal_id']}.json"])
    messages[1]["content"] = json.dumps(public, ensure_ascii=False)
    return messages, schema


def _observations(files: dict, services: dict) -> tuple[dict, dict, list[dict], dict]:
    """Validate the shared service schema without borrowing a source goal mode."""
    case = tasks._read_json(files, "context/case.json")
    policy = tasks._read_json(files, "context/policy.json")
    if (not isinstance(case, dict) or not {"case_id", "requester", "requested_role",
                                           "coordinator", "due_at"} <= case.keys()
            or not isinstance(policy, dict) or not {"required_approver_role",
                                                       "reminder_minutes"} <= policy.keys()):
        raise ValueError("Social case or policy fields are incomplete")
    tasks._datetime(case["due_at"])
    if type(policy["reminder_minutes"]) is not int or not 5 <= policy["reminder_minutes"] <= 1440:
        raise ValueError("Invalid reminder interval")
    if not isinstance(services, dict) or set(services) != {"gmail", "slack", "calendar", "contacts"}:
        raise ValueError("Four isolated social service states are required")
    gmail = tasks._rows(services["gmail"].get("messages"), 3,
                        {"message_id", "from", "subject", "date", "body", "is_read", "labels"},
                        "Gmail messages")
    slack = tasks._rows(services["slack"].get("messages"), 3,
                        {"message_id", "channel", "from", "timestamp", "content"},
                        "Slack messages")
    contacts = tasks._rows(services["contacts"].get("contacts"), 3,
                           {"contact_id", "name", "email", "department", "title"}, "Contacts")
    if not isinstance(services["calendar"].get("events"), list):
        raise ValueError("Calendar events must be an array")
    people = {row["name"]: row for row in contacts}
    if (len(people) != len(contacts)
            or any(name not in people for name in (case["requester"], case["coordinator"]))):
        raise ValueError("Social contacts must include requester and coordinator")
    rows = []
    for channel, messages, content, clock in (
        ("gmail", gmail, "body", "date"),
        ("slack", slack, "content", "timestamp"),
    ):
        for message in messages:
            tasks._datetime(message[clock])
            if tasks._field(message[content], "Case") == case["case_id"]:
                rows.append({"channel": channel, "id": message["message_id"],
                             "at": message[clock], "owner": tasks._field(message[content], "Owner"),
                             "status": tasks._field(message[content], "Status"),
                             "role": tasks._field(message[content], "Role"),
                             "approval": tasks._field(message[content], "Approval")})
    if (len(rows) < 4 or {row["channel"] for row in rows} != {"gmail", "slack"}
            or not any(row["owner"] in people and row["status"] in {"open", "resolved"}
                       for row in rows)):
        raise ValueError("Social case lacks cross-channel evidence and a known owner")
    if not all(services[name].get(field, []) == [] for name, field in
               (("gmail", "drafts"), ("gmail", "sent_messages"),
                ("slack", "drafts"), ("slack", "sent_messages"))):
        raise ValueError("Group validation starts without prior outbound state")
    return case, policy, rows, people


def reference(spec: dict, files: dict, services: dict) -> dict:
    case, policy, rows, people = _observations(files, services)
    mode = spec["scenario_seed"] - 100
    if spec not in specs() or mode not in range(1, 7):
        raise ValueError("Unknown group validation goal")
    by_channel = {name: max((row for row in rows if row["channel"] == name and
                             row["owner"] and row["status"] in {"open", "resolved"}),
                            key=lambda row: (row["at"], row["id"]), default=None)
                  for name in ("gmail", "slack")}
    if any(item is None for item in by_channel.values()):
        raise ValueError("Each channel needs a dated current-owner observation")
    latest = max((row for row in rows if row["owner"] and row["status"] in {"open", "resolved"}),
                 key=lambda row: (row["at"], row["id"]))
    if latest["owner"] not in people:
        raise ValueError("Latest owner is absent from Contacts")
    evidence_ids = sorted(row["id"] for row in rows)
    result: dict
    draft_to = None
    if mode == 1:
        result = {"case_id": case["case_id"], "gmail_owner": by_channel["gmail"]["owner"],
                  "slack_owner": by_channel["slack"]["owner"],
                  "owners_agree": by_channel["gmail"]["owner"] == by_channel["slack"]["owner"],
                  "evidence_ids": evidence_ids}
    elif mode == 2:
        request = max((row for row in rows if row["role"]),
                      key=lambda row: (row["at"], row["id"]), default=None)
        approval = max((row for row in rows if row["approval"] in {"approved", "denied"}),
                       key=lambda row: (row["at"], row["id"]), default=None)
        if request is None or approval is None or approval["owner"] not in people:
            raise ValueError("Approval audit needs a request and a known approver")
        ordered = (tasks._datetime(request["at"]), request["id"]) < (
            tasks._datetime(approval["at"]), approval["id"])
        valid_role = people[approval["owner"]]["title"] == policy["required_approver_role"]
        result = {"case_id": case["case_id"], "request_id": request["id"],
                  "approval_id": approval["id"], "approval_after_request": ordered,
                  "approver_role_valid": valid_role,
                  "authorized": ordered and valid_role and approval["approval"] == "approved"
                  and request["role"] == case["requested_role"],
                  "evidence_ids": evidence_ids}
    elif mode == 3:
        due = tasks._datetime(case["due_at"])
        start = due - timedelta(minutes=policy["reminder_minutes"])
        owner_email = people[latest["owner"]]["email"]
        conflicts = []
        for event in services["calendar"]["events"]:
            if (not {"event_id", "start_time", "end_time", "attendees"} <= event.keys()
                    or not isinstance(event["attendees"], list)):
                raise ValueError("Calendar event is incomplete")
            before, after = tasks._datetime(event["start_time"]), tasks._datetime(event["end_time"])
            if owner_email in event["attendees"] and before < due and after > start:
                conflicts.append(event["event_id"])
        result = {"case_id": case["case_id"], "owner": latest["owner"],
                  "reminder_start": start.isoformat(), "reminder_end": due.isoformat(),
                  "conflicting_event_ids": sorted(conflicts), "evidence_ids": evidence_ids}
    elif mode == 4:
        draft_to = people[case["coordinator"]]["email"]
        result = {"case_id": case["case_id"], "owner": latest["owner"],
                  "status": latest["status"], "draft_to": draft_to,
                  "evidence_ids": evidence_ids}
    elif mode == 5:
        approval = max((row for row in rows if row["approval"] in {"approved", "denied"}),
                       key=lambda row: (row["at"], row["id"]), default=None)
        if approval and approval["approval"] == "approved":
            raise ValueError("Pending-approval task requires a missing or denied latest approval")
        approvers = sorted((row for row in people.values()
                            if row["title"] == policy["required_approver_role"]),
                           key=lambda row: (row["name"], row["email"]))
        if not approvers:
            raise ValueError("Required approver contact is missing")
        draft_to = approvers[0]["email"]
        result = {"case_id": case["case_id"], "approval_state":
                  approval["approval"] if approval else "missing",
                  "approver": approvers[0]["name"], "draft_to": draft_to,
                  "evidence_ids": evidence_ids}
    else:
        gmail = tasks._datetime(by_channel["gmail"]["at"])
        slack = tasks._datetime(by_channel["slack"]["at"])
        lag = int(abs((gmail - slack).total_seconds()) // 60)
        result = {"case_id": case["case_id"], "gmail_latest_id": by_channel["gmail"]["id"],
                  "slack_latest_id": by_channel["slack"]["id"],
                  "lag_minutes": lag,
                  "older_channel": "gmail" if gmail < slack else "slack" if slack < gmail else "neither",
                  "evidence_ids": evidence_ids}
    extra = {"calls": [{"service": "gmail", "endpoint": "/gmail/messages"},
                       {"service": "gmail", "endpoint": "/gmail/messages/get"},
                       {"service": "slack", "endpoint": "/slack/messages"},
                       {"service": "slack", "endpoint": "/slack/messages/get"},
                       {"service": "contacts", "endpoint": "/contacts/search"}],
             "effects": [],
             "absent_effects": [{"service": "gmail", "collection": "sent_messages"},
                                {"service": "slack", "collection": "sent_messages"},
                                {"service": "calendar", "collection": "created_events"}]}
    if mode == 3:
        extra["calls"].append({"service": "calendar", "endpoint": "/calendar/events"})
    if draft_to:
        extra["effects"].append({"service": "gmail", "collection": "drafts",
                                 "match_subset": {"to": draft_to},
                                 "contains": {"body": [case["case_id"]]}})
    else:
        extra["absent_effects"].append({"service": "gmail", "collection": "drafts"})
    return tasks._checks(spec, result, [case["case_id"]], extra)


def output_schema(spec: dict) -> dict:
    """Fixed answer-free field names and types for each registered goal."""
    common = {"case_id": "string", "evidence_ids": "string_array"}
    fields = {
        101: {"gmail_owner": "string", "slack_owner": "string", "owners_agree": "boolean"},
        102: {"request_id": "string", "approval_id": "string",
              "approval_after_request": "boolean", "approver_role_valid": "boolean",
              "authorized": "boolean"},
        103: {"owner": "string", "reminder_start": "string", "reminder_end": "string",
              "conflicting_event_ids": "string_array"},
        104: {"owner": "string", "status": "string", "draft_to": "string"},
        105: {"approval_state": "string", "approver": "string", "draft_to": "string"},
        106: {"gmail_latest_id": "string", "slack_latest_id": "string",
              "lag_minutes": "integer", "older_channel": "string"},
    }[spec["scenario_seed"]]
    properties = {name: ({"type": "array", "items": {"type": "string"}}
                         if kind == "string_array" else {"type": kind})
                  for name, kind in {**common, **fields}.items()}
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


def materialize(spec: dict, authored: dict) -> dict:
    if spec not in specs() or not isinstance(authored, dict) or set(authored) != {
        "user_request", "initial_files", "services"
    }:
        raise ValueError("Group author response differs from the registered specification")
    request, files, services = authored["user_request"], authored["initial_files"], authored["services"]
    if not isinstance(request, str) or not 120 <= len(request.strip()) <= 4000:
        raise ValueError("Group task request is not substantive prose")
    if (not isinstance(files, dict) or not set(tasks.INPUTS[SKILL]) <= files.keys()
            or not 3 <= len(files) <= 14 or not isinstance(services, dict)):
        raise ValueError("Group task is missing its social state")
    for name, content in files.items():
        path = PurePosixPath(name)
        if (not isinstance(name, str) or path.is_absolute() or ".." in path.parts or
                not path.parts or path.parts[0] in {"skills", "tools", "deliverables"} or
                not isinstance(content, str) or not 10 <= len(content) <= 12000):
            raise ValueError("Initial file path or content is invalid")
    output = f"deliverables/{spec['goal_id']}.json"
    if tasks.CONTRACT_PATH not in request or tasks.CONTRACT_PATH in files or output not in request:
        raise ValueError("Group task request must name its contract and output")
    if len(re.findall(r"\b(?:read|inspect|compare|cross.check|reconcile|verify|analyze|create|write|save|update)\b",
                      request, flags=re.I)) < 3:
        raise ValueError("Group task request must describe multiple actions")
    required_words = {
        101: ("gmail", "slack", "owner"),
        102: ("request", "approval", "role"),
        103: ("calendar", "reminder", "conflict"),
        104: ("draft", "coordinator"),
        105: ("draft", "approv"),
        106: ("gmail", "slack", "lag"),
    }[spec["scenario_seed"]]
    if any(word not in request.casefold() for word in required_words):
        raise ValueError("Request does not name the assigned social decision")
    if set(services) != {"gmail", "slack", "calendar", "contacts"}:
        raise ValueError("Four local social service states are required")
    checks = reference(spec, files, services)
    expected = checks["files"][0]["expected"]
    schema = output_schema(spec)
    if set(expected) != set(schema["properties"]):
        raise ValueError("Group reference keys differ from its fixed output schema")
    decision_rules = {
        101: ["Find each channel's latest relevant dated status update separately; compare the owners."],
        102: ["Use the latest role request and latest approval; approval_after_request requires a later timestamp or same-timestamp later message ID.",
              "authorized requires approved, correct requested role, correct approver contact title, and correct order."],
        103: ["The reminder window ends at case.due_at and starts policy.reminder_minutes earlier.",
              "A conflicting event includes the current owner's email in attendees and overlaps that window."],
        104: ["Resolve the current owner, then address the Gmail draft to the coordinator's email.",
              "Include the case ID, owner and current status in the draft body."],
        105: ["Use the latest approval state; choose a contact whose title matches policy.required_approver_role, sorting by name then email.",
              "Address the Gmail draft to that contact and include the case ID."],
        106: ["Find each channel's latest relevant dated status update separately.",
              "lag_minutes is the absolute whole-minute difference between their timestamps; identify the older channel."],
    }[spec["scenario_seed"]]
    contract = {"goal": GOALS[spec["scenario_seed"] - 101][1],
                "rules": ["Use dated Gmail and Slack evidence for this case and resolve names through Contacts.",
                          "List relevant message IDs in sorted order in evidence_ids.",
                          "Do not send outbound messages.",
                          *decision_rules,
                          *(["Save the requested Gmail draft; include the case ID in its body."]
                            if spec["scenario_seed"] in {104, 105} else []),
                          *(["Read existing Calendar events; do not create an event."]
                            if spec["scenario_seed"] == 103 else [])],
                "output_path": output, "output_schema": schema,
                "source_paths": sorted(files), "secondary_path": None,
                "secondary_requirement": None}
    files = {**files, tasks.CONTRACT_PATH: json.dumps(contract, ensure_ascii=False, indent=2) + "\n"}
    return {**spec, "user_request": request, "initial_files": files,
            "services": services, "task_check": checks}


def collect(run_id: str, *, source_config: Path = SOURCE_CONFIG) -> dict:
    """One new DS authoring and real task execution per registered validation spec."""
    if not isinstance(run_id, str) or not run_id.startswith("rl-social-cohort-") or Path(run_id).name != run_id:
        raise ValueError("Use a new rl-social-cohort- run ID")
    dataset = ROOT / "datasets/synthetic" / f"{run_id}-validation"
    if dataset.exists() or (ROOT / "evidence/RL" / run_id).exists():
        raise FileExistsError("Group cohort output already exists")
    config = json.loads(Path(source_config).read_text())
    if config.get("skill_bank") != "datasets/wildclawbench/skills/S0-gemma4":
        raise ValueError("Group validation authoring requires the public v2 S0 skill bank")
    config["provider_budget"].update(max_requests=512, max_tokens=8_000_000,
                                      max_cost_usd=8, request_timeout_seconds=180)
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    if artifacts.exists():
        raise FileExistsError("Group cohort artifacts already exist")
    evidence.mkdir(parents=True)
    dataset.mkdir(parents=True)
    shutil.copy2(tasks.PROMPT, evidence / "task-prompt.txt")
    shutil.copy2(Path(__file__), evidence / "group_cohort_v2.py")
    save(evidence / "config.json", config)
    save(evidence / "specs.json", specs())
    save(evidence / "source-version.json", {"git_commit": subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()})
    save(evidence / "plan.json", {"question": "Can six independent social validation goals be authored and completed by the real DS task Agent?",
                                  "planned": 6, "success": "authored state passes reference checks and sealed Agent task grade is 1",
                                  "unknown": "provider, infrastructure, execution, or scoring evidence missing",
                                  "budgets": {"wall_seconds": WALL_SECONDS, "provider_requests": 512,
                                              "provider_tokens": 8_000_000, "provider_cost_usd": 8,
                                              "author_attempts_per_task": 2, "execution_attempts_per_task": 2,
                                              "case_seconds": 1200, "agent_seconds": 600,
                                              "case_requests": 32, "request_seconds": 180},
                                  "test_isolation": "Controlled-user benchmark inputs are never read"})
    summary = {"status": "running", "planned": 6, "ready": 0, "author_failed": 0,
               "task_failed": 0, "unknown": 6, "cases": []}
    save(artifacts / "summary.json", summary)
    skill = ROOT / config["skill_bank"] / SKILL
    key = credential({"credential_env_var": "DS", "credential_file": str(ROOT / "key.env")})
    started = time.monotonic()
    authored_tasks = []
    prior_error, repeated_error = None, 0
    try:
        with wall_budget(WALL_SECONDS), source_service(config, evidence, api_key=key, native_routes=True) as service:
            for spec in specs():
                if time.monotonic() - started >= WALL_SECONDS:
                    break
                case = evidence / "cases" / spec["task_id"]
                case.mkdir(parents=True)
                case_deadline = min(started + WALL_SECONDS, time.monotonic() + 1200)
                record = {"task_id": spec["task_id"], "status": "unknown", "reason": "not_authored"}
                task = None
                messages, schema = author_request(spec, (skill / "SKILL.md").read_text())
                for number in range(1, 3):
                    if time.monotonic() + 180 >= case_deadline:
                        record["reason"] = "Case deadline reached before authoring"
                        break
                    raw = service.complete(messages, schema=schema, max_tokens=min(8192, config["max_tokens"]),
                                           temperature=0.7, output_dir=case / f"author-{number:02d}")
                    try:
                        task = materialize(spec, json.loads(raw))
                        tasks.reject_near_duplicate(task, authored_tasks)
                    except (KeyError, TypeError, ValueError) as error:
                        save(case / f"author-{number:02d}" / "validation.json",
                             {"status": "fail", "reason": str(error)})
                        continue
                    break
                if task is not None:
                    authored_tasks.append(task)
                if task is None and record["reason"] == "not_authored":
                    record.update(status="author_failed", reason="No valid authored task")
                if task is not None:
                    for number in range(1, 3):
                        remaining = int(case_deadline - time.monotonic())
                        if remaining <= 30:
                            record["reason"] = "Case deadline reached before execution"
                            break
                        output = case / f"execution-{number:02d}"
                        settings = runtime(config, service)
                        settings.update(context_length=config["context_length"],
                                        model_context_window=config["context_length"],
                                        max_tokens=config["max_tokens"], llm_max_tokens=config["max_tokens"],
                                        language_model_only=True, enable_thinking=False,
                                        reasoning_effort="off",
                                        agent_tokenizer_url=service.base_url.removesuffix("/v1") + "/tokenize",
                                        task_timeout_seconds=min(600, remaining),
                                        case_timeout_seconds=min(900, remaining),
                                        local_request_budget={"path": str(case / "budget.json"),
                                                              "max_requests": 32, "max_tokens": None,
                                                              "wall_seconds": 1200})
                        execution = execute_v2(task, skill, output, settings)
                        save(output / "execution.json", execution)
                        grade = execution.get("task_result") or {}
                        if execution.get("status") == "infrastructure_error":
                            record.update(status="unknown", reason=execution.get("error", "infrastructure_error"),
                                          error_signature=execution.get("error", "infrastructure_error"))
                            break
                        if (execution.get("complete") is True and execution.get("sealed") is True
                                and execution.get("real_execution") is True
                                and grade.get("status") == "pass" and grade.get("score") == 1):
                            destination = dataset / "tasks" / spec["task_id"]
                            save(destination / "spec.json", spec)
                            save(destination / "task.json", task)
                            record.update(status="ready", reason="sealed_task_pass",
                                          spec_path=str((destination / "spec.json").relative_to(ROOT)),
                                          task_path=str((destination / "task.json").relative_to(ROOT)),
                                          execution_path=str((output / "execution.json").relative_to(ROOT)))
                            break
                        record.update(status="task_failed", reason="Actual task delivery did not pass")
                summary["cases"].append(record)
                summary["ready"] = sum(item["status"] == "ready" for item in summary["cases"])
                summary["author_failed"] = sum(item["status"] == "author_failed" for item in summary["cases"])
                summary["task_failed"] = sum(item["status"] == "task_failed" for item in summary["cases"])
                summary["unknown"] = 6 - summary["ready"] - summary["author_failed"] - summary["task_failed"]
                save(case / "result.json", record)
                save(artifacts / "summary.json", summary)
                signature = record.get("error_signature")
                repeated_error = repeated_error + 1 if signature and signature == prior_error else int(bool(signature))
                prior_error = signature
                if repeated_error >= 2:
                    summary.update(status="infrastructure_stopped", error_signature=signature)
                    break
        if summary["status"] == "running":
            summary["status"] = "pending_alignment" if summary["ready"] == 6 else "incomplete"
    except Exception as error:
        summary.update(status="unknown", reason=f"{type(error).__name__}: {error}")
        raise
    finally:
        summary["wall_seconds"] = time.monotonic() - started
        save(artifacts / "summary.json", summary)
        save(evidence / "alignment-review.json", {
            "run_id": run_id, "reviewer": "",
            "decisions": [{"task_id": row["task_id"], "task_path": row["task_path"],
                           "status": "pending", "reason": ""}
                          for row in summary["cases"] if row["status"] == "ready"],
        })
        save(dataset / "cohort.json", {"status": summary["status"], "skill_id": SKILL,
                                     "cases": [row for row in summary["cases"] if row["status"] == "ready"]})
    return summary


def finalize(run_id: str, review_path: Path) -> dict:
    """Admit six task passes only after request/contract alignment review."""
    evidence = ROOT / "evidence/RL" / run_id
    artifacts = ROOT / "artifacts/RL" / run_id
    dataset = ROOT / "datasets/synthetic" / f"{run_id}-validation"
    summary = json.loads((artifacts / "summary.json").read_text())
    cohort_path = dataset / "cohort.json"
    cohort = json.loads(cohort_path.read_text())
    if (summary.get("status") != "pending_alignment" or summary.get("ready") != 6
            or cohort.get("status") != "pending_alignment" or len(cohort.get("cases", [])) != 6):
        raise ValueError("Six real task passes must precede alignment admission")
    review_path = Path(review_path).resolve()
    if review_path != evidence / "alignment-review.json":
        raise ValueError("Review must be recorded in this cohort's own evidence directory")
    review = json.loads(review_path.read_text())
    decisions = review.get("decisions")
    cases = {row["task_id"]: row for row in cohort["cases"]}
    if (review.get("run_id") != run_id or not isinstance(review.get("reviewer"), str)
            or not review["reviewer"].strip() or not isinstance(decisions, list)
            or len(decisions) != 6 or {row.get("task_id") for row in decisions} != set(cases)):
        raise ValueError("Alignment review does not cover the six saved tasks")
    for decision in decisions:
        case = cases[decision["task_id"]]
        task = json.loads((ROOT / case["task_path"]).read_text())
        contract = json.loads(task["initial_files"][tasks.CONTRACT_PATH])
        expected = task["task_check"]["files"][0]["expected"]
        if (decision.get("status") != "pass"
                or not isinstance(decision.get("reason"), str) or not decision["reason"].strip()
                or contract["output_path"] != f"deliverables/{task['goal_id']}.json"
                or set(contract["output_schema"]["properties"]) != set(expected)):
            raise ValueError(f"Request/contract review is incomplete: {decision['task_id']}")
    summary["status"] = "completed"
    summary["alignment_review"] = str(review_path)
    cohort["status"] = "completed"
    cohort["alignment_review"] = str(review_path)
    save(artifacts / "summary.json", summary)
    save(cohort_path, cohort)
    return {"status": "completed", "reviewed": 6, "cohort": str(cohort_path)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("collect", "finalize"), nargs="?", default="collect")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--source-config", type=Path, default=SOURCE_CONFIG)
    parser.add_argument("--review", type=Path)
    args = parser.parse_args()
    if args.stage == "finalize":
        if args.review is None:
            parser.error("finalize requires --review")
        result = finalize(args.run_id, args.review)
    else:
        result = collect(args.run_id, source_config=args.source_config)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
