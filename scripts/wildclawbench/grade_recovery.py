"""Independent grading attempts over an authenticated, immutable Agent output."""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
from pathlib import Path
import shutil

from scripts.wildclawbench import alignment_snapshot, task_runtime
from scripts.wildclawbench.grader_corrections import validate_frozen_references
from scripts.wildclawbench.grading_cache import request_key, successful_response
from scripts.wildclawbench.protocol import canonical_hash, write_json


SCHEMA = "independent-grading-recovery-v1"
WEB_GAP_POLICY = "sealed-web-gap-deterministic-v1"
TASK_INPUT_POLICY = "sealed-appledouble-input-deterministic-v1"
WEB_GAP_TASKS = {
    "01_Productivity_Flow_task_1_arxiv_digest",
    "01_Productivity_Flow_task_3_bibtex",
    "01_Productivity_Flow_task_4_2022_conference_papers",
    "01_Productivity_Flow_task_5_wikipedia_biography",
}
OVERRIDES = {"local_judge_enable_thinking", "local_judge_max_tokens", "local_judge_temperature", "local_api_base_url",
             "gateway_log_dir", "local_request_budget", "grading_timeout_seconds", "case_timeout_seconds",
             "grading_recovery_max_requests", "log_dir", "frozen_web_recovery_policy", "task_input_recovery_policy"}


def _read(path):
    return json.loads(Path(path).read_text())


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _ref(path):
    return {"path": str(Path(path).resolve()), "sha256": _sha(path)}


def judge_policy(config):
    if config.get("external_judge"):
        raise ValueError("Independent local recovery does not enable paid judges")
    local = task_runtime.local_judge_settings(config) or {
        "enable_thinking": config.get("enable_thinking", True), "max_tokens": config["max_tokens"]}
    from scripts.wildclawbench.grader_corrections import correction_policy
    return {"model_id": config["model_id"], "model_revision": config["model_revision"],
        **({"frozen_web": config["frozen_web"]} if config.get("frozen_web") else {}),
        **({"frozen_web_grading_reference": config["frozen_web_grading_reference"]}
           if config.get("frozen_web_grading_reference") else {}),
        **({"local_grader_corrections": correction_policy(config)} if correction_policy(config) else {}),
        **{key: config.get(key) for key in ("seed", "temperature", "top_p", "top_k", "min_p",
            "presence_penalty", "repetition_penalty", "reasoning_effort", "context_length",
            "grading_timeout_seconds")}, **local}


def _events(source):
    path = source / "judge-api.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _deterministic_checks(source, *, extra_imports=()):
    checks = (source / "automated-checks.py").read_text()
    variant = _read(source / "task-variant.json")
    if variant.get("modified_checks_sha256") != hashlib.sha256(checks.encode()).hexdigest():
        raise ValueError("Web-gap recovery grader differs from its sealed task variant")
    imports = set()
    for node in ast.walk(ast.parse(checks)):
        if isinstance(node, ast.Import):
            imports.update(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add(node.module if not node.level else None)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if (node.func.id == "__import__" and len(node.args) == 1 and not node.keywords
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                imports.add(node.args[0].value)
            elif node.func.id in {"eval", "exec", "compile", "__import__"}:
                raise ValueError("Web-gap recovery requires a local deterministic grader")
    if (not imports <= ({"pathlib", "re", "unicodedata", "hashlib", "json", "urllib.parse", "csv", "io"} | set(extra_imports))
            or alignment_snapshot._mock_requirement(checks, [])):
        raise ValueError("Web-gap recovery requires a local deterministic grader")


def _web_gap_reassessment(source, original, execution):
    """Permit only sealed, normally stopped file-only graders after a web-gate correction."""
    from scripts.wildclawbench import frozen_web_runtime

    if (execution.get("status") != "agent_infrastructure_error"
            or execution.get("error_type") != "frozen_web_environment_gap"
            or execution.get("task_id") not in WEB_GAP_TASKS
            or execution.get("agent_error") is not None or not original.get("frozen_web")
            or execution.get("timed_out") is not False):
        raise ValueError("Web-gap recovery requires its exact normally stopped source execution")
    stopped = _read(source / "agent-quiescence.json")
    raw_result = _read(source / "runtime-result.json")
    if (stopped.get("quiescent") is not True or stopped.get("surviving_writers")
            or stopped.get("agent_exit_code") != 0 or stopped.get("deadline_expired") is not False
            or raw_result.get("error_type") != "frozen_web_environment_gap"
            or raw_result.get("gateway_main_errors") != [] or raw_result.get("transcript_model_errors") != []
            or raw_result.get("unconfirmed_agent_abort") is not False
            or _events(source) or (source / "grading-recovery-manifest.json").exists()
            or (source / "mock-replay.json").exists()):
        raise ValueError("Web-gap recovery cannot replace an incomplete Agent or earlier grading attempt")
    _deterministic_checks(source)
    web = _read(source / "frozen-web-evidence.json")
    log = source / "frozen-web-requests.jsonl"
    if (web.get("phase") != "agent" or web.get("errors")
            or web.get("manifest_sha256") != original["frozen_web"].get("sha256")
            or web.get("request_log_sha256") != _sha(log)):
        raise ValueError("Web-gap recovery lacks its original authenticated request evidence")
    rows = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
    classified = frozen_web_runtime.classify_requests(rows, original)
    if not isinstance(classified, dict) or classified.get("environment_error") is not False:
        raise ValueError("Web-gap recovery still has a real frozen-web environment error")
    return {"policy": WEB_GAP_POLICY, "source_execution_status": execution["status"],
        "source_web_evidence": _ref(source / "frozen-web-evidence.json"), "request_log": _ref(log),
        "classification": classified}


def _task_input_reassessment(source, original, execution):
    """Recover only a sealed image-task deadline with proven auxiliary AppleDouble errors."""
    if (execution.get("status") != "agent_infrastructure_error"
            or execution.get("error_type") != "main_model_api_failure"
            or execution.get("task_id") != "01_Productivity_Flow_task_8_real_image_category"
            or execution.get("agent_error") not in (None, "") or execution.get("timed_out") is not True):
        raise ValueError("Task-input recovery requires its exact stopped image-task execution")
    stopped = _read(source / "agent-quiescence.json")
    deadline = _read(source / "agent-deadline.json")
    raw_result = _read(source / "runtime-result.json")
    if (stopped.get("quiescent") is not True or stopped.get("surviving_writers") != []
            or stopped.get("deadline_expired") is not True
            or deadline.get("confirmed") is not True or deadline.get("outer_timeout") is not True
            or execution.get("task_deadline_evidence") != deadline
            or raw_result.get("error_type") != "main_model_api_failure"
            or raw_result.get("transcript_model_errors") != []
            or raw_result.get("unconfirmed_agent_abort") is not False
            or _events(source) or (source / "grading-recovery-manifest.json").exists()
            or (source / "mock-replay.json").exists()):
        raise ValueError("Task-input recovery lacks a sealed deadline or includes another failure/grading attempt")
    _deterministic_checks(source, extra_imports=("collections", "functools"))
    binding = _read(source / "execution-binding.json")
    messages = [json.loads(line) for line in (source / "chat.jsonl").read_text().splitlines() if line.strip()]
    failures = task_runtime._gateway_main_failures(original, binding["run_id"], stopped["agent_started_unix"])
    saved_failures = raw_result.get("gateway_main_errors")
    if (not failures or sorted(failures, key=lambda row: row["request_id"])
            != sorted(saved_failures or [], key=lambda row: row["request_id"])):
        raise ValueError("Task-input recovery gateway failures differ from the original result")
    remaining, client_errors = task_runtime._tool_input_errors(failures, messages)
    if remaining or len(client_errors) != len(failures) or any(
            row.get("classification") != "auxiliary_appledouble_image_input_error" for row in client_errors):
        raise ValueError("Task-input recovery includes an unproven input error or provider failure")
    if original.get("frozen_web"):
        from scripts.wildclawbench import frozen_web_runtime
        web = _read(source / "frozen-web-evidence.json")
        log = source / "frozen-web-requests.jsonl"
        if (web.get("phase") != "agent" or web.get("errors")
                or web.get("manifest_sha256") != original["frozen_web"].get("sha256")
                or web.get("request_log_sha256") != _sha(log)):
            raise ValueError("Task-input recovery lacks authenticated frozen-web evidence")
        requests = [json.loads(line) for line in log.read_text().splitlines() if line.strip()]
        if frozen_web_runtime.classify_requests(requests, original).get("environment_error") is not False:
            raise ValueError("Task-input recovery still has a real web environment error")
    references = {ref["path"]: ref for row in client_errors for ref in row["evidence"]}
    return {"policy": TASK_INPUT_POLICY, "source_execution_status": execution["status"],
        "classification": "auxiliary_appledouble_image_input_error", "rejected_requests": len(client_errors),
        "gateway_references": sorted(references.values(), key=lambda ref: ref["path"]),
        "deadline": _ref(source / "agent-deadline.json"), "quiescence": _ref(source / "agent-quiescence.json")}


def _successful_cache(source, config, binding, policy_sha, events):
    """Bind raw grader request fingerprints to the original gateway responses."""
    final = {row["fingerprint"]: row for row in events if row.get("kind") == "model_api"}
    valid = {key: row for key, row in final.items() if row.get("status") == 200 and not row.get("error")}
    entries, refs = {}, []
    evidence = Path(config["gateway_log_dir"]) / binding["run_id"]
    for record_path in sorted(evidence.glob("*/record.json")):
        record = _read(record_path)
        incoming, response = record_path.parent / "incoming.json", record_path.parent / "response.bin"
        if (record.get("status") != "completed" or record.get("http_status") != 200
                or record.get("protocol_hash") != binding["protocol_hash"]
                or record.get("actual_model") != config["model_id"]
                or not incoming.is_file() or not response.is_file()):
            continue
        raw, answer = incoming.read_bytes(), response.read_bytes()
        for fingerprint, event in valid.items():
            if hashlib.sha256(event["url"].encode() + raw).hexdigest() != fingerprint:
                continue
            if not successful_response(200, answer, raw):
                continue
            key = request_key(event["url"], raw, policy_sha)
            entries[key] = {"status": 200, "body": answer.decode(), "source_fingerprint": fingerprint}
            refs.extend(_ref(path) for path in (record_path, incoming, response))
    return entries, list({row["path"]: row for row in refs}.values())


def prepare_recovery(source_output: Path, attempt: Path, overrides: dict) -> dict:
    source, attempt = source_output.resolve(), attempt.resolve()
    if source == attempt or attempt.is_relative_to(source) or source.is_relative_to(attempt):
        raise ValueError("Recovery must use an independent attempt directory")
    if set(overrides) - OVERRIDES:
        raise ValueError("Recovery may change only explicit judge and grading transport settings")
    original = _read(source / "runtime-config.json")
    binding = _read(source / "execution-binding.json")
    execution = _read(source / "execution.json")
    web_policy = overrides.get("frozen_web_recovery_policy")
    if web_policy is not None and web_policy != WEB_GAP_POLICY:
        raise ValueError("Unknown frozen web grading recovery policy")
    input_policy = overrides.get("task_input_recovery_policy")
    if input_policy is not None and input_policy != TASK_INPUT_POLICY:
        raise ValueError("Unknown task-input grading recovery policy")
    if web_policy and input_policy:
        raise ValueError("Grading recovery policies cannot be combined")
    gate_recovery = web_policy or input_policy
    if not gate_recovery and execution.get("status") != "agent_completed":
        raise ValueError("Recovery requires a completed, sealed Agent execution")
    task_id = execution["task_id"]
    identity = alignment_snapshot.execution_identity(task_id, binding["run_id"], binding, original)
    sealed = alignment_snapshot.verify_agent_output(source, identity)
    reassessment = (_web_gap_reassessment(source, original, execution) if web_policy else
                    _task_input_reassessment(source, original, execution) if input_policy else None)
    recovery = None if gate_recovery else alignment_snapshot.verify_grading_recovery(source, identity)
    if (execution.get("output_snapshot_sha256") != sealed["manifest_sha256"]
            or not gate_recovery and execution.get("grading_recovery_sha256") != recovery["manifest_sha256"]):
        raise ValueError("Original execution does not bind its Agent/mock snapshots")
    selected = {**original, **overrides}
    selected.pop("stage_budget", None)  # This new attempt has its own case/grading hard limits.
    selected.pop("log_dir", None)
    selected["log_dir"] = str(attempt / "logs")
    selected["grade_recovery"] = {"attempt": str(attempt)}
    maximum = selected.get("grading_recovery_max_requests")
    if type(maximum) is not int or (maximum != 0 if gate_recovery else maximum <= 0):
        raise ValueError("Specify grading_recovery_max_requests for this independent allowance")
    old_policy, policy = judge_policy(original), judge_policy(selected)
    policy_sha = canonical_hash(policy)
    changed = old_policy != policy
    events = _events(source)
    result_path = source / "runtime-result.json"
    source_result = _read(result_path) if result_path.exists() else {}
    score = source_result.get("score")
    deterministic = (source_result.get("status") == "completed" and type(score) in (int, float)
        and math.isfinite(score) and 0 <= score <= 1
        and not any(row.get("kind") == "model_api" for row in events))
    if gate_recovery or source_result.get("scoring_parse_failures"):
        entries, gateway_refs = {}, []  # Ambiguous grader parsing does not certify a successful judgment.
    elif not changed:
        entries, gateway_refs = _successful_cache(source, original, binding, policy_sha, events)
    else:
        entries, gateway_refs = {}, []
    if attempt.exists():
        prior = verify_recovery(attempt, require_result=False)
        if prior["source_output"] != str(source) or prior["judge_policy_sha256"] != policy_sha:
            raise ValueError("Existing grading attempt belongs to another source/policy")
        if _read(attempt / "runtime-config.json") != selected:
            raise ValueError("Existing grading attempt configuration changed")
        return prior
    attempt.mkdir(parents=True)
    shutil.copytree(source / "workspace", attempt / "workspace", symlinks=True,
                    ignore=lambda path, names: {"gt"} if Path(path) == source / "workspace" else set())
    for row in sealed["files"]:
        relative = Path(row["path"])
        if relative.parts[0] == "workspace" or row["kind"] == "directory":
            continue
        target = attempt / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / relative, target)
    originals = ["agent-output-manifest.json", "grading-recovery-manifest.json", "execution.json",
                 "mock-replay.json"]
    for name in originals:
        if (source / name).exists():
            shutil.copy2(source / name, attempt / name)
    if gate_recovery:
        recovery = alignment_snapshot.seal_grading_recovery(
            attempt, identity, (source / "automated-checks.py").read_text(), [])
        if recovery.get("mock_required") or recovery.get("recoverable") is not True:
            raise ValueError("Web-gap recovery unexpectedly requires missing runtime mock state")
    write_json(attempt / "runtime-config.json", selected)
    write_json(attempt / "model-replay.json", {"schema": "grader-model-replay-v1",
        "judge_policy_sha256": policy_sha, "max_new_requests": maximum, "entries": entries})
    names = ["runtime-config.json", "execution-binding.json", "agent-output-manifest.json",
             "grading-recovery-manifest.json", "execution.json", "mock-replay.json", "runtime-result.json",
             "judge-api.jsonl", "raw-score.json"]
    if gate_recovery:
        names.extend(["frozen-web-evidence.json", "frozen-web-requests.jsonl", "task-variant.json", "automated-checks.py"])
    references = [_ref(source / name) for name in names if (source / name).exists()]
    receipt = {"schema": SCHEMA, "status": "prepared", "task_id": task_id,
        "source_output": str(source), "source_run_id": binding["run_id"],
        "scoring_run_id": "wcb-" + hashlib.sha256(str(attempt).encode()).hexdigest()[:20],
        "source_runtime_config_sha256": _sha(source / "runtime-config.json"),
        "source_execution_binding_sha256": _sha(source / "execution-binding.json"),
        "source_agent_manifest_sha256": _sha(source / "agent-output-manifest.json"),
        "source_recovery_manifest_sha256": None if gate_recovery else _sha(source / "grading-recovery-manifest.json"),
        "source_result_sha256": _sha(result_path) if result_path.exists() else None,
        "copied_agent_manifest_sha256": _sha(attempt / "agent-output-manifest.json"),
        "agent_snapshot_sha256": sealed["manifest_sha256"], "source_references": references + gateway_refs,
        "judge_policy": policy, "judge_policy_sha256": policy_sha, "source_judge_policy": old_policy,
        "judge_policy_changed": changed, "full_rejudge": changed and not deterministic,
        "deterministic_reuse": deterministic, "cached_successful_requests": len(entries),
        "max_new_requests": maximum,
        "model_cache_sha256": _sha(attempt / "model-replay.json"),
        "runtime_config_sha256": _sha(attempt / "runtime-config.json"), "new_agent_executions": 0}
    if web_policy:
        receipt.update(frozen_web_recovery_policy=WEB_GAP_POLICY, web_gate_reassessment=reassessment,
            copied_recovery_manifest_sha256=_sha(attempt / "grading-recovery-manifest.json"),
            full_rejudge=False)
    if input_policy:
        receipt.update(task_input_recovery_policy=TASK_INPUT_POLICY, task_input_reassessment=reassessment,
            copied_recovery_manifest_sha256=_sha(attempt / "grading-recovery-manifest.json"), full_rejudge=False)
        receipt["source_references"].extend(reassessment["gateway_references"])
    write_json(attempt / "grade-recovery.json", receipt)
    verify_recovery(attempt, require_result=False)
    return receipt


def verify_recovery(attempt: Path, *, require_result: bool = True) -> dict:
    attempt = attempt.resolve()
    receipt = _read(attempt / "grade-recovery.json")
    if receipt.get("schema") != SCHEMA or receipt.get("new_agent_executions") != 0:
        raise ValueError("Unknown grading recovery contract")
    source = Path(receipt["source_output"])
    for ref in receipt["source_references"]:
        if _sha(Path(ref["path"])) != ref["sha256"]:
            raise ValueError("Original grading/Agent evidence changed")
    original = _read(source / "runtime-config.json")
    binding = _read(source / "execution-binding.json")
    web_policy = receipt.get("frozen_web_recovery_policy")
    if web_policy is not None and web_policy != WEB_GAP_POLICY:
        raise ValueError("Unknown frozen web grading recovery policy")
    input_policy = receipt.get("task_input_recovery_policy")
    if input_policy is not None and input_policy != TASK_INPUT_POLICY or web_policy and input_policy:
        raise ValueError("Unknown or mixed task-input grading recovery policy")
    gate_recovery = web_policy or input_policy
    for field, name in (("source_runtime_config_sha256", "runtime-config.json"),
                        ("source_execution_binding_sha256", "execution-binding.json"),
                        ("source_agent_manifest_sha256", "agent-output-manifest.json"),
                        ("source_recovery_manifest_sha256", "grading-recovery-manifest.json")):
        if field == "source_recovery_manifest_sha256" and gate_recovery:
            if receipt[field] is not None or (source / name).exists():
                raise ValueError("Web-gap recovery changed its ungraded source evidence")
            continue
        if receipt[field] != _sha(source / name):
            raise ValueError("Original evidence reference changed: " + field)
    if receipt["source_run_id"] != binding["run_id"]:
        raise ValueError("Recovery refers to another Agent execution")
    identity = alignment_snapshot.execution_identity(receipt["task_id"], binding["run_id"], binding, original)
    alignment_snapshot.verify_agent_output(source, identity)
    alignment_snapshot.verify_agent_output(attempt, identity)
    if gate_recovery:
        reassessment = (_web_gap_reassessment(source, original, _read(source / "execution.json")) if web_policy else
                        _task_input_reassessment(source, original, _read(source / "execution.json")))
        if (reassessment != receipt.get("web_gate_reassessment" if web_policy else "task_input_reassessment")
                or receipt.get("max_new_requests") != 0
                or type(receipt.get("max_new_requests")) is not int
                or _sha(attempt / "grading-recovery-manifest.json") != receipt.get("copied_recovery_manifest_sha256")):
            raise ValueError("Web-gap recovery reassessment or deterministic-only allowance changed")
        recovery = alignment_snapshot.verify_grading_recovery(attempt, identity)
        if recovery.get("mock_required") or recovery.get("agent_manifest_sha256") != receipt["agent_snapshot_sha256"]:
            raise ValueError("Web-gap recovery depends on unavailable original mock state")
    else:
        alignment_snapshot.verify_grading_recovery(source, identity)
        alignment_snapshot.verify_grading_recovery(attempt, identity)
    config = _read(attempt / "runtime-config.json")
    if (_sha(attempt / "agent-output-manifest.json") != receipt["copied_agent_manifest_sha256"]
            or receipt["copied_agent_manifest_sha256"] != receipt["source_agent_manifest_sha256"]
            or _sha(attempt / "runtime-config.json") != receipt["runtime_config_sha256"]
            or _sha(attempt / "model-replay.json") != receipt["model_cache_sha256"]
            or canonical_hash(judge_policy(config)) != receipt["judge_policy_sha256"]):
        raise ValueError("Independent grading attempt binding changed")
    if gate_recovery and ((config.get("frozen_web_recovery_policy") != WEB_GAP_POLICY if web_policy else
            config.get("task_input_recovery_policy") != TASK_INPUT_POLICY)
            or type(config.get("grading_recovery_max_requests")) is not int
            or config.get("grading_recovery_max_requests") != 0
            or _read(attempt / "model-replay.json").get("max_new_requests") != 0
            or _read(attempt / "model-replay.json").get("entries") != {}):
        raise ValueError("Web-gap recovery cannot admit new model requests")
    # Cached and deterministic returns also require the actual pinned scoring
    # inputs; an unchanged configuration cannot authenticate missing or edited GT.
    validate_frozen_references(config)
    if require_result:
        result = attempt / receipt.get("result_path", "missing-result")
        if (receipt.get("status") != "completed" or result.parent != attempt
                or _sha(result) != receipt.get("result_sha256")):
            raise ValueError("Grading recovery has no authenticated completed result")
        value = _read(result)
        score = value.get("score")
        if (value.get("task_id") != receipt["task_id"] or value.get("run_id") != receipt["scoring_run_id"]
                or value.get("status") != "completed" or type(score) not in (int, float)
                or not math.isfinite(score) or not 0 <= score <= 1):
            raise ValueError("Grading recovery result is not a valid task score")
        for ref in receipt.get("result_evidence", []):
            if _sha(attempt / ref["path"]) != ref["sha256"]:
                raise ValueError("Independent grading evidence changed")
        if gate_recovery and any(row.get("kind") == "model_api" for row in _events(attempt)):
            raise ValueError("Web-gap recovery is not a deterministic-only grading result")
    return receipt


def run_recovery(attempt: Path) -> dict:
    attempt = attempt.resolve()
    receipt = verify_recovery(attempt, require_result=False)
    if receipt["status"] == "completed":
        verify_recovery(attempt)
        return _read(attempt / receipt["result_path"])
    if receipt["status"] != "prepared":
        raise ValueError("Grading attempt already started; use a new attempt for another allowance")
    config = _read(attempt / "runtime-config.json")
    receipt["status"] = "running"
    write_json(attempt / "grade-recovery.json", receipt)
    if receipt["deterministic_reuse"]:
        result = _read(Path(receipt["source_output"]) / "runtime-result.json")
        result.update(run_id=receipt["scoring_run_id"], rescore=False, deterministic_reuse=True)
        write_json(attempt / "runtime-result.json", result)
    else:
        binding = _read(attempt / "execution-binding.json")
        result = task_runtime.execute_task(receipt["task_id"], Path(binding["bank_dir"]), attempt, config)
    result.update(grade_recovery=str(attempt / "grade-recovery.json"), new_agent_executions=0)
    write_json(attempt / "experiment-result.json", result)
    receipt.update(status="completed" if result.get("status") == "completed" else "unknown",
        result_path="experiment-result.json", result_sha256=_sha(attempt / "experiment-result.json"))
    receipt["result_evidence"] = [{"path": name, "sha256": _sha(attempt / name)}
        for name in ("runtime-result.json", "raw-score.json", "judge-api.jsonl", "model-responses.json")
        if (attempt / name).exists()]
    write_json(attempt / "grade-recovery.json", receipt)
    verify_recovery(attempt, require_result=receipt["status"] == "completed")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--attempt", required=True, type=Path)
    parser.add_argument("--overrides", required=True, type=Path)
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args()
    prepared = prepare_recovery(args.source, args.attempt, _read(args.overrides))
    result = prepared if args.prepare_only else run_recovery(args.attempt)
    print(json.dumps({key: result.get(key) for key in ("status", "task_id", "score", "new_agent_executions")}))


if __name__ == "__main__":
    main()
