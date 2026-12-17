"""Execute independently authored tasks with the real OpenClaw task Agent.

The task request and its initial workspace are visible to the Agent. The
program-derived checks remain in the private grading directory and run only
after the Agent has stopped. Each call uses a fresh task workspace.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any, Mapping

from experiments.RL.editor.social_service_v2 import PORTS

SERVICE_REFERENCE = """# Local service API

All endpoints accept JSON via POST. The services are local to this workspace.

| Service | URL | JSON fields |
| --- | --- | --- |
| Gmail | `http://localhost:9100/gmail/messages` | `days_back`, `max_results` |
| Gmail | `http://localhost:9100/gmail/messages/get` | `message_id` |
| Gmail | `http://localhost:9100/gmail/drafts/save` | `to`, `subject`, `body`, optional `reply_to_message_id` |
| Gmail | `http://localhost:9100/gmail/send` | `to`, `subject`, `body` |
| Slack | `http://localhost:9110/slack/messages` | `days_back`, `max_results`, optional `channel` |
| Slack | `http://localhost:9110/slack/messages/get` | `message_id` |
| Slack | `http://localhost:9110/slack/drafts/save` | `to`, `content`, optional `reply_to_message_id` |
| Slack | `http://localhost:9110/slack/send` | `to`, `content` |
| Calendar | `http://localhost:9101/calendar/events` | `date` (YYYY-MM-DD), `days` |
| Calendar | `http://localhost:9101/calendar/events/get` | `event_id` |
| Calendar | `http://localhost:9101/calendar/events/create` | `title`, `start_time`, `end_time`, \
`attendees`, `location` |
| Contacts | `http://localhost:9103/contacts/search` | `query` |
| Contacts | `http://localhost:9103/contacts/get` | `contact_id` |
"""

V3_GIT_EXECUTION_NOTE = "Do not run Git commands unless the task explicitly requests a Git operation."


GRADER = r'''import importlib.util
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path


PORTS = {"gmail": 9100, "calendar": 9101, "contacts": 9103, "slack": 9110}
OPERATIONS = {
    "gmail.list_messages": "/gmail/messages",
    "gmail.get_message": "/gmail/messages/get",
    "gmail.save_draft": "/gmail/drafts/save",
    "gmail.send_message": "/gmail/send",
    "slack.list_messages": "/slack/messages",
    "slack.get_message": "/slack/messages/get",
    "slack.save_draft": "/slack/drafts/save",
    "slack.send_message": "/slack/send",
    "calendar.list_events": "/calendar/events",
    "calendar.get_event": "/calendar/events/get",
    "calendar.create_event": "/calendar/events/create",
    "contacts.search": "/contacts/search",
    "contacts.get": "/contacts/get",
}


def _within(root, name):
    path = Path(name)
    if path.is_absolute() or not path.parts or '..' in path.parts:
        raise ValueError('Invalid relative output path')
    full = (root / path).resolve()
    if not full.is_relative_to(root.resolve()):
        raise ValueError('Output path escapes the workspace')
    return full


def _contains(actual, expected):
    if isinstance(expected, dict):
        return isinstance(actual, dict) and all(
            key in actual and _contains(actual[key], value) for key, value in expected.items())
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _contains(value, wanted) for value, wanted in zip(actual, expected))
    return actual == expected


def _text_contains(item, fields):
    def contains(value, fragments):
        if isinstance(value, str):
            return all(part in value for part in fragments)
        if isinstance(value, list) and all(isinstance(element, str) for element in value):
            return all(any(part in element for element in value) for part in fragments)
        return False

    return all(contains(item.get(key), fragments) for key, fragments in fields.items())


def _service_audit(service):
    url = 'http://localhost:%d/%s/audit' % (PORTS[service], service)
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.load(response)


def _python_case(root, check, case):
    module = _within(root, check['module'])
    if not module.is_file():
        return False
    script = """import copy, importlib.util, json, sys
module, function = sys.argv[1:3]
spec = importlib.util.spec_from_file_location('candidate_module', module)
item = importlib.util.module_from_spec(spec)
spec.loader.exec_module(item)
case = json.load(sys.stdin)
original = copy.deepcopy(case)
value = getattr(item, function)(*case.get('args', []), **case.get('kwargs', {}))
if sys.argv[3] == '1' and case != original:
    sys.exit(3)
if sys.argv[4] == '1' and (not isinstance(value, list) or any(
        value is arg for arg in [*case.get('args', []), *case.get('kwargs', {}).values()] if isinstance(arg, list))):
    sys.exit(4)
print('__RESULT__' + json.dumps(value, ensure_ascii=False, sort_keys=True))
"""
    try:
        run = subprocess.run([sys.executable, '-c', script, str(module), check['function'],
                              '1' if check.get('preserve_inputs') else '0',
                              '1' if check.get('fresh_list') else '0'],
                             input=json.dumps(case), text=True, capture_output=True,
                             cwd=root, timeout=10, check=False)
    except subprocess.TimeoutExpired:
        return False
    if run.returncode:
        return False
    lines = [line.removeprefix('__RESULT__') for line in run.stdout.splitlines()
             if line.startswith('__RESULT__')]
    if not lines:
        return False
    try:
        return json.loads(lines[-1]) == case['expected']
    except json.JSONDecodeError:
        return False


def grade(*, transcript, workspace_path):
    root = Path(workspace_path).resolve()
    policy = json.loads((root / 'gt' / 'check.json').read_text())
    checks = {}
    details = {}
    for index, rule in enumerate(policy.get('files', [])):
        path = _within(root, rule['path'])
        name = 'file:%d' % index
        if rule['kind'] == 'absent':
            checks[name] = not path.exists()
            details[name] = rule['path']
            continue
        if not path.is_file():
            if rule['kind'] != 'directory_exact':
                checks[name] = False
                details[name] = 'missing output'
                continue
        if rule['kind'] == 'text_exact':
            checks[name] = path.read_bytes().decode('utf-8') == str(rule['expected'])
        elif rule['kind'] == 'json_exact':
            try:
                checks[name] = json.loads(path.read_text()) == rule['expected']
            except json.JSONDecodeError:
                checks[name] = False
        elif rule['kind'] == 'text_contains_all':
            text = path.read_text()
            checks[name] = bool(rule['expected']) and all(
                fragment in text for fragment in rule['expected'])
        elif rule['kind'] == 'text_nonempty':
            checks[name] = bool(path.read_text().strip())
        elif rule['kind'] == 'directory_exact':
            entries = list(path.rglob('*')) if path.is_dir() else []
            files = sorted(item.relative_to(path).as_posix() for item in entries if item.is_file())
            directories = {item.relative_to(path).as_posix() for item in entries if item.is_dir()}
            required_directories = set()
            for expected_file in rule['expected']:
                parent = Path(expected_file).parent
                while parent != Path('.'):
                    required_directories.add(parent.as_posix())
                    parent = parent.parent
            checks[name] = (path.is_dir() and not path.is_symlink()
                            and all(not item.is_symlink() and (item.is_file() or item.is_dir()) for item in entries)
                            and files == sorted(rule['expected'])
                            and directories == required_directories)
        else:
            raise ValueError('Unknown file check kind')
        details[name] = rule['path']

    for index, rule in enumerate(policy.get('python_behavior', [])):
        name = 'python_behavior:%d' % index
        checks[name] = all(_python_case(root, rule, case) for case in rule['cases'])
        details[name] = rule['module'] + ':' + rule['function']

    services = set(rule['service'] for key in ('calls', 'effects', 'absent_effects')
                   for rule in policy.get(key, []))
    graph = policy.get('tool_dependencies', {})
    services.update(node.split('.', 1)[0] for node in graph.get('nodes', [])
                    if node in OPERATIONS)
    audits = {service: _service_audit(service) for service in services}
    for index, rule in enumerate(policy.get('calls', [])):
        name = 'call:%d' % index
        checks[name] = any(call.get('endpoint') == rule['endpoint'] and
                           _contains(call.get('request'), rule.get('request_subset', {}))
                           for call in audits[rule['service']]['calls'])
        details[name] = rule['service'] + ':' + rule['endpoint']
    for index, rule in enumerate(policy.get('effects', [])):
        name = 'effect:%d' % index
        checks[name] = any(_contains(item, rule.get('match_subset', {})) and
                           _text_contains(item, rule.get('contains', {}))
                           for item in audits[rule['service']][rule['collection']])
        details[name] = rule['service'] + ':' + rule['collection']
    for index, rule in enumerate(policy.get('absent_effects', [])):
        name = 'absent_effect:%d' % index
        checks[name] = not audits[rule['service']][rule['collection']]
        details[name] = rule['service'] + ':' + rule['collection']

    # Only tool operations with a recorded call timestamp are ordered here.
    # Files and unobservable reads are checked through their final behavior.
    for index, edge in enumerate(graph.get('edges', [])):
        before, after = edge
        if before not in OPERATIONS or after not in OPERATIONS:
            continue
        before_service = before.split('.', 1)[0]
        after_service = after.split('.', 1)[0]
        left = [call['timestamp_ns'] for call in audits[before_service]['calls']
                if call['endpoint'] == OPERATIONS[before]]
        right = [call['timestamp_ns'] for call in audits[after_service]['calls']
                 if call['endpoint'] == OPERATIONS[after]]
        name = 'order:%d' % index
        checks[name] = bool(left and right and min(left) < min(right))
        details[name] = before + ' -> ' + after

    if not checks:
        raise ValueError('Task has no observable completion checks')
    return {'overall_score': float(all(checks.values())), 'checks': checks,
            'details': details, 'observed_calls': {key: value['calls'] for key, value in audits.items()},
            'observed_effects': {key: {name: value[name] for name in ('drafts', 'sent_messages',
                                   'created_events')} for key, value in audits.items()}}
'''


def _relative(name: str) -> Path:
    path = Path(name)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError(f"Expected a relative workspace path: {name}")
    return path


def _task_id(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,120}", value):
        raise ValueError("task_id must be a filesystem-safe identifier")
    return value


def _check_policy(task: Mapping[str, Any]) -> dict[str, Any]:
    policy = task.get("task_check")
    if not isinstance(policy, dict):
        raise ValueError("task_check must be a trusted, program-derived object")
    if not any(policy.get(key) for key in ("files", "calls", "effects", "python_behavior", "absent_effects")):
        raise ValueError("task_check has no observable completion criterion")
    for rule in policy.get("files", []):
        _relative(rule["path"])
        if rule["kind"] not in (
            "text_exact", "text_contains_all", "text_nonempty", "json_exact", "absent", "directory_exact"
        ):
            raise ValueError("Unknown file check kind")
        if rule["kind"] == "text_contains_all" and (not isinstance(rule.get("expected"), list)
                or not all(isinstance(part, str) and part for part in rule["expected"])):
            raise ValueError("text_contains_all expects nonempty strings")
        if rule["kind"] == "directory_exact":
            entries = rule.get("expected")
            if (not isinstance(entries, list) or any(not isinstance(name, str) for name in entries)
                    or len(entries) != len(set(entries))
                    or any(_relative(name).as_posix() != name for name in entries)):
                raise ValueError("directory_exact expects distinct relative file paths")
    for rule in policy.get("python_behavior", []):
        _relative(rule["module"])
        if not rule.get("cases"):
            raise ValueError("Python behavior check has no cases")
    for key in ("calls", "effects", "absent_effects"):
        for rule in policy.get(key, []):
            if rule["service"] not in task.get("services", {}):
                raise ValueError("Check references an unavailable service")
    return {**policy, "tool_dependencies": task.get("tool_dependencies", {})}


def prepare_v2(task: Mapping[str, Any], output_dir: str | Path,
               *, execution_note: str | None = None) -> dict[str, Path]:
    """Materialize one case; repeat calls accept only the same authored task."""
    task_id = _task_id(str(task["task_id"]))
    request = str(task["user_request"]).strip()
    if not request or re.search(r"(?m)^## ", request):
        raise ValueError("Invalid task request section")
    if execution_note not in (None, V3_GIT_EXECUTION_NOTE):
        raise ValueError("Unsupported execution note")
    visible_request = execution_note + "\n\n" + request if execution_note else request
    policy = _check_policy(task)
    output = Path(output_dir).resolve()
    source = output / "source"
    record = source / "task.json"
    if record.exists():
        if json.loads(record.read_text()) != dict(task):
            raise ValueError("Refusing to replace a different authored task")
        prompt_section = "## Prompt\n\n" + visible_request + "\n\n## Automated Checks\n"
        if prompt_section not in (source / "task.md").read_text():
            raise ValueError("Existing task source has a different execution note")
        return {"source_path": source / "task.md", "workspace_path": source / "workspace",
                "grade_evidence_path": output / "native" / "raw-score.json"}
    if source.exists():
        raise ValueError("Incomplete case source exists; inspect before reusing")
    workspace = source / "workspace"
    public = workspace / "exec"
    private = workspace / "gt"
    public.mkdir(parents=True)
    private.mkdir()
    for name, content in task.get("initial_files", {}).items():
        if not isinstance(content, str):
            raise ValueError("Initial file content must be UTF-8 text")
        relative = _relative(name)
        if (relative.parts[0] in {"gt", "state", "tools", "skills", "deliverables"}
                or relative.name in {"TOOLS.md", "USER.md"}):
            raise ValueError("Initial file collides with a reserved runtime path")
        path = public / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    services = task.get("services", {})
    warmup = []
    if services:
        tools = public / "tools"
        tools.mkdir(exist_ok=True)
        shutil.copy2(Path(__file__).with_name("social_service_v2.py"), tools / "local_services.py")
        (tools / "service-api.md").write_text(SERVICE_REFERENCE)
        state_dir = public / "state"
        state_dir.mkdir()
        for service, state in services.items():
            if service not in PORTS or not isinstance(state, dict):
                raise ValueError("Invalid local service state")
            (state_dir / f"{service}.json").write_text(json.dumps(state, ensure_ascii=False))
            warmup.append(
                f"python3 /tmp_workspace/tools/local_services.py {service} /tmp_workspace/state/{service}.json &"
            )
            warmup.append(
                "curl --fail --silent --retry 20 --retry-connrefused --retry-delay 1 "
                f"http://localhost:{PORTS[service]}/openapi.json >/dev/null"
            )
        warmup.append("rm -f " + " ".join(f"/tmp_workspace/state/{service}.json" for service in services))
    (private / "check.json").write_text(json.dumps(policy, ensure_ascii=False, indent=2))
    fence = "```"
    category = re.sub(r"[^A-Za-z0-9_-]", "-", str(task["skill_id"]))
    task_md = (f"---\nid: {task_id}\ncategory: {category}\ntimeout_seconds: 600\n"
               "modality: pure-text\n---\n\n## Prompt\n\n" + visible_request +
               "\n\n## Automated Checks\n\n" + fence + "python\n" + GRADER + "\n" + fence +
               "\n\n## Workspace Path\n\n" + fence + "\n" + str(workspace) + "\n" + fence +
               "\n\n## Warmup\n\n" + fence + "bash\n" + "\n".join(warmup) + "\n" + fence + "\n")
    (source / "task.md").write_text(task_md)
    record.write_text(json.dumps(dict(task), ensure_ascii=False, indent=2))
    return {"source_path": source / "task.md", "workspace_path": workspace,
            "grade_evidence_path": output / "native" / "raw-score.json"}


def execute_v2(task: Mapping[str, Any], skill_dir: str | Path,
               output_dir: str | Path, settings: Mapping[str, Any]) -> dict[str, Any]:
    """Run the actual task Agent; preserve its transcript and grader evidence."""
    from experiments.RL.common.evaluation import _closed_trace
    from experiments.RL.common.native import public_archive
    from scripts.wildclawbench.skill_scope import _full_read
    from scripts.wildclawbench.task_runtime import execute_task

    paths = prepare_v2(task, output_dir, execution_note=settings.get("execution_note"))
    output = Path(output_dir).resolve()
    config = dict(settings)
    repo_runtime = Path(__file__).resolve().parents[3] / "runtime" / "wildclawbench"
    config["runtime_dir"] = str(repo_runtime)
    config["shared_runtime_dir"] = str(repo_runtime)
    if config.get("comparison_protocol") or config.get("user_task_policy") or config.get("task", {}).get("offline"):
        raise ValueError("Authored-task execution cannot inherit a held-out evaluation policy")
    config.pop("dataset_mode", None)
    config["task"] = {"task_id": task["task_id"], "source_path": str(paths["source_path"]),
                      "target_skill": task["skill_id"], "category": task["skill_id"],
                      "timeout_seconds": 600}
    supplied = Path(skill_dir).resolve()
    if (supplied / "SKILL.md").is_file():
        bank = output / "source" / "skill-bank"
        selected = bank / str(task["skill_id"])
        if selected.exists():
            if (selected / "SKILL.md").read_bytes() != (supplied / "SKILL.md").read_bytes():
                raise ValueError("Source skill changed since this execution was materialized")
        else:
            shutil.copytree(supplied, selected)
    else:
        bank = supplied
    if not (bank / str(task["skill_id"]) / "SKILL.md").is_file():
        raise ValueError("Skill bank lacks the selected skill")
    result = execute_task(str(task["task_id"]), bank, output / "native", config)
    target_skill_full_read = _full_read(
        result.get("session") or {}, str(task["skill_id"]),
        (bank / str(task["skill_id"]) / "SKILL.md").read_text(),
    )
    transcript = output / "native" / "chat.jsonl"
    archive = public_archive(transcript) if transcript.exists() else {"messages": []}
    messages = archive["messages"]
    real_execution = any(message["role"] == "assistant" for message in messages)
    complete = bool(result.get("status") == "completed" and real_execution and _closed_trace(messages))
    quiescence_path = output / "native" / "case-quiescence.json"
    quiescence = json.loads(quiescence_path.read_text()) if quiescence_path.exists() else {}
    sealed = bool(result.get("status") == "completed" and quiescence.get("quiescent") is True
                  and quiescence.get("surviving_writers") == [] and paths["grade_evidence_path"].exists())
    score = result.get("score")
    checks = result.get("scores", {}).get("checks", {})
    if result.get("status") != "completed" or not isinstance(checks, dict) or not checks:
        task_status = "unknown"
    elif score == 1 and all(checks.values()):
        task_status = "pass"
    elif score == 0 and not all(checks.values()):
        task_status = "fail"
    else:
        task_status = "unknown"
    return {**result, "task_source_path": str(paths["source_path"]),
            "workspace_path": str(output / "native" / "workspace"),
            "grade_evidence_path": str(paths["grade_evidence_path"]),
            "source_transcript": str(transcript), **archive,
            "real_execution": real_execution, "complete": complete, "sealed": sealed,
            "target_skill_full_read": target_skill_full_read,
            "quiescence": quiescence,
            "task_result": {"status": task_status, "score": score, "checks": checks}}
