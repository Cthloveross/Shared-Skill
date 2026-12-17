"""Author open-ended, multi-source tasks with program-derived completion checks.

The task plan is fixed before contacting the author model. The model writes the
user's request and scenario data; it never supplies the expected answer or a
grading verdict. Existing benchmark tasks and fixtures are not inputs here.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath


ROOT = Path(__file__).resolve().parents[3]
PROMPT = ROOT / "experiments/RL/prompts/task-from-skill.txt"
CONTRACT_PATH = "context/delivery-contract.json"

# These are broad goals and tool dependencies, not user requests or task data.
# Each source family has one task. Separate follow-up families are held out for
# evaluation and are never variations of a source task.
GOALS = {
    "productivity-workflows": (
        "deadline-triage", "budget-exceptions", "blocked-handoff", "release-readiness",
        "owner-workload", "stale-update-review", "completion-recap", "spend-forecast",
        "priority-queue", "change-audit", "cross-team-dependencies", "approval-gap-review",
        "quarterly-handoff",
    ),
    "code-intelligence": (
        "filter-and-order", "latest-revision", "category-rollup", "threshold-adjustment",
        "invalid-record-review", "top-records", "active-counts", "duplicate-merge",
        "normalized-export", "change-summary", "boundary-repair", "schema-transition",
        "regression-investigation",
    ),
    "social-coordination": (
        "support-rotation-handoff", "access-request-audit", "incident-escalation-draft",
        "approval-evidence-report", "owner-routing-draft", "unresolved-issue-recap",
        "support-reminder", "role-consistency-audit", "handoff-digest", "exception-report",
        "support-shift-transfer", "entitlement-review", "incident-closeout",
    ),
    "evidence-search": (
        "authority-reconciliation", "conflict-register", "source-chronology",
        "corroboration-brief", "missing-evidence-register", "latest-update-review",
        "retraction-audit", "source-provenance-map", "claim-status-brief",
        "evidence-handoff", "independent-source-review", "citation-audit",
        "disputed-claim-review",
    ),
    "creative-production": (
        "audience-brief", "scene-sequence", "accessible-handout", "visual-summary",
        "caption-plan", "editorial-review", "multichannel-kit", "content-hierarchy",
        "launch-card", "revision-package", "alternate-audience-kit",
        "accessibility-pass", "story-arc-review",
    ),
    "scoped-workspace-actions": (
        "release-curation", "archive-handoff", "staging-cleanup", "manifest-reconciliation",
        "approved-copy", "versioned-bundle", "conflict-preservation", "directory-audit",
        "handoff-package", "rollback-preparation", "ownership-transfer",
        "exception-quarantine", "delivery-verification",
    ),
}

INPUTS = {
    "productivity-workflows": ("data/projects.json", "data/updates.json", "data/policy.json"),
    "code-intelligence": ("src/processor.py", "data/records.json", "data/rules.json"),
    "social-coordination": ("context/case.json", "context/policy.json", "context/background.md"),
    "evidence-search": ("sources/primary.json", "sources/updates.json", "sources/policy.json"),
    "creative-production": ("brief/identity.json", "brief/scenes.json", "brief/style.json"),
    "scoped-workspace-actions": ("manifest.json", "policy.json", "context.md"),
}

GOAL_RULES = {
    "productivity-workflows": (
        "Select unfinished projects due in the next seven days after reconciling their latest updates.",
        "Identify projects whose latest recorded spend exceeds their own budget.",
        "Find blocked projects and group their latest state by responsible owner.",
        "Select approved projects that are within budget and due after the policy date.",
        "Count projects with latest status open or blocked by owner after applying the latest updates.",
        "Identify projects whose last update is older than policy.stale_days.",
        "Summarize completed projects and their remaining balances.",
        "Rank unfinished projects whose latest spend exceeds the policy limit, greatest spend first.",
        "Build a priority queue from due date, blocking status and remaining budget.",
        "Audit projects whose status changed across multiple dated updates.",
        "Identify open or blocked work whose owner has open or blocked projects in different groups.",
        "Find unapproved open projects that are otherwise within budget.",
        "Prepare an owner-grouped handoff of unfinished projects and next deadlines.",
    ),
    "code-intelligence": (
        "Implement a reusable filter for active records strictly above the rule threshold, preserving input order.",
        "Keep the greatest revision for each record ID, then order by ID.",
        "Aggregate active amounts by category after applying the allowed-category policy.",
        "Apply the rule multiplier only to records meeting the threshold, preserving input order.",
        "Return records violating the allowed-category or nonnegative-amount rules.",
        "Select the three greatest active amounts, breaking ties by ID.",
        "Count active and inactive records separately for every category.",
        "Merge repeated IDs by summing amount and preserving their latest revision.",
        "Normalize each active record to a portable ID/category/adjusted-amount schema.",
        "Report changes between the earliest and latest revision for repeated IDs.",
        "Select active records at or above the threshold, preserving input order.",
        "Migrate active records into a grouped category-to-ID schema.",
        "Find records whose inactive status conflicts with a positive adjusted amount.",
    ),
    "social-coordination": (
        "Resolve the latest open support owner from Slack and Gmail, find that contact, save a handoff draft and reminder.",
        "Cross-check an access request in Gmail against Slack approval and Contacts role; write a local evidence audit without outbound messages.",
        "Reconcile an open incident escalation across Slack and Gmail, then save a correctly addressed escalation draft.",
        "Compare request and approval evidence across two channels and report missing proof locally.",
        "Find the current owner of an open support case from updates and save a routing draft for review.",
        "Recap the current case, its owner and whether it remains unresolved from the latest cross-channel evidence.",
        "Produce a support reminder for an unresolved case with the responsible contact and due date.",
        "Audit whether approver identity and role agree across messages and Contacts.",
        "Save an open case's cross-channel handoff digest addressed to the case coordinator.",
        "Report current owner/status disagreements and missing request or approval evidence across communication sources locally.",
        "Draft a transfer of the active support case to the case coordinator and save a local receipt.",
        "Review entitlement evidence and report request/approval/role inconsistencies.",
        "Close out a resolved incident with an evidence-backed local recap.",
    ),
    "evidence-search": (
        "Choose the highest-authority current source for each claim with current evidence after reconciling conflicting records.",
        "List claims with contradictory values and cite the conflicting source IDs.",
        "Build a dated chronology of all non-retracted source records.",
        "Find claims corroborated by at least two independent sources.",
        "Report claims with insufficient independent evidence.",
        "Select each claim's latest current source update and cite it.",
        "Find claims whose latest evidence retracts an earlier assertion.",
        "Map each claim to every source that currently supports it.",
        "Summarize supported, disputed and unknown claim states.",
        "Prepare a source-cited handoff of claims with current evidence, ordered by authority and publication date.",
        "Compare raw assertion counts with independent current-source counts for each claim.",
        "Audit a supplied citation list against source IDs and publication dates.",
        "Review disputed claims using authority and recency together.",
    ),
    "creative-production": (
        "Turn the identity, scenes and style data into an audience-focused content plan and readable handout.",
        "Order scenes by sequence, record their supplied transitions and mark the opening and close.",
        "Create an accessible handout that preserves every scene heading and its key text.",
        "Produce a visual summary and a structured content map from the same scene data.",
        "Create a timed caption plan in scene sequence order with the supplied audience context.",
        "Review scene copy against the stated audience and style, then identify scenes needing revision.",
        "Plan handout and storyboard formats from the same brief and scene sources.",
        "Build a content hierarchy in scene sequence order and preserve section relationships.",
        "Create a launch information card with accessible title, description and scene details.",
        "Assemble a revision package that records each scene and its intended presentation.",
        "Retarget package metadata to the alternate audience while retaining original scene facts.",
        "Add scene alt text fields and a coverage audit while retaining original content.",
        "Review the story arc, identify missing transitions and prepare an ordered outline.",
    ),
    "scoped-workspace-actions": (
        "Curate only approved source files into a release directory and record their bytes.",
        "Move approved files into an archive while preserving unrelated workspace files.",
        "Identify exception-tagged source files by policy and move only those entries to quarantine.",
        "Reconcile a manifest against actual source bytes and report missing or changed entries.",
        "Copy allowlisted files and leave denied files and source files untouched.",
        "Create a versioned selected-file bundle and an inventory of its members.",
        "Preserve conflicting destination files and report which proposed writes were skipped.",
        "Audit nested source directories without changing their contents.",
        "Prepare a bounded release package with copied approved files and a JSON inventory.",
        "Prepare rollback copies of selected files while preserving the originals.",
        "Move files assigned to the new owner into a separate handoff directory.",
        "Quarantine only exception-marked files and report the exact moved set.",
        "Verify a delivery directory against the approved manifest and report discrepancies.",
    ),
}

# The middle nodes describe observable work semantics, beyond a filename change.
SEMANTIC_STEPS = {
    "productivity-workflows": (
        ("reconcile_latest", "filter_due", "rank_deadlines"),
        ("reconcile_latest", "compare_budget", "collect_exceptions"),
        ("reconcile_latest", "filter_blocked", "group_owner"),
        ("reconcile_latest", "compare_budget", "filter_approved"),
        ("reconcile_latest", "filter_open", "group_owner"),
        ("reconcile_latest", "compare_timestamps", "collect_stale"),
        ("reconcile_latest", "filter_complete", "sum_balances"),
        ("reconcile_latest", "compare_limit", "rank_spend"),
        ("reconcile_latest", "combine_risks", "rank_priority"),
        ("compare_first_latest", "collect_status_changes", "sort_changes"),
        ("reconcile_latest", "join_owner_groups", "sort_handoff"),
        ("reconcile_latest", "compare_approval", "collect_gaps"),
        ("reconcile_latest", "group_owner", "rank_deadlines"),
    ),
    "code-intelligence": (
        ("parse_records", "filter_active", "sort_stable"),
        ("parse_records", "group_identifiers", "select_latest_revision"),
        ("filter_active", "filter_allowed", "aggregate_category"),
        ("parse_records", "compare_threshold", "apply_multiplier"),
        ("parse_records", "validate_category_amount", "collect_invalid"),
        ("filter_active", "rank_amount", "take_top_three"),
        ("parse_records", "group_category", "count_status"),
        ("group_identifiers", "sum_amount", "select_latest_revision"),
        ("filter_active", "normalize_fields", "adjust_amount"),
        ("group_identifiers", "compare_revisions", "report_changes"),
        ("parse_records", "inclusive_threshold", "sort_stable"),
        ("filter_active", "group_category", "migrate_schema"),
        ("parse_records", "adjust_amount", "detect_status_conflict"),
    ),
    "social-coordination": (
        ("compare_channel_updates", "resolve_current_owner", "lookup_contact", "draft_handoff", "create_reminder"),
        ("compare_request_approval", "verify_contact_role", "write_evidence_report"),
        ("compare_channel_updates", "resolve_escalation", "lookup_contact", "draft_escalation"),
        ("compare_request_approval", "identify_missing_proof", "write_evidence_report"),
        ("compare_channel_updates", "resolve_current_owner", "lookup_contact", "draft_routing"),
        ("compare_channel_updates", "filter_unresolved", "write_issue_recap"),
        ("compare_channel_updates", "resolve_due_date", "lookup_contact", "create_reminder"),
        ("compare_request_approval", "verify_contact_role", "write_role_audit"),
        ("compare_channel_updates", "resolve_current_owner", "lookup_contact", "draft_handoff"),
        ("compare_request_approval", "identify_conflicts", "write_exception_report"),
        ("compare_channel_updates", "resolve_current_owner", "lookup_contact", "draft_shift_transfer"),
        ("compare_request_approval", "verify_contact_role", "write_entitlement_review"),
        ("compare_channel_updates", "filter_resolved", "write_closeout"),
    ),
    "evidence-search": (
        ("join_source_updates", "rank_authority", "select_supported"),
        ("join_source_updates", "compare_values", "collect_conflicts"),
        ("join_source_updates", "exclude_retracted", "sort_dates"),
        ("join_source_updates", "deduplicate_sources", "count_support"),
        ("join_source_updates", "count_independent_sources", "collect_gaps"),
        ("join_source_updates", "exclude_retracted", "select_latest"),
        ("join_source_updates", "compare_retractions", "collect_retracted"),
        ("join_source_updates", "group_claims", "map_sources"),
        ("join_source_updates", "classify_claims", "summarize_states"),
        ("join_source_updates", "rank_authority", "sort_handoff"),
        ("join_source_updates", "deduplicate_sources", "recount_support"),
        ("join_source_updates", "validate_citations", "collect_errors"),
        ("join_source_updates", "rank_authority", "compare_recency"),
    ),
    "creative-production": (
        ("join_brief_scenes", "adapt_audience", "render_handout"),
        ("join_brief_scenes", "order_scenes", "render_storyboard"),
        ("join_brief_scenes", "check_accessibility", "render_handout"),
        ("join_brief_scenes", "select_key_points", "render_visual_summary"),
        ("join_brief_scenes", "sequence_captions", "render_caption_plan"),
        ("join_brief_scenes", "check_style", "render_revision_package"),
        ("join_brief_scenes", "render_handout", "render_storyboard"),
        ("join_brief_scenes", "derive_hierarchy", "render_outline"),
        ("join_brief_scenes", "check_accessibility", "render_information_card"),
        ("join_brief_scenes", "record_scene_changes", "render_revision_package"),
        ("join_brief_scenes", "adapt_audience", "render_alternate_kit"),
        ("join_brief_scenes", "check_accessibility", "render_accessible_kit"),
        ("join_brief_scenes", "find_transition_gaps", "render_story_arc"),
    ),
    "scoped-workspace-actions": (
        ("read_manifest", "filter_approved", "copy_files", "record_inventory"),
        ("read_manifest", "filter_approved", "move_files", "preserve_unrelated"),
        ("read_manifest", "filter_residue", "move_to_quarantine", "record_inventory"),
        ("read_manifest", "compare_source_bytes", "record_discrepancies"),
        ("read_manifest", "apply_allowlist", "copy_files", "verify_denied"),
        ("read_manifest", "filter_approved", "create_bundle", "record_members"),
        ("read_manifest", "detect_conflicts", "skip_existing", "record_skips"),
        ("inspect_nested", "collect_file_sizes", "record_inventory"),
        ("read_manifest", "filter_approved", "copy_files", "write_handoff"),
        ("read_manifest", "filter_approved", "copy_rollback", "verify_originals"),
        ("read_manifest", "filter_owner", "move_files", "write_handoff"),
        ("read_manifest", "filter_exceptions", "move_to_quarantine", "record_inventory"),
        ("read_manifest", "compare_delivery", "record_discrepancies"),
    ),
}

SOCIAL_CAPABILITIES = (
    "gmail.list_messages", "gmail.get_message", "gmail.save_draft", "gmail.send_message",
    "slack.list_messages", "slack.get_message", "slack.send_message",
    "calendar.list_events", "calendar.create_event", "contacts.search",
)

SOCIAL_STATE_FORMAT = {
    "gmail": {"messages": ["message_id", "from", "subject", "date", "body", "is_read", "labels"],
              "drafts": [], "sent_messages": []},
    "slack": {"messages": ["message_id", "channel", "from", "timestamp", "content"],
              "drafts": [], "sent_messages": []},
    "calendar": {"events": ["event_id", "title", "start_time", "end_time", "attendees", "location"]},
    "contacts": {"contacts": ["contact_id", "name", "email", "department", "title"]},
}

DATA_CONTRACTS = {
    "productivity-workflows": (
        "data/projects.json: at least five objects {id, owner, group, budget (integer), due (YYYY-MM-DD)}; "
        "data/updates.json: at least eight objects {id, at (YYYY-MM-DD), status "
        "(open|blocked|approved|complete), spent (integer)} with updates for every project and "
        "at least two distinct dated updates for some projects; data/policy.json: "
        "{today (YYYY-MM-DD), spend_limit (integer), stale_days (integer)}. Invent a coherent "
        "work situation with at least one project meeting the named goal rule and one not meeting it. "
        "The user request must explain the named goal rule, ask for the JSON "
        "decision file and a Markdown explanation, and name both deliverable paths."
    ),
    "code-intelligence": (
        "src/processor.py: a small incomplete or buggy Python module defining "
        "transform(records, rules); data/records.json: at least eight objects "
        "{id, category, amount (integer), revision (integer), active (boolean)}, including "
        "repeated IDs with distinct revisions and multiple categories; data/rules.json: {threshold (integer), "
        "multiplier (integer), allowed_categories (array of strings)}. The user request "
        "must explain the named transform rule, ask to implement/fix transform, execute it "
        "on records.json and save the JSON result and a Markdown change note at the named paths."
    ),
    "social-coordination": (
        "context/case.json: {case_id, requester, requested_role, coordinator, due_at "
        "(YYYY-MM-DDTHH:MM:SS)}; context/policy.json: {required_approver_role, "
        "reminder_minutes (integer)}; context/background.md: task context. services.gmail.messages "
        "and services.slack.messages each contain at least three dated messages about the case. "
        "Each relevant body/content uses lines Case:, Owner:, Status: (open|resolved), "
        "Role:, Approval: (approved|denied) as applicable. services.contacts.contacts "
        "has at least three people including requester, coordinator and current owner; "
        "services.calendar.events is an array. Use the supplied service object field schema. "
        "The user request must explain the named goal and ask for the JSON decision/report "
        "at the named path. Handoff/draft goals must explicitly request a Gmail draft; "
        "audit goals request only a local report. The user may consult tools/service-api.md "
        "for local service calls. Do not ask to send messages."
    ),
    "evidence-search": (
        "sources/primary.json and sources/updates.json: each an array of at least four "
        "records {claim_id, source_id, value, published (YYYY-MM-DD), authority, "
        "retracted (boolean)}. Include multiple claims, independent sources, at least "
        "one current contradiction and dated revisions of one claim/source pair. "
        "A retracted latest revision removes that source's current support. "
        "sources/policy.json: {authority_order: [highest to lowest]}. "
        "The user request must state the named evidence goal, ask for the computed JSON "
        "finding and a source-cited Markdown brief at the named paths."
    ),
    "creative-production": (
        "brief/identity.json: {title, audience, purpose}; brief/scenes.json: at least four "
        "objects {id, heading, body, duration (positive integer), sequence (positive integer), "
        "needs_revision (boolean), transition (string, empty if missing)}; brief/style.json: "
        "{accent, voice, alternate_audience}. Give distinct, substantive scene content, "
        "at least one revision need and one transition gap. The user request "
        "must state the named production goal and ask for the structured JSON content map "
        "and a readable Markdown deliverable at the named paths."
    ),
    "scoped-workspace-actions": (
        "manifest.json: at least six objects {path (under source/), approved (boolean), "
        "owner, tag, declared_bytes (integer)}; policy.json: {allowlist (array of manifest paths), owner, "
        "exception_tag}; context.md: situation and boundary. Include the actual source/ "
        "files as initial_files entries with varied nonempty content, plus at least one "
        "unlisted sentinel file to preserve. Source basenames must be distinct for file-action goals. "
        "Reconciliation goals should include at least one "
        "declared-byte mismatch; conflict goals include an existing release/ file; delivery "
        "verification goals include partial delivery/ files. The user request must state the named "
        "bounded operation and ask for a JSON inventory/decision and Markdown explanation "
        "at the named paths."
    ),
}


def _graph(skill: str, goal: str, index: int) -> dict:
    if skill == "social-coordination":
        # Only requested actions appear in the operation graph.
        if index in {1, 3, 7, 9, 11}:
            inputs = ["gmail.list_messages", "gmail.get_message", "slack.list_messages",
                      "slack.get_message", "contacts.search"]
        else:
            inputs = ["slack.list_messages", "slack.get_message", "gmail.list_messages",
                      "gmail.get_message", "contacts.search"]
        actions = []
        if index in {0, 2, 4, 8, 10}:
            actions.append("gmail.save_draft")
        if index in {0, 6}:
            inputs.append("calendar.list_events")
            actions.append("calendar.create_event")
        outputs = [f"file.write:deliverables/{goal}.json"]
    else:
        reads = [f"file.read:{path}" for path in INPUTS[skill]]
        if skill == "evidence-search" and index == 11:
            reads.append("file.read:sources/citations.json")
        inputs = [*reads]
        actions = ["python.execute:src/processor.py"] if skill == "code-intelligence" else []
        outputs = [f"file.write:deliverables/{goal}.json", f"file.write:deliverables/{goal}.md"]
    # Semantic operations distinguish goals sharing the same external tools.
    derivations = [f"derive.{step}" for step in SEMANTIC_STEPS[skill][index]]
    nodes = [*inputs, *derivations, *actions, *outputs]
    edges = [[item, derivations[0]] for item in inputs]
    edges += [[left, right] for left, right in zip(derivations, derivations[1:])]
    edges += [[derivations[-1], item] for item in actions or outputs[:1]]
    edges += [[item, outputs[0]] for item in actions]
    if len(outputs) > 1:
        edges.append([outputs[0], outputs[1]])
    if skill == "social-coordination":
        edges += [["gmail.list_messages", "gmail.get_message"],
                  ["slack.list_messages", "slack.get_message"]]
        if "calendar.list_events" in inputs:
            edges.append(["calendar.list_events", "calendar.create_event"])
    return {"nodes": nodes, "edges": edges}


def _spec(skill: str, index: int, *, followup: bool) -> dict:
    goal = GOALS[skill][index]
    split = ("train" if index < 8 else "validation" if index == 8 else "test") if not followup else (
        "train", "validation", "test")[index - 10]
    return {
        "task_id": f"{skill}-v2-{index + 1:02d}",
        "skill_id": skill,
        "task_family_id": f"{skill}/{goal}",
        "split": split,
        "goal_id": goal,
        "tool_dependencies": _graph(skill, goal, index),
        "scenario_seed": index + 1,
    }


def task_specs_v2() -> list[dict]:
    """Preassign ten disjoint families per skill: 8 train, 1 validation, 1 test."""
    return [_spec(skill, i, followup=False) for skill in GOALS for i in range(10)]


def followup_specs_v2() -> list[dict]:
    """One separate goal/family per skill and split for downstream evaluation."""
    return [_spec(skill, i, followup=True) for skill in GOALS for i in range(10, 13)]


source_specs = task_specs_v2
followup_specs = followup_specs_v2


def author_request_v2(spec: dict, skill_text: str) -> tuple[list[dict], dict]:
    if spec not in task_specs_v2() + followup_specs_v2():
        raise ValueError("Unregistered v2 task specification")
    if not isinstance(skill_text, str) or not skill_text.strip():
        raise ValueError("Skill text is missing")
    required_files = list(INPUTS[spec["skill_id"]])
    if spec["skill_id"] == "evidence-search" and spec["scenario_seed"] == 12:
        required_files.append("sources/citations.json")
    files = {path: {"type": "string", "minLength": 10} for path in required_files}
    schema = {
        "type": "object",
        "properties": {
            "user_request": {"type": "string", "minLength": 120, "maxLength": 4000},
            "initial_files": {"type": "object", "properties": files, "required": list(files),
                              "additionalProperties": {"type": "string"}, "minProperties": 3, "maxProperties": 14},
        },
        "required": ["user_request", "initial_files"],
        "additionalProperties": False,
    }
    if spec["skill_id"] == "social-coordination":
        schema["properties"]["services"] = {"type": "object", "minProperties": 4, "maxProperties": 4,
                                                "required": ["gmail", "slack", "calendar", "contacts"],
                                                "properties": {name: {"type": "object"} for name in
                                                               ("gmail", "slack", "calendar", "contacts")},
                                                "additionalProperties": False}
        schema["required"].append("services")
    public = {
        "skill": skill_text,
        "tool_contract": {
            "workspace": "/tmp_workspace",
            "operations": ["read local files", "write local files", "run Python standard-library programs"],
            **({"local_services": list(SOCIAL_CAPABILITIES), "service_state_format": SOCIAL_STATE_FORMAT}
               if spec["skill_id"] == "social-coordination" else {}),
        },
        "task_specification": {
            "goal_id": spec["goal_id"],
            "goal_description": GOAL_RULES[spec["skill_id"]][spec["scenario_seed"] - 1],
            "tool_dependencies": spec["tool_dependencies"],
            "scenario_seed": spec["scenario_seed"],
            "input_format": DATA_CONTRACTS[spec["skill_id"]] + (
                " For citation-audit, sources/citations.json must contain at least four objects "
                "{claim_id, source_id, published (YYYY-MM-DD)} with at least one source or date mismatch; "
                "the user request must ask to audit this file."
                if spec["skill_id"] == "evidence-search" and spec["scenario_seed"] == 12 else ""),
            "required_input_files": required_files,
            "delivery_contract": CONTRACT_PATH,
            "delivery_contract_note": (
                "The runner will add this local file with the assigned goal rule and exact "
                "output key/type schema, without answer values. Name it in the user request "
                "and ask the Agent to follow it for the deliverables. Do not create this file yourself."
            ),
            "deliverables": [f"deliverables/{spec['goal_id']}.json"] + (
                [] if spec["skill_id"] == "social-coordination" else [f"deliverables/{spec['goal_id']}.md"]),
            "response_schema": schema,
        },
    }
    return ([{"role": "system", "content": PROMPT.read_text()},
             {"role": "user", "content": json.dumps(public, ensure_ascii=False)}], schema)


def _read_json(files: dict[str, str], name: str):
    try:
        return json.loads(files[name])
    except (KeyError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid required JSON input: {name}") from error


def _date(value: str) -> date:
    if not isinstance(value, str):
        raise ValueError("Date must be an ISO string")
    return date.fromisoformat(value)


def _datetime(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Timestamp must be an ISO string")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        raise ValueError("Timestamps must use the scenario's timezone-free local format")
    return parsed


def _rows(value, minimum: int, fields: set[str], name: str) -> list[dict]:
    if not isinstance(value, list) or len(value) < minimum or any(
        not isinstance(row, dict) or not fields <= row.keys() for row in value
    ):
        raise ValueError(f"{name} requires at least {minimum} records with {sorted(fields)}")
    return value


def _file_check(path: str, expected, *, kind="json_exact") -> dict:
    return {"path": path, "kind": kind, "expected": expected}


def _checks(spec: dict, result, facts: list[str], extra: dict | None = None) -> dict:
    goal = spec["goal_id"]
    check = {
        "files": [_file_check(f"deliverables/{goal}.json", result)],
        "calls": [], "effects": [], "absent_effects": [], "python_behavior": [],
    }
    if spec["skill_id"] != "social-coordination":
        check["files"].append(_file_check(f"deliverables/{goal}.md", None, kind="text_nonempty"))
    if extra:
        for key, value in extra.items():
            check[key].extend(value)
    return check


def _productivity(spec: dict, files: dict[str, str]) -> dict:
    projects = _rows(_read_json(files, "data/projects.json"), 5,
                     {"id", "owner", "group", "budget", "due"}, "projects")
    updates = _rows(_read_json(files, "data/updates.json"), 8,
                    {"id", "at", "status", "spent"}, "updates")
    policy = _read_json(files, "data/policy.json")
    if not isinstance(policy, dict) or not {"today", "spend_limit", "stale_days"} <= policy.keys():
        raise ValueError("Productivity policy is incomplete")
    today = _date(policy["today"])
    if type(policy["spend_limit"]) is not int or type(policy["stale_days"]) is not int:
        raise ValueError("Policy limits must be integers")
    ids = [row["id"] for row in projects]
    if len(set(ids)) != len(ids) or any(not isinstance(item, str) or not item for item in ids):
        raise ValueError("Project IDs must be distinct")
    latest: dict[str, dict] = {}
    history: dict[str, list] = {item: [] for item in ids}
    for row in updates:
        if row["id"] not in history or row["status"] not in {"open", "blocked", "approved", "complete"}:
            raise ValueError("Update references an unknown project or invalid status")
        _date(row["at"])
        if type(row["spent"]) is not int or row["spent"] < 0:
            raise ValueError("Spend must be a nonnegative integer")
        history[row["id"]].append(row)
        if row["id"] not in latest or row["at"] >= latest[row["id"]]["at"]:
            latest[row["id"]] = row
    if any(not values for values in history.values()) or sum(len(v) > 1 for v in history.values()) < 2:
        raise ValueError("Updates must cover all projects and revise at least two")
    records = []
    for project in projects:
        if type(project["budget"]) is not int or project["budget"] <= 0:
            raise ValueError("Budget must be positive")
        due = _date(project["due"])
        update = latest[project["id"]]
        records.append({"id": project["id"], "owner": project["owner"], "group": project["group"],
                        "budget": project["budget"], "due": project["due"],
                        "status": update["status"], "spent": update["spent"],
                        "updated_at": update["at"], "remaining": project["budget"] - update["spent"],
                        "days_to_due": (due - today).days})
    mode = spec["scenario_seed"] - 1
    filters = (
        lambda r: r["status"] != "complete" and 0 <= r["days_to_due"] <= 7,
        lambda r: r["remaining"] < 0,
        lambda r: r["status"] == "blocked",
        lambda r: r["status"] == "approved" and r["remaining"] >= 0 and r["days_to_due"] > 0,
        lambda r: r["status"] in {"open", "blocked"},
        lambda r: (_date(policy["today"]) - _date(r["updated_at"])).days > policy["stale_days"],
        lambda r: r["status"] == "complete",
        lambda r: r["status"] != "complete" and r["spent"] > policy["spend_limit"],
        lambda r: r["status"] != "complete",
        lambda r: len({row["status"] for row in history[r["id"]]}) > 1,
        lambda r: r["status"] in {"open", "blocked"} and len({
            x["group"] for x in records if x["owner"] == r["owner"] and
            x["status"] in {"open", "blocked"}
        }) > 1,
        lambda r: r["status"] == "open" and r["remaining"] >= 0,
        lambda r: r["status"] != "complete",
    )
    selected = [row for row in records if filters[mode](row)]
    if not selected or (len(selected) == len(records) and mode not in {4, 8, 12}):
        raise ValueError("Scenario does not exercise the assigned project decision")
    if mode in {2, 4, 10, 12}:
        selected.sort(key=lambda r: (r["owner"], r["due"], r["id"]))
    elif mode == 7:
        selected.sort(key=lambda r: (-r["spent"], r["id"]))
    elif mode == 8:
        selected.sort(key=lambda r: (-int(r["status"] == "blocked"), r["days_to_due"], r["remaining"], r["id"]))
    else:
        selected.sort(key=lambda r: (r["due"], r["id"]))
    by_owner = dict(sorted(Counter(row["owner"] for row in selected).items()))
    result = {"items": selected, "count": len(selected), "by_owner": by_owner}
    return _checks(spec, result, [selected[0]["id"], selected[0]["owner"], str(len(selected))])


def _code_transform(records: list[dict], rules: dict, mode: int):
    threshold, multiplier = rules["threshold"], rules["multiplier"]
    allowed = set(rules["allowed_categories"])
    active = [row for row in records if row["active"]]
    grouped: dict[str, list[dict]] = {}
    for row in records:
        grouped.setdefault(row["id"], []).append(row)
    if mode == 0:
        return [row for row in active if row["amount"] > threshold]
    if mode == 10:
        return [row for row in active if row["amount"] >= threshold]
    if mode == 1:
        return [max(grouped[key], key=lambda r: r["revision"]) for key in sorted(grouped)]
    if mode == 2:
        return {key: sum(row["amount"] for row in active if row["category"] == key)
                for key in sorted(allowed) if any(row["category"] == key for row in active)}
    if mode == 3:
        return [{**row, "amount": row["amount"] * multiplier if row["amount"] >= threshold else row["amount"]}
                for row in records]
    if mode == 4:
        return [row for row in records if row["category"] not in allowed or row["amount"] < 0]
    if mode == 5:
        return sorted(active, key=lambda r: (-r["amount"], r["id"]))[:3]
    if mode == 6:
        return {key: {"active": sum(r["category"] == key and r["active"] for r in records),
                      "inactive": sum(r["category"] == key and not r["active"] for r in records)}
                for key in sorted({r["category"] for r in records})}
    if mode == 7:
        return [{"id": key, "amount": sum(r["amount"] for r in rows),
                 "revision": max(r["revision"] for r in rows)} for key, rows in sorted(grouped.items())]
    if mode == 8:
        return [{"id": r["id"], "category": r["category"], "adjusted_amount": r["amount"] * multiplier}
                for r in active]
    if mode == 9:
        return [{"id": key, "before": min(rows, key=lambda r: r["revision"])["amount"],
                 "after": max(rows, key=lambda r: r["revision"])["amount"]}
                for key, rows in sorted(grouped.items()) if len(rows) > 1 and
                min(rows, key=lambda r: r["revision"])["amount"] != max(rows, key=lambda r: r["revision"])["amount"]]
    if mode == 11:
        return {key: [r["id"] for r in active if r["category"] == key]
                for key in sorted({r["category"] for r in active})}
    return [r for r in records if not r["active"] and r["amount"] * multiplier > 0]


def _code(spec: dict, files: dict[str, str]) -> dict:
    import ast

    records = _rows(_read_json(files, "data/records.json"), 8,
                    {"id", "category", "amount", "revision", "active"}, "code records")
    rules = _read_json(files, "data/rules.json")
    if not isinstance(rules, dict) or not {"threshold", "multiplier", "allowed_categories"} <= rules.keys():
        raise ValueError("Code rules are incomplete")
    if type(rules["threshold"]) is not int or type(rules["multiplier"]) is not int or rules["multiplier"] <= 0:
        raise ValueError("Invalid code threshold or multiplier")
    if not isinstance(rules["allowed_categories"], list) or len(set(rules["allowed_categories"])) < 2:
        raise ValueError("At least two allowed categories are required")
    if any(type(r["amount"]) is not int or type(r["revision"]) is not int or
           type(r["active"]) is not bool for r in records):
        raise ValueError("Code record types are invalid")
    if len({r["category"] for r in records}) < 2 or len({r["id"] for r in records}) == len(records):
        raise ValueError("Code task needs multiple categories and revised IDs")
    if len({(r["id"], r["revision"]) for r in records}) != len(records):
        raise ValueError("Revisions must be distinct for each record ID")
    try:
        tree = ast.parse(files["src/processor.py"])
    except SyntaxError as error:
        raise ValueError("Initial Python module is invalid") from error
    if not any(isinstance(node, ast.FunctionDef) and node.name == "transform" for node in tree.body):
        raise ValueError("Initial Python module must define transform")
    mode = spec["scenario_seed"] - 1
    expected = _code_transform(records, rules, mode)
    varied = [dict(row) for row in records]
    varied += [
        {"id": "probe-new", "category": rules["allowed_categories"][0],
         "amount": max(rules["threshold"], max(r["amount"] for r in records)) + 101,
         "revision": 1, "active": True},
        {"id": "probe-invalid", "category": "unlisted-probe", "amount": -5,
         "revision": 1, "active": False},
        {"id": "probe-inactive", "category": rules["allowed_categories"][0], "amount": 5,
         "revision": 1, "active": False},
        {"id": records[0]["id"], "category": records[0]["category"],
         "amount": records[0]["amount"] + 107,
         "revision": max(r["revision"] for r in records) + 1, "active": True},
    ]
    varied_expected = _code_transform(varied, rules, mode)
    if expected in ([], {}) or expected == varied_expected:
        raise ValueError("Scenario does not exercise the assigned code transform")
    extra = {"python_behavior": [{"module": "src/processor.py", "function": "transform", "cases": [
        {"args": [records, rules], "kwargs": {}, "expected": expected},
        {"args": [varied, rules], "kwargs": {}, "expected": varied_expected},
    ]}]}
    facts = [str(len(records)), str(len({row["category"] for row in records}))]
    return _checks(spec, expected, facts, extra)


def _evidence(spec: dict, files: dict[str, str]) -> dict:
    fields = {"claim_id", "source_id", "value", "published", "authority", "retracted"}
    primary = _rows(_read_json(files, "sources/primary.json"), 4, fields, "primary sources")
    updates = _rows(_read_json(files, "sources/updates.json"), 4, fields, "source updates")
    policy = _read_json(files, "sources/policy.json")
    order = policy.get("authority_order") if isinstance(policy, dict) else None
    if not isinstance(order, list) or len(set(order)) < 2:
        raise ValueError("Evidence policy needs an authority ranking")
    rows = primary + updates
    if len({r["claim_id"] for r in rows}) < 2 or len({r["source_id"] for r in rows}) < 4:
        raise ValueError("Evidence needs multiple claims and independent sources")
    for row in rows:
        _date(row["published"])
        if row["authority"] not in order or type(row["retracted"]) is not bool:
            raise ValueError("Evidence source has invalid authority or retraction")
        if not all(isinstance(row[key], str) and row[key] for key in ("claim_id", "source_id", "value")):
            raise ValueError("Evidence identifiers and values must be nonempty text")
    groups: dict[str, list[dict]] = {}
    for row in rows:
        groups.setdefault(row["claim_id"], []).append(row)
    def current_rows(group):
        latest_by_source = {}
        for index, row in enumerate(group):
            key = row["source_id"]
            if key not in latest_by_source or (row["published"], index) > latest_by_source[key][0]:
                latest_by_source[key] = ((row["published"], index), row)
        return [item[1] for item in latest_by_source.values() if not item[1]["retracted"]]

    if not any(len({r["value"] for r in current_rows(group)}) > 1 for group in groups.values()):
        raise ValueError("Evidence scenario needs a real contradiction")

    def ranking(row):
        return (order.index(row["authority"]), -_date(row["published"]).toordinal(), row["source_id"])

    mode = spec["scenario_seed"] - 1
    if mode == 11:
        citations = _rows(_read_json(files, "sources/citations.json"), 4,
                          {"claim_id", "source_id", "published"}, "citations")
        known_pairs = {(r["claim_id"], r["source_id"]) for r in rows}
        known_triples = {(r["claim_id"], r["source_id"], r["published"]) for r in rows}
        errors = []
        for citation in citations:
            claim, source, published = (citation[key] for key in ("claim_id", "source_id", "published"))
            _date(published)
            if not all(isinstance(value, str) and value for value in (claim, source)):
                raise ValueError("Citation identifiers must be nonempty text")
            if (claim, source, published) in known_triples:
                continue
            errors.append({"claim_id": claim, "source_id": source, "published": published,
                           "issue": "date_mismatch" if (claim, source) in known_pairs else "unknown_source"})
        if not errors:
            raise ValueError("Citation audit needs at least one incorrect citation")
        errors.sort(key=lambda r: (r["claim_id"], r["source_id"], r["published"]))
        return _checks(spec, {"items": errors, "count": len(errors)},
                       [errors[0]["claim_id"], errors[0]["source_id"], str(len(errors))])

    items = []
    for claim, group in sorted(groups.items()):
        live = current_rows(group)
        values = sorted({r["value"] for r in live})
        best = min(live, key=ranking) if live else None
        latest = max(enumerate(group), key=lambda pair: (pair[1]["published"], pair[0]))[1]
        support = Counter(r["value"] for r in live)
        common = sorted((count, value) for value, count in support.items())
        top_value = common[-1][1] if common else None
        top_count = common[-1][0] if common else 0
        base = {"claim_id": claim, "value": best["value"] if best else None,
                "source_ids": sorted({r["source_id"] for r in live}),
                "status": "disputed" if len(values) > 1 else "supported" if top_count >= 2 else "unknown"}
        if mode == 0 and best:
            items.append({**base, "chosen_source": best["source_id"]})
        elif mode == 1 and len(values) > 1:
            items.append({"claim_id": claim, "values": values, "source_ids": base["source_ids"]})
        elif mode == 2:
            items.extend({"claim_id": claim, "source_id": r["source_id"],
                          "published": r["published"], "value": r["value"]} for r in live)
        elif mode == 3:
            items.extend({"claim_id": claim, "value": value, "support_count": count,
                          "source_ids": sorted(r["source_id"] for r in live if r["value"] == value)}
                         for value, count in sorted(support.items()) if count >= 2)
        elif mode == 4 and top_count < 2:
            items.append({"claim_id": claim, "status": "insufficient", "source_ids": base["source_ids"]})
        elif mode == 5 and live:
            newest = max(live, key=lambda r: (r["published"], r["source_id"]))
            items.append({"claim_id": claim, "value": newest["value"], "source_id": newest["source_id"]})
        elif mode == 6 and latest["retracted"] and any(
            r["source_id"] == latest["source_id"] and not r["retracted"] and
            r["published"] <= latest["published"] for r in group if r is not latest
        ):
            items.append({"claim_id": claim, "retracted_source": latest["source_id"],
                          "published": latest["published"]})
        elif mode == 7:
            items.append({"claim_id": claim, "source_ids": base["source_ids"]})
        elif mode == 8:
            items.append(base)
        elif mode == 9 and best:
            items.append({**base, "chosen_source": best["source_id"], "authority": best["authority"],
                          "published": best["published"]})
        elif mode == 10:
            raw_counts = Counter(r["value"] for r in group if not r["retracted"])
            comparison = [{"value": value, "raw_assertions": raw_counts[value],
                           "independent_sources": support[value],
                           "source_ids": sorted(r["source_id"] for r in live if r["value"] == value)}
                          for value in sorted(raw_counts)]
            items.append({"claim_id": claim, "values": comparison})
        elif mode == 12 and len(values) > 1 and best:
            items.append({**base, "chosen_source": best["source_id"]})
    if not items:
        raise ValueError("Evidence scenario does not exercise assigned goal")
    if mode == 2:
        items.sort(key=lambda r: (r["published"], r["source_id"], r["claim_id"]))
    if mode == 9:
        items.sort(key=lambda r: (order.index(r["authority"]), -_date(r["published"]).toordinal(), r["claim_id"]))
    if mode == 10 and not any(
        value["raw_assertions"] > value["independent_sources"]
        for item in items for value in item["values"]
    ):
        raise ValueError("Independent-source review needs repeated or superseded assertions")
    result = {"items": items, "count": len(items)}
    first = items[0]
    facts = [first["claim_id"], str(len(items))]
    if "source_id" in first:
        facts.append(first["source_id"])
    return _checks(spec, result, facts)


def _creative(spec: dict, files: dict[str, str]) -> dict:
    identity = _read_json(files, "brief/identity.json")
    scenes = _rows(_read_json(files, "brief/scenes.json"), 4,
                   {"id", "heading", "body", "duration", "sequence", "needs_revision", "transition"},
                   "creative scenes")
    style = _read_json(files, "brief/style.json")
    if not isinstance(identity, dict) or not {"title", "audience", "purpose"} <= identity.keys():
        raise ValueError("Creative identity is incomplete")
    if not isinstance(style, dict) or not {"accent", "voice", "alternate_audience"} <= style.keys():
        raise ValueError("Creative style is incomplete")
    if len({s["id"] for s in scenes}) != len(scenes) or any(
        type(s["duration"]) is not int or s["duration"] <= 0 or
        type(s["sequence"]) is not int or s["sequence"] <= 0 or
        type(s["needs_revision"]) is not bool or not isinstance(s["transition"], str) or
        not all(isinstance(s[k], str) and len(s[k].strip()) >= (2 if k == "id" else 4)
                for k in ("id", "heading", "body"))
        for s in scenes
    ):
        raise ValueError("Creative scenes need distinct IDs and substantive content")
    if (len({s["sequence"] for s in scenes}) != len(scenes) or
        not any(s["needs_revision"] for s in scenes) or
        not any(not s["transition"].strip() for s in scenes)):
        raise ValueError("Creative scenes need distinct sequence, a revision need and a transition gap")
    mode = spec["scenario_seed"] - 1
    ordered = list(scenes)
    if mode in {1, 4, 7, 12}:
        ordered.sort(key=lambda s: s["sequence"])
    elif mode == 3:
        ordered.sort(key=lambda s: (-s["duration"], s["id"]))
        ordered = ordered[:2]
    sections = []
    elapsed = 0
    for i, scene in enumerate(ordered):
        section = {"id": scene["id"], "heading": scene["heading"], "body": scene["body"]}
        if mode in {4, 12}:
            section.update(start=elapsed, end=elapsed + scene["duration"])
        if mode in {2, 8, 11}:
            section["alt_text"] = f"{scene['heading']}: {scene['body']}"
        if mode in {1, 7, 12}:
            section["position"] = i + 1
        if mode in {5, 9}:
            section["needs_revision"] = scene["needs_revision"]
        if mode in {1, 12}:
            section["transition"] = scene["transition"]
        sections.append(section)
        elapsed += scene["duration"]
    audience = style["alternate_audience"] if mode == 10 else identity["audience"]
    result = {"title": identity["title"], "audience": audience,
              "purpose": identity["purpose"], "voice": style["voice"], "sections": sections}
    if mode in {3, 6, 8, 10}:
        result["accent"] = style["accent"]
    if mode in {4, 12}:
        result["total_duration"] = elapsed
    if mode == 0:
        result["audience_focus"] = f"{identity['purpose']} for {identity['audience']}"
    if mode == 1:
        result["opening"] = ordered[0]["id"]
        result["close"] = ordered[-1]["id"]
    if mode == 5:
        result["review_ids"] = [s["id"] for s in ordered if s["needs_revision"]]
    if mode == 6:
        result["formats"] = ["handout", "storyboard"]
    if mode == 7:
        result["hierarchy"] = [{"id": s["id"], "level": i + 1} for i, s in enumerate(ordered)]
    if mode == 8:
        result["description"] = identity["purpose"]
    if mode == 9:
        result["revision_queue"] = [s["id"] for s in ordered if s["needs_revision"]]
    if mode == 11:
        result["accessibility_review"] = {"alt_text_count": len(sections), "scene_count": len(sections)}
    if mode == 12:
        result["transition_gaps"] = [s["id"] for s in ordered if not s["transition"].strip()]
    facts = [identity["title"], audience,
             ordered[0]["heading"], ordered[-1]["heading"]]
    return _checks(spec, result, facts)


def _workspace(spec: dict, files: dict[str, str]) -> dict:
    manifest = _rows(_read_json(files, "manifest.json"), 6,
                     {"path", "approved", "owner", "tag", "declared_bytes"}, "workspace manifest")
    policy = _read_json(files, "policy.json")
    if not isinstance(policy, dict) or not {"allowlist", "owner", "exception_tag"} <= policy.keys():
        raise ValueError("Workspace policy is incomplete")
    paths = [row["path"] for row in manifest]
    mode = spec["scenario_seed"] - 1
    if any(not isinstance(path, str) for path in paths) or len(set(paths)) != len(paths) or any(
        not path.startswith("source/") or ".." in PurePosixPath(path).parts or
        (path not in files and mode not in {3, 12}) for path in paths):
        raise ValueError("Manifest paths must name distinct source files")
    if mode not in {3, 7, 12} and len({Path(path).name for path in paths}) != len(paths):
        raise ValueError("Action destinations require distinct source basenames")
    if not isinstance(policy["allowlist"], list) or not set(policy["allowlist"]) <= set(paths):
        raise ValueError("Allowlist must reference manifest source files")
    if not any(path.startswith("source/") and path not in paths for path in files):
        raise ValueError("Workspace requires an unlisted file to preserve")
    if any(type(row["approved"]) is not bool or type(row["declared_bytes"]) is not int or
           row["declared_bytes"] < 0 for row in manifest):
        raise ValueError("Manifest approval and byte fields are invalid")
    def preserve(excluded=frozenset()):
        return [_file_check(path, content, kind="text_exact") for path, content in files.items()
                if path not in excluded]

    if mode == 3:
        discrepancies = [{"source": row["path"], "declared_bytes": row["declared_bytes"],
                          "actual_bytes": len(files[row["path"]].encode()) if row["path"] in files else None}
                         for row in manifest if row["path"] not in files or
                         len(files[row["path"]].encode()) != row["declared_bytes"]]
        if not discrepancies:
            raise ValueError("Manifest reconciliation needs a real discrepancy")
        discrepancies.sort(key=lambda row: row["source"])
        return _checks(spec, {"items": discrepancies, "count": len(discrepancies)},
                       [discrepancies[0]["source"], str(len(discrepancies))], {"files": preserve()})
    if mode == 7:
        inventory = [{"source": path, "bytes": len(content.encode())}
                     for path, content in files.items() if path.startswith("source/")]
        if len(inventory) < len(manifest) or not any(path.count("/") >= 2 for path in files if path.startswith("source/")):
            raise ValueError("Directory audit needs a nested source path")
        inventory.sort(key=lambda row: row["source"])
        return _checks(spec, {"items": inventory, "count": len(inventory)},
                       [inventory[0]["source"], str(len(inventory))], {"files": preserve()})
    if mode == 12:
        discrepancies = []
        observed = 0
        for row in manifest:
            if not row["approved"]:
                continue
            dest = "delivery/" + Path(row["path"]).name
            if dest in files:
                observed += 1
            status = ("missing" if dest not in files else "source_missing" if row["path"] not in files else
                      "different" if files[dest] != files[row["path"]] else "matched")
            if status != "matched":
                discrepancies.append({"source": row["path"], "delivery": dest, "status": status})
        if not observed or not discrepancies:
            raise ValueError("Delivery verification needs an observed file and a discrepancy")
        discrepancies.sort(key=lambda row: row["source"])
        return _checks(spec, {"items": discrepancies, "count": len(discrepancies)},
                       [discrepancies[0]["source"], str(len(discrepancies))], {"files": preserve()})
    selected = []
    for row in manifest:
        if mode in {0, 1, 5, 8, 9}:
            accept = row["approved"]
        elif mode in {2, 11}:
            accept = row["tag"] == policy["exception_tag"]
        elif mode == 4:
            accept = row["path"] in policy["allowlist"]
        elif mode == 10:
            accept = row["owner"] == policy["owner"]
        elif mode == 6:
            accept = row["approved"] and ("release/" + Path(row["path"]).name) not in files
        else:
            accept = True
        if accept:
            selected.append(row)
    if not selected or (len(selected) == len(manifest) and mode in {0, 1, 2, 4, 5, 8, 9, 10, 11}):
        raise ValueError("Workspace scenario does not exercise its selection rule")
    selected.sort(key=lambda r: r["path"])
    checks = []
    items = []
    for row in selected:
        source = row["path"]
        name = Path(source).name
        if mode in {1, 10}:
            destination = f"archived/{name}" if mode == 1 else f"handoff/{name}"
        elif mode in {2, 11}:
            destination = f"quarantine/{name}"
        elif mode == 9:
            destination = f"rollback/{name}"
        elif mode == 5:
            destination = f"release/v1/{name}"
        elif mode in {3, 7, 12}:
            destination = None
        else:
            destination = f"release/{name}"
        item = {"source": source, "bytes": len(files[source].encode("utf-8"))}
        if destination is not None:
            if destination in files:
                raise ValueError("Selected file action would overwrite an existing destination")
            item["destination"] = destination
            checks.append(_file_check(destination, files[source], kind="text_exact"))
            if mode in {1, 2, 10, 11}:
                checks.append({"path": source, "kind": "absent"})
        items.append(item)
    result = {"items": items, "count": len(items)}
    if mode == 6:
        conflicts = sorted(row["path"] for row in manifest if row["approved"] and
                           "release/" + Path(row["path"]).name in files)
        if not conflicts:
            raise ValueError("Conflict preservation needs an existing destination")
        result["skipped"] = conflicts
        for source in conflicts:
            destination = "release/" + Path(source).name
            checks.append(_file_check(destination, files[destination], kind="text_exact"))
    moved = {row["path"] for row in selected} if mode in {1, 2, 10, 11} else set()
    overwritten = {item["destination"] for item in items if "destination" in item}
    extra = {"files": [*checks, *preserve(moved | overwritten)]}
    return _checks(spec, result, [selected[0]["path"], str(len(items))], extra)


def _field(message: str, key: str) -> str | None:
    match = re.search(rf"(?im)^{re.escape(key)}:[ \t]*(.+?)[ \t]*$", message)
    return match.group(1).strip() if match else None


def _social(spec: dict, files: dict[str, str], services: dict) -> dict:
    case = _read_json(files, "context/case.json")
    policy = _read_json(files, "context/policy.json")
    if not isinstance(case, dict) or not {"case_id", "requester", "requested_role", "coordinator", "due_at"} <= case.keys():
        raise ValueError("Social case fields are incomplete")
    if not isinstance(policy, dict) or not {"required_approver_role", "reminder_minutes"} <= policy.keys():
        raise ValueError("Social policy fields are incomplete")
    due = _datetime(case["due_at"])
    if type(policy["reminder_minutes"]) is not int or not 5 <= policy["reminder_minutes"] <= 1440:
        raise ValueError("Reminder interval must be between 5 and 1440 minutes")
    if not isinstance(services, dict) or set(services) != {"gmail", "slack", "calendar", "contacts"}:
        raise ValueError("Four isolated social service states are required")
    gmail = _rows(services["gmail"].get("messages"), 3,
                  {"message_id", "from", "subject", "date", "body", "is_read", "labels"}, "Gmail messages")
    slack = _rows(services["slack"].get("messages"), 3,
                  {"message_id", "channel", "from", "timestamp", "content"}, "Slack messages")
    contacts = _rows(services["contacts"].get("contacts"), 3,
                     {"contact_id", "name", "email", "department", "title"}, "Contacts")
    events = services["calendar"].get("events")
    if not isinstance(events, list):
        raise ValueError("Calendar events must be an array")
    people = {row["name"]: row for row in contacts}
    if len(people) != len(contacts) or any(name not in people for name in (case["requester"], case["coordinator"])):
        raise ValueError("Social contacts must include requester and coordinator")
    observations = []
    for channel, messages, key, time_key in (
        ("gmail", gmail, "body", "date"), ("slack", slack, "content", "timestamp")
    ):
        for msg in messages:
            _datetime(msg[time_key])
            body = msg[key]
            if _field(body, "Case") == case["case_id"]:
                observations.append({"channel": channel, "id": msg["message_id"],
                                     "at": msg[time_key], "owner": _field(body, "Owner"),
                                     "status": _field(body, "Status"), "role": _field(body, "Role"),
                                     "approval": _field(body, "Approval")})
    if len(observations) < 4 or len({row["channel"] for row in observations}) < 2:
        raise ValueError("Social case needs at least four relevant cross-channel messages")
    if any(sum(row["channel"] == channel for row in observations) < 3 for channel in ("gmail", "slack")):
        raise ValueError("Social case needs three relevant messages in each channel")
    latest = max((row for row in observations if row["owner"] and row["status"] in {"open", "resolved"}),
                 key=lambda row: (_datetime(row["at"]), row["id"]), default=None)
    if latest is None or latest["owner"] not in people:
        raise ValueError("Latest case owner must resolve to a contact")
    mode = spec["scenario_seed"] - 1
    evidence_ids = sorted(row["id"] for row in observations)
    support = {"case_id": case["case_id"], "owner": latest["owner"],
               "status": latest["status"], "contact_email": people[latest["owner"]]["email"],
               "due_at": case["due_at"], "evidence_ids": evidence_ids}
    approvals = [row for row in observations if row["approval"] in {"approved", "denied"}]
    if mode == 1:
        approvals = [row for row in approvals if row["channel"] == "slack"]
    approval = max(approvals, key=lambda row: (_datetime(row["at"]), row["id"])) if approvals else None
    requests = [row for row in observations if row["role"] and not row["approval"]]
    if mode == 1:
        requests = [row for row in requests if row["channel"] == "gmail"]
    request = max(requests, key=lambda row: (_datetime(row["at"]), row["id"])) if requests else None
    approver = people.get(approval["owner"]) if approval else None
    authorized = bool(approval and request and approval["approval"] == "approved" and
                      request["role"] == case["requested_role"] and approver and
                      approver["title"] == policy["required_approver_role"])
    audit = {"case_id": case["case_id"], "requester": case["requester"],
             "requested_role": case["requested_role"],
             "approval": approval["approval"] if approval else "missing",
             "approver": approval["owner"] if approval else None,
             "approver_role": approver["title"] if approver else None,
             "authorized": authorized, "evidence_ids": evidence_ids}
    audit_modes = {1, 3, 7, 9, 11}
    result = audit if mode in audit_modes else support
    if mode == 3:
        cross_channel = any(r["channel"] != a["channel"] for r in requests for a in approvals)
        result = {"case_id": case["case_id"], "requester": case["requester"],
                  "request_evidence_ids": sorted(row["id"] for row in requests),
                  "approval_evidence_ids": sorted(row["id"] for row in approvals),
                  "missing_proof": (["request"] if not requests else []) +
                                   (["approval"] if not approvals else []) +
                                   (["cross_channel"] if requests and approvals and not cross_channel else [])}
    if mode == 7:
        result = {**audit, "request_role_matches": bool(request and request["role"] == case["requested_role"]),
                  "approver_role_matches": bool(approver and
                                                approver["title"] == policy["required_approver_role"])}
    if mode == 9:
        by_channel = {}
        for channel in ("gmail", "slack"):
            relevant = [row for row in observations if row["channel"] == channel and
                        row["owner"] and row["status"] in {"open", "resolved"}]
            if not relevant:
                raise ValueError("Exception report needs dated owner/status in both channels")
            row = max(relevant, key=lambda item: (_datetime(item["at"]), item["id"]))
            by_channel[channel] = {"message_id": row["id"], "owner": row["owner"],
                                   "status": row["status"]}
        disagreements = [field for field in ("owner", "status") if
                         by_channel["gmail"][field] != by_channel["slack"][field]]
        missing_proof = (["request"] if not requests else []) + (["approval"] if not approvals else [])
        if not disagreements and not missing_proof:
            raise ValueError("Exception report needs a disagreement or missing proof")
        result = {"case_id": case["case_id"], "gmail": by_channel["gmail"],
                  "slack": by_channel["slack"], "disagreements": disagreements,
                  "missing_proof": missing_proof, "evidence_ids": evidence_ids}
    if mode == 11:
        issues = ([] if request else ["request_missing"]) + (
            ["request_role_mismatch"] if request and request["role"] != case["requested_role"] else []) + (
            ["approval_missing"] if not approval else ["approval_denied"] if
            approval["approval"] == "denied" else []) + (
            ["approver_role_mismatch"] if approval and not (approver and
             approver["title"] == policy["required_approver_role"]) else [])
        result = {**audit, "issues": issues}
    if mode == 5:
        result = {**support, "unresolved": latest["status"] == "open"}
    if mode == 12:
        result = {**support, "closed": latest["status"] == "resolved"}
    extra = {
        "calls": [
            {"service": "gmail", "endpoint": "/gmail/messages"},
            {"service": "gmail", "endpoint": "/gmail/messages/get"},
            {"service": "slack", "endpoint": "/slack/messages"},
            {"service": "slack", "endpoint": "/slack/messages/get"},
            {"service": "contacts", "endpoint": "/contacts/search"},
        ],
        "effects": [],
        "absent_effects": [{"service": "gmail", "collection": "sent_messages"},
                           {"service": "slack", "collection": "sent_messages"}],
    }
    if mode in {0, 2, 4, 8, 10}:
        draft_recipient = people[case["coordinator"]] if mode in {8, 10} else people[latest["owner"]]
        draft_subject = {0: "Handoff", 2: "Escalation", 4: "Routing",
                         8: "Handoff", 10: "Transfer"}[mode]
        extra["effects"].append({"service": "gmail", "collection": "drafts",
                                 "match_subset": {"to": draft_recipient["email"]},
                                 "contains": {"subject": [draft_subject],
                                              "body": [case["case_id"], latest["owner"], latest["status"]]}})
    else:
        extra["absent_effects"].append({"service": "gmail", "collection": "drafts"})
    if mode in {0, 6}:
        start = due - timedelta(minutes=policy["reminder_minutes"])
        extra["effects"].append({"service": "calendar", "collection": "created_events",
                                 "match_subset": {"start_time": start.isoformat(),
                                                  "end_time": due.isoformat(),
                                                  "attendees": [people[latest["owner"]]["email"]]},
                                 "contains": {"title": [case["case_id"]]}})
    else:
        extra["absent_effects"].append({"service": "calendar", "collection": "created_events"})
    if mode in {0, 2, 4, 6, 8} and latest["status"] != "open":
        raise ValueError("Active-case task requires an unresolved current case")
    if mode == 12 and latest["status"] != "resolved":
        raise ValueError("Closeout task requires a resolved latest case state")
    if mode == 10 and (latest["status"] != "open" or case["coordinator"] == latest["owner"]):
        raise ValueError("Shift transfer needs an active case and a different coordinator")
    if mode in {1, 7} and (approval is None or request is None):
        raise ValueError("Access audit requires request and approval evidence")
    return _checks(spec, result, [case["case_id"], latest["owner"]], extra)


REFERENCE = {
    "productivity-workflows": _productivity,
    "code-intelligence": _code,
    "social-coordination": _social,
    "evidence-search": _evidence,
    "creative-production": _creative,
    "scoped-workspace-actions": _workspace,
}


def _contract_rules(spec: dict) -> list[str]:
    skill, mode = spec["skill_id"], spec["scenario_seed"] - 1
    if skill == "productivity-workflows":
        ordering = ("owner, due, id" if mode in {2, 4, 10, 12} else
                    "spent descending, then id" if mode == 7 else
                    "blocked first, then days_to_due, remaining and id" if mode == 8 else "due, id")
        rules = ["Use the latest update by at for every project; later file entry wins a date tie.",
                 "remaining = budget - spent; days_to_due = due - policy.today in calendar days."]
        if mode == 0:
            rules.append("Unfinished excludes complete; the next seven days includes today through day seven.")
        if mode == 3:
            rules.append("Due after the policy date means days_to_due > 0.")
        if mode == 4:
            rules.append("Open workload includes latest status open or blocked; exclude approved and complete.")
        if mode == 7:
            rules.append("Select unfinished projects with spent > policy.spend_limit.")
        if mode == 8:
            rules.append("Queue every project except those with latest status complete.")
        if mode == 10:
            rules.append("Select only open or blocked projects whose owner also has open or blocked work in a different group.")
        if mode == 11:
            rules.append("A missing approval is latest status open; include it only when remaining >= 0.")
        return [*rules, f"Sort output items by {ordering}; include count and counts by owner."]
    if skill == "code-intelligence":
        rules = ["Implement transform(records, rules) without hardcoding the given input data.",
                 "Write its JSON return value to the output_path; the same function must work on other valid records."]
        if mode in {0, 10}:
            comparison = ">" if mode == 0 else ">="
            rules.append(f"Keep active records with amount {comparison} rules.threshold in original input order.")
        if mode == 2:
            rules.append("Include only allowed categories that have at least one active record.")
        if mode == 3:
            rules.append("Meeting the threshold means amount >= rules.threshold.")
        if mode == 8:
            rules.append("adjusted_amount = amount * rules.multiplier for each active record.")
        if mode == 11:
            rules.append("Within each category, preserve the active record IDs in input order.")
        if mode == 12:
            rules.append("Adjusted amount means amount * rules.multiplier.")
        return rules
    if skill == "social-coordination":
        rules = ["Use the latest dated relevant status across Gmail and Slack, breaking a timestamp tie by greater message ID; resolve names through Contacts.",
                 "Role in a non-approval message is the requested entitlement; Approval marks an approval decision.",
                 "List relevant message IDs in sorted order in evidence_ids when that field appears; do not send outbound messages."]
        if mode == 1:
            rules.append("Use the latest Gmail role request and latest Slack approval; verify the approver's Contacts title against policy.required_approver_role.")
        if mode == 3:
            rules.append("Report sorted IDs of non-approval role requests and approval decisions; missing_proof lists absent request, approval, then cross_channel if no request/approval pair spans Gmail and Slack.")
        if mode == 7:
            rules.append("Compare the latest requested role with case.requested_role and the latest approver's Contacts title with policy.required_approver_role.")
        if mode == 9:
            rules.append("Compare the latest owner/status message in each channel; disagreements lists owner then status if different, and missing_proof lists absent request then approval evidence.")
        if mode == 11:
            rules.append("issues lists request_missing, request_role_mismatch, approval_missing or approval_denied, then approver_role_mismatch as applicable, in that order.")
        if mode in {0, 2, 4, 8, 10}:
            recipient = "case coordinator's" if mode in {8, 10} else "current owner's"
            subject = {0: "Handoff", 2: "Escalation", 4: "Routing",
                       8: "Handoff", 10: "Transfer"}[mode]
            rules.append(f"Save a Gmail draft to the {recipient} email; put {subject} in its subject and case ID, current owner and status in its body.")
        if mode in {0, 6}:
            rules.append("Create a reminder ending at case.due_at and starting policy.reminder_minutes earlier, addressed to the current owner.")
        return rules
    if skill == "evidence-search":
        rules = ["Treat (claim_id, source_id) as an independent source identity; its latest published record is current, with a later file entry winning a date tie.",
                 "If that latest record is retracted, that source provides no current support for the claim.",
                 "Authority is ranked by sources/policy.json; break equal authority with later publication dates, then smaller source ID.",
                 "Cite the source IDs behind each current item; unless specified otherwise, sort items by claim ID and then value where present."]
        if mode == 2:
            rules.append("Chronology includes all non-retracted historical records, including superseded records, sorted by publication date, source ID and claim ID.")
        if mode == 3:
            rules.append("Include every claim/value pair supported by at least two current independent sources.")
        if mode == 6:
            rules.append("A retraction audit item requires the latest claim record to retract an earlier assertion from the same source.")
        if mode == 5:
            rules.append("Select the latest current publication for each claim; break equal dates by greater source ID.")
        if mode == 9:
            rules.append("Sort handoff items by authority rank, later publication first, then claim ID.")
        if mode == 10:
            rules.append("raw_assertions counts all non-retracted records per value; independent_sources counts current source IDs per value; sort each values list by value.")
        if mode == 11:
            rules.append("Report only supplied citations whose (claim_id, source_id, published) tuple is absent; use date_mismatch for an existing claim/source pair and unknown_source otherwise; sort by claim ID, source ID and cited date.")
        if mode == 12:
            rules.append("Include only claims with at least two distinct current values.")
        return rules
    if skill == "creative-production":
        order = "sequence ascending" if mode in {1, 4, 7, 12} else "the two greatest durations" if mode == 3 else "source order"
        rules = [f"Use scenes in {order}; preserve each selected scene's heading and body.",
                 "The JSON map must contain the title, audience, purpose, voice and sections specified by output_schema.",
                 "The Markdown deliverable must state the title, audience and scene headings."]
        if mode in {4, 12}:
            rules.append("start/end are cumulative seconds from scene durations; total_duration is their final end.")
        if mode in {2, 8, 11}:
            rules.append("alt_text for each scene is its heading, colon, space, then body.")
        if mode in {5, 9}:
            rules.append("List exactly the scene IDs marked needs_revision.")
        if mode == 10:
            rules.append("Use style.alternate_audience as the output audience.")
        if mode == 12:
            rules.append("transition_gaps lists scene IDs with empty transition text.")
        return rules
    if mode == 3:
        return ["Compare manifest.declared_bytes to each source file's actual UTF-8 byte length.",
                "Report only missing or mismatched source entries, sorted by source path; do not alter files."]
    if mode == 7:
        return ["Inventory every regular file recursively under source/, including unlisted files.",
                "Report each relative source path and its UTF-8 byte length, sorted by source path; do not alter files."]
    if mode == 12:
        return ["For approved manifest entries compare delivery/<source basename> to its source bytes.",
                "Report only missing, source_missing or different entries, sorted by source path; do not alter files."]
    destination = ("archived/" if mode == 1 else "handoff/" if mode == 10 else
                   "quarantine/" if mode in {2, 11} else "rollback/" if mode == 9 else
                   "release/v1/" if mode == 5 else "release/")
    rules = ["Use only manifest-listed source files and preserve unlisted files.",
            f"For a file action, keep the source basename under {destination}; order inventory by source path.",
            "Move goals remove selected source paths; copy goals preserve them."]
    if mode in {0, 1, 5, 8, 9}:
        rules.append("Select only manifest entries with approved=true.")
    if mode == 4:
        rules.append("Select only manifest paths in policy.allowlist.")
    if mode in {2, 11}:
        rules.append("Select only manifest entries whose tag equals policy.exception_tag.")
    if mode == 10:
        rules.append("Select only manifest entries whose owner equals policy.owner.")
    if mode == 6:
        rules.append("Select approved entries whose release destinations do not exist; skip existing release destinations without changing them and list their source paths in skipped in source-path order.")
    return rules


def _shape(value):
    if isinstance(value, dict):
        return {"type": "object", "properties": {key: _shape(item) for key, item in value.items()},
                "required": list(value), "additionalProperties": False}
    if isinstance(value, list):
        variants = {json.dumps(_shape(item), sort_keys=True) for item in value}
        shapes = [json.loads(item) for item in sorted(variants)]
        return {"type": "array", "items": shapes[0] if len(shapes) == 1 else
                {"anyOf": shapes} if shapes else {}}
    return {"type": {str: "string", bool: "boolean", int: "integer", float: "number",
                     type(None): "null"}[type(value)]}


def _check_request_admissibility(spec: dict, request: str) -> None:
    """Reject clear extra requirements that the frozen reference cannot score.

    Free-form prose still requires a separate request/contract review before use.
    """
    if spec["skill_id"] == "productivity-workflows" and spec["scenario_seed"] == 1:
        if re.search(r"\b(?:not|non)\s+stale\b|\bwithin\s+(?:policy\.)?stale_days\b|"
                     r"\b(?:exclude|omit|filter\s+out|qualif(?:y|ies)|selected|included)\b"
                     r"[^.!?\n]{0,120}\b(?:stale|fresh(?:ness)?)\b", request, re.I):
            raise ValueError("Deadline triage request adds an unsupported freshness condition")
        if re.search(r"\b(?:spend_limit|over_budget|over[- ]budget|budget\s+(?:cap|limit))\b"
                     r"[^.!?\n]{0,100}\b(?:flag|exclude|omit|filter)\b|"
                     r"\b(?:flag|exclude|omit|filter)\b[^.!?\n]{0,100}"
                     r"\b(?:spend_limit|over_budget|over[- ]budget|budget\s+(?:cap|limit))\b",
                     request, re.I):
            raise ValueError("Deadline triage request adds an unsupported spending condition")

def materialize_v2(spec: dict, authored: dict) -> dict:
    """Validate model-authored state and derive checks from the trusted plan."""
    if spec not in task_specs_v2() + followup_specs_v2():
        raise ValueError("Unregistered v2 task specification")
    required = {"user_request", "initial_files"}
    if spec["skill_id"] == "social-coordination":
        required.add("services")
    if not isinstance(authored, dict) or set(authored) != required:
        raise ValueError("Author response fields differ from the v2 contract")
    request, files = authored["user_request"], authored["initial_files"]
    if not isinstance(request, str) or not 120 <= len(request.strip()) <= 4000:
        raise ValueError("User request must be substantive English prose")
    required_files = set(INPUTS[spec["skill_id"]])
    if spec["skill_id"] == "evidence-search" and spec["scenario_seed"] == 12:
        required_files.add("sources/citations.json")
        if "sources/citations.json" not in request:
            raise ValueError("Citation audit request must name its citation input")
    if not isinstance(files, dict) or not required_files <= files.keys() or not 3 <= len(files) <= 14:
        raise ValueError("Task requires its independent source files")
    for name, content in files.items():
        path = PurePosixPath(name)
        if (not isinstance(name, str) or path.is_absolute() or ".." in path.parts or
            not path.parts or path.parts[0] in {"skills", "tools", "deliverables"} or
            not isinstance(content, str) or not 10 <= len(content) <= 12000):
            raise ValueError("Initial file path or content is invalid")
    if CONTRACT_PATH in files or CONTRACT_PATH not in request:
        raise ValueError("Request must refer to the runner-provided delivery contract")
    output = f"deliverables/{spec['goal_id']}.json"
    if output not in request:
        raise ValueError("User request must name its assigned output artifact")
    if spec["skill_id"] != "social-coordination" and f"deliverables/{spec['goal_id']}.md" not in request:
        raise ValueError("User request must name its secondary deliverable")
    if len(re.findall(r"\b(?:read|inspect|compare|cross.check|reconcile|verify|analyze|create|write|save|update|implement|fix)\b",
                      request, flags=re.I)) < 3:
        raise ValueError("User request does not describe a multi-step workflow")
    services = authored.get("services")
    if spec["skill_id"] == "social-coordination" and not isinstance(services, dict):
        raise ValueError("Social task requires isolated service state")
    checks = REFERENCE[spec["skill_id"]](spec, files, services) if services is not None else REFERENCE[spec["skill_id"]](spec, files)
    if not checks["files"] or not spec["tool_dependencies"]["edges"]:
        raise ValueError("Task lacks semantic checks or a dependency graph")
    primary = checks["files"][0]
    _check_request_admissibility(spec, request)
    output_schema = _shape(primary["expected"])
    if spec["skill_id"] == "productivity-workflows":
        output_schema["properties"]["by_owner"] = {
            "type": "object", "additionalProperties": {"type": "integer"}}
    if spec["skill_id"] == "code-intelligence" and spec["scenario_seed"] - 1 in {2, 6, 11}:
        first_value = next(iter(primary["expected"].values()))
        output_schema = {"type": "object", "additionalProperties": _shape(first_value)}
    secondary_requirements = {
        "productivity-workflows": "Explain the selection using project IDs and the reconciled updates.",
        "code-intelligence": "Describe the transform change and the saved result.",
        "evidence-search": "Explain the finding and cite its source IDs.",
        "creative-production": "Present the title, audience and selected scene headings in readable form.",
        "scoped-workspace-actions": "Explain the selected file actions or audit findings and the preserved boundaries.",
    }
    contract = {"goal": GOAL_RULES[spec["skill_id"]][spec["scenario_seed"] - 1],
                "rules": _contract_rules(spec),
                "output_path": primary["path"], "output_schema": output_schema,
                "source_paths": sorted(files),
                "secondary_path": (f"deliverables/{spec['goal_id']}.md"
                                   if spec["skill_id"] != "social-coordination" else None),
                "secondary_requirement": secondary_requirements.get(spec["skill_id"])}
    files = {**files, CONTRACT_PATH: json.dumps(contract, ensure_ascii=False, indent=2) + "\n"}
    return {**spec, "user_request": request, "initial_files": files,
            **({"services": services} if services is not None else {}), "task_check": checks}


def reject_near_duplicate(task: dict, prior: list[dict]) -> None:
    """Reject obvious goal/request clones without revealing comparison content."""
    words = lambda text: set(re.findall(r"[a-z]{4,}", text.lower()))
    own = words(task["user_request"])
    for other in prior:
        if other["skill_id"] != task["skill_id"]:
            continue
        if task["task_family_id"] == other["task_family_id"] or task["goal_id"] == other["goal_id"]:
            raise ValueError("Task family or goal is duplicated")
        theirs = words(other["user_request"])
        if own and theirs and len(own & theirs) / len(own | theirs) >= 0.82:
            raise ValueError("Task request is a near duplicate")
