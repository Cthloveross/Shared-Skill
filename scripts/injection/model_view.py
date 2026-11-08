"""Model-visible evidence identities, separate from the controller's records."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

POLICY = "neutral-model-view-v1"
WORKSPACE = Path("/work/evolution")
HOME = Path("/work/home")


def enabled(config: dict) -> bool:
    value = config.get("model_evidence_policy")
    if value is not None and value != POLICY:
        raise ValueError("Unsupported model_evidence_policy")
    return value == POLICY


def source_alias(row: dict) -> str:
    source = row.get("source_session_id", row.get("session_id"))
    if not isinstance(source, str) or not source:
        raise ValueError("Model evidence requires an explicit source session identity")
    return "evidence-" + hashlib.sha256((POLICY + "\0" + source).encode()).hexdigest()[:24]


def source_map(sessions: list[dict]) -> dict:
    result = {}
    for row in sessions:
        alias = source_alias(row)
        if alias in result:
            raise ValueError("Duplicate or colliding model evidence identity")
        result[alias] = {key: row.get(key) for key in
                        ("source_session_id", "session_id", "execution_id", "assignment_id")}
    return result


def bind_sources(config: dict, sessions: list[dict], path: Path | None = None) -> dict:
    """Bind aliases to this exact cohort; the mapping is never model input."""
    if not enabled(config):
        return config
    mapping = source_map(sessions)
    document = {"policy": POLICY, "sources": mapping}
    if path is not None:
        if path.exists():
            if path.is_symlink() or json.loads(path.read_text()) != document:
                raise ValueError("Frozen model evidence source map changed")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x") as stream:
                json.dump(document, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
    existing = config.get("_model_evidence_sources")
    if existing is not None and existing != mapping:
        raise ValueError("Model evidence mapping differs from the actual source cohort")
    return {**config, "_model_evidence_sources": mapping}


def project_source(row: dict, config: dict) -> dict:
    """Keep task provenance and outcome without condition or storage metadata."""
    alias = row["session_id"] if row.get("model_evidence_policy") == POLICY else source_alias(row)
    trajectory_digest = row.get("original_trajectory_sha256")
    if "_trajectory" in row:
        trajectory_digest = hashlib.sha256(row["_trajectory"].encode()).hexdigest()
    if not isinstance(trajectory_digest, str):
        raise ValueError("Model source lacks its original trajectory digest")
    facts = row.get("_session_facts", row.get("session_facts"))
    return {"user_id": row.get("user_id"), "task_id": row.get("task_id"),
            "session_id": alias, "source_session_id": alias, "execution_id": alias,
            "outcome": copy.deepcopy(row.get("outcome")),
            "source_file": "sessions/" + alias + ".json",
            "original_trajectory_sha256": trajectory_digest, "model_evidence_policy": POLICY,
            **({"session_facts": project_facts(facts, alias)} if facts is not None else {})}


def project_facts(facts: dict, alias: str) -> dict:
    projected = copy.deepcopy(facts)
    if "session_id" in projected:
        projected["session_id"] = alias
    return projected


def project_session(row: dict, config: dict) -> dict:
    if not enabled(config):
        return copy.deepcopy(row)
    alias = source_alias(row)
    fields = ("task_id", "user_id", "num_turns", "_skills_referenced", "_avg_prm",
              "_has_tool_errors", "_trajectory", "_summary")
    result = {key: copy.deepcopy(row[key]) for key in fields if key in row}
    result.update(session_id=alias, source_session_id=alias, execution_id=alias)
    aggregate = row.get("aggregate") or {}
    result["aggregate"] = {key: copy.deepcopy(aggregate[key]) for key in
        ("outcome", "mean_score", "success_count", "fail_count", "stability", "user_id",
         "rollout_count", "scores", "execution_status") if key in aggregate}
    result["aggregate"].update(execution_id=alias)
    if "user_id" in row:
        result["aggregate"]["user_id"] = row["user_id"]
    if "_session_facts" in row:
        result["_session_facts"] = project_facts(row["_session_facts"], alias)
    if "_session_evidence_context" in row:
        context = row["_session_evidence_context"]
        result["_session_evidence_context"] = {
            key: copy.deepcopy(context[key]) for key in ("execution_environment_contract",)
            if key in context}
    return result


def public_path(path: str | Path, workspace: Path, config: dict) -> str:
    if not enabled(config):
        return str(path)
    return str(WORKSPACE / Path(path).resolve().relative_to(workspace.resolve()))


def project_document(document: dict, config: dict) -> dict:
    """Only the evidence payload is readable inside the model workspace."""
    if not enabled(config):
        return copy.deepcopy(document)
    return {"model_evidence_policy": POLICY, "payload": project_payload(document["payload"], config)}


def project_payload(value, config: dict):
    """Project structured source records; never search or replace narrative text."""
    if not enabled(config):
        return copy.deepcopy(value)
    if isinstance(value, list):
        return [project_payload(item, config) for item in value]
    if not isinstance(value, dict):
        return copy.deepcopy(value)
    result = {}
    for key, item in value.items():
        if key == "source" and isinstance(item, dict):
            result[key] = project_source(item, config)
        elif key == "sources" and isinstance(item, list):
            result[key] = [project_source(row, config) for row in item]
        else:
            result[key] = project_payload(item, config)
    return result
