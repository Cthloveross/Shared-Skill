"""Keep the actual approved S0 requests and retained model outputs unchanged."""
import copy
import json
from pathlib import Path

import httpx
import pytest

from experiments.comparisons.blackbox.gemma import author_s0


@pytest.mark.parametrize("presentation", ["actual", "frontmatter", "outer_markdown"])
def test_actual_gemma_yaml_header_preserves_metadata_and_body(presentation):
    response = json.loads((author_s0.EVIDENCE / "logs/calls/code-intelligence/response.json").read_text())
    content = response["choices"][0]["message"]["content"]
    assert content.startswith("```yaml\n")
    header, body = content.removeprefix("```yaml\n").split("\n```", 1)
    expected = "---\n" + header + "\n---" + body
    expected = expected.strip() + "\n"
    if presentation == "frontmatter":
        response["choices"][0]["message"]["content"] = expected
    elif presentation == "outer_markdown":
        response["choices"][0]["message"]["content"] = "```markdown\n" + expected + "```"
    text, normalization = author_s0._decode(response, "code-intelligence")
    assert text == expected
    assert normalization == {
        "actual": "leading-yaml-fence-to-frontmatter-v1",
        "frontmatter": "outer-whitespace-v1",
        "outer_markdown": "outer-markdown-fence-v1",
    }[presentation]


def test_prepare_reuses_exact_six_requests_without_qwen_only_parameters(tmp_path):
    original = json.loads(author_s0.ORIGINAL.read_text())
    result = author_s0.prepare(tmp_path / "evidence", tmp_path / "bank")
    assert len(result["calls"]) == 6
    for source, call in zip(original["calls"], result["calls"]):
        expected = copy.deepcopy(source["request"])
        expected["model"] = author_s0.MODEL
        expected.pop("reasoning_effort")
        expected["chat_template_kwargs"].pop("reasoning_effort")
        assert json.loads(Path(call["request_file"]).read_text()) == expected
        assert Path(call["input_file"]).read_bytes() == (author_s0.REPOSITORY / source["input_file"]).read_bytes()
    assert not (tmp_path / "bank").exists()


def test_real_saved_response_replay_preserves_six_skills_and_does_not_regenerate(tmp_path):
    original = json.loads(author_s0.ORIGINAL.read_text())
    by_system = {call["request"]["messages"][0]["content"]: call for call in original["calls"]}
    requests = []

    def respond(request):
        body = json.loads(request.content)
        source = by_system[body["messages"][0]["content"]]
        requests.append(body)
        return httpx.Response(200, json={
            "model": author_s0.MODEL, "usage": source["response"]["usage"],
            "choices": [{"finish_reason": "stop", "message": {
                "role": "assistant", "content": source["response"]["content"],
                "reasoning_content": "retained test reasoning",
            }}],
        })

    evidence, bank = tmp_path / "evidence", tmp_path / "bank"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = author_s0.run("http://127.0.0.1:18189/v1", evidence, bank, client=client)
        again = author_s0.run("http://127.0.0.1:18189/v1", evidence, bank, client=client)
    assert result["status"] == again["status"] == "completed"
    assert len(requests) == 6
    for source, call in zip(original["calls"], result["calls"]):
        expected = (author_s0.REPOSITORY / source["published_file"]).read_bytes()
        assert (bank / source["skill"] / "SKILL.md").read_bytes() == expected
        raw = json.loads(Path(call["response_file"]).read_text())
        assert raw["choices"][0]["message"]["reasoning_content"] == "retained test reasoning"


def test_invalid_response_is_preserved_without_retry_or_publishing_bank(tmp_path):
    requests = []

    def respond(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"model": author_s0.MODEL,
            "usage": {"prompt_tokens": 200, "completion_tokens": 8192, "total_tokens": 8392},
            "choices": [{"finish_reason": "length", "message": {"content": "incomplete"}}]})

    evidence, bank = tmp_path / "evidence", tmp_path / "bank"
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = author_s0.run("http://127.0.0.1:18189/v1", evidence, bank, client=client)
        again = author_s0.run("http://127.0.0.1:18189/v1", evidence, bank, client=client)
    assert result["status"] == again["status"] == "failed"
    assert len(requests) == 1
    assert result["usage"]["total_tokens"] == 8392
    assert Path(result["calls"][0]["response_file"]).is_file()
    assert not bank.exists()
