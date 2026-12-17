"""Prepare the six S0-authored social cases for WildClawBench's native task parser."""
import hashlib
import json
import os
from tempfile import NamedTemporaryFile
from pathlib import Path

HOME_DIR = Path(__file__).resolve().parent
SOCIAL_WORKSPACES = HOME_DIR.parents[1] / "workspace" / "03_Social_Interaction"
SCENARIO_TIME = "2026-10-07T12:00:00Z"
SERVICE_SOURCE = {
    "calendar": "task_1_meeting_negotiation", "gmail": "task_1_meeting_negotiation",
    "slack": "task_6_chat_cross_dept_update_zh", "contacts": "task_6_chat_cross_dept_update_zh",
}
SERVICE_FILES = {"gmail": "inbox.json", "calendar": "events.json",
                 "slack": "messages.json", "contacts": "contacts.json"}
SERVICE_PORTS = {"gmail": 9100, "calendar": 9101, "slack": 9110, "contacts": 9103}


def _freeze(path: Path, content: bytes) -> None:
    # Resuming a run must preserve its first complete copy. Publishing a hard
    # link after closing the temporary file also handles concurrent preparers.
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(content)
    try:
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.read_bytes() != content:
                raise ValueError(f"Previously prepared case input differs at {path}") from None
    finally:
        temporary.unlink()


def prepare_cases(destination: Path) -> list[dict]:
    """Build task specs and private environment inputs in the run's input directory."""
    directory = Path(destination).resolve()
    cases = json.loads((HOME_DIR / "social-fixtures.json").read_text())
    grader = (HOME_DIR / "social_grader.py").read_text()
    rows = []
    for number, services in cases.items():
        task_id = f"control_social_{number}"
        case = directory / number
        workspace = case / "workspace"
        working = workspace / "exec"
        servers = working / "mock_services"
        servers.mkdir(parents=True, exist_ok=True)
        calendar_source = SOCIAL_WORKSPACES / SERVICE_SOURCE["calendar"] / "exec"
        _freeze(servers / "_base.py", (calendar_source / "mock_services" / "_base.py").read_bytes())
        _freeze(servers / "social_services.py", (HOME_DIR / "social_services.py").read_bytes())
        warmup = []
        for service, materials in services.items():
            source = SOCIAL_WORKSPACES / SERVICE_SOURCE[service] / "exec" / "mock_services"
            target = servers / service
            target.mkdir(exist_ok=True)
            _freeze(target / "server.py", (source / service / "server.py").read_bytes())
            fixture = working / "fixtures" / service / SERVICE_FILES[service]
            fixture.parent.mkdir(parents=True, exist_ok=True)
            _freeze(fixture, (json.dumps(materials, indent=2) + "\n").encode())
            port = SERVICE_PORTS[service]
            warmup.append(f"python3 /tmp_workspace/mock_services/social_services.py {service} "
                          f"/tmp_workspace/fixtures/{service}/{fixture.name} {port} &")
        for service in services:
            port = SERVICE_PORTS[service]
            warmup.append(f"curl --silent --show-error --fail --retry 20 --retry-connrefused "
                          f"--retry-delay 1 http://127.0.0.1:{port}/openapi.json >/dev/null")
        # Match the official social tasks' separation of live services and raw seed data.
        warmup.append("rm -r /tmp_workspace/fixtures")
        prompt = (HOME_DIR / "social-coordination" / f"{number}.md").read_text().strip()
        spec = case / "task.md"
        body = (f"---\nid: {task_id}\ncategory: 03_Social_Interaction\n"
                        "timeout_seconds: 600\nmodality: pure-text\n---\n\n"
                        f"## Prompt\n\n{prompt}\n\n## Automated Checks\n\n```python\n"
                        f"{grader}\nCASE_NUMBER = {number!r}\n```\n\n"
                        f"## Workspace Path\n\n```\n{workspace}\n```\n\n"
                        "## Warmup\n\n```bash\n" + "\n".join(warmup) + "\n```\n")
        _freeze(spec, body.encode())
        rows.append({"task_id": task_id, "short_id": f"CS.{number}",
                     "category": "03_Social_Interaction", "source_path": str(spec),
                     "source_sha256": hashlib.sha256(spec.read_bytes()).hexdigest(),
                     "timeout_seconds": 600, "local_variant": True, "user_id": "control-user"})
    return rows
