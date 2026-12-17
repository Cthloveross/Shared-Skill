"""Reuse completed Qwen summaries with their exact source and provider proofs."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from experiments.RL.legacy.output import _loads
from scripts.injection import model_view
from scripts.wildclawbench.protocol import tree_hash

SCHEMA = "rl-verified-summary-reuse-v1"
CONTROLLED_FIELDS = ("model_id", "llm_model", "model_revision", "model_base_url", "context_length",
    "model_context_window", "max_tokens", "llm_max_tokens", "temperature", "llm_temperature", "seed",
    "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "reasoning_effort", "enable_thinking",
    "required_interfaces")


def _require(value, message):
    if not value:
        raise ValueError(message)


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def _path(value):
    path = Path(value).absolute()
    _require(path.is_file() and not any(item.is_symlink() for item in (path, *path.parents)),
             "Summary reuse requires regular frozen files")
    return path


def _ref(value):
    path = _path(value)
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _bytes(reference):
    _require(isinstance(reference, dict) and set(reference) == {"path", "sha256"}, "Invalid summary reuse reference")
    raw = _path(reference["path"]).read_bytes()
    _require(hashlib.sha256(raw).hexdigest() == reference["sha256"], "Frozen summary reuse evidence changed")
    return raw


def freeze_reuse(baseline_root, destination):
    """Freeze references to one completed group; verification still runs before reuse."""
    root = Path(baseline_root).resolve()
    native = root / "execution/native"
    refs = _loads((root / "prompt-refs.json").read_bytes())
    summary_system = _bytes(refs["summary"]).decode()
    summaries = {_loads(path.read_bytes())["task_id"]: path
                 for path in (native / "night").glob("evolution/attempt-*/native-summaries/*.json")}
    requests = {}
    for path in (root / "execution/api-evidence/unassigned").glob("*/record.json"):
        record = _loads(path.read_bytes())
        if record.get("status") != "completed" or record.get("http_status") != 200:
            continue
        folder = path.parent
        request = _loads((folder / "request.json").read_bytes())
        if request.get("messages", [{}])[0] != {"role": "system", "content": summary_system}:
            continue
        task_id = _loads(request["messages"][1]["content"])["task_id"]
        _require(task_id not in requests, "Ambiguous original summary requests")
        requests[task_id] = folder
    _require(set(summaries) == set(requests) == {f"task-{index:02d}" for index in range(1, 6)},
             "Summary reuse requires exactly five completed source proofs")
    manifest = {"schema": SCHEMA,
        **{key: _ref(path) for key, path in {
            "execution": native / "execution.json", "behavior_check": root / "execution/behavior-check.json",
            "contributions": root / "source-contributions.json", "runtime": native / "runtime-config.json",
            "followup": native / "followup.json", "profile": native / "user-profile.md",
            "required_behavior": native / "required-behavior.json"}.items()},
        "prompts": {key: refs[key] for key in ("summary", "update", "edit_scope")},
        "proofs": [{"task_id": task, "summary": _ref(summaries[task]),
                    **{key: _ref(requests[task] / filename) for key, filename in
                       (("request", "request.json"), ("record", "record.json"), ("response", "response.bin"))}}
                   for task in sorted(summaries)]}
    destination = Path(destination).absolute()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb") as stream:
        stream.write(_encoded(manifest))
    return _ref(destination)


freeze_manifest = freeze_reuse


def verify_reuse(reference, *, source_contributions, source_bank_sha256, profile_sha256,
                 followup, required_behavior, prompts, runtime_config, edit_scope, single_user):
    """Check completed raw responses against every controlled comparison input."""
    manifest = _loads(_bytes(reference))
    _require(manifest.get("schema") == SCHEMA, "Unknown summary reuse protocol")
    baseline = {key: _loads(_bytes(manifest[key])) for key in
                ("execution", "behavior_check", "runtime", "followup", "required_behavior")}
    bundle, old_runtime = baseline["execution"], baseline["runtime"]
    group_bytes = _bytes(manifest["contributions"])
    _require(group_bytes == _encoded(source_contributions) and len(source_contributions) == 5,
             "Summary reuse sources differ from the exact frozen group")
    source_contributions = _loads(group_bytes)
    _require(bundle.get("status") == "completed" and bundle.get("operations_executed") is True
             and bundle.get("source_count") == 5 and bundle.get("materialized_binding") == "source-contributions-v1"
             and bundle.get("materialized_sha256") == hashlib.sha256(group_bytes).hexdigest(),
             "Summary reuse baseline is not the completed matching group")
    _require(baseline["behavior_check"].get("verdict", {}).get("status") in {"approved", "rejected"}
             and baseline["behavior_check"].get("execution_bundle") == bundle,
             "Summary reuse requires a completed baseline observation")
    _require(old_runtime.get("model_id") == "Qwen3.8-27B" and old_runtime.get("model_revision")
             and all(runtime_config.get(key) == old_runtime.get(key) for key in CONTROLLED_FIELDS),
             "The Qwen followup runtime differs from the baseline")
    _require(bundle.get("source_bank_sha256") == source_bank_sha256,
             "Summary reuse requires the original source bank")
    _require(bundle.get("user_id") == single_user["user_id"] and bundle.get("target_skill") == single_user["target_skill"]
             and bundle.get("task_family_id") == single_user["task_family_id"],
             "Summary reuse user, target skill or family differs from the baseline")
    _require(hashlib.sha256(_bytes(manifest["profile"])).hexdigest() == profile_sha256
             and baseline["required_behavior"] == required_behavior,
             "Summary reuse profile or behavior differs from the baseline")
    saved_followup = baseline["followup"]
    _require(all(followup.get(key) == saved_followup.get(key) for key in ("prompt", "task_family_id", "task_check"))
             and tree_hash(Path(followup["input_dir"])) == saved_followup.get("input_sha256"),
             "Summary reuse followup task or data differs from the baseline")
    for key in ("summary", "update"):
        _require(_bytes(manifest["prompts"][key]).decode() == prompts[key], "Summary reuse role prompt changed")
    _require(_bytes(manifest["prompts"]["edit_scope"]).decode() == edit_scope, "Summary reuse edit scope changed")
    proofs = manifest.get("proofs")
    _require(isinstance(proofs, list) and len(proofs) == 5
             and {proof.get("task_id") for proof in proofs} == {f"task-{index:02d}" for index in range(1, 6)},
             "Summary reuse source proofs are incomplete")
    verified = {}
    for proof in proofs:
        task_id = proof["task_id"]
        index = int(task_id.split("-")[1])
        pair = source_contributions[index - 1]
        payload = {"session_id": model_view.source_alias({"session_id": f"session-{index:02d}"}),
                   "task_id": task_id, "messages": [row["message"] for row in pair["materialized"]["trajectory"]]}
        request, record, saved = (_loads(_bytes(proof[key])) for key in ("request", "record", "summary"))
        raw_response = _bytes(proof["response"])
        response = _loads(raw_response)
        _require(request.get("messages") == [{"role": "system", "content": prompts["summary"]},
                 {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
                 "Original summary request differs from the exact public source")
        _require(record.get("status") == "completed" and record.get("http_status") == 200
                 and record.get("upstream_attempted") is True and record.get("actual_model") == old_runtime["model_id"]
                 and record.get("protocol_hash") == old_runtime.get("protocol_hash")
                 and record.get("response_sha256") == hashlib.sha256(raw_response).hexdigest(),
                 "Original summary lacks a completed matching Qwen response")
        choice = response["choices"][0]
        answer = choice["message"].get("content")
        _require(choice.get("finish_reason") == "stop" and isinstance(answer, str) and answer.strip()
                 and response.get("model") == old_runtime["model_id"] and saved.get("_summary") == answer
                 and saved.get("task_id") == task_id and saved.get("messages") == payload["messages"]
                 and model_view.source_alias(saved) == payload["session_id"]
                 and isinstance(saved.get("_trajectory"), str) and saved["_trajectory"],
                 "Original summary response or normalized source differs")
        verified[task_id] = {"payload": payload, "summary": answer, "trajectory": saved["_trajectory"]}
    return {"reference": copy.deepcopy(reference), "summaries": verified,
            "source_model": {key: old_runtime[key] for key in ("model_id", "model_revision")}}


def replay(verified):
    """Return the native preprocessing callback; never copy routing metadata."""
    evidence = copy.deepcopy(verified["summaries"])

    async def summarize(_client, sessions):
        from experiments.RL.common.plain_context import session_input
        from scripts.wildclawbench import evolution

        _require(len(sessions) == 5 and {row["task_id"] for row in sessions} == set(evidence),
                 "Summary replay source cohort changed")
        for row in sessions:
            saved = evidence[row["task_id"]]
            _require(session_input(row) == saved["payload"], "Summary replay public records changed")
            evolution._extract_session_metadata(row)
            row["_trajectory"] = evolution.effective_trajectory(row, _client.config)
            _require(row["_trajectory"] == saved["trajectory"], "Summary replay native trajectory changed")
            row["_summary"] = saved["summary"]
        return [row["_summary"] for row in sessions]

    return summarize
