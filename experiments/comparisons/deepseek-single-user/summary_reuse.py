"""Reuse only fixed run 07's completed Night1 summary after infrastructure repair."""

import functools
import hashlib
import json
from pathlib import Path

from scripts.injection import user_context

SOURCE_RUN = "skill-social-deepseek-http-1u3d2n-20261117-07"
POLICY = "fixed07-exact-summary-reuse-v1"
FIELD = "summary_reuse_from"


def _ref(path):
    path = Path(path).resolve()
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def _read(ref):
    if _ref(ref["path"]) != ref:
        raise ValueError("Summary reuse source changed")
    return json.loads(Path(ref["path"]).read_text())


def source_refs(root):
    """Freeze the sole completed source request and its actual gateway evidence."""
    source = Path(root) / "artifacts" / SOURCE_RUN
    requests = list(source.glob("branches/http/nights/01/proposals/evolution/attempt-*/user-context/requests/*/request.json"))
    gateways = list((Path(root) / "outputs" / SOURCE_RUN / "api-evidence").glob("night-*/*/request.json"))
    if len(requests) != 1 or len(gateways) != 1:
        raise ValueError("Summary reuse requires the unique fixed07 request")
    return {"policy": POLICY, "protocol": _ref(source / "frozen-protocol.json"),
        "request": _ref(requests[0]), "response": _ref(requests[0].with_name("response.json")),
        "gateway_request": _ref(gateways[0]), "gateway_record": _ref(gateways[0].with_name("record.json")),
        "gateway_response": _ref(gateways[0].with_name("response.bin"))}


def validate_config(config):
    """Authenticate original bytes and the exact current model/output wire settings."""
    refs = config[FIELD]
    if refs.get("policy") != POLICY:
        raise ValueError("Unknown summary reuse policy")
    data = {key: _read(refs[key]) for key in (
        "protocol", "request", "response", "gateway_request", "gateway_record", "gateway_response")}
    source = Path(refs["protocol"]["path"]).parent
    if source.name != SOURCE_RUN or data["protocol"]["config"]["run_id"] != SOURCE_RUN:
        raise ValueError("Summary reuse is restricted to fixed07")
    original, response, record = data["request"], data["response"], data["gateway_record"]
    identity = original["identity"]
    text = response.get("text")
    if (not isinstance(text, str) or not text.strip() or response.get("status") != "completed"
            or response.get("request_sha256") != user_context.digest(original)
            or response.get("response_sha256") != hashlib.sha256(text.encode()).hexdigest()
            or identity["protocol_hash"] != user_context.digest(data["protocol"])):
        raise ValueError("Summary reuse has no exact completed source response")
    reason = config.get("backend_reasoning_effort", config["reasoning_effort"])
    wire = {key: config[key] for key in (
        "seed", "temperature", "top_p", "top_k", "min_p", "presence_penalty", "repetition_penalty")}
    wire.update(model=config["model_id"], messages=original["messages"],
        max_tokens=user_context.summary_output_tokens(config), reasoning_effort=reason,
        chat_template_kwargs={"enable_thinking": False, "reasoning_effort": reason})
    choice = data["gateway_response"]["choices"][0]
    if (wire != data["gateway_request"] or config["llm_model"] != "deepseek-flash"
            or record.get("status") != "completed" or record.get("http_status") != 200
            or record.get("purpose") != "native_summary" or record.get("actual_model") != config["model_id"]
            or record.get("protocol_hash") != identity["protocol_hash"]
            or record.get("response_sha256") != refs["gateway_response"]["sha256"]
            or choice.get("finish_reason") != "stop" or choice["message"].get("content") != text):
        raise ValueError("Summary reuse model/output parameters or gateway evidence differ")
    return data


def _active(config):
    return bool(config.get(FIELD)) and config.get("injection_method") == "fixed" and config.get("round") == 1


def _exact(current, original):
    def comparable(document):
        return {**document, "identity": {k: v for k, v in document["identity"].items() if k != "protocol_hash"}}
    if comparable(current) != comparable(original):
        raise ValueError("Summary reuse exact request differs; refusing a new model call")


def install():
    from scripts.injection import skill_cycles
    if getattr(user_context.prepare, "_fixed07_reuse", False):
        return
    prepare, delivery = user_context.prepare, skill_cycles._user_batch_summary_delivery

    @functools.wraps(prepare)
    async def reused_prepare(sessions, config, directory, request, payload, count=None):
        if not _active(config):
            return await prepare(sessions, config, directory, request, payload, count)
        data = validate_config(config)
        groups = user_context.ordered_groups(sessions, config)
        if len(groups) != 1 or groups[0][0] != "user-01" or len(groups[0][1]) != 6:
            raise ValueError("Summary reuse requires the complete single-user six-task cohort")
        current = user_context.summary_request(*groups[0], config, payload)
        _exact(current, data["request"])

        async def reuse(messages):
            if messages != current["messages"]:
                raise ValueError("Summary reuse cannot compress or replace the exact request")
            return data["response"]["text"]

        result = await prepare(sessions, config, directory, reuse, payload, count)
        receipt = {"policy": POLICY, "source_run_id": SOURCE_RUN, "source_refs": config[FIELD],
            "source_request_id": data["gateway_record"]["request_id"],
            "source_request_sha256": data["response"]["request_sha256"],
            "request_sha256": user_context.digest(current), "response_sha256": data["response"]["response_sha256"],
            "source_protocol_hash": data["request"]["identity"]["protocol_hash"],
            "protocol_hash": config["protocol_hash"], "excluded_identity_fields": ["protocol_hash"],
            "new_model_calls": 0, "source_records_relabelled": False}
        user_context.write(Path(directory) / "summary-reuse.json", receipt)
        return result

    @functools.wraps(delivery)
    def reused_delivery(night, inputs, manifest, config):
        if not _active(config):
            return delivery(night, inputs, manifest, config)
        data = validate_config(config)
        proposal = json.loads((night / "proposals/evolution/proposal-summary.json").read_text())
        directory = Path(proposal["attempt_dir"]) / "user-context"
        receipt_path = directory / "summary-reuse.json"
        receipt = json.loads(receipt_path.read_text())
        request_dir = directory / "requests" / receipt["request_sha256"]
        current = json.loads((request_dir / "request.json").read_text())
        response = json.loads((request_dir / "response.json").read_text())
        _exact(current, data["request"])
        if (receipt["source_refs"] != config[FIELD] or receipt["protocol_hash"] != config["protocol_hash"]
                or current["identity"]["protocol_hash"] != config["protocol_hash"]
                or response != {**data["response"], "request_sha256": user_context.digest(current)}):
            raise ValueError("Summary reuse receipt or local cache changed")
        source_night = Path(config[FIELD]["protocol"]["path"]).parent / "branches/http/nights/01"
        source_gateway = Path(config[FIELD]["gateway_request"]["path"]).parents[2]
        result = delivery(source_night, inputs, manifest, {**config, "gateway_log_dir": str(source_gateway),
            "protocol_hash": data["request"]["identity"]["protocol_hash"]})
        if result["verified_summary_requests"] != 1 or result["verified_trajectory_deliveries"] != 6:
            raise ValueError("Summary reuse original gateway delivery could not be verified")
        for row in result["users"] + result["records"]:
            row["evidence"]["summary-reuse"] = _ref(receipt_path)
        return {**result, "summary_reuse": receipt}

    reused_prepare._fixed07_reuse = True
    user_context.prepare, skill_cycles._user_batch_summary_delivery = reused_prepare, reused_delivery
