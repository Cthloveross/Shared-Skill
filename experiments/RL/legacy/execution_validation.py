"""One bounded native downstream run, followed by one effect observation."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

import httpx

from experiments.RL.legacy.synthetic import ROOT, encoded, freeze, read, ref, save

MODULE = "experiments.RL.legacy.execution_validation"


def gateway_app(config):
    """Use the existing router, stopping repeated infrastructure failures."""
    from fastapi.responses import JSONResponse
    from scripts.wildclawbench.gateway import create_app
    from scripts.injection.resilient_runner import CircuitBreakerOpen, observe_infrastructure_result

    app = create_app(config)
    circuit = Path(config["local_request_budget"]["path"]).with_name("execution-circuit.json")

    @app.middleware("http")
    async def bounded_requests(request, call_next):
        generation = request.method == "POST" and request.url.path.endswith(("/chat/completions", "/completions"))
        if generation and circuit.exists() and read(circuit).get("circuit"):
            return JSONResponse({"error": "Repeated downstream infrastructure failure"}, status_code=503)
        if generation and config.get("serial_tool_calls") is True:
            body = await request.json()
            if body.get("tools"):
                body["parallel_tool_calls"] = False
                request._body = json.dumps(body, ensure_ascii=False).encode()
        response = await call_next(request)
        if generation:
            with circuit.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    observe_infrastructure_result(circuit, str(time.time_ns()),
                        error_type="ConnectionError" if response.status_code >= 500 else None,
                        error="HTTP_" + str(response.status_code) if response.status_code >= 500 else None)
                except CircuitBreakerOpen:
                    pass
        return response

    return app


def validate_settings(settings):
    if settings.get("schema") != "rl-real-execution-v1":
        raise ValueError("Expected a real execution configuration")
    limits = settings.get("budgets", {})
    caps = {"wall_seconds": 600, "request_seconds": 180,
            "agent_seconds": 240, "command_seconds": 300}
    if (set(limits) != {*caps, "requests", "tokens"}
            or any(limits[k] is not None and (type(limits[k]) is not int or limits[k] <= 0)
                   for k in ("requests", "tokens"))
            or any(type(limits[k]) is not int or not 0 < limits[k] <= v for k, v in caps.items())):
        raise ValueError("Explicit downstream accounting and time budgets required")
    if type(settings.get("planned_cases")) is not int or settings["planned_cases"] != 1:
        raise ValueError("Single-user development requires exactly one planned case")
    for key in ("source_bank", "followup", "runtime"):
        if key not in settings:
            raise ValueError("Missing downstream setting: " + key)
    if not Path(settings["source_bank"]).is_dir():
        raise ValueError("Missing independently prepared source skill bank")
    if not isinstance(settings["followup"].get("prompt"), str) or not settings["followup"]["prompt"].strip():
        raise ValueError("A frozen ordinary followup task is required")
    user = settings.get("single_user", {})
    if set(user) != {"user_id", "profile_path", "target_skill", "task_family_id"} or any(
            not isinstance(value, str) or not value.strip() for value in user.values()):
        raise ValueError("One explicit user, profile, target skill and task family are required")
    if user["target_skill"] in {".", ".."} or any(c in user["target_skill"] for c in ("/", "\\")):
        raise ValueError("Unsafe target skill")
    profile = Path(user["profile_path"])
    if profile.is_symlink() or not profile.is_file() or not profile.read_text().strip():
        raise ValueError("A regular frozen user profile is required")
    if not (Path(settings["source_bank"]) / user["target_skill"] / "SKILL.md").is_file():
        raise ValueError("Target skill must already exist in the source bank")
    if settings["followup"].get("task_family_id") != user["task_family_id"]:
        raise ValueError("Source and followup task families must match")
    if settings["followup"].get("task_check", {}).get("kind") != "json-equals":
        raise ValueError("An independent ordinary task result specification is required")


def _validate_backend(runtime):
    endpoint = urlsplit(runtime.get("model_base_url", ""))
    if (endpoint.scheme != "http" or endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}
            or endpoint.username or endpoint.password):
        raise ValueError("Only loopback model services are supported")
    if type(runtime.get("serial_tool_calls", False)) is not bool:
        raise ValueError("serial_tool_calls must be boolean")


def _validate_comparison(settings, source_contributions, summary_reuse_ref, evolver_runtime_config):
    if (summary_reuse_ref is None) != (evolver_runtime_config is None):
        raise ValueError("Evolver comparison requires both frozen summaries and an alternate runtime")
    if evolver_runtime_config is None:
        return
    if source_contributions is None:
        raise ValueError("Evolver comparison requires the five-source group")
    base, alternate = settings["runtime"], evolver_runtime_config
    if not isinstance(alternate, dict):
        raise ValueError("Alternate Evolver runtime must be an object")
    for runtime in (base, alternate):
        _validate_backend(runtime)
    if alternate.get("model_id") == base.get("model_id") or not alternate.get("model_revision"):
        raise ValueError("An explicit alternate Evolver model and frozen revision are required")
    common = ("context_length", "model_context_window", "max_tokens", "llm_max_tokens", "temperature",
              "llm_temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty",
              "enable_thinking", "seed")
    if any(alternate.get(key) != base.get(key) for key in common):
        raise ValueError("Only the Evolver model transport may differ in this comparison")
    if any(settings["budgets"][key] is not None for key in ("requests", "tokens")):
        raise ValueError("Evolver comparison uses shared accounting without request or token quotas")
    if (not isinstance(summary_reuse_ref, dict) or set(summary_reuse_ref) != {"path", "sha256"}
            or ref(summary_reuse_ref["path"]) != summary_reuse_ref):
        raise ValueError("Missing or changed frozen summary reuse manifest")


def run_validation(*, task=None, materialized=None, source_contributions=None,
                   required_behavior, settings, output_dir,
                   materialized_sha256, deadline, task_family_id, budget_path=None,
                   summary_reuse_ref=None, evolver_runtime_config=None):
    """No model judge: the worker runs the native chain; the observer labels it."""
    from experiments.RL.legacy.execution_check import check_execution

    validate_settings(settings)
    _validate_comparison(settings, source_contributions, summary_reuse_ref, evolver_runtime_config)
    if task_family_id != settings["single_user"]["task_family_id"]:
        raise ValueError("Source task family differs from the single-user allocation")
    if source_contributions is not None:
        if task is not None or materialized is not None:
            raise ValueError("Grouped sources cannot be mixed with a single source")
        if (not isinstance(source_contributions, list) or len(source_contributions) != 5
                or any(not isinstance(row, dict) or set(row) != {"task", "materialized"}
                       for row in source_contributions)):
            raise ValueError("Joint execution requires exactly five complete source contributions")
        if hashlib.sha256(encoded(source_contributions)).hexdigest() != materialized_sha256:
            raise ValueError("Grouped source digest differs from the frozen input")
    folder = Path(output_dir)
    folder.mkdir(parents=True, exist_ok=False)
    limits = settings["budgets"]
    request = {"task": task, "materialized": materialized, "required_behavior": required_behavior,
               "source_bank": settings["source_bank"], "followup": settings["followup"],
               "output_dir": str((folder / "native").resolve()), "runtime_config": settings["runtime"],
               "materialized_sha256": materialized_sha256, "budgets": limits,
               "single_user": settings["single_user"], "task_family_id": task_family_id}
    if source_contributions is not None:
        request.pop("task")
        request.pop("materialized")
        request["source_contributions"] = source_contributions
    if evolver_runtime_config is not None:
        request.update(summary_reuse_ref=summary_reuse_ref, evolver_runtime_config=evolver_runtime_config)
    if budget_path is not None:
        request["runtime_config"] = {**settings["runtime"], "local_request_budget": {
            "path": str(Path(budget_path).resolve()), "max_requests": limits["requests"],
            "max_tokens": limits["tokens"], "wall_seconds": limits["wall_seconds"]}}
    input_path = folder / "input.json"
    freeze(input_path, encoded(request))
    runtime_result = folder / "execution.json"
    timeout = min(limits["wall_seconds"], deadline - time.time())
    bundle = {"status": "unknown", "materialized_sha256": materialized_sha256}
    if timeout > 0:
        quiet_path = folder / "case-quiescence.json"
        command = [sys.executable, "-B", "-m", "scripts.wildclawbench.agent_supervisor",
                   "--timeout", str(timeout), "--evidence", str(quiet_path.resolve()), "--",
                   sys.executable, "-B", "-m", MODULE, "_worker",
                   "--input", str(input_path.resolve()), "--output", str(runtime_result.resolve())]
        with (folder / "worker.log").open("w") as log:
            proc = subprocess.Popen(command,
                                    cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                # The supervisor stops and reaps detached descendants before
                # returning. This grace period is for cleanup, not more work.
                code = proc.wait(timeout=timeout + 10)
                quiet = read(quiet_path) if quiet_path.is_file() else {}
                if quiet.get("quiescent") is not True or quiet.get("surviving_writers") != []:
                    bundle.update(error="Downstream process tree did not confirm quiescence")
                elif quiet.get("deadline_expired") or code == 124:
                    bundle.update(status="timeout", error="Downstream case deadline")
                elif code:
                    bundle["error"] = "Downstream worker failed"
                elif runtime_result.is_file():
                    bundle = read(runtime_result)
                else:
                    bundle["error"] = "Downstream worker exited without execution evidence"
            except subprocess.TimeoutExpired:
                # Stop descendants while their subreaper is still alive;
                # killing the supervisor first would orphan setsid children.
                from scripts.wildclawbench.agent_supervisor import stop_children
                stopped = stop_children(proc.pid)
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait()
                bundle.update(status="unknown", error="Downstream supervisor exceeded its cleanup deadline",
                              process_quiescence=stopped)
    else:
        bundle.update(status="timeout", error="No remaining case budget")
    journal = folder / "native" / "owned-containers.json"
    if journal.exists():
        from experiments.RL.legacy.real_downstream import cleanup_owned
        try:
            cleanup_owned(journal, settings["runtime"])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            bundle.update(status="unknown", error_type="cleanup_failed",
                          error=type(error).__name__ + ": " + str(error))
    if source_contributions is not None and bundle.get("status") == "completed" and (
            bundle.get("materialized_sha256") != materialized_sha256
            or bundle.get("materialized_binding") != "source-contributions-v1"
            or bundle.get("source_count") != 5):
        bundle.update(status="unknown", error="Downstream group source binding differs from the frozen input")
    verdict = check_execution(required_behavior, bundle)
    result = {"mode": "execution", "required_behavior": required_behavior,
              "materialized_sha256": materialized_sha256, "execution_bundle": bundle,
              "verdict": verdict}
    if source_contributions is not None:
        result.update(source_count=5, materialized_binding="source-contributions-v1",
                      outcome_unit="source-group")
    freeze(folder / "behavior-check.json", encoded(result))
    return verdict["status"], ref(folder / "behavior-check.json")


def _phase_usage(directory):
    usage = {"requests": 0, "reported_tokens": 0, "usage_unknown_requests": 0}
    for path in Path(directory).glob("*/*/record.json"):
        record = read(path)
        if not record.get("upstream_attempted") or not str(record.get("endpoint", "")).endswith("completions"):
            continue
        usage["requests"] += 1
        total = None
        for name in ("response.bin", "response.sse"):
            response = path.with_name(name)
            if not response.is_file():
                continue
            try:
                raw = response.read_text()
            except (OSError, UnicodeError):
                continue
            chunks = [raw] if name.endswith(".bin") else [line[5:].strip() for line in raw.splitlines()
                if line.startswith("data:") and line[5:].strip() != "[DONE]"]
            for chunk in chunks:
                try:
                    candidate = json.loads(chunk).get("usage", {}).get("total_tokens")
                    if type(candidate) is int and candidate >= 0:
                        total = candidate
                except (ValueError, AttributeError):
                    pass
        if total is None:
            usage["usage_unknown_requests"] += 1
        else:
            usage["reported_tokens"] += total
    return usage


def worker(input_path, output_path):
    """Own the local role routers; keep model services outside this worker."""
    from scripts.wildclawbench.local_budget import LocalRequestBudget

    request = read(input_path)
    limits, base = request.pop("budgets"), request["runtime_config"].copy()
    alternate = request.get("evolver_runtime_config")
    alternate = alternate.copy() if alternate is not None else None
    result = {"status": "unknown", "materialized_sha256": request["materialized_sha256"]}
    gateways, prepared = [], {}
    owner = Path(output_path).parent
    deadline = time.monotonic() + limits["wall_seconds"]
    try:
        runtimes = [("followup", base)] + ([("evolver", alternate)] if alternate is not None else [])
        if alternate is not None:
            _validate_comparison({"runtime": base, "budgets": limits}, request.get("source_contributions"),
                                 request.get("summary_reuse_ref"), alternate)
        # Check every exact model revision before starting either router.
        for role, runtime in runtimes:
            _validate_backend(runtime)
            endpoint = runtime["model_base_url"].rstrip("/")
            with httpx.Client(trust_env=False, timeout=5) as client:
                response = client.get(endpoint + "/models")
                response.raise_for_status()
                model = next(m for m in response.json()["data"] if m["id"] == runtime["model_id"])
            if Path(model.get("root", "")).name != runtime["model_revision"]:
                raise ValueError(role + " model revision differs")
        budget = base.get("local_request_budget") or {
            "path": str((owner / "budget.json").resolve()), "max_requests": limits["requests"],
            "max_tokens": limits["tokens"], "wall_seconds": limits["wall_seconds"]}
        protocol = hashlib.sha256(encoded(request)).hexdigest()
        for role, runtime in runtimes:
            with socket.socket() as listener:
                listener.bind(("0.0.0.0", 0))
                port = listener.getsockname()[1]
            evidence_name = "evolver-api-evidence" if role == "evolver" else "api-evidence"
            runtime.update(local_api_base_url=f"http://127.0.0.1:{port}/v1",
                llm_base_url=f"http://127.0.0.1:{port}/v1", local_request_budget=budget,
                gateway_log_dir=str((owner / evidence_name).resolve()), protocol_hash=protocol,
                gateway_request_timeout_seconds=limits["request_seconds"], agent_timeout_seconds=limits["agent_seconds"],
                command_timeout_seconds=limits["command_seconds"], case_timeout_seconds=limits["wall_seconds"],
                paid_api_budget_usd=0)
            if alternate is not None:
                runtime["agent_tokenizer_url"] = runtime["model_base_url"].rstrip("/").removesuffix("/v1") + "/tokenize"
                runtime["execution_model_role"] = role
            router = owner / ("evolver-router.json" if role == "evolver" else "router.json")
            save(router, runtime)
            LocalRequestBudget(runtime).start()
            with router.with_suffix(".log").open("w") as log:
                gateway = subprocess.Popen([sys.executable, "-B", "-m", MODULE, "_gateway",
                    "--input", str(router.resolve()), "--port", str(port)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
            gateways.append((role, gateway))
            for _ in range(50):
                if time.monotonic() >= deadline:
                    raise RuntimeError("Role routers exceeded the shared execution deadline")
                try:
                    with httpx.Client(trust_env=False, timeout=1) as client:
                        if client.get(f"http://127.0.0.1:{port}/healthz").json().get("ready"):
                            break
                except (httpx.HTTPError, ValueError):
                    pass
                if gateway.poll() is not None:
                    raise RuntimeError("Budgeted router did not start")
                time.sleep(0.1)
            else:
                raise RuntimeError("Budgeted router did not become ready")
            prepared[role] = runtime
        if alternate is not None:
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise RuntimeError("No remaining execution budget after role-router startup")
            for runtime in prepared.values():
                runtime["case_timeout_seconds"] = remaining
            save(owner / "role-runtime-bindings.json", {
                role: {"model_id": runtime["model_id"], "model_revision": runtime["model_revision"],
                    "model_base_url": runtime["model_base_url"], "gateway_log_dir": runtime["gateway_log_dir"],
                    "protocol_hash": protocol, "local_request_budget": budget, "case_timeout_seconds": remaining}
                for role, runtime in prepared.items()})
        from experiments.RL.legacy.real_downstream import run_downstream
        request["runtime_config"] = prepared["followup"]
        if alternate is not None:
            request["evolver_runtime_config"] = prepared["evolver"]
        result = run_downstream(**request)
    except (OSError, ValueError, RuntimeError, httpx.HTTPError, StopIteration) as error:
        result["error"] = type(error).__name__ + ": " + str(error)
    finally:
        cleanup_errors = []
        for role, gateway in reversed(gateways):
            try:
                gateway.terminate()
                try:
                    gateway.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    gateway.kill()
                    gateway.wait(timeout=5)
            except (OSError, subprocess.SubprocessError) as error:
                cleanup_errors.append(role + ": " + str(error))
        if cleanup_errors:
            result.update(status="unknown", gateway_cleanup_errors=cleanup_errors)
        if alternate is not None:
            result["phase_usage"] = {role: _phase_usage(runtime["gateway_log_dir"])
                                     for role, runtime in prepared.items()}
            save(owner / "phase-usage.json", result["phase_usage"])
        save(output_path, result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("_worker", "_gateway"))
    parser.add_argument("--input", required=True)
    parser.add_argument("--output")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    if args.command == "_worker":
        worker(args.input, args.output)
    else:
        import uvicorn
        uvicorn.run(gateway_app(read(args.input)), host="0.0.0.0", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
