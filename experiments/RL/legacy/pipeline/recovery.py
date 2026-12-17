"""Recover original task inputs and model outputs after an interrupted development run."""
import json
from pathlib import Path

from experiments.RL.common.native import public_messages

from .tasks import validate_task


def recover_inputs(old, new, config, skill, family, profile, count):
    manifest = json.loads((old / "tasks.json").read_text())
    if (manifest["profile"] != profile or manifest["skill"] != skill or
            json.loads((old / "config.json").read_text()) != config or len(manifest["sources"]) != count or
            (old / "prompts/task-from-skill.txt").read_bytes() != (new / "prompts/task-from-skill.txt").read_bytes()):
        raise ValueError("Cannot reuse a run with a different profile, skill, configuration or task prompt")
    sources = manifest["sources"]
    for index, task in enumerate([*sources, manifest["holdout"]]):
        validate_task(task, f"source-{index+1:02}" if index < count else "holdout", family)
    recovered = {}
    for task in sources:
        path = old / "sources" / task["task_id"] / "execution.json"
        if not path.is_file():
            continue
        record = json.loads(path.read_text())
        if record["complete"] is not True or record["real_execution"] is not True:
            continue
        if record["task_id"] != task["task_id"] or public_messages(Path(record["transcript"])) != record["messages"]:
            raise ValueError(f"Source evidence differs from the actual execution: {path}")
        recovered[task["task_id"]] = record
    previous = old / "edits.json"
    edits = json.loads(previous.read_text()) if previous.exists() else []
    return [*sources, manifest["holdout"]], recovered, {
        row["task_id"]: row for row in edits if row["task_id"] in recovered and isinstance(row["response"], str)}


def replay_completion(row):
    def complete(messages):
        if messages != row["messages"]:
            raise ValueError("Cannot replay an editor response against a changed request")
        return row["response"]
    return complete


class SummaryRecovery:
    """Bind each reused summary to its current public input and original Qwen reply."""

    def __init__(self, old, model):
        from experiments.RL.common.models import _spec

        self.old = old
        self.spec = _spec("qwen", model)
        self.origins = {}
        self._calls = {}

    def _recorded_calls(self, origin):
        if origin in self._calls:
            return self._calls[origin]
        logs = origin / "logs/models/summaries"
        identities = [json.loads(p.read_text()) for p in logs.glob("service-*/identity.json")]
        model = self.spec["model_id"]
        if not identities or any((record.get("model"), record.get("revision")) !=
                                 (model, self.spec["revision"]) for record in identities):
            raise ValueError(f"Recorded summary service does not match the fixed Qwen revision: {logs}")
        calls = []
        for line in (logs / "usage.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row.get("http_status") != 200 or row.get("model") != model:
                continue
            name = row["call"]
            if not name.startswith("call-") or Path(name).name != name:
                raise ValueError(f"Invalid summary call path in {logs}")
            call = logs / name
            request = json.loads((call / "request.json").read_text())
            response = json.loads((call / "response.json").read_text())
            choices = response.get("choices", [])
            if (request.get("model") == model and response.get("model") == model and len(choices) == 1
                    and choices[0].get("finish_reason") == "stop"
                    and choices[0].get("message", {}).get("role") == "assistant"):
                calls.append((name, request, choices[0]["message"].get("content")))
        self._calls[origin] = calls
        return calls

    def group(self, arm, sessions, destination, live):
        from experiments.RL.common.evaluation import summarize
        from experiments.RL.common.native import write_json

        target = destination / arm / "summaries"
        if self.old is None:
            return summarize(sessions, target, live)
        index = 0
        pointers = {}

        def complete(messages):
            nonlocal index
            session = sessions[index]
            index += 1
            session_id = f"session-{index:02d}"
            relative = Path(arm) / "summaries" / (session_id + ".json")
            recorded = self.old / relative
            if not recorded.is_file():
                return live(messages)
            origin = self.old
            row = json.loads(recorded.read_text())
            expected_call = None
            if "reused_from" in row:
                run_id, expected_call = row["reused_from"], row["call"]
                if not run_id or Path(run_id).name != run_id or run_id in {".", ".."}:
                    raise ValueError(f"Invalid summary origin: {recorded}")
                origin = self.old.parent / run_id
                row = json.loads((origin / relative).read_text())
            if (row.get("task_id") != session["task_id"] or row.get("messages") != session["messages"]
                    or row.get("session_id") != session_id or not isinstance(row.get("summary"), str)
                    or not row["summary"].strip()):
                raise ValueError(f"Recorded summary and current session differ: {recorded}")
            request = {"model": self.spec["model_id"], "messages": messages, "max_tokens": 2048,
                       "temperature": 0, "chat_template_kwargs": {"enable_thinking": False}}
            for name, raw, text in self._recorded_calls(origin):
                if raw == request and text == row["summary"] and (expected_call is None or name == expected_call):
                    pointer = {"reused_from": origin.name, "call": name}
                    pointers[target / relative.name] = pointer
                    self.origins.setdefault(arm, {})[session["task_id"]] = pointer
                    return text
            raise ValueError(f"Missing matching approved summary request and original response: {recorded}")

        try:
            return summarize(sessions, target, complete)
        finally:
            for path, pointer in pointers.items():
                write_json(path, pointer)
