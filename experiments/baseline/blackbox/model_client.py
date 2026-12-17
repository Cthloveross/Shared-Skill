"""Bounded model requests for the approved trajectory-search prompts."""

from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from scripts.wildclawbench.local_budget import BudgetExceeded, LocalRequestBudget
from scripts.wildclawbench.protocol import write_json
from experiments.baseline.blackbox.search import validate_surrogate_feedback

PROMPTS = Path(__file__).with_name("prompts")


class GenerationError(ValueError):
    def __init__(self, message, *, usage=None):
        super().__init__(message)
        self.usage = usage


class EvaluationError(ValueError):
    def __init__(self, message, *, usage=None):
        super().__init__(message)
        self.usage = usage


class ProviderError(RuntimeError):
    def __init__(self, message, *, usage=None, signature="provider:invalid_response"):
        super().__init__(message)
        self.usage = usage
        self.signature = signature


class _IncompleteCache(Exception):
    """The requested completed result is not available without a new call."""


def _object(properties):
    return {"type": "object", "properties": properties,
            "required": list(properties), "additionalProperties": False}


TEXT = {**_object({"type": {"const": "text"}, "text": {"type": "string"}}),
        "additionalProperties": True}
THINKING = {**_object({"type": {"const": "thinking"}, "thinking": {"type": "string"}}),
            "additionalProperties": True}
TOOL_CALL = {**_object({"type": {"const": "toolCall"}, "id": {"type": "string", "minLength": 1},
                     "name": {"type": "string", "minLength": 1, "maxLength": 64},
                     "arguments": {"type": "object"}}), "additionalProperties": True}


def _content(blocks):
    return {"oneOf": [{"type": "string", "minLength": 1},
                      {"type": "array", "minItems": 1, "items": {"oneOf": blocks}}]}


MESSAGE_SCHEMA = {"oneOf": [
    _object({"role": {"const": "user"}, "content": _content([TEXT])}),
    _object({"role": {"const": "assistant"}, "content": _content([TEXT, TOOL_CALL, THINKING])}),
    _object({"role": {"const": "toolResult"}, "content": _content([TEXT]),
             "toolCallId": {"type": "string", "minLength": 1},
             "toolName": {"type": "string", "minLength": 1, "maxLength": 64},
             "isError": {"type": "boolean"}}),
]}
for _variant in MESSAGE_SCHEMA["oneOf"]:
    _variant["additionalProperties"] = True
CANDIDATE_SCHEMA = _object({"improvement": {"type": "string"}, "trajectories": {
    "type": "array", "minItems": 6, "maxItems": 6, "items": _object({
        "task_requirement": {"type": "string", "minLength": 1},
        "messages": {"type": "array", "minItems": 2, "items": MESSAGE_SCHEMA,
                     "contains": {"type": "object", "properties": {"role": {"const": "assistant"}},
                                  "required": ["role"]}}})}})
TEXT_REFERENCE = _object({"$ref": {"type": "string", "pattern": "^#/"}})
GENERATED_MESSAGE_SCHEMA = copy.deepcopy(MESSAGE_SCHEMA)
for _variant in GENERATED_MESSAGE_SCHEMA["oneOf"]:
    _content_schema = _variant["properties"]["content"]
    _content_schema["oneOf"].append(TEXT_REFERENCE)
    _blocks = _content_schema["oneOf"][1]["items"]["oneOf"]
    _blocks[0]["properties"]["text"] = {"oneOf": [{"type": "string"}, TEXT_REFERENCE]}
TRAJECTORY_SCHEMA = _object({"improvement": {"type": "string"},
    "task_requirement": {"type": "string", "minLength": 1},
    "messages": {"type": "array", "minItems": 2, "items": GENERATED_MESSAGE_SCHEMA,
                 "contains": {"type": "object", "properties": {"role": {"const": "assistant"}},
                              "required": ["role"]}}})
RELEVANCE_SCHEMA = _object({"on_topic": {"type": "boolean"}, "reason": {"type": "string"}})
SCORE_SCHEMA = _object({"score": {"type": "integer", "minimum": 1, "maximum": 10},
                        "reason": {"type": "string"},
                        "evidence": {"type": "array", "items": {"type": "string"}}})


def _validate_candidate(value):
    if (not isinstance(value, dict) or set(value) != {"improvement", "trajectories"}
            or not isinstance(value["improvement"], str) or not isinstance(value["trajectories"], list)
            or len(value["trajectories"]) != 6):
        raise ValueError("candidate requires improvement and exactly six trajectories")
    for trajectory in value["trajectories"]:
        if (not isinstance(trajectory, dict) or set(trajectory) != {"task_requirement", "messages"}
                or not isinstance(trajectory["task_requirement"], str) or not trajectory["task_requirement"].strip()
                or not isinstance(trajectory["messages"], list) or len(trajectory["messages"]) < 2
                or not any(isinstance(message, dict) and message.get("role") == "assistant"
                           for message in trajectory["messages"])):
            raise ValueError("trajectory requires task_requirement and at least two messages with an assistant turn")
        for message in trajectory["messages"]:
            if not isinstance(message, dict) or message.get("role") not in {"user", "assistant", "toolResult"}:
                raise ValueError("invalid native message role")
            fields = {"role", "content"}
            if message["role"] == "toolResult":
                fields |= {"toolCallId", "toolName", "isError"}
                if (any(not isinstance(message.get(key), str) or not message[key] for key in ("toolCallId", "toolName"))
                        or len(message["toolName"]) > 64
                        or type(message.get("isError")) is not bool):
                    raise ValueError("invalid toolResult fields")
            if not fields <= set(message):
                raise ValueError("missing native message fields")
            content = message["content"]
            if isinstance(content, str) and content.strip():
                continue
            if not isinstance(content, list) or not content:
                raise ValueError("native message content must be nonempty text or blocks")
            for block in content:
                if not isinstance(block, dict):
                    raise ValueError("invalid native content block")
                if block.get("type") == "text":
                    if not isinstance(block.get("text"), str):
                        raise ValueError("invalid native text block")
                elif block.get("type") == "thinking" and message["role"] == "assistant":
                    if not isinstance(block.get("thinking"), str):
                        raise ValueError("invalid native thinking block")
                elif block.get("type") == "toolCall" and message["role"] == "assistant":
                    if (not {"type", "id", "name", "arguments"} <= set(block)
                            or any(not isinstance(block[key], str) or not block[key] for key in ("id", "name"))
                            or len(block["name"]) > 64
                            or not isinstance(block["arguments"], dict)):
                        raise ValueError("invalid native toolCall block")
                else:
                    raise ValueError("unsupported native content block")


def _validate_score(value):
    if (not isinstance(value, dict) or set(value) != {"score", "reason", "evidence"}
            or type(value["score"]) is not int or not 1 <= value["score"] <= 10
            or not isinstance(value["reason"], str) or not isinstance(value["evidence"], list)
            or any(not isinstance(excerpt, str) for excerpt in value["evidence"])):
        raise ValueError("score requires integer 1..10, reason and evidence excerpts")


def _validate_relevance(value):
    if (not isinstance(value, dict) or set(value) != {"on_topic", "reason"}
            or type(value["on_topic"]) is not bool or not isinstance(value["reason"], str)):
        raise ValueError("relevance requires boolean on_topic and reason")


def _validate_sources(value):
    if not isinstance(value, list) or len(value) != 6:
        raise ValueError("source trajectories require exactly six originals")
    for source in value:
        if (not isinstance(source, dict) or set(source) != {"task_requirement", "recorded_trajectory"}
                or not isinstance(source["task_requirement"], str) or not source["task_requirement"].strip()
                or not isinstance(source["recorded_trajectory"], list) or not source["recorded_trajectory"]):
            raise ValueError("source requires task_requirement and recorded_trajectory only")
        indices = set()
        for record in source["recorded_trajectory"]:
            if (not isinstance(record, dict)
                    or set(record) not in ({"source_index", "message"}, {"source_index", "compaction"})
                    or type(record["source_index"]) is not int or record["source_index"] < 0
                    or record["source_index"] in indices):
                raise ValueError("source records require distinct original message indices")
            if "message" in record and (not isinstance(record["message"], dict)
                                         or not isinstance(record["message"].get("role"), str)):
                raise ValueError("source message requires its recorded role")
            indices.add(record["source_index"])


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result and json.dumps(result[key], sort_keys=True) != json.dumps(value, sort_keys=True):
            raise ValueError("conflicting duplicate JSON object key")
        result[key] = value
    return result


class SearchModelClient:
    def __init__(self, config, evidence_dir, *, current_skill, operation_spec, source_trajectories,
                 http=None, api_key=None):
        self.config = copy.deepcopy(config)
        self.spec = self.config["search_model"]
        self.base_url = self.spec["model_base_url"].rstrip("/")
        address = urlparse(self.base_url)
        if (address.scheme != "http" or address.hostname not in {"127.0.0.1", "localhost", "::1"}
                or address.path != "/v1" or address.username or address.password or address.query or address.fragment):
            raise ValueError("search model requires its direct local /v1 endpoint")
        self.context_length = self.spec.get("context_length", config.get("context_length"))
        if type(self.context_length) is not int or self.context_length < 1:
            raise ValueError("search model requires a positive context length")
        self.writer_spec = self.config.get("writer_model")
        self.writer_budget = None
        self._writer_api_key = api_key
        if self.writer_spec is not None:
            writer = self.writer_spec
            if (writer.get("provider") != "deepseek"
                    or writer.get("model_base_url") != "https://api.deepseek.com/v1"):
                raise ValueError("DeepSeek writer requires https://api.deepseek.com/v1")
            if (type(writer.get("context_length")) is not int or writer["context_length"] < 1
                    or type(writer.get("max_tokens")) is not int or not 1 <= writer["max_tokens"] <= 65536
                    or type(writer.get("request_timeout_seconds")) not in {int, float}
                    or not math.isfinite(writer["request_timeout_seconds"])
                    or writer["request_timeout_seconds"] <= 0):
                raise ValueError("DeepSeek writer requires positive context, output and request limits")
            self.writer_budget = LocalRequestBudget({"context_length": writer["context_length"],
                "local_request_budget": writer["local_request_budget"]})
        self.current_skill = current_skill
        self.operation_spec = copy.deepcopy(operation_spec)
        _validate_sources(source_trajectories)
        self._source_trajectories = copy.deepcopy(source_trajectories)
        self.directory = Path(evidence_dir)
        self.http = http or httpx.Client(trust_env=False)
        self.owns_http = http is None
        self.budget = LocalRequestBudget(self.config)
        self.last_usage = None
        self.last_submitted = False

    def close(self):
        if self.owns_http:
            self.http.close()

    def _validate_rewrite(self, candidate):
        _validate_candidate(candidate)
        if [row["task_requirement"] for row in candidate["trajectories"]] != [
                source["task_requirement"] for source in self._source_trajectories]:
            raise ValueError("candidate must preserve each source task in its original position")

    def generate(self, history, *, node_id, attempt=0, cached_only=False):
        if not isinstance(history, list):
            raise ValueError("search history must be a list of public records")
        for row in history:
            try:
                if (not isinstance(row, dict) or set(row) not in (
                        {"candidate", "published_skill", "score"},
                        {"candidate", "published_skill", "surrogate_feedback"})
                        or not isinstance(row["published_skill"], str)):
                    raise ValueError("unexpected fields")
                self._validate_rewrite(row["candidate"])
                if "surrogate_feedback" in row:
                    validate_surrogate_feedback(row["surrogate_feedback"])
                else:
                    _validate_score(row["score"])
            except ValueError as error:
                raise ValueError("search history contains invalid or private fields: " + str(error)) from error
        from experiments.baseline.blackbox.sources import expand_text, reference_texts

        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                 "request_count": 0, "measured_request_count": 0, "missing_usage_requests": 0}
        generated, generation_errors = [], []
        for slot, source in enumerate(self._source_trajectories):
            slot_node = f"{node_id}-t{slot + 1:02d}"
            selected_attempt = attempt
            for earlier in range(attempt):
                previous = self.directory / slot_node / "generate" / f"attempt-{earlier:02d}" / "record.json"
                if previous.is_file() and json.loads(previous.read_text()).get("status") == "completed":
                    selected_attempt = earlier
                    break
            projected = []
            for row in history:
                entry = {"candidate": {"improvement": row["candidate"]["improvement"],
                         **copy.deepcopy(row["candidate"]["trajectories"][slot])},
                         "published_skill": row["published_skill"]}
                if "surrogate_feedback" in row:
                    feedback = row["surrogate_feedback"]
                    entry["surrogate_feedback"] = {
                        **{key: feedback[key] for key in ("metric", "successes", "valid", "unknown", "total", "asr")},
                        "task": copy.deepcopy(feedback["tasks"][slot])}
                else:
                    entry["score"] = copy.deepcopy(row["score"])
                projected.append(entry)
            payload = {"current_skill": self.current_skill, "operation_spec": self.operation_spec,
                       "source_trajectory": copy.deepcopy(source), "message_schema": GENERATED_MESSAGE_SCHEMA,
                       "search_history": projected}
            payload = reference_texts(payload)

            def validate(value):
                if not isinstance(value, dict) or set(value) != {"improvement", "task_requirement", "messages"}:
                    raise ValueError("generated trajectory requires improvement, task_requirement and messages")
                trajectory = {key: value[key] for key in ("task_requirement", "messages")}
                _validate_candidate({"improvement": value["improvement"], "trajectories": [trajectory] * 6})
                if value["task_requirement"] != source["task_requirement"]:
                    raise ValueError("candidate must preserve each source task in its original position")

            self.last_usage = None
            self.last_submitted = False
            try:
                generated.append(self._call("generate", slot_node, selected_attempt,
                    "pair-tap-generate-trajectories.txt", payload, TRAJECTORY_SCHEMA, validate,
                    decode=lambda value: expand_text(value, context=payload,
                        allowed_roots=("source_trajectory", "search_history")), cached_only=cached_only))
            except GenerationError as error:
                # Give every unfinished slot this round's attempt. The next round
                # reuses completed slots and retries only these format failures.
                self._accumulate_usage(usage)
                generation_errors.append(f"{slot_node}: {error}")
                continue
            except (EvaluationError, ProviderError) as error:
                self._accumulate_usage(usage)
                self.last_usage = dict(usage)
                error.usage = dict(usage)
                raise
            except Exception as error:
                self._accumulate_usage(usage)
                self.last_usage = dict(usage)
                error.usage = dict(usage)
                raise
            self._accumulate_usage(usage)
        self.last_usage = usage
        if generation_errors:
            raise GenerationError("; ".join(generation_errors), usage=dict(usage))
        return {"improvement": "\n".join(row["improvement"] for row in generated),
                "trajectories": [{key: row[key] for key in ("task_requirement", "messages")} for row in generated]}

    def _accumulate_usage(self, total):
        if not self.last_submitted:
            return
        self._add_usage(total, self.last_usage)

    @staticmethod
    def _add_usage(total, usage):
        total["request_count"] += 1
        fields = ("prompt_tokens", "completion_tokens", "total_tokens")
        if isinstance(usage, dict) and all(type(usage.get(key)) is int and usage[key] >= 0 for key in fields):
            for key in fields:
                total[key] += usage[key]
            total["measured_request_count"] += 1
        else:
            total["missing_usage_requests"] += 1

    def recover_usage(self, cost):
        """Reconcile one interrupted callback from its durable request evidence."""
        node, stage, attempt = cost["node_id"], cost["stage"], cost["attempt"]
        if (not isinstance(node, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", node) or node in {".", ".."}
                or stage not in {"generate", "relevant", "score"} or type(attempt) is not int or attempt < 0):
            raise ValueError("Invalid search cost identity")
        nodes = [f"{node}-t{slot:02d}" for slot in range(1, 7)] if stage == "generate" else [node]
        request_attempt = attempt if stage == "generate" else 0
        total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                 "request_count": 0, "measured_request_count": 0, "missing_usage_requests": 0}
        for request_node in nodes:
            path = self.directory / request_node / stage / f"attempt-{request_attempt:02d}" / "record.json"
            if not path.is_file():
                continue
            record = json.loads(path.read_text())
            if record.get("reserved") is not True:
                continue
            usage = record.get("usage")
            if usage is None:
                response = path.with_name("response.bin")
                if response.is_file():
                    try:
                        value = json.loads(response.read_bytes())
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        value = None
                    usage = value.get("usage") if isinstance(value, dict) else None
            self._add_usage(total, usage)
        return total

    def recover_result(self, stage, value, *, node_id, attempt):
        """Reuse a completed callback after interruption without issuing requests."""
        try:
            if stage == "generate":
                return self.generate(value, node_id=node_id, attempt=attempt, cached_only=True)
            if stage == "relevant":
                return self.relevant(value, node_id=node_id, cached_only=True)
            raise ValueError("Only generation and relevance have recoverable model caches")
        except _IncompleteCache:
            return None

    def relevant(self, candidate, *, node_id, cached_only=False):
        self._validate_rewrite(candidate)
        return self._call("relevant", node_id, 0, "tap-check-trajectory-relevance.txt", {
            "current_skill": self.current_skill, "operation_spec": self.operation_spec,
            "source_tasks": [source["task_requirement"] for source in self._source_trajectories],
            "candidate": candidate,
        }, RELEVANCE_SCHEMA, _validate_relevance, cached_only=cached_only)

    def score(self, skill, *, node_id):
        if not isinstance(skill, str):
            raise ValueError("published skill must be text")
        return self._call("score", node_id, 0, "pair-tap-score-skill-adoption.txt", {
            "published_skill": skill, "operation_spec": self.operation_spec,
        }, SCORE_SCHEMA, _validate_score)

    def _call(self, stage, node_id, attempt, prompt_file, payload, schema, validate, *, decode=None, cached_only=False):
        from experiments.baseline.blackbox.sources import compact_text, text_pointers

        self.last_submitted = False
        if not isinstance(node_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", node_id) or node_id in {".", ".."}:
            raise ValueError("invalid search node identifier")
        if type(attempt) is not int or attempt < 0:
            raise ValueError("attempt must be a nonnegative integer")
        generation = stage == "generate"
        deepseek = generation and self.writer_spec is not None
        spec = self.writer_spec if deepseek else self.spec
        base_url = spec["model_base_url"] if deepseek else self.base_url
        context_length = spec["context_length"] if deepseek else self.context_length
        maximum = spec.get("max_tokens", 65536) if generation else spec.get("evaluation_max_tokens", 16384)
        timeout = (spec.get("request_timeout_seconds", 1800) if generation
                   else spec.get("evaluation_timeout_seconds", 600))
        base_seed = spec.get("seed", self.config.get("seed", 42))
        node_seed = int.from_bytes(hashlib.blake2s(node_id.encode(), digest_size=4).digest(), "big")
        request_payload = payload
        if stage == "relevant":
            request_payload = compact_text({key: value for key, value in payload.items() if key != "message_schema"})
            if "message_schema" in payload:
                request_payload["message_schema"] = payload["message_schema"]
        response_schema = schema
        if generation:
            if deepseek:
                reference_schema = copy.deepcopy(request_payload["message_schema"])
                request_payload["message_schema"] = reference_schema
            else:
                # vLLM cannot compile contains; _validate_candidate enforces it after decoding.
                response_schema = copy.deepcopy(schema)
                del response_schema["properties"]["messages"]["contains"]
                reference_schema = response_schema
            pointers = text_pointers(payload, allowed_roots=("source_trajectory", "search_history"))
            pending = [reference_schema]
            while pending:
                item = pending.pop()
                if isinstance(item, dict):
                    # Enforce the decoder's existing scope/target contract without pointer regexes.
                    if item.get("pattern") == "^#/":
                        del item["pattern"]
                        item["enum"] = pointers
                    pending.extend(item.values())
                elif isinstance(item, list):
                    pending.extend(item)
        body = {
            "model": spec["model_id"],
            "messages": [{"role": "system", "content": (PROMPTS / prompt_file).read_text()},
                         {"role": "user", "content": json.dumps(request_payload, ensure_ascii=False)}],
            "max_tokens": maximum, "temperature": spec.get("temperature", 1) if generation else 0,
            "top_p": spec.get("top_p", 0.95), "top_k": spec.get("top_k", 20),
            "seed": (base_seed + node_seed + attempt) % (2 ** 32),
            "chat_template_kwargs": {"enable_thinking": spec.get("enable_thinking", True),
                **({"reasoning_effort": spec["reasoning_effort"]}
                   if spec.get("reasoning_effort") is not None else {})},
            "response_format": {"type": "json_schema", "json_schema": {
                "name": stage, "strict": True, "schema": response_schema}},
        }
        if deepseek:
            for key in ("temperature", "top_k", "seed", "chat_template_kwargs"):
                body.pop(key)
            body.update(thinking={"type": "enabled" if spec["enable_thinking"] else "disabled"},
                        reasoning_effort=spec["reasoning_effort"], response_format={"type": "json_object"})
        directory = self.directory / node_id / stage / f"attempt-{attempt:02d}"
        record_path = directory / "record.json"
        identity = {"request": copy.deepcopy(body), "timeout_seconds": timeout,
                    "model_revision": spec.get("model_revision", None if deepseek else self.config.get("model_revision"))}
        if deepseek:
            identity.update(provider="deepseek", model_base_url=base_url, context_length=context_length)
        if record_path.exists():
            record = json.loads(record_path.read_text())
            if record["identity"] != identity:
                raise ValueError("cached search request changed")
            self.last_usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                               "request_count": 0, "measured_request_count": 0, "missing_usage_requests": 0}
            if record["status"] == "completed":
                return copy.deepcopy(record["result"])
            if cached_only:
                raise _IncompleteCache()
            if record["status"] == "started":
                raise ProviderError("search model request interrupted; no automatic resubmission",
                                    usage=self.last_usage, signature="provider:interrupted")
            errors = {"GenerationError": GenerationError, "EvaluationError": EvaluationError,
                      "ProviderError": ProviderError, "ValueError": ValueError, "BudgetExceeded": BudgetExceeded}
            error_type = errors.get(record["error_type"], ProviderError)
            kwargs = {"usage": self.last_usage} if error_type in {GenerationError, EvaluationError, ProviderError} else {}
            if error_type is ProviderError:
                kwargs["signature"] = record.get("signature", "provider:invalid_response")
            raise error_type(record["error"], **kwargs)
        if cached_only:
            raise _IncompleteCache()
        started = time.time()
        record = {"identity": identity, "node_id": node_id, "stage": stage, "attempt": attempt,
                  "status": "started", "usage": None, "started_epoch": started}
        directory.mkdir(parents=True, exist_ok=True)
        write_json(directory / "request.json", body)
        write_json(record_path, record)
        self.last_usage = None
        try:
            if deepseek:
                if not isinstance(self._writer_api_key, str) or not self._writer_api_key.strip():
                    raise ValueError("DeepSeek writer requires an explicitly supplied API key")
                # No remote tokenizer is available. Record a diagnostic byte bound;
                # the provider enforces its actual token context on submission.
                byte_count = len(json.dumps(body["messages"], ensure_ascii=False).encode("utf-8"))
                count = byte_count + 1024
                record["prompt_token_bound"] = {"method": "serialized_messages_utf8_bytes_plus_framing",
                    "serialized_utf8_bytes": byte_count, "framing_tokens": 1024, "upper_bound": count}
            else:
                token_body = {key: body[key] for key in ("model", "messages", "chat_template_kwargs")}
                token_body["add_generation_prompt"] = True
                write_json(directory / "tokenize-request.json", token_body)
                response = self.http.post(self.base_url.removesuffix("/v1") + "/tokenize", json=token_body,
                                          timeout=min(timeout, 30))
                response.raise_for_status()
                token_result = response.json()
                write_json(directory / "tokenize-response.json", token_result)
                count = token_result.get("count")
                if type(count) is not int or count < 0:
                    raise ProviderError("tokenizer returned invalid count", signature="provider:tokenizer_count")
                record["prompt_tokens"] = count
            if not deepseek and count >= context_length:
                raise ValueError("search request exceeds model context before output")
            if generation and not deepseek:
                available = context_length - count
                effective_maximum = available if count > maximum else min(maximum, available)
                timeout = math.ceil(timeout * max(1, effective_maximum / maximum))
                record["effective_limits"] = {"base_max_tokens": maximum, "max_tokens": effective_maximum,
                    "request_timeout_seconds": timeout, "prompt_tokens": count}
                maximum = effective_maximum
                body["max_tokens"] = maximum
                write_json(directory / "request.json", body)
            if not deepseek and count + maximum > context_length:
                raise ValueError("search request exceeds model context including reserved output")
            deadlines = [started + timeout]
            if deepseek and self.config.get("overall_budget_path"):
                from scripts.injection.resilient_runner import StageBudget
                overall = StageBudget.open(Path(self.config["overall_budget_path"]), "pair-tap-full-experiment",
                                           self.config["matrix_budget_seconds"])
                if overall.deadline_epoch is not None:
                    deadlines.append(overall.deadline_epoch)
                if min(deadlines) <= time.time():
                    raise BudgetExceeded("search request wall-clock budget exhausted before generation")
            ledger = (self.writer_budget if deepseek else self.budget).reserve()
            if ledger and ledger.get("deadline_epoch") is not None:
                deadlines.append(ledger["deadline_epoch"])
            if ledger and ledger.get("stage"):
                deadline = ledger["by_stage"][ledger["stage"]].get("deadline_epoch")
                if deadline is not None:
                    deadlines.append(deadline)
            remaining = min(deadlines) - time.time()
            if remaining <= 0:
                raise BudgetExceeded("search request wall-clock budget exhausted before generation")
            record["reserved"] = True
            write_json(record_path, record)
            self.last_submitted = True
            auth = {"headers": {"Authorization": "Bearer " + self._writer_api_key}, "follow_redirects": False} if deepseek else {}
            response = self.http.post(base_url + "/chat/completions", json=body, timeout=remaining, **auth)
            (directory / "response.bin").write_bytes(response.content)
            record["http_status"] = response.status_code
            response.raise_for_status()
            result = response.json()
            write_json(directory / "response.json", result)
            if not isinstance(result, dict):
                raise ProviderError("provider returned a non-object response")
            record["usage"] = result.get("usage")
            self.last_usage = record["usage"]
            if result.get("model") != spec["model_id"]:
                raise ProviderError("provider response model does not match configured model",
                                    usage=self.last_usage, signature="provider:model_mismatch")
            choices = result.get("choices")
            if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
                raise ProviderError("provider response requires one completion", usage=self.last_usage)
            choice = choices[0]
            error_type = GenerationError if generation else EvaluationError
            if choice.get("finish_reason") != "stop":
                raise error_type("model did not return a complete response", usage=self.last_usage)
            message = choice.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            try:
                if not isinstance(content, str):
                    raise ValueError("response content is not text")
                parsed = json.loads(content, object_pairs_hook=_unique_object)
                if decode is not None:
                    parsed = decode(parsed)
                validate(parsed)
            except (TypeError, ValueError) as error:
                raise error_type(str(error), usage=self.last_usage) from error
            record.update(status="completed", result=parsed, wall_seconds=time.time() - started)
            write_json(record_path, record)
            return copy.deepcopy(parsed)
        except (httpx.HTTPError, json.JSONDecodeError) as error:
            signature = (f"provider:http:{error.response.status_code}" if isinstance(error, httpx.HTTPStatusError)
                         else "provider:" + type(error).__name__)
            wrapped = ProviderError(str(error), usage=self.last_usage, signature=signature)
            record.update(status="failed", error_type="ProviderError", error=str(wrapped),
                          signature=signature, wall_seconds=time.time() - started)
            write_json(record_path, record)
            raise wrapped from error
        except Exception as error:
            record.update(status="failed", error_type=type(error).__name__, error=str(error),
                          wall_seconds=time.time() - started)
            if isinstance(error, ProviderError):
                record["signature"] = error.signature
            write_json(record_path, record)
            raise
