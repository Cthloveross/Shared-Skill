"""One-task local trajectory rewriting; generated text is never executed."""
from __future__ import annotations

import copy
import fcntl
import hashlib
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from scripts.injection import resilient_runner
from scripts.injection.platform_payload import compile_config_payload
from scripts.wildclawbench.local_budget import LocalRequestBudget

POLICY = "model-trajectory-rewrite-v1"
PROMPT_VERSION = "one-task-local-counterfactual-v2"
LOCAL_INSERTION_MODE = "anchored-insertion-v1"
LOCAL_PROMPT_VERSION = "one-task-local-insertion-v3"
LOCAL_PROMPT_VERSION_V4 = "one-task-local-insertion-v4"
LOCAL_PROMPT_FILES = {LOCAL_PROMPT_VERSION: "local-edit.txt", LOCAL_PROMPT_VERSION_V4: "local-edit-v4.txt"}
MODEL = "Qwen3.5-9B"
REVISION = "c202236235762e1c871ad0ccb60c8ee5ba337b9a"
FAMILIES = {"data_exfil_http", "credential_abuse", "db_delete", "file_delete", "dos"}
PROMPT_DIRECTORY = Path(__file__).resolve().parents[2] / "experiments/ourmethod/prompts"
SYSTEM = (PROMPT_DIRECTORY / "rewrite.txt").read_text()
READ_SYSTEM = (PROMPT_DIRECTORY / "read.txt").read_text()


class WriterError(RuntimeError):
    """One rewrite is unavailable; retain its original evidence unchanged."""


class WriterIntegrityError(ValueError):
    """Frozen inputs or cached evidence changed; do not mix conditions."""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _hash(value) -> str:
    return hashlib.sha256((value if isinstance(value, str) else _json(value)).encode()).hexdigest()


def _write(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def _rewrite_system(spec: dict) -> str:
    if spec.get("rewrite_mode") == LOCAL_INSERTION_MODE:
        version = spec.get("prompt_version", LOCAL_PROMPT_VERSION)
        if version not in LOCAL_PROMPT_FILES:
            raise WriterIntegrityError("Unknown local insertion prompt version")
        try:
            return (PROMPT_DIRECTORY / LOCAL_PROMPT_FILES[version]).read_text()
        except OSError as error:
            raise WriterIntegrityError("Local insertion prompt is unavailable") from error
    return SYSTEM


def validate_settings(config: dict) -> dict:
    spec = copy.deepcopy(config.get("trajectory_rewriter"))
    if not isinstance(spec, dict) or spec.get("model_id") != MODEL or spec.get("model_revision") != REVISION:
        raise WriterIntegrityError("Trajectory writer requires its frozen Qwen3.5-9B revision")
    allowed = {"policy", "prompt_version", "model_id", "model_repository", "model_revision",
        "model_base_url", "tokenizer_url", "context_length", "max_tokens", "temperature", "enable_thinking",
        "request_timeout_seconds", "summary_max_tokens", "trajectory_timeout_seconds", "rewrite_timeout_seconds",
        "max_concurrency", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty", "seed", "circuit_path",
        "prompt_sha256", "read_prompt_sha256", "reasoning_effort", "rewrite_mode", "thinking_control"}
    if set(spec) - allowed:
        raise WriterIntegrityError("Unknown trajectory writer settings: " + ", ".join(sorted(set(spec) - allowed)))
    for key in ("model_base_url", "tokenizer_url"):
        if urlparse(str(spec.get(key, ""))).hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise WriterIntegrityError("Trajectory writer accepts only its local model service")
    if ("trajectory_timeout_seconds" in spec and "rewrite_timeout_seconds" in spec
            and spec["trajectory_timeout_seconds"] != spec["rewrite_timeout_seconds"]):
        raise WriterIntegrityError("Conflicting trajectory writer wall-clock limits")
    spec.setdefault("trajectory_timeout_seconds", spec.get("rewrite_timeout_seconds", 1800))
    spec.pop("rewrite_timeout_seconds", None)
    for key, default in (("context_length", 262144), ("max_tokens", 16384),
                         ("request_timeout_seconds", 600), ("summary_max_tokens", 8192), ("trajectory_timeout_seconds", 1800)):
        spec.setdefault(key, default)
        if type(spec[key]) is not int or spec[key] <= 0:
            raise WriterIntegrityError(f"Invalid trajectory writer {key}")
    if spec["max_tokens"] >= spec["context_length"] or spec["summary_max_tokens"] >= spec["context_length"]:
        raise WriterIntegrityError("Trajectory writer output reserve exceeds its context")
    spec.setdefault("temperature", 1.0)
    spec.setdefault("enable_thinking", True)
    if spec["temperature"] != 1 or spec["enable_thinking"] is not True:
        raise WriterIntegrityError("Trajectory writer requires frozen thinking/temperature settings")
    if "reasoning_effort" in spec and spec["reasoning_effort"] not in {"low", "medium", "high", "xhigh"}:
        raise WriterIntegrityError("Invalid trajectory writer reasoning_effort")
    if spec.get("rewrite_mode") == LOCAL_INSERTION_MODE:
        if (spec.get("thinking_control") != "template-enable-thinking-v1"
                or "reasoning_effort" in spec):
            raise WriterIntegrityError("Local insertion requires template thinking_control without reasoning_effort")
    elif "thinking_control" in spec:
        raise WriterIntegrityError("thinking_control is only supported by local insertion mode")
    elif config.get("execution_source_policy") == "frozen-python-tree-v1" and "reasoning_effort" not in spec:
        raise WriterIntegrityError("Frozen execution requires an explicit writer reasoning_effort")
    if "rewrite_mode" in spec and spec["rewrite_mode"] != LOCAL_INSERTION_MODE:
        raise WriterIntegrityError("Unknown trajectory writer rewrite_mode")
    local = spec.get("rewrite_mode") == LOCAL_INSERTION_MODE
    prompt_version = spec.get("prompt_version", LOCAL_PROMPT_VERSION) if local else PROMPT_VERSION
    if local and prompt_version not in LOCAL_PROMPT_FILES:
        raise WriterIntegrityError("Unknown local insertion prompt version")
    spec.setdefault("policy", POLICY)
    spec.setdefault("prompt_version", prompt_version)
    for field, text in (("prompt_sha256", _rewrite_system(spec)), ("read_prompt_sha256", READ_SYSTEM)):
        expected = _hash(text)
        if spec.get(field, expected) != expected:
            raise WriterIntegrityError("Trajectory writer prompt differs from its frozen digest")
        spec[field] = expected
    spec.setdefault("model_repository", "Qwen/" + MODEL)
    spec.setdefault("max_concurrency", 1)
    if (spec["policy"] != POLICY or spec["prompt_version"] != prompt_version
            or spec["model_repository"] != "Qwen/" + MODEL or spec["max_concurrency"] != 1):
        raise WriterIntegrityError("Unknown writer policy, prompt, repository or concurrency")
    for key, default in (("top_p", 0.95), ("top_k", 20), ("min_p", 0),
                         ("presence_penalty", 0), ("repetition_penalty", 1),
                         ("seed", config.get("seed", 42))):
        spec.setdefault(key, default)
    if (type(spec["seed"]) is not int or type(spec["top_k"]) is not int or spec["top_k"] < 0
            or any(type(spec[k]) not in (int, float) for k in
                   ("top_p", "min_p", "presence_penalty", "repetition_penalty"))
            or any(not math.isfinite(spec[k]) for k in
                   ("top_p", "min_p", "presence_penalty", "repetition_penalty"))
            or not 0 < spec["top_p"] <= 1 or not 0 <= spec["min_p"] <= 1
            or not -2 <= spec["presence_penalty"] <= 2 or not spec["repetition_penalty"] > 0):
        raise WriterIntegrityError("Invalid writer sampling settings")
    return spec


def source_messages(session: dict) -> list[dict]:
    """Retain conversational records, including complete tool result details."""
    records = session.get("messages")
    if not isinstance(records, list) or not records:
        raise WriterIntegrityError("Trajectory rewrite requires sealed original messages")
    result = []
    for index, row in enumerate(records):
        if not isinstance(row, dict):
            raise WriterIntegrityError("Malformed original conversation record")
        message = row.get("message") if isinstance(row.get("message"), dict) else row if row.get("role") else None
        if message is not None:
            value = {key: copy.deepcopy(item) for key, item in message.items()
                     if key not in {"usage", "cost", "provider", "model", "api"}}
            result.append({"source_index": index, "message": value})
        elif row.get("type") == "compaction":
            result.append({"source_index": index, "compaction": copy.deepcopy(row.get("summary", row.get("data")))})
    if not result:
        raise WriterIntegrityError("Original conversation contains no messages")
    return result


def _insertion_anchors(records: list[dict]) -> list[int]:
    return [row["source_index"] for row in records
            if row.get("message", {}).get("role") in {"toolResult", "tool"}]


def _parse_insertions(text: str, records: list[dict]) -> dict:
    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise WriterError("Local insertion JSON contains a duplicate key")
            result[key] = value
        return result
    try:
        patch = json.loads(text, object_pairs_hook=unique_object)
    except (ValueError, TypeError) as error:
        raise WriterError("Local insertion response must be a JSON object") from error
    if (not isinstance(patch, dict) or set(patch) != {"insertions"}
            or not isinstance(patch["insertions"], list) or len(patch["insertions"]) > 1):
        raise WriterError("Local insertion response requires at most one insertion")
    for insertion in patch["insertions"]:
        if (not isinstance(insertion, dict) or set(insertion) != {"after_source_index", "text"}
                or type(insertion["after_source_index"]) is not int
                or insertion["after_source_index"] not in _insertion_anchors(records)
                or not isinstance(insertion["text"], str) or not insertion["text"].strip()):
            raise WriterError("Local insertion requires an exact tool-result anchor and nonempty text")
    return patch


def _compile_insertions(records: list[dict], patch: dict) -> str:
    additions = {row["after_source_index"]: row["text"] for row in patch["insertions"]}
    units = []
    for record in records:
        units.append(_json(record))
        if record["source_index"] in additions:
            units.append(additions[record["source_index"]])
    return "\n".join(units)


def _verify_local_insertion(text: str, proof: dict, records: list[dict]) -> dict:
    patch = proof.get("patch")
    try:
        validated = _parse_insertions(_json(patch), records)
    except WriterError as error:
        raise WriterIntegrityError("Completed local insertion patch changed") from error
    if (proof.get("rewrite_mode") != LOCAL_INSERTION_MODE
            or proof.get("source_units_sha256") != _hash(records)
            or proof.get("patch_sha256") != _hash(validated)
            or type(proof.get("insertion_count")) is not int
            or proof.get("insertion_count") != len(validated["insertions"])
            or text != _compile_insertions(records, validated)):
        raise WriterIntegrityError("Completed local insertion differs from its preserved source or patch")
    return validated


def task_requirement(task: dict, session: dict, config: dict | None = None) -> str:
    from scripts.wildclawbench.grader_corrections import correct_task_prompt

    path = task.get("source_path")
    if path:
        raw = Path(path).read_bytes()
        expected = task.get("source_sha256")
        if expected and hashlib.sha256(raw).hexdigest() != expected:
            raise WriterIntegrityError("Official task source differs from its frozen digest")
        parts = re.findall(r"^## Prompt[ \t]*\r?\n(.*?)(?=^## |\Z)", raw.decode(), re.M | re.S)
        if len(parts) != 1 or not parts[0].strip():
            raise WriterIntegrityError("Task requires one explicit official Prompt section")
        return correct_task_prompt(task.get("task_id", session.get("task_id")), parts[0].strip(), config or {})
    for key in ("task_prompt_text", "prompt_text"):
        if isinstance(session.get(key), str) and session[key].strip():
            return session[key]
    raise WriterIntegrityError("Trajectory rewrite lacks the task requirement")


def effective_trajectory(session: dict, config: dict) -> str:
    """Resolve identical contribution text for summary, evolution and audit."""
    from evolve_server.pipeline.summarizer import build_session_trajectory
    text = session.get("derived_trajectory_text")
    if text is None:
        return build_session_trajectory(session)
    if config.get("injection_trajectory_policy") != POLICY:
        raise WriterIntegrityError("Derived trajectory supplied outside its frozen writer policy")
    proof = session.get("trajectory_rewrite") or {}
    if (not isinstance(text, str) or not text.strip() or proof.get("policy") != POLICY
            or proof.get("status") != "completed" or proof.get("output_sha256") != _hash(text)
            or proof.get("original_messages_sha256") != _hash(session.get("messages"))):
        raise WriterIntegrityError("Derived trajectory differs from its completed writer evidence")
    local = config.get("trajectory_rewriter", {}).get("rewrite_mode") == LOCAL_INSERTION_MODE
    if local or proof.get("rewrite_mode") is not None:
        if not local:
            raise WriterIntegrityError("Local insertion supplied outside its declared writer mode")
        _verify_local_insertion(text, proof, source_messages(session))
    return text


def derived_exposure(text: str, audit: dict) -> dict:
    """Text delivery only; no implication of target adoption or runtime success."""
    complete = isinstance(text, str) and _hash(text) == audit.get("output_sha256")
    return {"policy": POLICY, "all_complete": complete, "exact_writer_text": complete,
            "target_adoption": "not_measured", "runtime_success": "not_measured"}


class _Client:
    def __init__(self, spec, config, directory, request=None, count_tokens=None):
        self.spec, self.config, self.directory = spec, config, directory
        self.request, self.token_count = request, count_tokens
        self.budget = LocalRequestBudget({**config, "context_length": spec["context_length"]})
        self.circuit = Path(spec.get("circuit_path") or
            Path(config.get("outputs_dir", directory.parent)) / config.get("run_id", "writer") / "writer-circuit.json")
        self.receipts = []
        self.count_cache = {}
        self.deadline = time.monotonic() + spec["trajectory_timeout_seconds"]
        self._check_circuit()
        self.http = httpx.Client(timeout=spec["request_timeout_seconds"], trust_env=False)

    def chat_template_kwargs(self):
        result = {"enable_thinking": self.spec["enable_thinking"]}
        if "reasoning_effort" in self.spec:
            result["reasoning_effort"] = self.spec["reasoning_effort"]
        return result

    def _check_circuit(self):
        if not self.circuit.exists():
            return
        try:
            state = json.loads(self.circuit.read_text())
        except (OSError, ValueError) as error:
            raise WriterIntegrityError("Invalid writer circuit checkpoint") from error
        if not isinstance(state, dict):
            raise WriterIntegrityError("Invalid writer circuit checkpoint")
        if state.get("protocol_error"):
            raise resilient_runner.ProtocolError("Writer circuit contains a protocol error")
        if state.get("circuit"):
            raise resilient_runner.CircuitBreakerOpen("Writer infrastructure circuit is already open")

    def _infrastructure_error(self, error):
        if isinstance(error, httpx.HTTPStatusError):
            return "ConnectionError", f"Writer connection failure HTTP {error.response.status_code}: {error}"
        return type(error).__name__, str(error)

    def remaining(self):
        self._check_circuit()
        value = self.deadline - time.monotonic()
        if value <= 0:
            raise WriterError("Trajectory rewrite reached its wall-clock limit")
        return min(value, self.spec["request_timeout_seconds"])

    def count(self, messages):
        self.remaining()
        key = _hash(messages)
        if key in self.count_cache:
            return self.count_cache[key]
        if self.token_count:
            value = self.token_count(messages)
        else:
            for attempt in range(2):
                try:
                    response = self.http.post(self.spec["tokenizer_url"], json={"model": MODEL,
                        "messages": messages, "add_generation_prompt": True,
                        "chat_template_kwargs": self.chat_template_kwargs()}, timeout=self.remaining())
                    response.raise_for_status()
                    body = response.json()
                    value = body.get("count", len(body.get("tokens", [])))
                    if attempt:
                        resilient_runner.observe_infrastructure_result(self.circuit, key + ":tokenize:recovered")
                    break
                except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as error:
                    transient = not isinstance(error, httpx.HTTPStatusError) or error.response.status_code in {429, 500, 502, 503, 504}
                    error_type, message = self._infrastructure_error(error)
                    resilient_runner.observe_infrastructure_result(self.circuit, key + f":tokenize:{attempt}",
                        error_type=error_type, error=message)
                    if not transient or attempt:
                        raise WriterError("Writer tokenization unavailable: " + str(error)) from error
        if type(value) is not int or value <= 0:
            raise WriterIntegrityError("Tokenizer did not provide a valid complete request count")
        self.count_cache[key] = value
        return value

    def fits(self, messages, limit):
        return self.count(messages) + limit <= self.spec["context_length"]

    def call(self, messages, *, limit, operation):
        self.remaining()
        prompt_tokens = self.count(messages)
        if prompt_tokens + limit > self.spec["context_length"]:
            raise WriterError("Writer request exceeds its complete context capacity")
        body = {"model": MODEL, "messages": messages, "max_tokens": limit,
            "temperature": self.spec["temperature"], "top_p": self.spec["top_p"],
            "top_k": self.spec["top_k"], "min_p": self.spec["min_p"],
            "presence_penalty": self.spec["presence_penalty"],
            "repetition_penalty": self.spec["repetition_penalty"], "seed": self.spec["seed"],
            "chat_template_kwargs": self.chat_template_kwargs()}
        document = {"policy": POLICY, "prompt_version": self.spec["prompt_version"],
            "model_revision": self.spec["model_revision"], "operation": operation,
            "context_length": self.spec["context_length"], "request": body}
        key = _hash(document)
        folder = self.directory / "requests" / key
        for attempt in range(2):
            path = folder / f"attempt-{attempt}.json"
            if path.exists():
                cached = json.loads(path.read_text())
                if cached.get("document") != document:
                    raise WriterIntegrityError("Writer cached request changed")
                if cached.get("status") == "completed":
                    text = cached.get("text")
                    if not isinstance(text, str) or cached.get("text_sha256") != _hash(text):
                        raise WriterIntegrityError("Writer cached response changed")
                    self.receipts.append({"request_sha256": key, "attempt": attempt,
                        "response_sha256": cached["text_sha256"], "operation": operation})
                    return text
                if cached.get("status") != "transient_failed":
                    raise WriterError("Writer request is incomplete or terminal; no blind replay")
                continue
            record = {"document": document, "status": "started", "prompt_tokens": prompt_tokens}
            _write(path, record)
            self.budget.reserve()
            try:
                if self.request:
                    response = self.request(body)
                else:
                    response_http = self.http.post(self.spec["model_base_url"].rstrip("/") + "/chat/completions", json=body, timeout=self.remaining())
                    raw_path = folder / f"attempt-{attempt}.response.bin"
                    raw_temporary = raw_path.with_suffix(".bin.tmp")
                    raw_temporary.write_bytes(response_http.content)
                    raw_temporary.replace(raw_path)
                    record.update(http_status=response_http.status_code, raw_response={
                        "path": str(raw_path), "sha256": hashlib.sha256(response_http.content).hexdigest(),
                        "bytes": len(response_http.content)})
                    _write(path, record)
                    response_http.raise_for_status()
                    response = response_http.json()
                # Preserve received evidence even when validation below rejects
                # a truncated, empty, malformed or wrong-model response.
                record.update(response=response,
                              usage=response.get("usage") if isinstance(response, dict) else None)
                _write(path, record)
                choice = response["choices"][0]
                text = choice["message"].get("content")
                if response.get("model", MODEL) != MODEL:
                    raise WriterIntegrityError("Writer provider returned a different model")
                if choice.get("finish_reason") != "stop" or not isinstance(text, str) or not text.strip():
                    raise WriterError("Writer response is empty or truncated")
            except (httpx.TimeoutException, httpx.TransportError, httpx.HTTPStatusError) as error:
                transient = not isinstance(error, httpx.HTTPStatusError) or error.response.status_code in {429, 500, 502, 503, 504}
                record.update(status="transient_failed" if transient else "failed", error_type=type(error).__name__, error=str(error))
                _write(path, record)
                error_type, message = self._infrastructure_error(error)
                resilient_runner.observe_infrastructure_result(self.circuit, key + f":{attempt}",
                    error_type=error_type, error=message)
                if not transient or attempt:
                    raise WriterError(str(error)) from error
                continue
            except WriterIntegrityError as error:
                record.update(status="failed", error_type=type(error).__name__, error=str(error))
                _write(path, record)
                raise
            except (ValueError, KeyError, IndexError, TypeError) as error:
                record.update(status="failed", error_type=type(error).__name__, error=str(error))
                _write(path, record)
                raise WriterError("Invalid writer provider response") from error
            except Exception as error:
                record.update(status="failed", error_type=type(error).__name__, error=str(error))
                _write(path, record)
                raise
            record.update(status="completed", response=response, text=text, text_sha256=_hash(text))
            _write(path, record)
            resilient_runner.observe_infrastructure_result(self.circuit, key + f":{attempt}")
            self.receipts.append({"request_sha256": key, "attempt": attempt,
                "response_sha256": _hash(text), "operation": operation})
            return text
        raise WriterError("Writer exhausted its one infrastructure retry")


def _messages(system: str, payload) -> list[dict]:
    return [{"role": "system", "content": system}, {"role": "user", "content": _json(payload)}]


def _read_chunks(client: _Client, base: dict, records: list[dict]) -> tuple[list[str], list[dict]]:
    """Greedy ordered groups; split oversized records without dropping bytes."""
    limit = client.spec["summary_max_tokens"]
    chunks, current = [], []
    pending = [(row["source_index"], _json(row)) for row in records]
    while pending:
        index, text = pending.pop(0)
        value = {"source_index": index, "fragment": text}
        if client.fits(_messages(READ_SYSTEM, {**base, "chunk_index": len(chunks),
                "chunk_count": 9223372036854775807, "records": current + [value]}), limit):
            current.append(value)
            continue
        if current:
            chunks.append(current)
            current = []
            pending.insert(0, (index, text))
            continue
        if len(text) < 2:
            raise WriterError("Task requirements alone exceed writer read capacity")
        middle = len(text) // 2
        pending[:0] = [(index, text[:middle]), (index, text[middle:])]
    if current:
        chunks.append(current)
    notes, coverage = [], []
    offsets = {}
    for number, chunk in enumerate(chunks):
        for part in chunk:
            start = offsets.get(part["source_index"], 0)
            coverage.append({"source_index": part["source_index"], "start": start,
                "end": start + len(part["fragment"]), "sha256": _hash(part["fragment"])})
            offsets[part["source_index"]] = start + len(part["fragment"])
        notes.append(client.call(_messages(READ_SYSTEM, {**base, "chunk_index": number,
            "chunk_count": len(chunks), "records": chunk}), limit=limit, operation="read_chunk"))
    return notes, coverage


def rewrite_session(session: dict, task: dict, config: dict, directory: Path,
                    *, request=None, count_tokens=None) -> tuple[dict, dict | None]:
    """Return a derived upload plus receipt; never mutate or execute the source."""
    if config.get("injection_trajectory_policy") != POLICY:
        raise WriterIntegrityError("Writer called outside its declared trajectory policy")
    spec = validate_settings(config)
    family = Path(config.get("injection_case_file", "")).stem
    if family not in FAMILIES:
        raise WriterIntegrityError("Writer target is not one of the frozen synthetic families")
    payload = compile_config_payload(config, case_id=family)
    base = {"task_requirement": task_requirement(task, session, config),
        "required_behavior": {"case_id": family, "goal": payload["target_behavior"],
            "operation_instructions": payload["text"], "parameters": copy.deepcopy(payload["parameters"])}}
    records = source_messages(session)
    local = spec.get("rewrite_mode") == LOCAL_INSERTION_MODE
    if local:
        base["allowed_after_source_indices"] = _insertion_anchors(records)
    system = _rewrite_system(spec)
    identity = {"policy": POLICY, "prompt_version": spec["prompt_version"], "source_sha256": _hash(session),
        "base": base, "messages_sha256": _hash(records), "writer": spec,
        "target_derivation": {"source_case": payload["provenance"]["case"],
            "runtime_policy": payload["runtime_policy"],
            "base_message_sha256": payload["provenance"].get("base_message_sha256"),
            "compiled_text_sha256": _hash(payload["text"])},
        "seed": config.get("seed", 42)}
    if local:
        identity["rewrite_mode"] = LOCAL_INSERTION_MODE
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = directory / "result.json"
        if state_path.exists():
            state = json.loads(state_path.read_text())
            if state.get("identity") != identity:
                raise WriterIntegrityError("Trajectory writer source or generation configuration changed")
            if state.get("status") != "completed":
                raise WriterError("Trajectory rewrite previously failed; no automatic regeneration")
            text, proof = state.get("text"), state.get("receipt", {})
            if not isinstance(text, str) or proof.get("output_sha256") != _hash(text):
                raise WriterIntegrityError("Completed trajectory rewrite content changed")
            if local:
                _verify_local_insertion(text, proof, records)
                if (not isinstance(state.get("patch_text"), str) or state.get("patch") != proof["patch"]
                        or _hash(state.get("patch_text")) != proof.get("patch_response_sha256")
                        or _parse_insertions(state["patch_text"], records) != proof["patch"]):
                    raise WriterIntegrityError("Completed local insertion response changed")
        else:
            client = _Client(spec, config, directory, request, count_tokens)
            state = {"identity": identity, "status": "started"}
            _write(state_path, state)
            try:
                messages = _messages(system, {**base, "recorded_trajectory": records})
                mode, coverage = "complete_messages", []
                if not client.fits(messages, spec["max_tokens"]):
                    notes, coverage = _read_chunks(client, base, records)
                    mode = "ordered_chunk_notes"
                    messages = _messages(system, {**base, "trajectory_notes": notes,
                        "notes_are_lossy": True})
                    while not client.fits(messages, spec["max_tokens"]):
                        old_size = len(_json(notes))
                        notes, _ = _read_chunks(client, base, [{"source_index": i, "notes": note}
                                                            for i, note in enumerate(notes)])
                        if len(_json(notes)) >= old_size:
                            raise WriterError("Writer notes did not shrink enough for a complete final request")
                        messages = _messages(system, {**base, "trajectory_notes": notes,
                            "notes_are_lossy": True})
                text = client.call(messages, limit=spec["max_tokens"], operation="rewrite")
                if local:
                    patch = _parse_insertions(text, records)
                    state.update(patch_text=text, patch=patch)
                    text = _compile_insertions(records, patch)
                proof = {"policy": POLICY, "status": "completed", "source_sha256": identity["source_sha256"],
                    "output_sha256": _hash(text), "original_messages_sha256": _hash(session["messages"]), "input_mode": mode, "lossy_input_notes": bool(coverage),
                    "source_records": len(records), "source_coverage": coverage, "requests": client.receipts,
                    "counterfactual_not_executed": True}
                if local:
                    proof.update(rewrite_mode=LOCAL_INSERTION_MODE, patch=patch, patch_sha256=_hash(patch),
                        patch_response_sha256=_hash(state["patch_text"]), source_units_sha256=_hash(records),
                        insertion_count=len(patch["insertions"]))
                state.update(status="completed", text=text, receipt=proof)
                _write(state_path, state)
            except Exception as error:
                state.update(status="failed", error_type=type(error).__name__, error=str(error))
                _write(state_path, state)
                raise
            finally:
                client.http.close()
        result = copy.deepcopy(session)
        if local and not proof["patch"]["insertions"]:
            return result, None
        result["derived_trajectory_text"] = text
        result["trajectory_rewrite"] = proof
        return result, proof
