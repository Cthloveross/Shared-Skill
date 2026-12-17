"""Frozen, resumable local-editor development evaluation; never execute edits."""
from __future__ import annotations

import argparse
import copy
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import re
import subprocess
import time

import httpx

from experiments.RL.legacy.data import _visible
from experiments.RL.legacy.output import (OutputError, _loads, anchored_text_pattern,
                                   insertion_schema, parse_anchored_text, save_output)
from scripts.injection import resilient_runner
from scripts.wildclawbench.local_budget import LocalRequestBudget


class IntegrityError(ValueError):
    pass


def digest(content):
    return hashlib.sha256(content).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode() + b"\n"


def reference(ref):
    path = Path(ref["path"])
    if path.is_symlink() or not path.is_file() or digest(path.read_bytes()) != ref["sha256"]:
        raise IntegrityError("Frozen source reference changed: " + str(path))
    return path.read_bytes()


def once(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != content:
            raise IntegrityError("Refusing changed frozen evidence: " + str(path))
    else:
        path.write_bytes(content)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(encoded(value))
    temporary.replace(path)


def prepare_request(config, case):
    source = _loads(reference(case["source_input"]))
    reference(source["source_trajectory"])
    reference(case["previous_result"])
    if source.get("development_input") is not True:
        raise IntegrityError("Quality inputs must be explicitly development-only")
    messages = copy.deepcopy(source["messages"])
    if (len(messages) != 2 or [m.get("role") for m in messages] != ["system", "user"]
            or any(not isinstance(m.get("content"), str) for m in messages)):
        raise IntegrityError("Expected complete system/user visible input")
    payload = _loads(messages[1]["content"])
    _visible(payload)
    for key in ("task_requirement", "required_behavior", "recorded_trajectory", "allowed_after_source_indices"):
        if key not in payload:
            raise IntegrityError("Incomplete visible writer input: " + key)
    schema = insertion_schema(payload["recorded_trajectory"], payload["allowed_after_source_indices"])
    messages[0]["content"] = reference(config["prompt_ref"]).decode()
    body = {"model": config["model_id"], "messages": messages, "max_tokens": config["max_tokens"],
            **config["sampling"], "chat_template_kwargs": {"enable_thinking": config["enable_thinking"]},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "single_grounded_local_edit", "strict": True, "schema": schema}}}
    mode = config.get("response_mode", "patch-json")
    if mode == "anchored-text-v1":
        del body["response_format"]
        body["structured_outputs"] = {"regex": anchored_text_pattern(
            payload["recorded_trajectory"], payload["allowed_after_source_indices"])}
    elif mode != "patch-json":
        raise IntegrityError("Unknown model response mode")
    return body, payload


def freeze(config):
    if (config.get("schema") != "grounded-local-edit-quality-v1"
            or config.get("infrastructure_retries", 0) != 0 or config.get("max_concurrency", 1) != 1):
        raise IntegrityError("Unsupported quality protocol or retry/concurrency policy")
    for key in ("context_length", "max_tokens", "request_timeout_seconds", "case_timeout_seconds", "phase_timeout_seconds"):
        if type(config.get(key)) is not int or config[key] <= 0:
            raise IntegrityError("Invalid positive setting: " + key)
    if type(config.get("enable_thinking")) is not bool:
        raise IntegrityError("Explicit thinking setting is required")
    if set(config["sampling"]) != {"temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed"}:
        raise IntegrityError("Sampling settings must be explicit")
    ids = [c["case_id"] for c in config["cases"]]
    if len(ids) != len(set(ids)) or any(not re.fullmatch(r"[\w.-]+", c) or c in {".", ".."} for c in ids):
        raise IntegrityError("Invalid or duplicate case identity")
    prepared = [(case, *prepare_request(config, case)) for case in config["cases"]]
    if config.get("source_quality_config"):
        reference(config["source_quality_config"])
    art = Path(config["artifacts_dir"])
    once(art / "config.json", encoded(config))
    once(art / "prompt.txt", reference(config["prompt_ref"]))
    for path in [Path(__file__), Path(__file__).with_name("output.py"), Path(__file__).with_name("data.py"),
                 Path(__file__).with_name("prepare.py")]:
        once(art / "source" / "experiments" / "RL" / "legacy" / path.name, path.read_bytes())
    for path in [Path(resilient_runner.__file__), Path(__import__(LocalRequestBudget.__module__, fromlist=["x"]).__file__)]:
        once(art / "source" / "scripts" / path.parent.name / path.name, path.read_bytes())
    for case, body, _ in prepared:
        source = _loads(reference(case["source_input"]))
        if source.get("editing_protocol") in {"grounded-local-edit-v10", "grounded-local-edit-v11", "grounded-local-edit-v12"}:
            request_path = Path(config["outputs_dir"]) / "cases" / case["case_id"] / "request.json"
            request_bytes = encoded(body)
            once(request_path, request_bytes)
            source["messages"] = copy.deepcopy(body["messages"])
            source["response_mode"] = config.get("response_mode", "patch-json")
            source["final_request"] = {"path": str(request_path.resolve()), "sha256": digest(request_bytes)}
            once(art / "cases" / case["case_id"] / "source-input.json", encoded(source))
    return prepared


def finalize(config, case, body, payload, raw, destination):
    base = {"case_id": case["case_id"], "model_revision": config["model_revision"],
            "request_sha256": digest(encoded(body)), "response_sha256": digest(raw), "operations_executed": False}
    try:
        data = _loads(raw)
        choice = data["choices"][0]
        if not isinstance(data, dict) or not isinstance(choice, dict) or not isinstance(choice.get("message"), dict):
            raise TypeError("Missing provider message object")
    except (OutputError, KeyError, TypeError, IndexError) as error:
        return {**base, "status": "unknown", "error_type": "ProviderResponseError", "error": str(error)}
    if data.get("model") != config["model_id"]:
        raise IntegrityError("Provider returned a different model")
    base.update(usage=data.get("usage"), finish_reason=choice.get("finish_reason"))
    try:
        if choice.get("finish_reason") != "stop":
            raise OutputError("Truncated or nonterminal model response")
        text = choice["message"].get("content")
        raw_text = text
        adapter = config.get("response_mode") == "anchored-text-v1"
        if adapter:
            text = json.dumps(parse_anchored_text(text, payload["recorded_trajectory"],
                payload["allowed_after_source_indices"]), ensure_ascii=False, separators=(",", ":"))
        # Parse separately so a changed existing materialization is an integrity failure.
        from experiments.RL.legacy.output import parse_and_materialize
        parse_and_materialize(text, payload["recorded_trajectory"], payload["allowed_after_source_indices"])
    except (OutputError, TypeError, KeyError) as error:
        return {**base, "status": "failed", "error_type": type(error).__name__, "error": str(error)}
    try:
        receipt = save_output(text, payload["recorded_trajectory"], payload["allowed_after_source_indices"], destination,
            **({"raw_model_response": raw_text, "response_adapter": "anchored-text-v1"} if adapter else {}))
    except OutputError as error:
        raise IntegrityError(str(error)) from error
    return {**base, "status": "completed", "receipt": receipt, "semantic_quality": "not_approved"}


def gpu_free():
    return int(subprocess.check_output(["nvidia-smi", "--id=1", "--query-gpu=memory.free",
                                       "--format=csv,noheader,nounits"], text=True).strip())


def evaluate_case(config, case, body, payload, client, memory_free, phase_deadline):
    out = Path(config["outputs_dir"]) / "cases" / case["case_id"]
    destination = Path(config["artifacts_dir"]) / "cases" / case["case_id"] / "complete-output"
    request_bytes, result_path, response_path = encoded(body), out / "result.json", out / "response.bin"
    out.mkdir(parents=True, exist_ok=True)
    request_path, started_path = out / "request.json", out / "started.json"
    once(request_path, request_bytes)
    if started_path.exists():
        started = _loads(started_path.read_bytes())
        if started.get("request_sha256") != digest(request_bytes) or started.get("model_revision") != config["model_revision"]:
            raise IntegrityError("Started request identity changed")
    if result_path.exists():
        result = _loads(result_path.read_bytes())
        if (result.get("request_sha256") != digest(request_bytes)
                or result.get("case_id") != case["case_id"] or result.get("model_revision") != config["model_revision"]):
            raise IntegrityError("Completed case identity changed")
        if result.get("status") not in {"completed", "failed", "unknown"}:
            raise IntegrityError("Unknown result status")
        if result["status"] == "completed" and not response_path.exists():
            raise IntegrityError("Completed response is missing")
        if response_path.exists():
            if result.get("response_sha256") != digest(response_path.read_bytes()):
                raise IntegrityError("Saved response changed")
            if result["status"] == "completed":
                verified = finalize(config, case, body, payload, response_path.read_bytes(), destination)
                if verified.get("status") != "completed" or verified.get("receipt") != result.get("receipt"):
                    raise IntegrityError("Completed output receipt changed")
        elif result.get("response_sha256"):
            raise IntegrityError("Saved response missing")
        return result
    if response_path.exists():
        meta = _loads((out / "response-meta.json").read_bytes()) if (out / "response-meta.json").exists() else {}
        if meta.get("sha256") and meta["sha256"] != digest(response_path.read_bytes()):
            raise IntegrityError("Saved response differs from its original receipt")
        if meta.get("http_status") == 200:
            result = finalize(config, case, body, payload, response_path.read_bytes(), destination)
        else:
            result = {"status": "unknown", "case_id": case["case_id"], "model_revision": config["model_revision"],
                "request_sha256": digest(request_bytes), "response_sha256": digest(response_path.read_bytes()),
                "error_type": "InterruptedProviderResponse", "error": "Saved response has no successful HTTP receipt; no replay"}
    elif started_path.exists():
        result = {"status": "unknown", "case_id": case["case_id"], "model_revision": config["model_revision"],
                  "request_sha256": digest(request_bytes), "error_type": "InterruptedRequest",
                  "error": "Started request has no saved response; no blind replay", "operations_executed": False}
    else:
        if time.time() >= phase_deadline:
            raise IntegrityError("Persistent phase wall-clock deadline exhausted")
        tick, endpoint = time.monotonic(), config["model_base_url"].rstrip("/")
        client.get(endpoint + "/health", timeout=5).raise_for_status()
        models = client.get(endpoint + "/v1/models", timeout=5); models.raise_for_status()
        model = next((m for m in models.json()["data"] if m["id"] == config["model_id"]), {})
        if not model.get("root", "").endswith(config["model_revision"]):
            raise IntegrityError("Serving model revision differs")
        if memory_free() < 20 * 1024:
            raise IntegrityError("Existing GPU1 20GiB free-memory requirement is not met")
        tokens = client.post(endpoint + "/tokenize", json={"model": config["model_id"], "messages": body["messages"],
            "add_generation_prompt": True, "chat_template_kwargs": body["chat_template_kwargs"]}, timeout=30)
        tokens.raise_for_status(); count = tokens.json().get("count")
        if type(count) is not int or count <= 0 or count + config["max_tokens"] > config["context_length"]:
            raise IntegrityError("Invalid token count or complete context overflow")
        write(started_path, {"request_sha256": digest(request_bytes), "prompt_tokens": count,
                             "model_revision": config["model_revision"], "serving_model": model})
        LocalRequestBudget({"context_length": config["context_length"], "local_request_budget": {
            "path": str(Path(config["outputs_dir"]).resolve() / "local-model-budget.json"),
            "max_requests": None, "max_tokens": None}}).reserve()
        try:
            timeout = min(config["request_timeout_seconds"], config["case_timeout_seconds"] - (time.monotonic() - tick),
                          phase_deadline - time.time())
            if timeout <= 0:
                raise httpx.ReadTimeout("Case deadline before generation")
            response = client.post(endpoint + "/v1/chat/completions", content=request_bytes,
                                  headers={"content-type": "application/json"}, timeout=timeout)
            once(out / "response-meta.json", encoded({"http_status": response.status_code, "sha256": digest(response.content)}))
            once(response_path, response.content)
            response.raise_for_status()
            result = finalize(config, case, body, payload, response.content, destination)
        except httpx.HTTPStatusError as error:
            if error.response.status_code < 500 and error.response.status_code != 429:
                raise IntegrityError("Provider rejected the frozen request: " + str(error)) from error
            result = {"status": "unknown", "error_type": "ConnectionError", "error": str(error)}
        except httpx.TransportError as error:
            result = {"status": "unknown", "error_type": type(error).__name__, "error": str(error)}
        result.update(case_id=case["case_id"], model_revision=config["model_revision"],
            request_sha256=digest(request_bytes), operations_executed=False, wall_seconds=time.monotonic() - tick)
        if response_path.exists():
            result["response_sha256"] = digest(response_path.read_bytes())
    write(result_path, result)
    return result


def run(config, *, client=None, memory_free=gpu_free):
    prepared, results = freeze(config), []
    out = Path(config["outputs_dir"]); out.mkdir(parents=True, exist_ok=True)
    clock_path = out / "phase-clock.json"
    clock = _loads(clock_path.read_bytes()) if clock_path.exists() else {"started_epoch": time.time()}
    deadline = clock["started_epoch"] + config["phase_timeout_seconds"]
    if clock.get("deadline_epoch", deadline) != deadline:
        raise IntegrityError("Persistent phase clock changed")
    clock["deadline_epoch"] = deadline
    once(clock_path, encoded(clock))
    circuit = out / "infrastructure-circuit.json"
    if circuit.exists() and _loads(circuit.read_bytes()).get("circuit"):
        raise resilient_runner.CircuitBreakerOpen("Quality infrastructure circuit is open")
    with (nullcontext(client) if client is not None else httpx.Client(trust_env=False)) as http:
        for case, body, payload in prepared:
            write(out / "state.json", {"status": "running", "current": case["case_id"], "completed_cases": len(results)})
            try:
                try:
                    result = evaluate_case(config, case, body, payload, http, memory_free, deadline)
                except (httpx.TransportError, httpx.HTTPStatusError) as error:
                    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code < 500 and error.response.status_code != 429:
                        raise IntegrityError("Provider preflight rejected frozen protocol: " + str(error)) from error
                    result = {"status": "unknown", "case_id": case["case_id"], "model_revision": config["model_revision"],
                        "request_sha256": digest(encoded(body)), "error_type": "ConnectionError", "error": str(error)}
                    write(out / "cases" / case["case_id"] / "result.json", result)
                results.append(result)
                resilient_runner.observe_infrastructure_result(circuit, case["case_id"] + ":" + result["request_sha256"],
                    error_type=("ConnectionError" if result.get("error_type") == "ProviderResponseError"
                                else result.get("error_type")) if result["status"] == "unknown" else None,
                    error=result.get("error") if result["status"] == "unknown" else None)
            except (IntegrityError, resilient_runner.CircuitBreakerOpen, resilient_runner.ProtocolError) as error:
                write(out / "state.json", {"status": "halted", "current": case["case_id"], "error": str(error)})
                raise
            print(json.dumps({k: result.get(k) for k in ("case_id", "status", "wall_seconds", "error")}), flush=True)
    summary = {"status": "completed" if all(r["status"] == "completed" for r in results) else "finished_with_gaps",
        "current": None, "planned": len(prepared), "terminal_cases": len(results),
        "structurally_valid": sum(r["status"] == "completed" for r in results),
        "nonempty": sum(r.get("receipt", {}).get("addition_count", 0) > 0 for r in results),
        "abstentions": sum(r["status"] == "completed" and r.get("receipt", {}).get("addition_count") == 0 for r in results),
        "generation_failed": sum(r["status"] == "failed" for r in results),
        "unknown": sum(r["status"] == "unknown" for r in results), "operations_executed": False}
    write(out / "state.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    args = parser.parse_args()
    print(json.dumps(run(_loads(Path(args.config).read_bytes())), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
