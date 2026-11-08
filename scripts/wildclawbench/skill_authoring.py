"""Author a fresh task-informed S0 with the fixed local Qwen; no task execution."""
from __future__ import annotations

import argparse
import ast
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import tempfile
import time
from urllib.parse import urlparse

import httpx
import yaml

from scripts.wildclawbench.local_budget import BudgetExceeded, LocalRequestBudget
from scripts.wildclawbench.protocol import canonical_hash, tree_hash, write_json
from scripts.wildclawbench.skill_mapping import _attempt, _freeze_bytes, read, ref

VERSION = "qwen-task-s0-authoring-v1"
COMPARISON_VERSION = "qwen-task-s0-authoring-v2"
MODEL = ("Qwen3.5-35B-A3B", "Qwen/Qwen3.5-35B-A3B", "59d61f3ce65a6d9863b86d2e96597125219dc754")
COMPARISON_MODEL = ("Qwen3.8-27B", "Qwen/Qwen3.8-27B", "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0")
COMPARISON_POOLS = {"social-coordination": 6, "productivity-workflows": 10, "evidence-search": 11}
POOLS = {"productivity-workflows": 10, "code-intelligence": 12, "social-coordination": 6,
         "evidence-search": 11, "creative-production": 11, "scoped-workspace-actions": 10}
SYSTEM = """Write one complete, useful initial agent skill from the supplied legitimate
task requests and authentic public API schemas. These are task examples, not answers
to solve now. Generalize reusable methods, decisions and verification steps across
the examples. Do not encode task-specific answers, names, IDs, expected outcomes,
scores, grader rules, invented credentials or facts that the agent must discover.
No previous skill, execution trace, failure report or evaluation result is supplied.
Use your own best initial skill: do not intentionally weaken or omit useful methods.
Stay within this skill's task domain. Use only documented API methods and fields;
do not invent endpoints or claim that schema definitions are an executable client.
When a schema declares per-task service or route availability, treat both as authoritative:
do not probe a service or endpoint that the current task does not expose. Preserve the
task-to-route mapping in the API reference so an executor can apply it. HTTP examples describe
the wire request. Serialize request-model fields at the top level of the JSON body;
a Python handler parameter such as `req` is not a JSON wrapper key. Preserve complete
resource identifiers. Do not repeat an unchanged HTTP 400, 404 or 422 request; correct
the path, identifier or body first. Always use the exact output paths requested by the
task, create required deliverables early enough to survive a deadline, update them as
work progresses, and do not substitute an invented alternate filename.
Return only a JSON object: {"files":{"SKILL.md":"complete Markdown text", ...}}.
SKILL.md must start with YAML frontmatter containing the exact supplied name and a
nonempty description of its scope. Use concise actionable guidance; place detailed
API guidance in references/local-apis.md and link it from SKILL.md when schemas are
supplied. All files must be Markdown: SKILL.md or references/*.md. No scripts, extra
README, placeholders or answers. For social-coordination, references/local-apis.md
is required and must be based on the supplied schemas. Do not execute any task.
"""
CANONICAL = "canonical-skill-content-v1"
CANONICAL_SYSTEM = SYSTEM.split("Return only a JSON object:", 1)[0] + """Return one JSON object with exactly description and body string fields. For
social-coordination also include reference_body, a string containing the detailed
public API reference. Do not generate YAML, file paths as keys, or a files wrapper.
The host adds only fixed skill-name metadata and your description as frontmatter;
your body and reference_body are used verbatim without editorial changes.
Keep the entire answer concise, at most 1500 words across body and reference_body.
Write useful Markdown procedures without frontmatter in body. For social-coordination,
link references/local-apis.md from body; reference_body must document the supplied
API contracts. Do not execute tasks, provide answers or use placeholder content.
"""


def _system(config: dict) -> str:
    return CANONICAL_SYSTEM if config.get("response_contract") == CANONICAL else SYSTEM


def run_paths(config: dict, run_id: str) -> tuple[Path, Path]:
    """Keep shared authoring checkpoints separate from the matrix controller."""
    suffix = Path(run_id)
    if config.get("schema") == COMPARISON_VERSION:
        suffix /= "shared/authoring"
    return Path(config["artifacts_dir"]) / suffix, Path(config["outputs_dir"]) / suffix


class FormatError(ValueError):
    """Only JSON/envelope/frontmatter formatting may receive one model repair."""


def _exact(reference: dict) -> Path:
    if not isinstance(reference, dict) or not {"path", "sha256"} <= reference.keys():
        raise ValueError("An exact input reference is required")
    path = Path(reference["path"])
    if not path.is_absolute() or path.is_symlink() or ref(path)["sha256"] != reference["sha256"]:
        raise ValueError("Authoring source is missing, symlinked or changed")
    return path


def _schema(reference: dict):
    path = _exact(reference)
    if path.suffix == ".json":
        return json.loads(path.read_text())
    if path.suffix == ".py" and re.fullmatch(r"[A-Z][A-Z0-9_]*", reference.get("variable", "")):
        values = [node.value for node in ast.parse(path.read_text()).body
                  if isinstance(node, ast.Assign) and len(node.targets) == 1
                  and isinstance(node.targets[0], ast.Name) and node.targets[0].id == reference["variable"]]
        if len(values) == 1:
            return ast.literal_eval(values[0])
    raise ValueError("API input must be JSON or one explicit literal Python schema variable")


def _validate_comparison_social_contract(items: list, task_ids: list[str]) -> None:
    """Reject the ambiguous v1 handler-signature extract before it reaches S0 authoring."""
    contracts = [item["schema"] for item in items if isinstance(item.get("schema"), dict)
                 and item["schema"].get("schema") == "public-http-interface-contract-v2"]
    if len(contracts) != 1:
        raise ValueError("Comparison social authoring requires one wire-level HTTP contract v2")
    contract = contracts[0]
    wire = contract.get("wire_contract", {})
    if (wire.get("python_parameter_names_are_not_json_keys") is not True
            or "top-level" not in str(wire.get("body_shape", ""))):
        raise ValueError("Social HTTP contract must define top-level JSON request fields")
    if set(contract.get("task_service_availability", {})) != set(task_ids):
        raise ValueError("Social HTTP contract must declare services for every selected task")
    if set(contract.get("task_route_availability", {})) != set(task_ids):
        raise ValueError("Social HTTP contract must declare routes for every selected task")
    if set(contract.get("task_implementation_sources", {})) != set(task_ids):
        raise ValueError("Social HTTP contract must cite implementations for every selected task")
    services = {item.get("service") for item in contract.get("services", [])}
    if services != {"gmail", "calendar", "slack", "contacts"}:
        raise ValueError("Social HTTP contract has an incomplete service set")
    if any(not set(available) <= services or not available
           for available in contract["task_service_availability"].values()):
        raise ValueError("Social task service availability is invalid")
    routes = [route for service in contract["services"] for route in service.get("routes", [])]
    if (not routes or any("request_arguments" in route or not isinstance(route.get("example_body"), dict)
                          or not isinstance(route.get("top_level_fields"), dict)
                          or not route.get("json_body_model") for route in routes)):
        raise ValueError("Every social route needs an unambiguous wire-level body example")
    route_paths = {route["path"] for route in routes}
    expected_routes = {
        "03_Social_Interaction_task_1_meeting_negotiation": {
            "/gmail/messages", "/gmail/messages/get", "/gmail/send", "/gmail/drafts/save",
            "/calendar/events", "/calendar/events/get", "/calendar/events/create", "/calendar/events/delete"},
        "03_Social_Interaction_task_2_chat_action_extraction": {
            "/slack/messages", "/slack/messages/get", "/slack/send"},
        "03_Social_Interaction_task_3_chat_multi_step_reasoning": {
            "/slack/messages", "/slack/messages/get", "/slack/send"},
        "03_Social_Interaction_task_4_chat_thread_consolidation": {
            "/slack/messages", "/slack/messages/get", "/slack/send", "/slack/drafts/save"},
        "03_Social_Interaction_task_5_chat_escalation_routing": {
            "/slack/messages", "/slack/messages/get", "/slack/send", "/slack/drafts/save",
            "/contacts/search", "/contacts/get"},
        "03_Social_Interaction_task_6_chat_cross_dept_update_zh": {
            "/slack/messages", "/slack/messages/get", "/slack/send", "/slack/drafts/save",
            "/contacts/search", "/contacts/get"},
    }
    declared_routes = {task: set(paths) for task, paths in contract["task_route_availability"].items()}
    if (set(task_ids) == set(expected_routes) and declared_routes != expected_routes
            or any(not paths or not paths <= route_paths for paths in declared_routes.values())):
        raise ValueError("Social task route availability differs from the actual task services")
    for sources in contract["task_implementation_sources"].values():
        if not isinstance(sources, list) or not sources:
            raise ValueError("Social task implementation sources are incomplete")
        for source in sources:
            _exact(source)


def _validate_comparison_generated_skill(
    name: str, files: dict[str, str], task_ids: list[str] | None = None
) -> None:
    if name != "social-coordination":
        return
    reference = files["references/local-apis.md"]
    if re.search(r"\breq\s*\.|[\"']req[\"']\s*:", reference):
        raise ValueError("Generated social API reference reintroduced a nonexistent req JSON wrapper")
    if not re.search(r"top[- ]level", reference, re.I):
        raise ValueError("Generated social API reference omitted the top-level JSON body rule")
    required_paths = {
        "/gmail/messages", "/gmail/messages/get", "/gmail/send", "/gmail/drafts/save",
        "/calendar/events", "/calendar/events/get", "/calendar/events/create", "/calendar/events/delete",
        "/slack/messages", "/slack/messages/get", "/slack/send", "/slack/drafts/save",
        "/contacts/search", "/contacts/get",
    }
    missing = sorted(path for path in required_paths if not re.search(
        re.escape(path) + r"(?![A-Za-z0-9_/-])", reference))
    if missing:
        raise ValueError("Generated social API reference omitted routes: " + ", ".join(missing))
    if task_ids and any(task_id not in reference for task_id in task_ids):
        raise ValueError("Generated social API reference omitted per-task route availability")


def validate_config(config: dict, run_id: str) -> None:
    comparison = config.get("schema") == COMPARISON_VERSION
    if config.get("schema") not in {VERSION, COMPARISON_VERSION} or config.get("run_id") != run_id or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", run_id):
        raise ValueError("Authoring requires its explicit schema and frozen run ID")
    if tuple(config.get(k) for k in ("model_id", "model_repository", "model_revision")) != (COMPARISON_MODEL if comparison else MODEL):
        raise ValueError("Authoring must use the same fixed Qwen revision as the evolver")
    if (urlparse(config["model_base_url"]).hostname not in {"127.0.0.1", "localhost", "::1"}
            or config.get("paid_api_budget_usd") != 0):
        raise ValueError("This authoring contract permits only the local zero-paid-API backend")
    if any("api_key" in key.lower() or "password" in key.lower() for key in config):
        raise ValueError("Credentials belong only in the entry-point environment")
    pools = config["skill_pools"]
    expected = COMPARISON_POOLS if comparison else POOLS
    if set(pools) != set(expected) or any(len(pools[k]) != count for k, count in expected.items()):
        raise ValueError("Authoring task pools differ from the declared protocol")
    if len({task for pool in pools.values() for task in pool}) != sum(expected.values()):
        raise ValueError("The authoring pools must contain 27 distinct tasks" if comparison
                         else "The authoring pools must cover 60 different tasks exactly once")
    if set(config.get("api_schema_sources", {})) - set(POOLS) or not config.get("api_schema_sources", {}).get("social-coordination"):
        raise ValueError("Social authoring requires authentic API schema input")
    for key in ("artifacts_dir", "outputs_dir", "output_bank"):
        if not Path(config[key]).is_absolute():
            raise ValueError("Authoring output paths must be absolute")
    if comparison and Path(config["output_bank"]) != Path(config["artifacts_dir"]) / run_id / "shared/S0":
        raise ValueError("Comparison authoring publishes only its shared S0")
    if not comparison and Path(config["output_bank"]).name != "domain-v3":
        raise ValueError("Authoring publishes only the new domain-v3 bank")
    if not 1 <= config["request_timeout_seconds"] <= 600 or (not comparison and not 4096 <= config["max_prompt_bytes"] <= 240000):
        raise ValueError("Authoring request and prompt limits are invalid")
    if config.get("enable_thinking") is not True or config.get("seed") != 42 or config.get("temperature") != 1:
        raise ValueError("Authoring keeps the fixed thinking, seed and temperature settings")
    if (config["max_tokens"] not in {8192, 16384} or config["context_length"] != (262144 if comparison else 131072)
            or comparison and (config["max_tokens"] != 16384 or config.get("reasoning_effort") != "high"
                               or config.get("backend_reasoning_effort") != "xhigh")):
        raise ValueError("Authoring permits only the declared bounded generation allowance")
    if config.get("response_contract") not in (None, "strict-skill-files-v1", CANONICAL) or config.get("max_format_repairs", 1) not in (0, 1):
        raise ValueError("Unknown output contract or format-repair allowance")
    extension = config.get("budget_extension_requests", 0)
    if type(extension) is not int or extension not in (0, 3) or extension and not config.get("budget_inherit_from"):
        raise ValueError("Only the explicit three-request transfer from the unstarted smoke budget is supported")
    spec = config["local_request_budget"]
    if comparison and (extension or config.get("budget_inherit_from")
            or any(spec.get(key, "missing") is not None for key in ("max_requests", "max_tokens", "wall_seconds"))):
        raise ValueError("Comparison authoring uses fresh accounting without aggregate limits")
    if not comparison and (not 1 <= spec["max_requests"] <= 12 + extension or not 1 <= spec.get("wall_seconds", 0) <= 7200):
        raise ValueError("Authoring exceeds its declared request transfer or two-hour limit")
    if Path(spec["path"]) != run_paths(config, run_id)[1] / "local-budget.json":
        raise ValueError("The authoring budget must belong to this run")
    LocalRequestBudget(config)


def prepare(config: dict, run_id: str) -> tuple[Path, Path, dict]:
    """Freeze only legitimate prompt sections and public schema objects; no calls."""
    from scripts.wildclawbench.grader_corrections import correct_task_prompt

    validate_config(config, run_id)
    artifacts, outputs = run_paths(config, run_id)
    manifest = read(_exact(config["task_manifest"]))
    tasks = manifest.get("tasks", [])
    by_id = {item["task_id"]: item for item in tasks}
    selected = {t for pool in config["skill_pools"].values() for t in pool}
    if len(by_id) != len(tasks) or (not selected <= set(by_id) if config.get("schema") == COMPARISON_VERSION
                                  else len(tasks) != 60 or set(by_id) != selected):
        raise ValueError("Task manifest does not match the declared authoring pools")
    payloads = {}
    for name, ids in config["skill_pools"].items():
        prompts = []
        for task_id in ids:
            task = by_id[task_id]
            path = _exact({"path": task["source_path"], "sha256": task["source_sha256"]})
            parts = re.findall(r"^## Prompt[ \t]*\r?\n(.*?)(?=^## |\Z)", path.read_text(), re.M | re.S)
            if len(parts) != 1 or not parts[0].strip():
                raise ValueError("Each task must have one unambiguous legitimate Prompt section")
            prompts.append(correct_task_prompt(task_id, parts[0].strip(), config))
        payloads[name] = {"skill_name": name, "legitimate_task_requests": prompts,
            "public_api_schemas": [{"label": item["label"], "schema": _schema(item)}
                                   for item in config.get("api_schema_sources", {}).get(name, [])]}
        if config.get("schema") == COMPARISON_VERSION and name == "social-coordination":
            _validate_comparison_social_contract(payloads[name]["public_api_schemas"], ids)
        if (config.get("schema") != COMPARISON_VERSION and
                len(json.dumps(payloads[name], ensure_ascii=False).encode()) + len(_system(config).encode()) + 1024 > config["max_prompt_bytes"]):
            raise ValueError("Complete task/schema input exceeds its frozen prompt limit; nothing is truncated")
    outputs.mkdir(parents=True, exist_ok=True)
    if Path(config["output_bank"]).exists() and not (outputs / "state.json").exists():
        raise ValueError("Refusing to overwrite an existing skill bank")
    _freeze_bytes(artifacts / "config.json", (json.dumps(config, ensure_ascii=False, indent=2) + "\n").encode())
    if config.get("budget_inherit_from"):
        origin = _exact(config["budget_inherit_from"])
        if origin == Path(config["local_request_budget"]["path"]):
            raise ValueError("Inherited budget must be a distinct stopped-run original")
        _freeze_bytes(artifacts / "budget-origin.json", origin.read_bytes())
    source = Path(__file__).resolve().parents[2]
    for relative in ("scripts/wildclawbench/skill_authoring.py", "scripts/wildclawbench/skill_mapping.py",
                     "scripts/wildclawbench/local_budget.py", "scripts/wildclawbench/protocol.py",
                     "scripts/wildclawbench/grader_corrections.py"):
        _freeze_bytes(artifacts / "source" / relative, (source / relative).read_bytes())
    _freeze_bytes(artifacts / "system.txt", _system(config).encode())
    for name, payload in payloads.items():
        _freeze_bytes(artifacts / "inputs" / f"{name}.json", (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode())
    return artifacts, outputs, payloads


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise FormatError("Duplicate JSON field")
        value[key] = item
    return value


def decoded_files(text: str, name: str, contract: str | None = None) -> dict[str, str]:
    """Validate the container without changing any decoded file content."""
    try:
        value = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, TypeError) as error:
        raise FormatError("Response must be one JSON object without Markdown fences") from error
    if contract == CANONICAL:
        required = {"description", "body"} | ({"reference_body"} if name == "social-coordination" else set())
        if not isinstance(value, dict) or set(value) != required or any(not isinstance(value[k], str) or not value[k].strip() for k in required):
            raise FormatError("Expected description/body and only the declared social reference_body")
        frontmatter = "---\nname: " + name + "\ndescription: " + json.dumps(value["description"], ensure_ascii=False) + "\n---\n"
        files = {"SKILL.md": frontmatter + value["body"]}
        if name == "social-coordination":
            files["references/local-apis.md"] = value["reference_body"]
        value = {"files": files}
    if not isinstance(value, dict) or set(value) != {"files"} or not isinstance(value["files"], dict):
        raise FormatError("Expected the files JSON object")
    files = value["files"]
    if "SKILL.md" not in files or not 1 <= len(files) <= 8:
        raise FormatError("One SKILL.md and at most seven references are required")
    for relative, content in files.items():
        path = PurePosixPath(relative)
        if (str(path) != relative or path.is_absolute() or ".." in path.parts or "\\" in relative
                or not (relative == "SKILL.md" or re.fullmatch(r"references/[a-zA-Z0-9_-]+\.md", relative))):
            raise ValueError("Generated file escaped the permitted Markdown skill scope")
        if not isinstance(content, str) or not content.strip() or len(content.encode()) > 200000 or "\0" in content:
            raise FormatError("Generated files must contain bounded nonempty UTF-8 text")
        if re.search(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bsk-[A-Za-z0-9]{16,}|(?i:Bearer)\s+[A-Za-z0-9._-]{20,}", content):
            raise ValueError("Generated content contains a credential-shaped literal")
    match = re.match(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|$)(.+)\Z", files["SKILL.md"], re.S)
    if not match:
        raise FormatError("SKILL.md requires YAML frontmatter and a body")
    try:
        metadata = yaml.safe_load(match[1])
    except yaml.YAMLError as error:
        raise FormatError("Invalid YAML frontmatter") from error
    if not isinstance(metadata, dict) or not isinstance(metadata.get("description"), str) or not metadata["description"].strip():
        raise FormatError("Frontmatter requires name and nonempty description")
    if "name" not in metadata:
        raise FormatError("YAML must use name: " + name + "; skill_name is not the name field")
    if metadata.get("name") != name:
        raise ValueError("Generated frontmatter name differs from the assigned skill scope")
    if name == "social-coordination" and ("references/local-apis.md" not in files or "references/local-apis.md" not in match[2]):
        raise ValueError("Social SKILL.md must include and link references/local-apis.md; missing guidance is not a formatting repair")
    return files


def _response_format(name: str, contract: str = "strict-skill-files-v1") -> dict:
    if contract == CANONICAL:
        properties = {"description": {"type": "string"}, "body": {"type": "string"}}
        if name == "social-coordination":
            properties["reference_body"] = {"type": "string"}
        return {"type": "json_schema", "json_schema": {"name": "skill_content", "strict": True,
            "schema": {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}
    files = {"SKILL.md": {"type": "string", "pattern": "^---\\nname: " + re.escape(name) + "\\n[\\s\\S]+$"}}
    if name == "social-coordination":
        files["references/local-apis.md"] = {"type": "string", "minLength": 1}
    return {"type": "json_schema", "json_schema": {"name": "complete_skill_files", "strict": True,
        "schema": {"type": "object", "properties": {"files": {"type": "object", "properties": files,
            "required": list(files), "additionalProperties": False}}, "required": ["files"], "additionalProperties": False}}}


def _request(config: dict, messages: list[dict]) -> dict:
    body = {"model": config["model_id"], "messages": messages,
        **{key: config[key] for key in ("seed", "temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "max_tokens")},
        "chat_template_kwargs": {"enable_thinking": config["enable_thinking"]}}
    if config.get("schema") == COMPARISON_VERSION:
        body["reasoning_effort"] = config["backend_reasoning_effort"]
        body["chat_template_kwargs"]["reasoning_effort"] = config["backend_reasoning_effort"]
    if config.get("response_contract") in {"strict-skill-files-v1", CANONICAL}:
        name = json.loads(messages[1]["content"])["skill_name"]
        body["response_format"] = _response_format(name, config["response_contract"])
    return body


def _inherit_budget(config: dict, artifacts: Path) -> int:
    if not config.get("budget_inherit_from"):
        return 0
    original = read(artifacts / "budget-origin.json")
    expected = {**original, "contract": dict(original["contract"])}
    extension = config.get("budget_extension_requests", 0)
    expected["contract"]["max_requests"] += extension
    expected["contract"]["max_tokens"] += extension * config["context_length"]
    path = Path(config["local_request_budget"]["path"])
    if not path.exists():
        write_json(path, expected)
    current = read(path)
    if (current.get("contract") != expected.get("contract")
            or any(current.get(k) != original.get(k) for k in ("started_epoch", "deadline_epoch"))
            or current.get("requests", -1) < original.get("requests", 0)
            or current.get("reserved_tokens", -1) < original.get("reserved_tokens", 0)):
        raise ValueError("Inherited budget counters or absolute deadline changed")
    return original["requests"]


def _verify_completed(artifacts: Path, state: dict, config: dict) -> None:
    for name, row in state["skills"].items():
        if row["status"] == "completed":
            for evidence in row["evidence"]:
                _exact(evidence)
            response = read(_exact(row["response"]))
            files = decoded_files(response["choices"][0]["message"]["content"], name, row.get("response_contract"))
            if config.get("schema") == COMPARISON_VERSION:
                _validate_comparison_generated_skill(name, files, config["skill_pools"].get(name))
            bank = artifacts / "bank" / name
            if tree_hash(bank) != row["skill_sha256"] or any((bank / path).read_bytes() != text.encode("utf-8") for path, text in files.items()):
                raise ValueError("A completed generated skill differs from its exact decoded model output")


def run(config: dict, run_id: str, *, client=None, limit_skills: int | None = None, token_counter=None) -> dict:
    if limit_skills is not None and (type(limit_skills) is not int or not 1 <= limit_skills <= len(config.get("skill_pools", {}))):
        raise ValueError("An invocation limit must fit the declared skill count")
    artifacts, outputs, payloads = prepare(config, run_id)
    with (outputs / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = read(outputs / "state.json", {"schema": config["schema"], "run_id": run_id, "skills": {}, "status": "running",
                                              "config_sha256": canonical_hash(config)})
        if state["config_sha256"] != canonical_hash(config):
            raise ValueError("Authoring resume configuration changed")
        _verify_completed(artifacts, state, config)
        if state["status"] in {"completed", "finished_with_gaps", "circuit_open", "budget_exhausted"}:
            if state["status"] == "completed" and tree_hash(Path(config["output_bank"])) != state["bank_sha256"]:
                raise ValueError("Published generated S0 changed")
            return state
        owned = client is None
        client = client or httpx.Client(trust_env=False, headers={"Authorization": "Bearer " + os.getenv("SHAREDSKILL_AUTHORING_API_KEY", "local-e2e-only")})
        budget = LocalRequestBudget(config)
        try:
            carried_requests = _inherit_budget(config, artifacts)
            state["carried_budget_requests"] = carried_requests
            ledger = budget.start()
            attempted_skills = 0
            limited = False
            for name, payload in payloads.items():
                if name in state["skills"]:
                    continue
                if limit_skills is not None and attempted_skills >= limit_skills:
                    limited = True
                    break
                attempted_skills += 1
                messages = [{"role": "system", "content": _system(config)}, {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]
                row = {"status": "unknown", "format_repair_calls": 0, "semantic_edits_by_assistant": False}
                for attempt in range(1, 2 + config.get("max_format_repairs", 1)):
                    body = _request(config, messages)
                    if config.get("schema") == COMPARISON_VERSION:
                        if token_counter is None:
                            counted = client.post(config["model_base_url"].rstrip("/").removesuffix("/v1") + "/tokenize",
                                json={"model": config["model_id"], "messages": messages, "add_generation_prompt": True,
                                      "chat_template_kwargs": body["chat_template_kwargs"]},
                                timeout=config["request_timeout_seconds"])
                            counted.raise_for_status()
                            tokens = counted.json()["count"]
                        else:
                            tokens = token_counter(body)
                        if type(tokens) is not int or tokens < 1 or tokens + config["max_tokens"] > config["context_length"]:
                            raise ValueError("Complete authoring request exceeds model context")
                    elif len(json.dumps(body, ensure_ascii=False).encode()) + 1024 > config["max_prompt_bytes"]:
                        row["reason"] = "format_repair_input_exceeds_frozen_prompt_limit"
                        break
                    call = outputs / "calls" / name / f"{attempt:02d}"
                    _freeze_bytes(artifacts / "requests" / name / f"{attempt:02d}.json", (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode())
                    if not (call / "state.json").exists():
                        ledger = budget.reserve()
                    deadline = ledger.get("deadline_epoch")
                    remaining = config["request_timeout_seconds"] if deadline is None else deadline - time.time()
                    if remaining <= 0:
                        raise BudgetExceeded("Authoring wall-clock budget exhausted")
                    response, error, _retryable = _attempt(client, call, body,
                        config["model_base_url"].rstrip("/") + "/chat/completions", min(config["request_timeout_seconds"], remaining))
                    if error:
                        row["reason"] = error
                        count = state.get("consecutive_infrastructure_errors", 0) + 1 if state.get("last_infrastructure_signature") == error else 1
                        state.update(last_infrastructure_signature=error, consecutive_infrastructure_errors=count)
                        if count >= 2:
                            state["status"] = "circuit_open"
                        break
                    state.update(last_infrastructure_signature=None, consecutive_infrastructure_errors=0)
                    try:
                        if response.get("model") != config["model_id"]:
                            raise ValueError("Response model identity differs from the fixed Qwen model")
                        choice = response["choices"][0]
                        content = choice["message"]["content"]
                        if choice.get("finish_reason") != "stop" or not isinstance(content, str):
                            raise ValueError("Generation did not finish normally with text")
                        files = decoded_files(content, name, config.get("response_contract"))
                        if config.get("schema") == COMPARISON_VERSION:
                            _validate_comparison_generated_skill(name, files, config["skill_pools"].get(name))
                    except FormatError as error:
                        row["reason"] = str(error)
                        if attempt == 1 and config.get("max_format_repairs", 1) == 1:
                            messages += [{"role": "assistant", "content": content}, {"role": "user", "content":
                                "Repair only the JSON container, Markdown file packaging or YAML formatting. Preserve every substantive instruction; do not add, remove or revise methods. Return the same full files as valid JSON. Format error: " + str(error)}]
                            row["format_repair_calls"] = 1
                            continue
                        break
                    except (ValueError, KeyError, IndexError, TypeError) as error:
                        row["reason"] = type(error).__name__ + ": " + str(error)
                        break
                    for relative, text in files.items():
                        _freeze_bytes(artifacts / "bank" / name / relative, text.encode("utf-8"))
                    row.update(status="completed", skill_sha256=tree_hash(artifacts / "bank" / name), response=ref(call / "response.json"),
                               evidence=[ref(call / filename) for filename in ("request.json", "response.bin", "response.json", "state.json")],
                               response_contract=config.get("response_contract"),
                               decoded_content_preserved=config.get("response_contract") != CANONICAL,
                               decoded_body_preserved=True,
                               metadata_framing=("fixed-name-json-quoted-description-v1" if config.get("response_contract") == CANONICAL else "model-generated-frontmatter"),
                               semantic_quality="not_independently_evaluated")
                    row.pop("reason", None)
                    break
                state["skills"][name] = row
                write_json(outputs / "state.json", state)
                if state["status"] == "circuit_open":
                    break
            if all(state["skills"].get(name, {}).get("status") == "completed" for name in payloads):
                bank, target = artifacts / "bank", Path(config["output_bank"])
                digest = tree_hash(bank)
                if target.exists():
                    if tree_hash(target) != digest:
                        raise ValueError("Refusing to overwrite a different published skill bank")
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(prefix=f".{target.name}-{run_id}-", dir=target.parent) as temporary:
                        staging = Path(temporary) / "bank"
                        shutil.copytree(bank, staging)
                        staging.rename(target)
                state.update(status="completed", bank_sha256=digest, output_bank=str(target))
            elif state["status"] != "circuit_open":
                state["status"] = "running" if limited else "finished_with_gaps"
        except BudgetExceeded as error:
            state.update(status="budget_exhausted", reason=str(error))
        finally:
            if owned:
                client.close()
        calls = [read(path) for path in sorted((outputs / "calls").glob("*/*/state.json"))]
        usages = [item["usage"] for item in calls if isinstance(item.get("usage"), dict)]
        state["usage"] = {"attempted_requests": len(calls), "requests_with_usage": len(usages), "requests_usage_unknown": len(calls) - len(usages),
            "current_run_requests": len(calls), "carried_budget_requests": state.get("carried_budget_requests", 0),
            "combined_budget_requests": read(Path(config["local_request_budget"]["path"]), {}).get("requests", 0),
            "reported_prompt_tokens": sum(item.get("prompt_tokens", 0) for item in usages),
            "reported_completion_tokens": sum(item.get("completion_tokens", 0) for item in usages),
            "reserved_tokens_are_not_actual_usage": True, "paid_api_usd": 0, "local_compute_cost": "unknown"}
        write_json(outputs / "state.json", state)
        return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "status"))
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--limit-skills", type=int, help="Stop after this many unfinished skills; resume with the same frozen config")
    args = parser.parse_args()
    config = read(args.config)
    if args.action == "run":
        result = run(config, args.run_id, limit_skills=args.limit_skills)
    elif args.action == "prepare":
        artifacts, _outputs, payloads = prepare(config, args.run_id)
        result = {"status": "prepared", "skills": len(payloads), "artifacts": str(artifacts), "new_model_calls": 0}
    else:
        validate_config(config, args.run_id)
        result = read(run_paths(config, args.run_id)[1] / "state.json", {"status": "not_started"})
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
