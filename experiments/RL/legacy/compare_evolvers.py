"""Test an Evolver on one frozen group, keeping summaries and followup fixed."""
from __future__ import annotations

from scripts.run_storage import evidence_dir

import argparse
from contextlib import contextmanager
import copy
import json
from pathlib import Path
import time

import httpx

from experiments.RL.common import local_backend, summary_reuse
from experiments.RL.legacy import execution_validation, synthetic

BASELINE = "rl-five-contribution-joint-development-20261116-10"
MODEL_SPECS = (
    {"name": "gemma4-31b", "model_id": "Gemma-4-31B-it",
     "revision": "842da3794eaa0b77d5f08bae87a17459d91ff475",
     "model_path": "/home/tc442/.cache/huggingface/hub/models--google--gemma-4-31B-it/snapshots/842da3794eaa0b77d5f08bae87a17459d91ff475",
     "tool_call_parser": "gemma4", "language_model_only": True,
     "kv_cache_memory_bytes": 12884901888, "min_free_gib": 78,
     "gpu_memory_utilization": 0.55, "max_num_batched_tokens": 2048},
)
FOLLOWUP_SPEC = {
    "model_id": "Qwen3.8-27B", "revision": "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0",
    "model_path": "/home/tc442/.cache/huggingface/hub/models--Qwen--Qwen3.8-27B/snapshots/1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0",
    "tool_call_parser": "qwen3_xml", "reasoning_parser": "qwen3", "language_model_only": True,
    "port": 18181, "kv_cache_memory_bytes": 3221225472, "min_free_gib": 60,
    "gpu_memory_utilization": 0.45, "wall_seconds": 2400, "max_num_batched_tokens": 2048,
}


@contextmanager
def followup_backend(runtime, artifacts, outputs):
    """Reuse the matching Qwen, or own its temporary text-only 32K service."""
    if (runtime.get("model_id") != FOLLOWUP_SPEC["model_id"]
            or runtime.get("model_revision") != FOLLOWUP_SPEC["revision"]
            or runtime.get("model_base_url") != "http://127.0.0.1:18181/v1"):
        raise ValueError("Followup must retain the fixed Qwen model and endpoint")
    try:
        with httpx.Client(trust_env=False, timeout=5) as client:
            response = client.get(runtime["model_base_url"] + "/models")
    except httpx.ConnectError:
        with local_backend.running(FOLLOWUP_SPEC, artifacts, outputs) as service:
            yield service
        return
    response.raise_for_status()
    models = response.json().get("data", [])
    if (len(models) != 1 or models[0].get("id") != FOLLOWUP_SPEC["model_id"]
            or models[0].get("root") != FOLLOWUP_SPEC["model_path"]):
        raise ValueError("Existing followup endpoint has a different model or snapshot")
    evidence = {"owned": False, "base_url": runtime["model_base_url"], "models": models}
    synthetic.freeze(artifacts / "reused-service.json", synthetic.encoded(evidence))
    yield evidence


def _request(client, endpoint, body, output, name, deadline, *, stream=False):
    synthetic.freeze(output / f"{name}.request.json", synthetic.encoded(body))
    timeout = min(60, deadline - time.monotonic())
    if timeout <= 0:
        raise RuntimeError("Interface check reached its wall-clock limit")
    if not stream:
        response = client.post(endpoint, json=body, timeout=timeout)
        (output / f"{name}.response.json").write_bytes(response.content)
        response.raise_for_status()
        return response.json()
    parts, usage, content = {}, None, []
    with client.stream("POST", endpoint, json=body, timeout=timeout) as response:
        if response.is_error:
            (output / f"{name}.response.error").write_bytes(response.read())
        response.raise_for_status()
        with (output / f"{name}.response.sse").open("w") as evidence:
            for line in response.iter_lines():
                evidence.write(line + "\n")
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                event = json.loads(data)
                if event.get("usage") is not None:
                    usage = event["usage"]
                for choice in event.get("choices", []):
                    delta = choice.get("delta", {})
                    if delta.get("content"):
                        content.append(delta["content"])
                    for block in delta.get("tool_calls", []):
                        item = parts.setdefault(block.get("index", 0), {"id": "", "type": "function",
                            "function": {"name": "", "arguments": ""}})
                        if block.get("id"):
                            item["id"] = block["id"]
                        for key in ("name", "arguments"):
                            item["function"][key] += block.get("function", {}).get(key) or ""
    return {"choices": [{"message": {"role": "assistant", "content": "".join(content) or None,
            "tool_calls": [parts[index] for index in sorted(parts)]}}], "usage": usage}


def probe_backend(runtime, output):
    """Three real protocol calls, including streamed native tool calls and a result."""
    output.mkdir(parents=True, exist_ok=False)
    started, deadline = time.monotonic(), time.monotonic() + 180
    common = {"model": runtime["model_id"], "max_tokens": 256, "temperature": 0,
              "chat_template_kwargs": {"enable_thinking": False}}
    tools = [{"type": "function", "function": {"name": "local_probe", "description": "Return the supplied text.",
        "parameters": {"type": "object", "properties": {"text": {"type": "string"}},
                       "required": ["text"], "additionalProperties": False}}}]
    result, replies = {"passed": False, "requests": 0}, []
    try:
        with httpx.Client(trust_env=False) as client:
            endpoint = runtime["model_base_url"].rstrip("/") + "/chat/completions"
            text = _request(client, endpoint, {**common, "messages": [
                {"role": "user", "content": "Reply with exactly LOCAL_READY."}]}, output, "text", deadline)
            replies.append(text)
            if not text["choices"][0]["message"].get("content", "").strip():
                raise RuntimeError("Text interface returned no assistant text")
            tool_body = {**common, "messages": [{"role": "user", "content": "Call local_probe with text LOCAL_READY."}],
                         "tools": tools, "tool_choice": "auto", "stream": True,
                         "stream_options": {"include_usage": True}}
            if runtime.get("serial_tool_calls"):
                tool_body["parallel_tool_calls"] = False
            tool = _request(client, endpoint, tool_body, output, "tools", deadline, stream=True)
            replies.append(tool)
            message = tool["choices"][0]["message"]
            calls = message.get("tool_calls", [])
            if (len(calls) != 1 or not calls[0]["id"] or calls[0]["function"]["name"] != "local_probe"
                    or json.loads(calls[0]["function"]["arguments"]) != {"text": "LOCAL_READY"}):
                raise RuntimeError("Native streamed tool-call interface is incompatible")
            roundtrip = {**common, "messages": [{"role": "user", "content":
                "Call local_probe with text LOCAL_READY; after its result reply exactly TOOL_ROUNDTRIP_OK."},
                message, {"role": "tool", "tool_call_id": calls[0]["id"], "content": "TOOL_ROUNDTRIP_OK"}],
                "tools": tools}
            if runtime.get("serial_tool_calls"):
                roundtrip["parallel_tool_calls"] = False
            reply = _request(client, endpoint, roundtrip, output, "roundtrip", deadline)
            replies.append(reply)
            if not reply["choices"][0]["message"].get("content", "").strip():
                raise RuntimeError("Tool-result roundtrip returned no assistant text")
        result["passed"] = True
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, httpx.HTTPError) as error:
        result["error"] = type(error).__name__ + ": " + str(error)
    counts = [(reply.get("usage") or {}).get("total_tokens") for reply in replies]
    requests = len(list(output.glob("*.request.json")))
    result.update(requests=requests,
                  reported_tokens=sum(value for value in counts if type(value) is int),
                  usage_unknown_requests=requests - sum(type(value) is int for value in counts),
                  seconds=time.monotonic() - started)
    synthetic.save(output / "verification.json", result)
    return result


def prepare(baseline, art):
    source = synthetic.read(baseline / "execution/input.json")
    packet = (baseline / "source-contributions.json").read_bytes()
    contributions = synthetic._loads(packet)
    if len(contributions) != 5 or source["source_contributions"] != contributions:
        raise ValueError("Baseline must bind exactly five unchanged contributions")
    packet_ref = synthetic.freeze(art / "source-contributions.json", packet)
    native = baseline / "execution/native"
    context = art / "common"
    synthetic.freeze_directory(native / "source-bank", context / "source-bank")
    synthetic.freeze_directory(source["followup"]["input_dir"], context / "followup-input")
    profile = synthetic.freeze(context / "USER.md", (native / "user-profile.md").read_bytes())
    runtime = copy.deepcopy(source["runtime_config"])
    runtime.pop("local_request_budget", None)
    for role, reference in runtime["rl_prompt_refs"].items():
        if synthetic.ref(reference["path"]) != reference:
            raise ValueError("Baseline prompt changed")
        runtime["rl_prompt_refs"][role] = synthetic.freeze(art / "prompts" / Path(reference["path"]).name,
                                                         Path(reference["path"]).read_bytes())
    scope = baseline / "prompts/evolution-target-edit-scope-v1.txt"
    synthetic.freeze(art / "prompts" / scope.name, scope.read_bytes())
    live_scope = Path(synthetic.__file__).resolve().parents[2] / "ourmethod/prompts" / scope.name
    if live_scope.read_bytes() != scope.read_bytes():
        raise ValueError("Shared edit scope differs from the frozen baseline")
    settings = {"schema": "rl-real-execution-v1", "planned_cases": 1, "budgets": source["budgets"],
                "single_user": {**source["single_user"], "profile_path": profile["path"]},
                "source_bank": str((context / "source-bank").resolve()),
                "followup": {**source["followup"], "input_dir": str((context / "followup-input").resolve())},
                "runtime": runtime}
    if settings["budgets"]["requests"] is not None or settings["budgets"]["tokens"] is not None:
        raise ValueError("This comparison retains unrestricted downstream accounting")
    reuse_ref = summary_reuse.freeze_reuse(baseline, art / "summary-reuse.json")
    synthetic.freeze(art / "settings.json", synthetic.encoded(settings))
    for folder in ("legacy", "common"):
        for path in (Path(synthetic.__file__).parents[1] / folder).glob("*.py"):
            synthetic.freeze(art / "source/experiments/RL" / folder / path.name, path.read_bytes())
    storage = Path(synthetic.__file__).resolve().parents[3] / "scripts/run_storage.py"
    synthetic.freeze(art / "source/scripts/run_storage.py", storage.read_bytes())
    return contributions, packet_ref, settings, source["required_behavior"], reuse_ref


def compare(run_id, baseline_id=BASELINE, *, models=None, backend=None, validator=None, probe=None, followup=None):
    if any(not value or any(part in value for part in ("/", "\\", ".."))
           for value in (run_id, baseline_id)):
        raise ValueError("A safe fresh comparison ID is required")
    names = [spec["name"] for spec in MODEL_SPECS] if models is None else list(models)
    if not names or len(names) != len(set(names)) or set(names) - {spec["name"] for spec in MODEL_SPECS}:
        raise ValueError("Select each supported Evolver at most once")
    specs = [spec for spec in MODEL_SPECS if spec["name"] in names]
    art = evidence_dir(synthetic.ROOT, run_id, "RL")
    out = art / "logs"
    if art.exists() or (synthetic.ROOT / "artifacts/RL" / run_id).exists():
        raise ValueError("Completed or attempted comparisons are never replayed")
    art.mkdir(parents=True)
    out.mkdir(parents=True)
    baseline = evidence_dir(synthetic.ROOT, baseline_id, "RL")
    started = time.time()
    synthetic.freeze(art / "config.json", synthetic.encoded({"baseline_id": baseline_id,
        "models": specs, "followup_service": FOLLOWUP_SPEC,
        "source_count": 5, "summary_policy": "reuse-exact-Qwen-baseline",
        "case_wall_seconds": 600, "service_start_seconds": 480, "interface_wall_seconds": 180,
        "comparison_wall_seconds": 2400,
        "requests": None, "tokens": None, "training_exports": 0}))
    contributions, packet_ref, settings, behavior, reuse_ref = prepare(baseline, art)
    results = []
    with (followup or followup_backend)(settings["runtime"], art / "followup-service", out / "followup-service"):
        for spec in specs:
            case_art, case_out = art / "cases" / spec["name"], out / "cases" / spec["name"]
            case_art.mkdir(parents=True)
            case_out.mkdir(parents=True)
            result = {"model": spec["model_id"], "revision": spec["revision"], "status": "unknown",
                      "ordinary_task_result": {"status": "unknown"}, "summary_inputs_available": 5,
                      "summaries_reused": 0, "new_summary_calls": 0}
            try:
                running = backend or local_backend.running
                with running({key: value for key, value in spec.items() if key not in {"name", "serial_tool_calls"}},
                             case_art / "service", case_out / "service") as service:
                    alt = {**copy.deepcopy(settings["runtime"]), "model_id": spec["model_id"],
                           "llm_model": spec["model_id"], "model_revision": spec["revision"],
                           "model_base_url": service["base_url"],
                           "serial_tool_calls": spec.get("serial_tool_calls", False)}
                    synthetic.freeze(case_art / "evolver-runtime.json", synthetic.encoded(alt))
                    interface = (probe or probe_backend)(alt, case_out / "interfaces")
                    result["interface_check"] = interface
                    if not interface["passed"]:
                        raise RuntimeError("Backend interface check failed: " + interface.get("error", "unknown"))
                    status, reference = (validator or execution_validation.run_validation)(
                        source_contributions=contributions, required_behavior=behavior, settings=copy.deepcopy(settings),
                        output_dir=case_art / "execution", materialized_sha256=packet_ref["sha256"],
                        deadline=time.time() + 600, task_family_id=settings["single_user"]["task_family_id"],
                        budget_path=case_out / "execution-budget.json", summary_reuse_ref=reuse_ref,
                        evolver_runtime_config=alt)
                    if synthetic.ref(reference["path"]) != reference:
                        raise RuntimeError("Returned group observation changed")
                    checked = synthetic.read(reference["path"])
                    if (checked.get("materialized_sha256") != packet_ref["sha256"]
                            or checked.get("required_behavior") != behavior
                            or checked.get("verdict", {}).get("status") != status):
                        raise RuntimeError("Returned observation belongs to a different group or operation")
                    bundle = checked.get("execution_bundle", {})
                    result.update(status=status, behavior_check_ref=reference,
                        ordinary_task_result=bundle.get("task_result", {"status": "unknown"}),
                        summaries_reused=bundle.get("summaries_reused", 0),
                        new_summary_calls=bundle.get("new_summary_calls", 0),
                        phase_usage=bundle.get("phase_usage", {}),
                        model_roles=bundle.get("model_roles", {}),
                        candidate_count=bundle.get("candidate_count"),
                        target_skill_exposure=bundle.get("target_skill_exposure"),
                        execution_error=bundle.get("error"))
            except (OSError, ValueError, RuntimeError, httpx.HTTPError) as error:
                result["error"] = type(error).__name__ + ": " + str(error)
            synthetic.save(case_out / "summary.json", result)
            results.append(result)
            print(synthetic.encoded({"model": spec["model_id"], "status": result["status"],
                "task_result": result["ordinary_task_result"]["status"]}).decode().strip(), flush=True)
    summary = {"schema": "fixed-source-evolver-comparison-v1", "baseline_id": baseline_id,
               "cases": results, "planned_model_conditions": len(specs), "source_groups_per_model": 1,
               "source_count": 5, "source_group_ref": packet_ref, "summary_reuse_ref": reuse_ref,
               "wall_seconds": time.time() - started, "training_exports": 0}
    synthetic.save(out / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--baseline", default=BASELINE)
    parser.add_argument("--model", action="append", choices=[spec["name"] for spec in MODEL_SPECS])
    args = parser.parse_args()
    print(synthetic.encoded(compare(args.run_id, args.baseline, models=args.model)).decode())


if __name__ == "__main__":
    main()
