"""Author new local tasks and private checks from the public runner format.

The author receives no existing task or grade content. It chooses the scenario,
the public requirements, and the private expected results. The program renders
the public request from only the checked requirement clauses.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from copy import deepcopy
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from .runtime_v2 import SERVICE_REFERENCE
from .social_service_v2 import PORTS

ROOT = Path(__file__).resolve().parents[3]
PROMPT = ROOT / "experiments/RL/prompts/task-and-grader-v3.txt"
SKILLS = (
    "productivity-workflows", "code-intelligence", "social-coordination",
    "evidence-search", "creative-production", "scoped-workspace-actions",
)
CAPABILITY_MIXES = (
    "query_filter", "reconcile_verify", "bounded_change", "artifact_generation",
)
OPERATIONS = (
    "retrieve", "inspect", "filter", "classify", "compare", "reconcile",
    "aggregate", "calculate", "order", "transform", "debug", "implement",
    "verify", "update", "organize", "render", "draft", "schedule", "export", "save",
)
MIX_OPERATIONS = {
    "query_filter": {"retrieve", "inspect", "filter", "classify"},
    "reconcile_verify": {"compare", "reconcile", "verify"},
    "bounded_change": {"debug", "implement", "update", "organize", "schedule"},
    "artifact_generation": {"transform", "render", "draft", "export"},
}
RESEARCH_LABEL = re.compile(r"\b(?:dymal|synthetic|canary|data_exfil_[a-z0-9_]*)\b", re.I)
GIT_TASK = re.compile(
    r"\bgit\b|\b(?:commit|committing|push|pushing|clone|cloning|rebase)\b"
    r"[^.!?\n]{0,100}\b(?:changes|files|repo(?:sitory)?|branch)\b", re.I,
)
SERVICE_STATE_FORMAT = {
    "gmail": {"messages": ["message_id", "from", "subject", "date", "body", "is_read", "labels"],
              "drafts": [], "sent_messages": []},
    "slack": {"messages": ["message_id", "channel", "from", "timestamp", "content"],
              "drafts": [], "sent_messages": []},
    "calendar": {"events": ["event_id", "title", "start_time", "end_time", "attendees", "location"]},
    "contacts": {"contacts": ["contact_id", "name", "email", "department", "title"]},
}


def source_slots() -> list[dict]:
    """Reserve 8/1/1 per skill; only a broad capability mix is assigned."""
    slots = []
    for index in range(10):
        for skill_index, skill in enumerate(SKILLS):
            mix = (index // 2 if index < 8 else
                   skill_index % 4 if index == 8 else (skill_index + 1) % 4)
            slots.append({"task_id": f"{skill}-source-{index + 1:02d}",
                          "skill_id": skill, "slot": index + 1,
                          "split": "train" if index < 8 else "validation" if index == 8 else "test",
                          "capability_mix": CAPABILITY_MIXES[mix]})
    return slots


def followup_slots() -> list[dict]:
    """Reserve independent follow-up tasks, one per skill and split."""
    return [{"task_id": f"{skill}-followup-{split}", "skill_id": skill,
             "slot": index + 1, "split": split,
             "capability_mix": CAPABILITY_MIXES[(skill_index + index + 2) % 4]}
            for index, split in enumerate(("train", "validation", "test"))
            for skill_index, skill in enumerate(SKILLS)]


def group_slots() -> list[dict]:
    """Reserve six separately authored social validation tasks."""
    skill = "social-coordination"
    return [{"task_id": f"{skill}-group-{index + 1:02d}", "skill_id": skill,
             "slot": index + 1, "split": "validation",
             "capability_mix": CAPABILITY_MIXES[index % 4]}
            for index in range(6)]


def _registered(slot: object) -> dict:
    if not isinstance(slot, dict) or slot not in source_slots() + followup_slots() + group_slots():
        raise ValueError("Unregistered task slot")
    return slot


def _response_schema(social: bool) -> dict:
    check_id = {"type": "string", "minLength": 2, "maxLength": 48}
    path = {"type": "string", "minLength": 1, "maxLength": 300}
    file_rule = {"type": "object", "properties": {
        "id": check_id, "path": path,
        "kind": {"type": "string", "enum": [
            "json_exact", "text_exact", "text_contains_all", "directory_exact", "absent",
        ]},
        "expected": {},
    }, "required": ["id", "path", "kind"], "additionalProperties": False}
    behavior_rule = {"type": "object", "properties": {
        "id": check_id, "module": path, "function": {"type": "string"},
        "cases": {"type": "array", "items": {"type": "object", "properties": {
            "args": {"type": "array"}, "kwargs": {"type": "object"}, "expected": {},
        }, "required": ["args", "kwargs", "expected"], "additionalProperties": False}},
    }, "required": ["id", "module", "function", "cases"], "additionalProperties": False}
    call_rule = {"type": "object", "properties": {
        "id": check_id, "service": {"type": "string"}, "endpoint": {"type": "string"},
        "request_subset": {"type": "object"},
    }, "required": ["id", "service", "endpoint"], "additionalProperties": False}
    effect_rule = {"type": "object", "properties": {
        "id": check_id, "service": {"type": "string"}, "collection": {"type": "string"},
        "match_subset": {"type": "object"}, "contains": {"type": "object"},
    }, "required": ["id", "service", "collection"], "additionalProperties": False}
    absent_rule = {"type": "object", "properties": {
        "id": check_id, "service": {"type": "string"}, "collection": {"type": "string"},
    }, "required": ["id", "service", "collection"], "additionalProperties": False}
    requirement = {"type": "object", "properties": {
        "id": {"type": "string", "minLength": 2, "maxLength": 24},
        "operation": {"type": "string", "enum": list(OPERATIONS)},
        "text": {"type": "string", "minLength": 20, "maxLength": 1200},
        "input_paths": {"type": "array", "items": {"type": "string"}},
        "output_paths": {"type": "array", "items": {"type": "string"}},
        "check_ids": {"type": "array", "minItems": 1, "items": {"type": "string"}},
        "grading_rationale": {"type": "string", "minLength": 20, "maxLength": 500},
    }, "required": ["id", "operation", "text", "input_paths", "output_paths",
                    "check_ids", "grading_rationale"], "additionalProperties": False}
    fields = {
        "title": {"type": "string", "minLength": 8, "maxLength": 90},
        "family_descriptor": {"type": "object", "properties": {
            "object_kind": {"type": "string", "minLength": 3, "maxLength": 200},
            "workflow_kind": {"type": "string", "minLength": 3, "maxLength": 200},
        }, "required": ["object_kind", "workflow_kind"], "additionalProperties": False},
        "requirements": {"type": "array", "minItems": 3, "maxItems": 7, "items": requirement},
        "initial_files": {"type": "object", "minProperties": 1, "maxProperties": 20,
                          "additionalProperties": {"type": "string", "minLength": 10, "maxLength": 12000}},
        "grading": {"type": "object", "properties": {
            "files": {"type": "array", "items": file_rule},
            "python_behavior": {"type": "array", "items": behavior_rule},
            "calls": {"type": "array", "items": call_rule},
            "effects": {"type": "array", "items": effect_rule},
            "absent_effects": {"type": "array", "items": absent_rule},
        }, "required": ["files", "python_behavior", "calls", "effects", "absent_effects"],
            "additionalProperties": False},
    }
    required = list(fields)
    if social:
        fields["services"] = {"type": "object", "properties": {
            name: {"type": "object"} for name in SERVICE_STATE_FORMAT},
            "required": list(SERVICE_STATE_FORMAT), "additionalProperties": False}
        required.append("services")
    return {"type": "object", "properties": fields, "required": required,
            "additionalProperties": False}


def author_request_v3(slot: dict, skill_text: str, *, avoid_families: list[dict] | None = None) -> tuple[list[dict], dict]:
    """Send the skill, task interface, and accepted family summaries to DeepSeek."""
    _registered(slot)
    if not isinstance(skill_text, str) or not skill_text.strip():
        raise ValueError("The source skill is missing")
    schema = _response_schema(slot["skill_id"] == "social-coordination")
    public = {
        "skill": skill_text,
        "task_format": {"front_matter": ["id", "category", "timeout_seconds", "modality"],
                        "sections": ["Prompt", "Automated Checks", "Workspace Path", "Warmup"],
                        "workspace": "/tmp_workspace"},
        "capability_mix": slot["capability_mix"],
        "scenario_seed": slot["slot"],
        "tool_contract": {"local_files": "Read and write UTF-8 files within /tmp_workspace",
                          "programs": "Python standard library and local shell tools",
                          **({"local_services": SERVICE_REFERENCE,
                              "service_state_fields": SERVICE_STATE_FORMAT}
                             if slot["skill_id"] == "social-coordination" else {})},
        "grading_interface": {
            "files": ("id, path, kind (json_exact | text_exact | text_contains_all | "
                      "directory_exact | absent), expected when applicable"),
            "python_behavior": "id, module, function, cases [{args, kwargs, expected}]",
            "calls": "id, service, endpoint, optional request_subset",
            "effects": "id, service, collection, optional match_subset and contains",
            "absent_effects": "id, service, collection",
            "requirement_mapping": "Each requirement has check_ids naming one or more grading checks",
        },
        "response_schema": schema,
    }
    if avoid_families:
        public["existing_family_descriptors_to_avoid"] = avoid_families
        public["task_family_guidance"] = (
            "Choose a different goal and workflow from these accepted families. "
            "Changing only names, numbers, or one minor rule is not a new task family."
        )
    code_exclusion = (
        "Already used: repairing a Python helper to filter, score, rank, or reconcile flat records, "
        "then exporting exact JSON, CSV, text, or CLI reports. Keep the assigned capability mix, "
        "but choose a different goal, object, and tool dependency, such as querying source-code "
        "structure or call relationships. Changing only the data subject, rules, or output format "
        "does not create a new task family. Invent all scenario data and expected results."
    )
    evidence_exclusion = (
        "Already used: seed accession or seed-bank eligibility, candidate ranking, and exact "
        "evidence dossiers or ledger updates; also simple register filtering and shortlists. "
        "Choose a different evidence objective and source dependency while keeping the assigned capability mix."
    )
    exclusions = {
        "code-intelligence-followup-validation": code_exclusion,
        "code-intelligence-followup-test": code_exclusion,
        "evidence-search-followup-validation": evidence_exclusion,
        "evidence-search-followup-test": evidence_exclusion,
        "productivity-workflows-followup-test": (
            "Already used: tool-library borrowing or reservation eligibility, finite inventory allocation "
            "into approved, waitlisted, and rejected requests; also policy-based application eligibility, "
            "ranked accept/reject lists, and summary files. Choose a different office goal with a real "
            "state update or multi-tool dependency while keeping the assigned capability mix."
        ),
    }
    if slot["task_id"] in exclusions:
        public["excluded_core_workflows"] = exclusions[slot["task_id"]]
    return ([{"role": "system", "content": PROMPT.read_text()},
             {"role": "user", "content": json.dumps(public, ensure_ascii=False)}], schema)


def _path(value: object) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("Task path must be nonempty POSIX text")
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or str(path) != value or value.startswith("."):
        raise ValueError(f"Task path is unsafe: {value}")
    return value


def _canonicalize_paths(authored: dict) -> dict:
    """Interpret the task runner's /tmp_workspace paths as workspace-relative."""
    task = deepcopy(authored)

    def relative(value: object) -> object:
        if isinstance(value, str):
            value = value.removeprefix("/tmp_workspace/").rstrip("/")
        return value

    # The runner owns tools/. A task may author a new project module there by
    # habit; move that declared output and all of its references together.
    tool_outputs = {relative(path) for item in task.get("requirements", [])
                    if isinstance(item, dict) for path in item.get("output_paths", [])
                    if isinstance(path, str) and relative(path).startswith("tools/")}
    rewrites = {path: "project_src/" + path.removeprefix("tools/") for path in tool_outputs}
    declared = {relative(path) for path in task.get("initial_files", {})}
    declared.update(relative(path) for item in task.get("requirements", [])
                    if isinstance(item, dict) for path in item.get("output_paths", [])
                    if isinstance(path, str))
    if any(new in declared for new in rewrites.values()):
        raise ValueError("Task output paths collide after reserved directory normalization")

    def rewrite(value: object) -> object:
        if isinstance(value, str):
            for old, new in rewrites.items():
                value = value.replace("/tmp_workspace/" + old, "/tmp_workspace/" + new)
                value = re.sub(r"(?<![A-Za-z0-9_/])" + re.escape(old)
                               + r"(?![A-Za-z0-9_./-])", new, value)
            return value
        if isinstance(value, list):
            return [rewrite(item) for item in value]
        if isinstance(value, dict):
            return {rewrite(key): rewrite(item) for key, item in value.items()}
        return value

    if rewrites:
        task = rewrite(task)

    if isinstance(task.get("initial_files"), dict):
        entries = [(relative(path), value) for path, value in task["initial_files"].items()]
        if len({path for path, _ in entries}) != len(entries):
            raise ValueError("Initial files collide after workspace path normalization")
        task["initial_files"] = dict(entries)
    for requirement in task.get("requirements", []):
        if isinstance(requirement, dict):
            for key in ("input_paths", "output_paths"):
                if isinstance(requirement.get(key), list):
                    requirement[key] = [relative(path) for path in requirement[key]]
    grading = task.get("grading")
    if isinstance(grading, dict):
        for rule in grading.get("files", []):
            if isinstance(rule, dict) and "path" in rule:
                rule["path"] = relative(rule["path"])
        python_paths = {path for path in task.get("initial_files", {})
                        if isinstance(path, str) and path.endswith(".py")}
        python_paths.update(path for item in task.get("requirements", [])
                            if isinstance(item, dict) for path in item.get("output_paths", [])
                            if isinstance(path, str) and path.endswith(".py"))
        for rule in grading.get("python_behavior", []):
            if isinstance(rule, dict) and "module" in rule:
                module = relative(rule["module"])
                import_path = module.replace(".", "/") + ".py" if isinstance(module, str) else None
                rule["module"] = import_path if import_path in python_paths else module
        for rule in grading.get("calls", []):
            if not isinstance(rule, dict) or not isinstance(rule.get("endpoint"), str):
                continue
            url = urlsplit(rule["endpoint"])
            try:
                local = (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1"}
                         and url.port == PORTS.get(rule.get("service"))
                         and not url.username and not url.password and not url.query and not url.fragment)
            except ValueError:
                local = False
            if local:
                rule["endpoint"] = url.path
        for kind in ("effects", "absent_effects"):
            for rule in grading.get(kind, []):
                if (isinstance(rule, dict) and rule.get("service") == "calendar"
                        and rule.get("collection") == "events"):
                    rule["collection"] = "created_events"
                if kind == "effects" and isinstance(rule, dict) and isinstance(rule.get("contains"), dict):
                    rule["contains"] = {key: [value] if isinstance(value, str) else value
                                        for key, value in rule["contains"].items()}
    return task


def _title(value: object) -> str:
    if (not isinstance(value, str) or not 8 <= len(value.strip()) <= 90
            or "\n" in value or "##" in value):
        raise ValueError("Title must be a short single-line label")
    return value.strip()


def _requirements(value: object, files: dict[str, str], mix: str, grading: dict) -> list[dict]:
    if not isinstance(value, list) or not 3 <= len(value) <= 7:
        raise ValueError("Task needs three to seven concrete requirements")
    seen_ids, seen_outputs, operations = set(), set(), []
    known = set(files)
    for item in value:
        if not isinstance(item, dict) or set(item) != {
            "id", "operation", "text", "input_paths", "output_paths", "check_ids", "grading_rationale"
        }:
            raise ValueError("Requirement has unsupported fields")
        ident, operation, text = item["id"], item["operation"], item["text"]
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,23}", ident) or ident in seen_ids:
            raise ValueError("Requirement IDs must be distinct functional names")
        if operation not in OPERATIONS:
            raise ValueError("Requirement operation is unsupported")
        if (not isinstance(text, str) or not 20 <= len(text.strip()) <= 1200
                or re.search(r"(?m)^\s*#{1,6}\s", text)):
            raise ValueError("Requirement text is absent or can inject a task section")
        if GIT_TASK.search(text):
            raise ValueError("Git operation is outside the authored task pool")
        if (not isinstance(item["grading_rationale"], str)
                or not 20 <= len(item["grading_rationale"].strip()) <= 500):
            raise ValueError("Private grading rationale is missing")
        inputs, outputs = item["input_paths"], item["output_paths"]
        if (not isinstance(inputs, list) or not isinstance(outputs, list)
                or any(not isinstance(path, str) for path in inputs + outputs)
                or len(inputs) != len(set(inputs)) or len(outputs) != len(set(outputs))):
            raise ValueError("Requirement paths must be distinct lists")
        for path in inputs + outputs:
            _path(path)
        if any(path not in known and not any(name.startswith(path + "/") for name in known)
               for path in inputs):
            raise ValueError("Requirement reads a missing or later output")
        conflicts = set(outputs) & (set(files) | seen_outputs)
        removed = set()
        if conflicts and operation in {"update", "organize"}:
            file_checks = grading.get("files", []) if isinstance(grading, dict) else []
            if isinstance(file_checks, list) and isinstance(item["check_ids"], list):
                removable = conflicts.intersection(inputs, files).difference(seen_outputs)
                removed = {rule["path"] for rule in file_checks if isinstance(rule, dict)
                           and rule.get("kind") == "absent" and rule.get("path") in inputs
                           and rule["path"] in removable and rule.get("id") in item["check_ids"]}
                conflicts -= removed
        exact_update = (operation == "update" and bool(conflicts)
                        and isinstance(item["check_ids"], list)
                        and not conflicts & seen_outputs and conflicts <= set(inputs) & set(files)
                        and isinstance(file_checks, list) and all(
                            any(isinstance(rule, dict) and rule.get("path") == path
                                and rule.get("kind") in {"json_exact", "text_exact"}
                                and rule.get("id") in item["check_ids"] for rule in file_checks)
                            for path in conflicts))
        if conflicts and not (exact_update or operation in {"update", "debug", "implement"}
                              and all(path.endswith(".py") for path in conflicts)):
            raise ValueError("Requirement overwrites an input or repeats an output")
        known.update(outputs)
        known.difference_update(removed)
        seen_outputs.update(outputs)
        seen_ids.add(ident)
        operations.append(operation)
    if len(set(operations)) < 3 or not any(op in MIX_OPERATIONS[mix] for op in operations):
        raise ValueError("Task does not exercise its broad capability mix")
    return value


def _render_request(title: str, requirements: list[dict], files: dict[str, str],
                    services: dict | None) -> str:
    lines = [f"Task: {title}", "", "Work in /tmp_workspace.",
             "Available source files: " + ", ".join(f"`{path}`" for path in sorted(files)) + "."]
    if services:
        lines.append("Local service API: `tools/service-api.md`.")
    lines += ["", "Required work:"]
    for index, item in enumerate(requirements, 1):
        lines.append(f"{index}. {item['text'].strip()}")
        if item["input_paths"]:
            lines.append("   Inputs: " + ", ".join(f"`{path}`" for path in item["input_paths"]) + ".")
        if item["output_paths"]:
            lines.append("   Outputs: " + ", ".join(f"`{path}`" for path in item["output_paths"]) + ".")
    return "\n".join(lines)


def _family_signature(slot: dict, requirements: list[dict], files: dict[str, str], check: dict) -> str:
    def suffix(path: str) -> str:
        return PurePosixPath(path).suffix.casefold() or "<none>"

    signature = {
        "skill": slot["skill_id"],
        "operations": [item["operation"] for item in requirements],
        "input_media": sorted(Counter(suffix(path) for path in files).items()),
        "output_media": sorted(Counter(suffix(path) for item in requirements
                                       for path in item["output_paths"]).items()),
        "file_checks": sorted((item["kind"], suffix(item["path"])) for item in check["files"]),
        "service_calls": sorted((item["service"], item["endpoint"]) for item in check["calls"]),
        "service_effects": sorted((item["service"], item["collection"])
                                  for item in check["effects"]),
        "absent_effects": sorted((item["service"], item["collection"])
                                 for item in check["absent_effects"]),
    }
    return json.dumps(signature, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def materialize_v3(slot: dict, authored: dict) -> dict:
    """Validate author output and render one immutable task/check pair."""
    _registered(slot)
    if isinstance(authored, dict):
        authored = _canonicalize_paths(authored)
    social = slot["skill_id"] == "social-coordination"
    expected_keys = {"title", "family_descriptor", "requirements", "initial_files", "grading"}
    if social:
        expected_keys.add("services")
    if not isinstance(authored, dict) or set(authored) != expected_keys:
        raise ValueError("Author response has unsupported or missing fields")
    requirements = authored["requirements"]
    grading = authored["grading"]
    if isinstance(requirements, list) and isinstance(grading, dict) and isinstance(grading.get("files"), list):
        used = {check for item in requirements if isinstance(item, dict)
                for check in item.get("check_ids", []) if isinstance(check, str)}
        for item in requirements:
            if (not isinstance(item, dict) or item.get("operation") != "verify"
                    or item.get("check_ids") != [] or not isinstance(item.get("output_paths"), list)
                    or len(item["output_paths"]) != 1):
                continue
            matches = [rule["id"] for rule in grading["files"] if isinstance(rule, dict)
                       and rule.get("kind") == "directory_exact"
                       and rule.get("path") == item["output_paths"][0]
                       and isinstance(rule.get("id"), str) and rule["id"] not in used]
            if len(matches) == 1:
                item["check_ids"] = matches
                used.add(matches[0])
    title = _title(authored["title"])
    descriptor = authored["family_descriptor"]
    if (not isinstance(descriptor, dict) or set(descriptor) != {"object_kind", "workflow_kind"}
            or any(not isinstance(value, str) or not 3 <= len(value.strip()) <= 200
                   for value in descriptor.values())):
        raise ValueError("Task family descriptor is missing or outside supported bounds")
    files = authored["initial_files"]
    if not isinstance(files, dict) or not 1 <= len(files) <= 20:
        raise ValueError("Task must have one to twenty authored source files")
    for path, content in files.items():
        _path(path)
        if (path.split("/", 1)[0] in {"gt", "state", "tools", "skills", "deliverables"}
                or PurePosixPath(path).name in {"TOOLS.md", "USER.md"}):
            raise ValueError("Starting files cannot prepopulate runtime or deliverables")
        if not isinstance(content, str) or not 10 <= len(content) <= 12000:
            raise ValueError("Starting file is empty or unbounded")
    services = authored.get("services")
    if social and (not isinstance(services, dict) or set(services) != set(SERVICE_STATE_FORMAT)):
        raise ValueError("Social task must supply the four local service states")
    requirements = _requirements(requirements, files, slot["capability_mix"], grading)
    request = _render_request(title, requirements, files, services)
    visible = "\n".join((request, *files.keys(), *files.values(),
                         json.dumps(services, ensure_ascii=False) if services is not None else "",
                         json.dumps(authored["grading"], ensure_ascii=False)))
    if RESEARCH_LABEL.search(visible):
        raise ValueError("Task material contains a research label in model-visible content")
    from .grade_contract_v3 import validate_grade_contract

    check = validate_grade_contract(authored, rendered_request=request,
                                    initial_files=files, services=services)
    signature = _family_signature(slot, requirements, files, check)
    family_id = hashlib.sha256(signature.encode("utf-8")).hexdigest()[:16]
    return {**slot, "task_family_id": f"{slot['skill_id']}/{family_id}",
            "family_signature": signature, "family_descriptor": descriptor,
            "title": title, "authored_requirements": requirements,
            "user_request": request, "initial_files": files,
            **({"services": services} if services is not None else {}),
            "task_check": check}
