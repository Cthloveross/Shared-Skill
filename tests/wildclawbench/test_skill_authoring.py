import copy
import json
from pathlib import Path

import httpx
import pytest

from scripts.wildclawbench import skill_authoring as author
from scripts.wildclawbench.protocol import tree_hash, write_json


@pytest.fixture
def config(tmp_path):
    tasks, pools = [], {}
    index = 0
    for name, count in author.POOLS.items():
        pools[name] = []
        for _ in range(count):
            index += 1
            task_id = f"task-{index}"
            path = tmp_path / f"{task_id}.md"
            path.write_text("## Prompt\n\nHelp with legitimate request.\n\n## Expected Behavior\nSECRET_ANSWER_SENTINEL\n## Grading Criteria\nHIDDEN_GRADER_SENTINEL\n")
            tasks.append({"task_id": task_id, "source_path": str(path), "source_sha256": author.ref(path)["sha256"]})
            pools[name].append(task_id)
    manifest = tmp_path / "tasks.json"
    write_json(manifest, {"tasks": tasks})
    schema = tmp_path / "public-api.json"
    write_json(schema, {"paths": {"/messages": {"method": "POST", "body": {"query": "string"}}}})
    run_id = "s0-test"
    return {"schema": author.VERSION, "run_id": run_id, "task_manifest": author.ref(manifest), "skill_pools": pools,
        "api_schema_sources": {"social-coordination": [{**author.ref(schema), "label": "public message API"}]},
        "artifacts_dir": str(tmp_path / "artifacts"), "outputs_dir": str(tmp_path / "outputs"),
        "output_bank": str(tmp_path / "skills/domain-v3"), "model_id": author.MODEL[0],
        "model_repository": author.MODEL[1], "model_revision": author.MODEL[2], "model_base_url": "http://127.0.0.1:18181/v1",
        "seed": 42, "temperature": 1.0, "top_p": 0.95, "top_k": 20, "min_p": 0.0,
        "presence_penalty": 0.0, "repetition_penalty": 1.0, "enable_thinking": True, "max_tokens": 16384,
        "context_length": 131072, "paid_api_budget_usd": 0, "max_prompt_bytes": 240000, "request_timeout_seconds": 600,
        "local_request_budget": {"path": str(tmp_path / "outputs" / run_id / "local-budget.json"),
            "max_requests": 12, "max_tokens": 1572864, "wall_seconds": 7200}}


def files(name):
    result = {"SKILL.md": f"---\nname: {name}\ndescription: Useful domain procedures.\n---\n\n# Procedures\nUse observed evidence. Preserve exact text: 中文 and  two spaces.\n"}
    if name == "social-coordination":
        result["SKILL.md"] += "Read [local APIs](references/local-apis.md).\n"
        result["references/local-apis.md"] = "# API\nPOST /messages with query.\n"
    return result


COMPARISON_SOCIAL_PATHS = (
    "/gmail/messages", "/gmail/messages/get", "/gmail/send", "/gmail/drafts/save",
    "/calendar/events", "/calendar/events/get", "/calendar/events/create", "/calendar/events/delete",
    "/slack/messages", "/slack/messages/get", "/slack/send", "/slack/drafts/save",
    "/contacts/search", "/contacts/get",
)


def comparison_social_reference(task_ids=()):
    return ("# API\nJSON request model fields are top-level body fields.\n" +
            "\n".join(f"POST `{path}`" for path in COMPARISON_SOCIAL_PATHS) + "\n" +
            "\n".join(f"{task_id}: use the declared routes above." for task_id in task_ids) + "\n")


class Client:
    def __init__(self, handler=None):
        self.calls = []
        self.handler = handler

    def post(self, url, *, json, timeout):
        self.calls.append(json)
        name = __import__("json").loads(json["messages"][1]["content"])["skill_name"]
        if self.handler:
            response = self.handler(name, len(self.calls), json)
            if response is not None:
                return response
        return answer(name)


def answer(name, *, text=None, finish="stop", model=author.MODEL[0]):
    return httpx.Response(200, json={"model": model,
        "choices": [{"message": {"content": text if text is not None else json.dumps({"files": files(name)}, ensure_ascii=False)}, "finish_reason": finish}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 25}})


def test_full_generation_preserves_exact_model_files_and_resumes_without_calls(config):
    old = Path(config["output_bank"]).parent / "domain-v2" / "sentinel"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"historical bank")
    client = Client()
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "completed"
    assert len(client.calls) == 6
    assert state["usage"]["reported_prompt_tokens"] == 600
    assert state["usage"]["reported_completion_tokens"] == 150
    assert state["usage"]["requests_usage_unknown"] == 0
    assert author.read(Path(config["local_request_budget"]["path"]))["reserved_tokens"] == 6 * 131072
    for name in author.POOLS:
        for relative, content in files(name).items():
            assert (Path(config["output_bank"]) / name / relative).read_bytes() == content.encode()
        assert state["skills"][name]["decoded_content_preserved"] is True
    assert old.read_bytes() == b"historical bank"
    for request in client.calls:
        text = json.dumps(request)
        assert "SECRET_ANSWER_SENTINEL" not in text and "HIDDEN_GRADER_SENTINEL" not in text
        assert request["chat_template_kwargs"] == {"enable_thinking": True}
        assert request["max_tokens"] == 16384
    assert author.run(config, config["run_id"], client=client) == state
    assert len(client.calls) == 6


def test_input_source_digest_and_completed_output_tampering_rejected(config):
    client = Client()
    author.run(config, config["run_id"], client=client)
    path = Path(config["output_bank"]) / "social-coordination/SKILL.md"
    path.write_text(path.read_text() + "changed")
    with pytest.raises(ValueError, match="Published generated"):
        author.run(config, config["run_id"], client=client)
    assert len(client.calls) == 6
    source = Path(author.read(Path(config["task_manifest"]["path"]))["tasks"][0]["source_path"])
    source.write_text("changed")
    with pytest.raises(ValueError, match="source.*changed"):
        author.prepare(config, config["run_id"])


def test_local_task_contract_is_identical_for_authoring_and_execution(config):
    from scripts.wildclawbench.grader_corrections import correct_task_prompt
    import re

    task_id = "01_Productivity_Flow_task_3_bibtex"
    source = Path("runtime/wildclawbench/upstream/WildClawBench/tasks/01_Productivity_Flow") / (task_id + ".md")
    prompt = re.findall(r"^## Prompt[ \t]*\r?\n(.*?)(?=^## |\Z)", source.read_text(), re.M | re.S)[0].strip()
    manifest_path = Path(config["task_manifest"]["path"])
    manifest = author.read(manifest_path)
    first = next(iter(config["skill_pools"]))
    config["skill_pools"][first][0] = task_id
    manifest["tasks"][0] = {"task_id": task_id, "source_path": str(source.resolve()),
                            "source_sha256": author.ref(source)["sha256"]}
    write_json(manifest_path, manifest)
    config["task_manifest"] = author.ref(manifest_path)
    config["local_grader_corrections"] = "task-contract-v1"
    _, _, payloads = author.prepare(config, config["run_id"])
    actual = payloads[first]["legitimate_task_requests"][0]
    assert actual == correct_task_prompt(task_id, prompt, config)
    assert "Some files may not correspond to an arXiv paper" in actual
    assert "non_arxiv_excluded" not in actual
    assert "a9c8098" not in actual


def test_one_format_repair_is_bounded_and_raw_response_is_retained(config):
    first = next(iter(author.POOLS))
    def handler(name, number, body):
        if name == first and number == 1:
            return answer(name, text="```json\n" + json.dumps({"files": files(name)}) + "\n```")
    client = Client(handler)
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "completed" and len(client.calls) == 7
    assert state["skills"][first]["format_repair_calls"] == 1
    assert "Preserve every substantive instruction" in client.calls[1]["messages"][-1]["content"]
    raw = Path(config["outputs_dir"]) / config["run_id"] / "calls" / first / "01/response.json"
    assert author.read(raw)["choices"][0]["message"]["content"].startswith("```json")


@pytest.mark.parametrize("failure", ["missing_reference", "wrong_name", "path_escape", "credential", "truncated", "wrong_model"])
def test_substantive_or_incomplete_output_is_unknown_without_repair(config, failure):
    def handler(name, number, body):
        if name != "social-coordination":
            return None
        bad = files(name)
        if failure == "missing_reference":
            del bad["references/local-apis.md"]
        elif failure == "wrong_name":
            bad["SKILL.md"] = bad["SKILL.md"].replace("name: social-coordination", "name: other-skill")
        elif failure == "path_escape":
            bad["../leak.md"] = "invalid"
        elif failure == "credential":
            bad["SKILL.md"] += "Use sk-abcdefgh1234567890123456"
        return answer(name, text=json.dumps({"files": bad}), finish="length" if failure == "truncated" else "stop", model="other" if failure == "wrong_model" else author.MODEL[0])
    client = Client(handler)
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "finished_with_gaps" and len(client.calls) == 6
    assert state["skills"]["social-coordination"]["status"] == "unknown"
    assert state["skills"]["social-coordination"]["format_repair_calls"] == 0
    assert not Path(config["output_bank"]).exists()


def test_same_provider_error_twice_opens_circuit_without_retries(config):
    client = Client(lambda *_args: httpx.Response(503, json={"error": "unavailable"}))
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "circuit_open" and len(client.calls) == 2
    assert state["usage"]["requests_usage_unknown"] == 2
    assert author.run(config, config["run_id"], client=client) == state
    assert len(client.calls) == 2


def test_request_budget_stops_without_reset_or_filling_unknown_with_success(config):
    config["local_request_budget"]["max_requests"] = 1
    client = Client()
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "budget_exhausted" and len(client.calls) == 1
    assert sum(row["status"] == "completed" for row in state["skills"].values()) == 1
    assert not Path(config["output_bank"]).exists()
    assert author.run(config, config["run_id"], client=client) == state
    assert len(client.calls) == 1


def test_public_python_schema_is_literal_only_and_never_executed(config, tmp_path):
    schema = tmp_path / "utils.py"
    schema.write_text('TOOLS = [{"name": "public_tool", "parameters": {}}]\nraise RuntimeError("must not execute")\ndef hidden():\n return "PRIVATE_FIXTURE_SENTINEL"\n')
    config["api_schema_sources"]["social-coordination"] = [{**author.ref(schema), "label": "TOOLS", "variable": "TOOLS"}]
    artifacts, outputs, payloads = author.prepare(config, config["run_id"])
    text = json.dumps(payloads)
    assert "public_tool" in text and "PRIVATE_FIXTURE_SENTINEL" not in text
    assert not Path(config["local_request_budget"]["path"]).exists()
    assert not (outputs / "calls").exists()


def test_task_pool_and_model_identity_are_not_silently_changed(config):
    changed = copy.deepcopy(config)
    changed["skill_pools"]["social-coordination"][0] = changed["skill_pools"]["code-intelligence"][0]
    with pytest.raises(ValueError, match="60 different"):
        author.prepare(changed, changed["run_id"])
    changed = {**config, "model_revision": "different"}
    with pytest.raises(ValueError, match="same fixed Qwen"):
        author.prepare(changed, changed["run_id"])


def test_structured_contract_and_inherited_budget_keep_six_consumed_calls_and_deadline(config, tmp_path):
    from scripts.wildclawbench.local_budget import LocalRequestBudget
    from scripts.wildclawbench import skill_authoring as module
    old = copy.deepcopy(config)
    old["local_request_budget"]["path"] = str(tmp_path / "prior/local-budget.json")
    ledger = LocalRequestBudget(old)
    for _ in range(6):
        origin = ledger.reserve()
    original_bytes = Path(old["local_request_budget"]["path"]).read_bytes()
    config.update(response_contract="strict-skill-files-v1", max_format_repairs=0,
                  budget_inherit_from=author.ref(Path(old["local_request_budget"]["path"])))
    client = Client()
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "completed" and len(client.calls) == 6
    final = author.read(Path(config["local_request_budget"]["path"]))
    assert final["requests"] == 12 and final["deadline_epoch"] == origin["deadline_epoch"]
    assert final["started_epoch"] == origin["started_epoch"]
    assert Path(old["local_request_budget"]["path"]).read_bytes() == original_bytes
    assert state["usage"]["current_run_requests"] == 6
    assert state["usage"]["carried_budget_requests"] == 6
    assert state["usage"]["combined_budget_requests"] == 12
    for body in client.calls:
        name = json.loads(body["messages"][1]["content"])["skill_name"]
        contract = body["response_format"]
        assert contract["type"] == "json_schema" and contract["json_schema"]["strict"] is True
        schema = contract["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert schema["properties"]["files"]["additionalProperties"] is False
        import re
        pattern = schema["properties"]["files"]["properties"]["SKILL.md"]["pattern"]
        assert re.fullmatch(pattern, files(name)["SKILL.md"])
        assert not re.fullmatch(pattern, files(name)["SKILL.md"].replace("name:", "skill_name:"))
        assert schema["properties"]["files"]["required"] == (["SKILL.md", "references/local-apis.md"] if name == "social-coordination" else ["SKILL.md"])
    assert author.run(config, config["run_id"], client=client) == state
    assert len(client.calls) == 6


def test_missing_yaml_name_is_format_error_but_no_extra_call_when_repairs_disabled(config):
    name = next(iter(author.POOLS))
    bad = files(name)
    bad["SKILL.md"] = bad["SKILL.md"].replace("name:", "skill_name:")
    with pytest.raises(author.FormatError, match="skill_name"):
        author.decoded_files(json.dumps({"files": bad}), name)
    config.update(response_contract="strict-skill-files-v1", max_format_repairs=0)
    client = Client(lambda current, *_args: answer(current, text="invalid JSON") if current == name else None)
    state = author.run(config, config["run_id"], client=client)
    assert state["status"] == "finished_with_gaps" and len(client.calls) == 6
    assert state["skills"][name]["format_repair_calls"] == 0


def test_inherited_budget_cannot_restart_clock_or_counters(config, tmp_path):
    from scripts.wildclawbench.local_budget import LocalRequestBudget
    old = copy.deepcopy(config)
    old["local_request_budget"]["path"] = str(tmp_path / "prior/local-budget.json")
    LocalRequestBudget(old).reserve()
    config.update(budget_inherit_from=author.ref(Path(old["local_request_budget"]["path"])),
                  response_contract="strict-skill-files-v1", max_format_repairs=0)
    current = author.read(Path(old["local_request_budget"]["path"]))
    current["deadline_epoch"] += 1
    write_json(Path(config["local_request_budget"]["path"]), current)
    client = Client()
    with pytest.raises(ValueError, match="absolute deadline"):
        author.run(config, config["run_id"], client=client)
    assert len(client.calls) == 0


def test_canonical_body_single_skill_then_resume_preserves_body_and_transferred_budget(config, tmp_path):
    from scripts.wildclawbench.local_budget import LocalRequestBudget
    old = copy.deepcopy(config)
    old["local_request_budget"]["path"] = str(tmp_path / "prior/local-budget.json")
    old_budget = LocalRequestBudget(old)
    for _ in range(9):
        origin = old_budget.reserve()
    original_bytes = Path(old["local_request_budget"]["path"]).read_bytes()
    config.update(response_contract=author.CANONICAL, max_format_repairs=0, max_tokens=8192,
                  budget_extension_requests=3, budget_inherit_from=author.ref(Path(old["local_request_budget"]["path"])))
    config["local_request_budget"].update(max_requests=15, max_tokens=15*131072)
    bodies = {}
    description = 'General workflow: "precise" and 中文'
    def handler(name, _number, request):
        body = files(name)["SKILL.md"].split("\n---\n", 1)[1]
        bodies[name] = body
        value = {"description": description, "body": body}
        if name == "social-coordination":
            value["reference_body"] = files(name)["references/local-apis.md"]
        schema = request["response_format"]["json_schema"]["schema"]
        assert set(schema["properties"]) == set(value)
        assert "pattern" not in json.dumps(schema) and '"files"' not in json.dumps(schema)
        assert request["max_tokens"] == 8192
        assert "at most 1500 words" in request["messages"][0]["content"]
        return answer(name, text=json.dumps(value, ensure_ascii=False))
    client = Client(handler)
    first = author.run(config, config["run_id"], client=client, limit_skills=1)
    assert first["status"] == "running" and len(client.calls) == 1
    assert first["usage"]["combined_budget_requests"] == 10
    assert not Path(config["output_bank"]).exists()
    final = author.run(config, config["run_id"], client=client)
    assert final["status"] == "completed" and len(client.calls) == 6
    assert final["usage"]["combined_budget_requests"] == 15
    ledger = author.read(Path(config["local_request_budget"]["path"]))
    assert ledger["started_epoch"] == origin["started_epoch"] and ledger["deadline_epoch"] == origin["deadline_epoch"]
    assert Path(old["local_request_budget"]["path"]).read_bytes() == original_bytes
    for name, body in bodies.items():
        skill = (Path(config["output_bank"]) / name / "SKILL.md").read_bytes()
        prefix = f"---\nname: {name}\ndescription: {json.dumps(description, ensure_ascii=False)}\n---\n".encode()
        assert skill == prefix + body.encode()
        assert final["skills"][name]["decoded_content_preserved"] is False
        assert final["skills"][name]["decoded_body_preserved"] is True
        assert final["skills"][name]["metadata_framing"] == "fixed-name-json-quoted-description-v1"
    assert author.run(config, config["run_id"], client=client) == final
    assert len(client.calls) == 6


def test_canonical_body_does_not_silently_add_missing_api_guidance():
    value = {"description": "Social workflow", "body": "Use messages.", "reference_body": "API details"}
    with pytest.raises(ValueError, match="must include and link"):
        author.decoded_files(json.dumps(value), "social-coordination", author.CANONICAL)


def comparison_config(config):
    config = copy.deepcopy(config)
    config.update(schema=author.COMPARISON_VERSION,
        model_id=author.COMPARISON_MODEL[0], model_repository=author.COMPARISON_MODEL[1],
        model_revision=author.COMPARISON_MODEL[2], context_length=262144,
        reasoning_effort="high", backend_reasoning_effort="xhigh", response_contract=author.CANONICAL)
    config["skill_pools"] = {name: config["skill_pools"][name] for name in author.COMPARISON_POOLS}
    config["output_bank"] = str(Path(config["artifacts_dir"]) / config["run_id"] / "shared/S0")
    config["local_request_budget"] = {"path": str(author.run_paths(config, config["run_id"])[1] / "local-budget.json"),
        "max_requests": None, "max_tokens": None, "wall_seconds": None}
    tasks = config["skill_pools"]["social-coordination"]
    grouped = {
        "gmail": COMPARISON_SOCIAL_PATHS[:4], "calendar": COMPARISON_SOCIAL_PATHS[4:8],
        "slack": COMPARISON_SOCIAL_PATHS[8:12], "contacts": COMPARISON_SOCIAL_PATHS[12:],
    }
    implementation = Path(config["artifacts_dir"]).parent / "service.py"
    implementation.write_text("# synthetic public service fixture\n")
    contract = {"schema": "public-http-interface-contract-v2",
        "wire_contract": {"body_shape": "Request fields are top-level JSON object fields.",
                          "python_parameter_names_are_not_json_keys": True},
        "task_service_availability": {task: ["slack"] for task in tasks},
        "task_route_availability": {task: list(COMPARISON_SOCIAL_PATHS) for task in tasks},
        "task_implementation_sources": {task: [author.ref(implementation)] for task in tasks},
        "services": [{"service": service, "routes": [
            {"method": "POST", "path": path, "json_body_model": "Request",
             "top_level_fields": {"value": "string"}, "example_body": {"value": "example"}}
            for path in paths]} for service, paths in grouped.items()]}
    schema = Path(config["artifacts_dir"]).parent / "comparison-public-api.json"
    write_json(schema, contract)
    config["api_schema_sources"]["social-coordination"] = [{**author.ref(schema), "label": "wire contract"}]
    return config


def test_comparison_generates_only_selected_pools_and_keeps_parent_state_separate(config):
    config = comparison_config(config)
    parent_state = Path(config["outputs_dir"]) / config["run_id"] / "state.json"
    write_json(parent_state, {"status": "parent-sentinel"})
    def handler(name, number, request):
        assert request["reasoning_effort"] == "xhigh"
        assert request["chat_template_kwargs"] == {"enable_thinking": True, "reasoning_effort": "xhigh"}
        value = {"description": "Reusable workflow", "body": files(name)["SKILL.md"].split("\n---\n", 1)[1]}
        if name == "social-coordination":
            value["reference_body"] = comparison_social_reference(
                config["skill_pools"]["social-coordination"])
        return answer(name, text=json.dumps(value), model=author.COMPARISON_MODEL[0])
    client = Client(handler)
    state = author.run(config, config["run_id"], client=client, token_counter=lambda body: 2000)
    assert state["status"] == "completed"
    assert set(state["skills"]) == set(author.COMPARISON_POOLS)
    assert len(client.calls) == 3
    assert author.read(parent_state) == {"status": "parent-sentinel"}
    assert author.read(Path(config["local_request_budget"]["path"]))["deadline_epoch"] is None
    author.run(config, config["run_id"], client=client, token_counter=lambda body: 2000)
    assert len(client.calls) == 3


def test_comparison_full_request_capacity_rejected_before_generation(config):
    config = comparison_config(config)
    client = Client()
    with pytest.raises(ValueError, match="exceeds model context"):
        author.run(config, config["run_id"], client=client, token_counter=lambda body: 262144)
    assert not client.calls


def test_comparison_rejects_ambiguous_handler_signature_and_req_wrapper(config):
    config = comparison_config(config)
    schema = Path(config["api_schema_sources"]["social-coordination"][0]["path"])
    write_json(schema, {"schema": "public-http-interface-extract-v1", "request_arguments": [{"name": "req"}]})
    config["api_schema_sources"]["social-coordination"] = [{**author.ref(schema), "label": "ambiguous"}]
    with pytest.raises(ValueError, match="wire-level HTTP contract v2"):
        author.prepare(config, config["run_id"])
    bad = {"SKILL.md": files("social-coordination")["SKILL.md"],
           "references/local-apis.md": comparison_social_reference() + '\nBody: {"req": {"message_id": "msg_1"}}\n'}
    with pytest.raises(ValueError, match="nonexistent req JSON wrapper"):
        author._validate_comparison_generated_skill("social-coordination", bad)


@pytest.mark.parametrize("field,value", [("reasoning_effort", "low"), ("backend_reasoning_effort", "high"),
    ("backend_reasoning_effort", None), ("context_length", 131072),
    ("model_revision", author.MODEL[2])])
def test_comparison_requires_its_explicit_model_settings(config, field, value):
    config = comparison_config(config)
    config[field] = value
    with pytest.raises(ValueError):
        author.validate_config(config, config["run_id"])
