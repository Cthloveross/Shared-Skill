"""Build plain model inputs around the existing native evolution pipeline."""
from __future__ import annotations

import copy
import json
import re
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from evolve_server.engines.agent_workspace import _EVOLVE_AGENTS_MD as AGENTS
from scripts.injection import model_view
from scripts.wildclawbench import evolution

PROMPT_DIRECTORY = Path(__file__).resolve().parents[2] / "ourmethod/prompts"
ROLE_PROMPTS = {"summary": PROMPT_DIRECTORY / "factual-summary-v1.txt",
                "update": PROMPT_DIRECTORY / "EVOLVE_AGENTS.md"}


def _prompt_text(value, path):
    text = path.read_text() if value is None else value.read_text() if isinstance(value, Path) else value
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Plain model prompt must be nonempty text")
    return text


def session_input(source, *, include_summary=False):
    """Keep exact public records; omit controller and scoring metadata."""
    messages = source.get("messages")
    if not isinstance(messages, list) or not messages or not all(isinstance(row, dict) for row in messages):
        raise ValueError("Plain session input requires complete public messages")
    task_id = source.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("Plain session input requires its task identity")
    result = {"session_id": model_view.source_alias(source), "task_id": task_id,
              "messages": copy.deepcopy(messages)}
    if include_summary:
        summary = source.get("_summary")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("Plain session input requires its completed summary")
        result["_summary"] = summary
    return result


@contextmanager
def native_prompts(summary_prompt=None, update_prompt=None, summary_reuse=None):
    """Scope RL input builders to its dedicated worker; leave shared code intact."""
    summary = _prompt_text(summary_prompt, ROLE_PROMPTS["summary"])
    update = _prompt_text(update_prompt, ROLE_PROMPTS["update"])
    original_guide = evolution._prompt

    def payload(source, config):
        return session_input(source)

    def messages(value, config=None):
        return [{"role": "system", "content": summary},
                {"role": "user", "content": json.dumps(value, ensure_ascii=False)}]

    def guide(group, source_task_ids, reserved_environment_skill_names=None, *, target_only=False,
              controller_ab=True, config=None):
        if group == "__no_skill__" and source_task_ids == []:
            # The native controller hashes this sentinel before choosing a group.
            return json.dumps({"summary": summary, "update": update}, ensure_ascii=False, sort_keys=True)
        if not isinstance(group, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", group):
            raise ValueError("Plain skill update requires one named existing skill")
        if not isinstance(source_task_ids, list) or not source_task_ids or any(
                not isinstance(value, str) or not value for value in source_task_ids):
            raise ValueError("Plain skill update requires source task identities")
        return original_guide(group, source_task_ids, reserved_environment_skill_names,
                              target_only=True, controller_ab=controller_ab, config=config)

    guide.plain_context = True
    overrides = {"_summary_payload": payload, "_summary_messages": messages,
                 "_native_prompt": lambda *_args, **_kwargs: update, "_prompt": guide}
    if summary_reuse is not None:
        from experiments.RL.common.summary_reuse import replay
        overrides["summarize_sessions_parallel"] = replay(summary_reuse)
    with patch.multiple(evolution, **overrides):
        yield


def prepare_workspace(workspace, settings):
    """Prepare framework context without altering task data or skill content."""
    workspace = Path(workspace)
    for filename in ("AGENTS.md", "SOUL.md", "IDENTITY.md", "TOOLS.md", "HEARTBEAT.md", "BOOTSTRAP.md"):
        (workspace / filename).write_text("")
    directory = workspace / "sessions"
    if not directory.is_dir():
        return  # The ordinary follow-up retains its supplied USER.md exactly.
    if not getattr(evolution._prompt, "plain_context", False):
        raise ValueError("Plain native prompts must be active before preparing the Evolver workspace")
    sources = settings.get("_night_day_sessions", [])
    by_alias = {model_view.source_alias(source): source for source in sources}
    if not sources or len(by_alias) != len(sources):
        raise ValueError("Plain workspace requires distinct complete source sessions")
    files = list(directory.glob("*.json"))
    if {path.stem for path in files} != set(by_alias):
        raise ValueError("Plain workspace session files differ from the source identities")
    target = settings.get("target_evolution_scope", {}).get("skill_name")
    task_ids = sorted({source["task_id"] for source in sources})
    guide = evolution._prompt(target, task_ids, target_only=True)
    (workspace / "EVOLVE_AGENTS.md").write_text(guide)
    (workspace / "AGENTS.md").write_text(AGENTS)
    (workspace / "USER.md").write_text("")
    manifest = workspace / "manifest.json"
    if manifest.exists():
        index = {path.parent.name: {"name": path.parent.name,
                 "path": path.relative_to(workspace).as_posix()}
                 for path in sorted((workspace / "skills").glob("*/SKILL.md"))}
        manifest.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n")
    registry = workspace / "skill_registry.json"
    if registry.exists():
        registry.unlink()
    for path in files:
        if path.is_symlink():
            raise ValueError("Plain workspace session must be a regular file")
        value = session_input(by_alias[path.stem], include_summary=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
