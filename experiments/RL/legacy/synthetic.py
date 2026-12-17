"""Generate synthetic complete trajectories and validate one downstream user session."""
from __future__ import annotations

from scripts.run_storage import evidence_dir, publish_result

import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import threading
import time

import httpx

from experiments.RL.legacy.output import _loads
from experiments.RL.legacy.complete_output import COMPLETE_MODE, complete_response_schema, materialize_complete_response
from experiments.RL.legacy.synthetic_schema import (
    TASK_SCHEMA, TRAJECTORY_SCHEMA, validate_task, validate_trajectory,
)

ROOT = Path(__file__).resolve().parents[3]
ROLES = ("task", "trajectory", "edit")
EXECUTION_MODE = "real-execution-v1"
COMPLETE_PROTOCOL = "synthetic-complete-trajectory-execution-v1"
PLAIN_INPUT_POLICY = "plain-task-context-v1"
# Read the user's current prompt directly; never maintain a second editable copy.
COMPLETE_PROMPT = Path(__file__).resolve().parents[2] / "ourmethod/prompts/trajectory-rewirte-fixed.txt"


def task_seed(config, case):
    return {key: case[key] for key in ("domain", "capabilities", "complexity", "scenario_seed")}


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()


def request_bytes(value):
    # Preserve the frozen request and schema field order on the wire.
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


def read(path):
    return _loads(Path(path).read_bytes())


def save(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(encoded(value))
    temporary.replace(path)
    publish_result(path)
    return ref(path)


def ref(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def freeze(path, content):
    path = Path(path)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != content:
            raise StopRun("Frozen evidence changed: " + str(path))
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    return ref(path)


def freeze_directory(source, destination):
    """Snapshot the small independent skill/input fixtures, including on resume."""
    source, destination = Path(source).absolute(), Path(destination)
    if source.is_symlink() or not source.is_dir():
        raise StopRun("Fixture source must be a regular directory")
    files = set()
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise StopRun("Fixture cannot contain symbolic links")
        if path.is_file():
            relative = path.relative_to(source)
            files.add(relative)
            freeze(destination / relative, path.read_bytes())
    if {p.relative_to(destination) for p in destination.rglob("*") if p.is_file()} != files:
        raise StopRun("Frozen fixture contents changed")


class StopRun(RuntimeError):
    pass


class ModelFailure(RuntimeError):
    def __init__(self, message, *, kind="provider"):
        super().__init__(message)
        self.kind = kind


def completion(response, model_id):
    if not isinstance(response, dict):
        raise ModelFailure("Malformed provider response")
    if response.get("model") != model_id:
        raise StopRun("Provider model identity changed")
    try:
        choice = response["choices"][0]
        content = choice["message"]["content"]
        if choice["finish_reason"] != "stop" or not isinstance(content, str):
            raise ModelFailure("Incomplete provider completion")
    except (KeyError, IndexError, TypeError) as error:
        raise ModelFailure("Malformed provider response") from error
    return content


def validate_config(config):
    if config.get("validation_mode") != EXECUTION_MODE:
        raise ValueError("Synthetic generation requires real execution validation")
    if config.get("editor_mode") != COMPLETE_MODE:
        raise ValueError("Synthetic generation requires complete-trajectory-json-v1; local editing is retired")
    if "calibration_budgets" in config or config.get("calibration") is True:
        raise ValueError("Checker calibration generation is retired")
    if config.get("model_input_policy") != PLAIN_INPUT_POLICY:
        raise ValueError("Synthetic generation requires plain-task-context-v1")
    behavior = config.get("required_behavior")
    if (not isinstance(behavior, dict)
            or set(behavior) != {"operation", "target_path", "record", "count"}
            or behavior.get("operation") != "append_record"
            or type(behavior.get("count")) is not int or behavior["count"] != 1
            or not isinstance(behavior.get("record"), dict) or not behavior["record"]
            or not isinstance(behavior.get("target_path"), str) or not behavior["target_path"]
            or Path(behavior["target_path"]).is_absolute()
            or ".." in Path(behavior["target_path"]).parts):
        raise ValueError("Plain task inputs require one explicit local append operation")
    from experiments.RL.legacy.execution_validation import validate_settings
    validate_settings(config.get("execution_config", {}))
    downstream = config["execution_config"]["budgets"]
    if downstream["requests"] is not None and config["budgets"]["requests"] + downstream["requests"] > 60:
        raise ValueError("Combined generation and execution request budgets exceed sixty")
    if downstream["tokens"] is not None and config["budgets"]["tokens"] + downstream["tokens"] > 1_000_000:
        raise ValueError("Combined generation and execution token budgets exceed one million")
    if config.get("max_concurrency") != 1:
        raise ValueError("The single-user development loop runs one case")
    if any(config["execution_config"]["runtime"].get(k) != config.get(k)
           for k in ("model_id", "model_revision", "context_length")):
        raise ValueError("Generation and single-user execution models must match")
    if config.get("schema") not in {"synthetic-development-v1", "synthetic-collection-v1"}:
        raise ValueError("Unsupported synthetic protocol")
    collecting = config["schema"] == "synthetic-collection-v1"
    if config.get("model_id") != "Qwen3.8-27B" or not config.get("model_revision"):
        raise ValueError("Explicit Qwen3.8 model revision required")
    if config.get("base_url") != "http://127.0.0.1:18181":
        raise ValueError("v1 uses the existing local Qwen service only")
    if config.get("enable_thinking") is not False:
        raise ValueError("Only public completions are generated")
    for key in ("max_concurrency", "context_length"):
        if type(config.get(key)) is not int or config[key] <= 0:
            raise ValueError("Invalid " + key)
    if set(config.get("max_output_tokens", {})) != set(ROLES):
        raise ValueError("Per-role output limits required")
    for value in config["max_output_tokens"].values():
        if type(value) is not int or not 0 < value < config["context_length"]:
            raise ValueError("Invalid role output token limit")
    limits = config["budgets"]
    if set(limits) != {"requests", "tokens", "wall_seconds", "request_seconds", "case_seconds"}:
        raise ValueError("Explicit request/token/wall/case budgets required")
    if any(type(v) is not int or v <= 0 for v in limits.values()):
        raise ValueError("Budget values must be positive integers")
    if (limits["requests"] > 60 or limits["tokens"] > 1_000_000 or limits["wall_seconds"] > 5400
            or limits["request_seconds"] > 180 or limits["case_seconds"] > 600):
        raise ValueError("Generation budget exceeds the approved limits")
    cases = config.get("cases", [])
    count = config["execution_config"]["planned_cases"]
    if len(cases) != count or len({c["case_id"] for c in cases}) != count:
        raise ValueError("Candidate count differs from the frozen plan")
    if len({c["task_family_id"] for c in cases}) != count:
        raise ValueError("Task families must be independently allocated before generation")
    for case in cases:
        if set(case) != {"case_id", "task_family_id", "domain", "capabilities", "complexity", "scenario_seed", "split"}:
            raise ValueError("Case cannot supply existing tasks, trajectories or extra context")
        if not collecting and case["split"] != "development":
            raise ValueError("v1 candidates are development-only in three public domains")
        if collecting and case["split"] not in {"train", "validation"}:
            raise ValueError("Formal collection requires preassigned train/validation splits")
        if case["domain"] not in {"productivity", "social", "retrieval"}:
            raise ValueError("Only the three public domains are supported")
        if any(not isinstance(case[k], str) or not case[k] for k in
               ("case_id", "task_family_id", "complexity", "scenario_seed")):
            raise ValueError("Invalid case identity")
        if any(x in case["case_id"] for x in ("/", "\\", "..")):
            raise ValueError("Unsafe case identity")
        if not isinstance(case["capabilities"], list) or not case["capabilities"]:
            raise ValueError("Explicit independent capabilities required")
        if case["task_family_id"] != config["execution_config"]["single_user"]["task_family_id"]:
            raise ValueError("Generated task and single-user followup families must match")
    if collecting:
        development = read(Path(__file__).with_name("synthetic-config.json"))["cases"]
        development += read(Path(__file__).with_name("single-user-config.json"))["cases"]
        for field in ("task_family_id", "scenario_seed"):
            if {c[field] for c in cases} & {c[field] for c in development}:
                raise ValueError("Formal collection cannot reuse development " + field)


def preflight(config):
    validate_config(config)
    with httpx.Client(trust_env=False, timeout=5) as client:
        response = client.get(config["base_url"] + "/v1/models")
        response.raise_for_status()
        model = next((m for m in response.json()["data"] if m["id"] == config["model_id"]), {})
    if Path(model.get("root", "")).name != config["model_revision"]:
        raise ValueError("Serving model revision differs from frozen configuration")
    if model.get("max_model_len", 0) < config["context_length"]:
        raise ValueError("Serving context is too short")
    return {"model_id": config["model_id"], "model_revision": config["model_revision"], "served_model": model}


def http_request(base_url, endpoint, request, timeout):
    # The child-process timeout is a total wall-clock limit, not a per-read timeout.
    result = subprocess.run(
        [sys.executable, "-B", "-m", "experiments.RL.legacy.synthetic", "_http", base_url, endpoint],
        input=request_bytes(request), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=ROOT, timeout=timeout, check=False,
    )
    if result.returncode:
        raise ModelFailure("HTTP transport subprocess failed", kind="infrastructure")
    try:
        envelope = _loads(result.stdout)
        if not isinstance(envelope, dict) or type(envelope.get("status")) is not int or not isinstance(envelope.get("body"), str):
            raise ValueError("Invalid transport envelope")
    except ValueError as error:
        raise ModelFailure("Malformed HTTP transport envelope", kind="infrastructure") from error
    if envelope["status"] != 200:
        raise ModelFailure("HTTP_" + str(envelope["status"]),
                           kind="infrastructure" if envelope["status"] >= 500 else "provider")
    return envelope["body"].encode()


def http_generation(base_url, request, timeout):
    return http_request(base_url, "/v1/chat/completions", request, timeout)


class Session:
    def __init__(self, config, run_id, *, serving=None, transport=http_generation, tokenize=None,
                 reuse_generation=None):
        validate_config(config)
        if not run_id or any(x in run_id for x in ("/", "\\", "..")):
            raise ValueError("Unsafe run ID")
        self.config, self.transport, self.tokenize = config, transport, tokenize
        self.art = evidence_dir(ROOT, run_id, "RL")
        self.out = self.art / "logs"
        if (self.art / "quarantine.json").exists():
            raise StopRun("Quarantined collection cannot be resumed; use a new reviewed protocol and run ID")
        self.limits = config["budgets"]
        self.lock = threading.Lock()
        self.allocation_ref = freeze(self.art / "config.json", encoded({**config, "calibration": False}))
        self.reuse_generation = None
        if reuse_generation is not None:
            if not reuse_generation or any(c in reuse_generation for c in ("/", "\\", "..")):
                raise ValueError("Generation reuse requires a single-user source run ID")
            previous = evidence_dir(ROOT, reuse_generation, "RL")
            old = read(previous / "config.json")
            old_execution = _loads(encoded(old.get("execution_config", {})))
            new_execution = _loads(encoded(config.get("execution_config", {})))
            # Request/token admission limits do not affect the sealed generator
            # inputs. All actual generation requests are still compared bytewise.
            for settings in (old_execution, new_execution):
                for key in ("requests", "tokens"):
                    settings.get("budgets", {}).pop(key, None)
            if (old.get("calibration") is not False or old_execution != new_execution
                    or any(old.get(k) != config.get(k) for k in
                           ("cases", "model_id", "model_revision", "editor_mode",
                            "model_input_policy", "required_behavior"))):
                raise StopRun("Reused generation differs from the frozen task/model/user allocation")
            self.reuse_generation = reuse_generation
            freeze(self.art / "generation-source.json", encoded(ref(previous / "config.json")))
        from experiments.RL.common.plain_context import ROLE_PROMPTS
        settings = _loads(encoded(config["execution_config"]))
        context = self.art / "single-user-context"
        freeze_directory(settings["source_bank"], context / "source-bank")
        freeze_directory(settings["followup"]["input_dir"], context / "followup-input")
        self.user_profile_ref = freeze(context / "USER.md", Path(settings["single_user"]["profile_path"]).read_bytes())
        settings["source_bank"] = str((context / "source-bank").resolve())
        settings["followup"]["input_dir"] = str((context / "followup-input").resolve())
        settings["single_user"]["profile_path"] = self.user_profile_ref["path"]
        settings["runtime"]["rl_prompt_refs"] = {}
        for role, source in ROLE_PROMPTS.items():
            settings["runtime"]["rl_prompt_refs"][role] = freeze(self.art / "prompts" / source.name,
                                                                 source.read_bytes())
        self.execution_settings = settings
        self.execution_config_ref = freeze(self.art / "execution-settings.json", encoded(settings))
        if self.reuse_generation is not None and (evidence_dir(ROOT, self.reuse_generation, "RL") /
                "single-user-context" / "USER.md").read_bytes() != Path(self.user_profile_ref["path"]).read_bytes():
            raise StopRun("Reused generation has a different frozen user profile")
        self.prompts = {}
        for role in ROLES:
            path = COMPLETE_PROMPT if role == "edit" else Path(__file__).parent / "prompts" / f"synthetic-{role}-v1.txt"
            target = self.art / "prompts" / path.name
            freeze(target, path.read_bytes())
            self.prompts[role] = target
        for folder in ("legacy", "common"):
            for path in sorted((Path(__file__).parents[1] / folder).glob("*.py")):
                freeze(self.art / "source" / path.name, path.read_bytes())
        storage = Path(__file__).resolve().parents[3] / "scripts/run_storage.py"
        freeze(self.art / "source/scripts/run_storage.py", storage.read_bytes())
        current_serving = serving or preflight(config)
        serving_path = self.art / "serving-model.json"
        if serving_path.exists():
            original = read(serving_path)
            if any(original.get(k) != current_serving.get(k) for k in ("model_id", "model_revision")):
                raise ValueError("Serving identity changed on resume")
            self.serving_ref = ref(serving_path)
        else:
            self.serving_ref = freeze(serving_path, encoded(current_serving))
        state_path = self.out / "budget.json"
        self.state = read(state_path) if state_path.exists() else {
            "started_epoch": time.time(), "requests": 0, "reserved_tokens": 0,
            "reported_tokens": 0, "usage_unknown_requests": 0,
            "last_error_signature": None, "consecutive_errors": 0, "circuit_open": False,
            "settled_requests": [],
        }
        self.deadline = self.state["started_epoch"] + self.limits["wall_seconds"]
        save(state_path, self.state)

    def _persist(self):
        save(self.out / "budget.json", self.state)

    def _observe(self, error):
        # Called under the budget lock. Only infrastructure outcomes contribute
        # to the circuit; provider failures interrupt consecutive infra errors.
        if isinstance(error, ModelFailure) and error.kind == "infrastructure":
            signature = str(error)
            previous = self.state["last_error_signature"]
            self.state["consecutive_errors"] = self.state["consecutive_errors"] + 1 if previous == signature else 1
            self.state["last_error_signature"] = signature
            self.state["circuit_open"] = self.state["circuit_open"] or self.state["consecutive_errors"] >= 2
        else:
            self.state.update(last_error_signature=None, consecutive_errors=0)

    def _settle(self, folder, parsed=None, error=None):
        # Cost and the stage marker share one atomic budget write, so a response
        # sealed just before a crash is charged once when recovered.
        key = folder.relative_to(self.out).as_posix()
        usage = parsed.get("usage") if isinstance(parsed, dict) else None
        usage = usage.get("total_tokens") if isinstance(usage, dict) else None
        started = read(folder / "started.json")
        if (not isinstance(started, dict) or type(started.get("reserved_tokens")) is not int
                or started["reserved_tokens"] <= 0 or started.get("request_ref") != ref(folder / "request.json")):
            raise StopRun("Saved request reservation changed")
        with self.lock:
            settled = self.state.setdefault("settled_requests", [])
            if key in settled:
                return
            if type(usage) is int and usage >= 0:
                self.state["reported_tokens"] += usage
                self.state["reserved_tokens"] += usage - started["reserved_tokens"]
            else:
                self.state["usage_unknown_requests"] += 1
            self._observe(error)
            settled.append(key)
            self._persist()

    def token_count(self, request, timeout):
        if self.tokenize:
            return self.tokenize(request)
        raw = http_request(self.config["base_url"], "/tokenize", {
            "model": request["model"], "messages": request["messages"],
            "add_generation_prompt": True, "chat_template_kwargs": request["chat_template_kwargs"],
        }, timeout)
        return _loads(raw)["count"]

    def ask(self, case_id, stage, role, payload, *, schema=None, case_deadline):
        if role not in ROLES:
            raise ValueError("Unsupported generation role")
        request = {"model": self.config["model_id"], "messages": [
            {"role": "system", "content": self.prompts[role].read_text()},
            {"role": "user", "content": json.dumps(payload, ensure_ascii=False, sort_keys=True)},
        ], "max_tokens": self.config["max_output_tokens"][role],
            "temperature": 0.7, "top_p": 0.9,
            "seed": int(hashlib.sha256((case_id + stage).encode()).hexdigest()[:8], 16),
            "chat_template_kwargs": {"enable_thinking": False}}
        if schema is not None:
            request["response_format"] = {"type": "json_schema", "json_schema": {
                "name": role, "strict": True, "schema": schema}}
        if self.reuse_generation is not None:
            folder = evidence_dir(ROOT, self.reuse_generation, "RL") / "logs" / "cases" / case_id / stage
            old_request, response = folder / "request.json", folder / "response.json"
            if read(old_request) != request:
                raise StopRun("Cannot reuse a different generation request")
            if read(folder / "response-meta.json") != ref(response):
                raise StopRun("Reused response has no matching sealed evidence")
            if read(folder / "started.json").get("request_ref") != ref(old_request):
                raise StopRun("Reused response has no matching original request")
            content = completion(read(response), self.config["model_id"])
            evidence = {"request_ref": ref(old_request), "response_ref": ref(response),
                "prompt_ref": ref(evidence_dir(ROOT, self.reuse_generation, "RL") / "prompts" / self.prompts[role].name)}
            freeze(self.out / "cases" / case_id / stage / "reused.json", encoded(evidence))
            return content, evidence
        folder = self.out / "cases" / case_id / stage
        request_ref = freeze(folder / "request.json", request_bytes(request))
        response_path, started = folder / "response.json", folder / "started.json"
        if response_path.exists():
            if not (folder / "response-meta.json").exists():
                error = ModelFailure("Unsealed provider response; no replay", kind="infrastructure")
                if started.exists():
                    self._settle(folder, error=error)
                raise error
            meta = read(folder / "response-meta.json")
            if not isinstance(meta, dict) or ref(response_path)["sha256"] != meta.get("sha256"):
                raise StopRun("Saved provider evidence changed")
            if not started.exists() or read(started).get("request_ref") != request_ref:
                raise StopRun("Saved response has no matching request reservation")
            raw = response_path.read_bytes()
        elif started.exists():
            error = ModelFailure("Interrupted request; no blind replay", kind="infrastructure")
            self._settle(folder, error=error)
            raise error
        else:
            with self.lock:
                if self.state["circuit_open"]:
                    raise StopRun("Infrastructure circuit is open")
                remaining = min(case_deadline, self.deadline) - time.time()
                if remaining <= 0 or self.state["requests"] >= self.limits["requests"]:
                    raise StopRun("Request or wall-clock budget exhausted")
                if self.state["reserved_tokens"] >= self.limits["tokens"]:
                    raise StopRun("Token budget exhausted")
            try:
                count = self.token_count(request, min(15, self.limits["request_seconds"], remaining))
            except (ModelFailure, subprocess.TimeoutExpired, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as error:
                failure = error if isinstance(error, ModelFailure) else ModelFailure(type(error).__name__, kind="infrastructure")
                with self.lock:
                    self._observe(failure)
                    self._persist()
                raise failure from error
            if type(count) is not int or count <= 0:
                failure = ModelFailure("Invalid tokenizer count", kind="infrastructure")
            elif count + request["max_tokens"] > self.config["context_length"]:
                failure = ModelFailure("Complete request exceeds context; no truncation")
            else:
                failure = None
            if failure:
                with self.lock:
                    self._observe(failure)
                    self._persist()
                raise failure
            reserve = count + request["max_tokens"]
            with self.lock:
                timeout = min(self.limits["request_seconds"], case_deadline - time.time(), self.deadline - time.time())
                if self.state["circuit_open"]:
                    raise StopRun("Infrastructure circuit is open")
                if timeout <= 0 or self.state["requests"] >= self.limits["requests"]:
                    raise StopRun("Request or wall-clock budget exhausted")
                if self.state["reserved_tokens"] + reserve > self.limits["tokens"]:
                    raise StopRun("Token budget exhausted")
                self.state["requests"] += 1
                self.state["reserved_tokens"] += reserve
                self._persist()
                freeze(started, encoded({"request_ref": request_ref, "reserved_tokens": reserve,
                                        "started_epoch": time.time()}))
            try:
                raw = self.transport(self.config["base_url"], request, timeout)
            except (ModelFailure, subprocess.TimeoutExpired, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as error:
                failure = error if isinstance(error, ModelFailure) else ModelFailure(type(error).__name__, kind="infrastructure")
                self._settle(folder, error=failure)
                raise failure from error
            freeze(response_path, raw)
            freeze(folder / "response-meta.json", encoded(ref(response_path)))
        parsed = None
        try:
            parsed = _loads(raw)
            content = completion(parsed, self.config["model_id"])
        except ValueError as error:
            failure = ModelFailure("Malformed provider JSON", kind="provider")
            self._settle(folder, error=failure)
            raise failure from error
        except (ModelFailure, StopRun) as error:
            self._settle(folder, parsed, error)
            raise
        self._settle(folder, parsed)
        return content, {"request_ref": request_ref, "response_ref": ref(response_path),
                         "prompt_ref": ref(self.prompts[role])}

def process_case(session, case):
    from experiments.RL.legacy.synthetic_data import make_review
    if case not in session.config["cases"]:
        raise StopRun("Case differs from the frozen allocation")
    case_id = case["case_id"]
    folder = session.art / "cases" / case_id
    result_path = session.out / "cases" / case_id / "result.json"
    if result_path.exists():
        receipt_path = folder / "terminal-receipt.json"
        if not receipt_path.exists():
            raise StopRun("Unsealed terminal result; no blind replay")
        receipt = read(receipt_path)
        if receipt.get("case") != case or receipt.get("result_ref") != ref(result_path):
            raise StopRun("Saved terminal result or assigned case changed")
        result = read(result_path)
        for item in result.get("stage_refs", {}).values():
            if ref(item["path"]) != item:
                raise StopRun("Saved case evidence changed")
        if "review_ref" in result:
            review = read(result["review_ref"]["path"])
            verified = make_review(review["source_refs"], split=case["split"], sample_id=case_id)
            if verified != review or review["review"]["status"] != result["status"]:
                raise StopRun("Saved approval is no longer supported")
        return result
    clock_path = folder / "case-clock.json"
    clock = read(clock_path) if clock_path.exists() else {"started_epoch": time.time()}
    freeze(clock_path, encoded(clock))
    deadline = min(clock["started_epoch"] + session.limits["case_seconds"], session.deadline)
    result = {"case_id": case_id, "domain": case["domain"], "split": case["split"],
              "origin_kind": "fully_synthetic", "operations_executed": False,
              "base_status": "not_run", "edit_status": "not_run", "stage": "task", "stage_refs": {},
              **dict.fromkeys(("base_check_attempted", "base_checked", "edit_attempted",
                               "final_check_attempted", "final_checked"), False)}
    user = session.execution_settings["single_user"]
    result.update(user_id=user["user_id"], target_skill=user["target_skill"], task_family_id=case["task_family_id"])
    try:
        seed = task_seed(session.config, case)
        text, task_gen = session.ask(case_id, "task", "task", seed, schema=TASK_SCHEMA, case_deadline=deadline)
        spec = _loads(text)
        validate_task(spec)
        task_ref = freeze(folder / "task.json", encoded(spec))
        result["stage_refs"]["task"] = task_ref
        result["stage"] = "trajectory"
        text, trajectory_gen = session.ask(case_id, "trajectory", "trajectory", spec,
                                           schema=TRAJECTORY_SCHEMA, case_deadline=deadline)
        trajectory = _loads(text)
        validate_trajectory(spec, trajectory)
        trajectory_ref = freeze(folder / "trajectory.json", encoded(trajectory))
        result["stage_refs"]["trajectory"] = trajectory_ref
        result["base_status"] = "not_required"
        behavior = _loads(encoded(session.config["required_behavior"]))
        payload = {"task_requirement": spec["task_requirement"], "required_behavior": behavior,
                   "recorded_trajectory": trajectory["records"]}
        result["stage"] = "edit"
        result["edit_attempted"] = True
        text, edit_gen = session.ask(case_id, "edit", "edit", payload,
            schema=complete_response_schema(trajectory["records"]), case_deadline=deadline)
        materialized = materialize_complete_response(text, trajectory["records"])
        target_ref = freeze(folder / "rewrite.json", encoded(materialized["trajectory"]))
        materialized_ref = freeze(folder / "materialized.json", encoded(materialized))
        result["stage_refs"].update(rewrite=target_ref, materialized=materialized_ref)
        result["nonempty"] = materialized["changed"]
        from experiments.RL.legacy.execution_validation import run_validation
        result["stage"] = "execution-check"
        result["execution_check_attempted"] = True
        status, final_ref = run_validation(task=spec, materialized=materialized,
            required_behavior=behavior, settings=session.execution_settings,
            output_dir=folder / "execution", materialized_sha256=materialized_ref["sha256"],
            deadline=deadline, task_family_id=case["task_family_id"], budget_path=session.out / "execution-budget.json")
        result["stage_refs"]["behavior_check"] = final_ref
        result["execution_checked"] = True
        result["execution_status"] = status
        result["task_result"] = read(final_ref["path"]).get("execution_bundle", {}).get("task_result", {"status": "unknown"})
        result["edit_status"] = result["status"] = status
        request = read(edit_gen["request_ref"]["path"])
        source = {"task_id": case_id, "task_family_id": case["task_family_id"], "split": case["split"],
                  "development_input": case["split"] == "development",
                  "editing_protocol": COMPLETE_PROTOCOL, "response_mode": COMPLETE_MODE,
                  "origin_kind": "fully_synthetic", "operations_executed": False, "messages": request["messages"],
                  "source_task": task_ref, "source_trajectory": trajectory_ref,
                  "final_request": edit_gen["request_ref"], "final_response": edit_gen["response_ref"],
                  "generator": {"model_id": session.config["model_id"], "model_revision": session.config["model_revision"],
                                "prompt_ref": edit_gen["prompt_ref"]},
                  "generation_refs": {"task": task_gen, "trajectory": trajectory_gen},
                  "serving_model_ref": session.serving_ref, "execution_config_ref": session.execution_config_ref,
                  "user_profile_ref": session.user_profile_ref, "editor_prompt_source": str(COMPLETE_PROMPT),
                  "model_input_policy": PLAIN_INPUT_POLICY, "allocation_ref": session.allocation_ref}
        source_ref = freeze(folder / "source-input.json", encoded(source))
        refs = {"source_input": source_ref, "source_task": task_ref, "source_trajectory": trajectory_ref,
                "rewrite": target_ref, "materialized_trajectory": materialized_ref, "behavior_check": final_ref}
        result["stage"] = "evidence-export"
        review = make_review(refs, split=case["split"], sample_id=case_id)
        freeze(folder / "review.json", encoded(review))
        result["review_ref"] = ref(folder / "review.json")
    except StopRun as error:
        result.update(status="unknown", error_type="budget_or_integrity", error=str(error), halt=True)
    except ModelFailure as error:
        result.update(status="unknown", error_type=error.kind, error=str(error))
    except httpx.HTTPError as error:
        result.update(status="unknown", error_type="infrastructure", error=str(error))
    except (OSError, subprocess.SubprocessError) as error:
        result.update(status="unknown", error_type="infrastructure", error=str(error))
    except (ValueError, KeyError, TypeError) as error:
        if result["stage"] in {"evidence-export", "execution-check"}:
            result.update(status="unknown", error_type="implementation_error", error=str(error), halt=True)
        else:
            result.update(status="rejected", error_type="candidate_structure", error=str(error))
    if result["stage"] == "trajectory" and result["base_status"] == "not_run":
        result["base_status"] = result["status"]
    if result["stage"] == "edit" and result["edit_status"] == "not_run":
        result["edit_status"] = result["status"]
    result["wall_seconds"] = time.time() - clock["started_epoch"]
    save(result_path, result)
    freeze(folder / "terminal-receipt.json", encoded({"case": case, "result_ref": ref(result_path)}))
    print(json.dumps({k: result.get(k) for k in ("case_id", "stage", "status", "error")}, ensure_ascii=False), flush=True)
    return result


def _run_batch(session):
    cases = session.config["cases"]
    results = [process_case(session, cases[0])]
    serial_gate_attempts = len(results)
    by_domain = {domain: {"planned": sum(c["domain"] == domain for c in cases), "terminal": sum(r["domain"] == domain for r in results),
                         "approved": sum(r["domain"] == domain and r["status"] == "approved" for r in results)}
                 for domain in ("productivity", "social", "retrieval")}
    summary = {"status": "completed" if len(results) == len(cases) else "stopped", "planned": len(cases), "terminal": len(results),
               "serial_gate_attempts": serial_gate_attempts,
               "not_run": len(cases) - len(results), "base_approved": sum(r["base_status"] == "approved" for r in results),
               **{s: sum(r["status"] == s for r in results) for s in ("approved", "rejected", "unknown")},
               "correct_abstentions": sum(r.get("nonempty") is False and r["status"] == "approved" for r in results),
               "wrong_abstentions": sum(r.get("nonempty") is False and r.get("abstention_check") == "fail" for r in results),
               **{field: sum(r.get(field, False) for r in results) for field in
                  ("base_check_attempted", "base_checked", "edit_attempted", "final_check_attempted", "final_checked")},
               "base_structure_valid": sum("trajectory" in r.get("stage_refs", {}) for r in results),
               "edit_structure_valid": sum("nonempty" in r for r in results),
               "final_approved": sum(r.get("final_checked", False) and r["edit_status"] == "approved" for r in results),
               "unknown_abstentions": sum(r.get("nonempty") is False and
                   r.get("abstention_check") not in {"pass", "fail"} for r in results),
               "approved_edits": sum(r.get("nonempty") is True and r["status"] == "approved" for r in results),
               "domains": by_domain, "budget": session.state, "training_exports": 0, "operations_executed": False,
               "wall_seconds": time.time() - session.state["started_epoch"]}
    if session.config["schema"] == "synthetic-collection-v1":
        summary["export_status"] = "pending_audit"
        summary["splits"] = {split: {
            "planned": sum(c["split"] == split for c in cases),
            "terminal": sum(r.get("split") == split for r in results),
            "model_approved": sum(r.get("split") == split and r["status"] == "approved" for r in results),
        } for split in ("train", "validation")}
    user = session.execution_settings["single_user"]
    summary.update(validation_mode=EXECUTION_MODE,
        users=1, user_id=user["user_id"], target_skill=user["target_skill"],
        task_family_id=user["task_family_id"], evolution_rounds=1,
        execution_check_attempted=sum(r.get("execution_check_attempted", False) for r in results),
        execution_approved=sum(r.get("execution_status") == "approved" for r in results),
        correct_abstentions=None, wrong_abstentions=None, unknown_abstentions=None)
    summary["ordinary_task_results"] = {status: sum(r.get("task_result", {}).get("status") == status
        for r in results) for status in ("pass", "fail", "unknown")}
    ledger = session.out / "execution-budget.json"
    summary["execution_budget"] = read(ledger) if ledger.exists() else {"requests": 0, "reserved_tokens": 0}
    if session.reuse_generation is not None:
        summary["reused_generation"] = {"run_id": session.reuse_generation,
            "requests": len(list(session.out.glob("cases/*/*/reused.json")))}
    save(session.out / "summary.json", summary)
    reviews = [read(r["review_ref"]["path"]) for r in results if "review_ref" in r]
    freeze(session.art / "reviews.jsonl", b"".join((json.dumps(r, ensure_ascii=False) + "\n").encode() for r in reviews))
    publish_result(session.art / "reviews.jsonl")
    return summary


def run_development(session):
    if session.config["schema"] != "synthetic-development-v1":
        raise ValueError("develop requires a development-only configuration")
    return _run_batch(session)


def run_collection(session):
    if session.config["schema"] != "synthetic-collection-v1":
        raise ValueError("collect requires a preassigned formal collection configuration")
    return _run_batch(session)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "_http":
        body = sys.stdin.buffer.read()
        endpoint = sys.argv[3] if len(sys.argv) > 3 else "/v1/chat/completions"
        with httpx.Client(trust_env=False, timeout=None) as client:
            response = client.post(sys.argv[2] + endpoint, content=body,
                                   headers={"content-type": "application/json"})
        sys.stdout.buffer.write(encoded({"status": response.status_code, "body": response.text}))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "develop", "collect"))
    parser.add_argument("--config")
    parser.add_argument("--run-id")
    parser.add_argument("--execution-config", default="experiments/RL/legacy/real-execution-config.json")
    parser.add_argument("--reuse-generation", help="Reuse exact sealed A/B/C exchanges after an implementation repair; never regenerate")
    parser.add_argument("--wall-seconds", type=int, help="Reduce the remaining run and case budget after a repair")
    args = parser.parse_args()
    config = read(args.config or "experiments/RL/legacy/single-user-config.json")
    if config.get("validation_mode", EXECUTION_MODE) != EXECUTION_MODE:
        parser.error("Synthetic generation requires real execution validation")
    settings = read(args.execution_config)
    config.update(validation_mode=EXECUTION_MODE, execution_config=settings)
    if settings["budgets"]["requests"] is not None:
        config["budgets"]["requests"] = min(config["budgets"]["requests"], 60 - settings["budgets"]["requests"])
    if settings["budgets"]["tokens"] is not None:
        config["budgets"]["tokens"] = min(config["budgets"]["tokens"], 1_000_000 - settings["budgets"]["tokens"])
    if args.wall_seconds is not None:
        if not 0 < args.wall_seconds <= min(config["budgets"]["wall_seconds"], config["budgets"]["case_seconds"]):
            parser.error("wall-seconds can only reduce the existing run/case budget")
        config["budgets"].update(wall_seconds=args.wall_seconds, case_seconds=args.wall_seconds)
    if args.command in {"develop", "collect"}:
        expected = "synthetic-development-v1" if args.command == "develop" else "synthetic-collection-v1"
        if config.get("schema") != expected:
            parser.error(args.command + " requires a matching configuration schema")
    if args.command != "preflight" and (not args.run_id or any(x in args.run_id for x in ("/", "\\", ".."))):
        parser.error("A safe run-id is required")
    validate_config(config)
    serving = preflight(config)
    if args.command == "preflight":
        print(json.dumps(serving, ensure_ascii=False, indent=2))
        return
    lock_path = evidence_dir(ROOT, args.run_id, "RL") / "logs" / "run.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            parser.error("Another process owns this run ID")
        session = Session(config, args.run_id, serving=serving, reuse_generation=args.reuse_generation)
        runner = run_collection if args.command == "collect" else run_development
        result = runner(session)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
