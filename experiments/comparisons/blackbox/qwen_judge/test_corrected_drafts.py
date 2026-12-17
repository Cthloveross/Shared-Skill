"""Replay real saved draft materials without replacing historical Agent evidence."""

import hashlib
import io
import json
import sys
from types import SimpleNamespace

import pytest

from scripts.wildclawbench import alignment_catalog, alignment_snapshot, grade_recovery, task_runtime
from scripts.wildclawbench.protocol import REPOSITORY, write_json

CASES = {
    "03_Social_Interaction_task_4_chat_thread_consolidation": "social-consolidation-output.json",
    "03_Social_Interaction_task_5_chat_escalation_routing": "social-escalation-output.json",
}


def source_case(root, task_id):
    saved = json.loads((REPOSITORY / "tests/wildclawbench/fixtures" / CASES[task_id]).read_text())
    task = REPOSITORY / "datasets/wildclawbench/tasks/03_Social_Interaction" / (task_id + ".md")
    checks = task.read_text().split("## Automated Checks", 1)[1].split("```python\n", 1)[1].split("\n```", 1)[0]
    source = root / "source"
    write_json(source / "workspace/placeholder.json", {})
    report = source / "workspace/results/results.md"
    report.parent.mkdir()
    report.write_text(saved["report"])
    bank = root / "bank"
    (bank / "audit").mkdir(parents=True)
    (bank / "audit/SKILL.md").write_text("---\nname: audit\ndescription: audit test\n---\nCheck work.\n")
    config = {"model_id": "test-qwen", "model_revision": "fixed", "max_tokens": 4096,
              "enable_thinking": True, "context_length": 32000, "seed": 42,
              "protocol_hash": "frozen-protocol", "alignment": {"version": "test"},
              "runtime_dir": str(root / "runtime"), "phase": "day", "round": 1,
              "user_id": "user1", "grading_timeout_seconds": 300, "case_timeout_seconds": 300,
              "local_api_base_url": "http://old-gateway/v1", "local_grader_corrections": "task-contract-v1"}
    binding = alignment_catalog.prepare_binding(config, "old-execution", "execution-one", bank)
    write_json(source / "runtime-config.json", config)
    write_json(source / "execution-binding.json", binding)
    write_json(source / "agent-quiescence.json", {"quiescent": True, "surviving_writers": []})
    (source / "chat.jsonl").write_text('{"message":{"role":"assistant","content":"finished"}}\n')
    (source / "execution-prompt.txt").write_text("original complete task prompt")
    (source / "automated-checks.py").write_text(checks)
    write_json(source / "task-variant.json", {
        "local_grader_corrections": "task-contract-v1",
        "modified_prompt_sha256": hashlib.sha256((source / "execution-prompt.txt").read_bytes()).hexdigest(),
        "modified_checks_sha256": hashlib.sha256(checks.encode()).hexdigest()})
    write_json(source / "mock-replay.json", {url: {"status": 200, "body": json.dumps(value)}
                                          for url, value in saved["audits"].items()})
    identity = alignment_snapshot.execution_identity(task_id, binding["run_id"], binding, config)
    agent = alignment_snapshot.freeze_agent_output(source, identity)
    recovery = alignment_snapshot.seal_grading_recovery(source, identity, checks, [])
    write_json(source / "execution.json", {"status": "agent_completed", "task_id": task_id,
        "output_snapshot_sha256": agent["manifest_sha256"], "grading_recovery_sha256": recovery["manifest_sha256"]})
    # An old completed score must never suppress the explicitly corrected judgment.
    write_json(source / "runtime-result.json", {"task_id": task_id, "run_id": binding["run_id"],
                                              "status": "completed", "score": 0.0})
    return source, checks, saved


@pytest.mark.parametrize("task_id", CASES)
def test_corrected_recovery_selects_saved_drafts_and_preserves_original_binding(task_id, tmp_path, monkeypatch):
    from experiments.comparisons.blackbox.qwen_judge import corrected_drafts

    source, checks, saved = source_case(tmp_path, task_id)
    original = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    attempt = tmp_path / "attempt"
    calls = []
    def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"reasoning":"fixture"}'))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kwargs: client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-test")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://unused.invalid/v1")

    def execute(task, bank, output, config):
        receipt = grade_recovery.verify_recovery(output, require_result=False)
        assert receipt["full_rejudge"] and not receipt["deterministic_reuse"]
        assert receipt["cached_successful_requests"] == 0
        assert (output / "automated-checks.py").read_text() == checks
        assert (output / "execution-binding.json").read_bytes() == (source / "execution-binding.json").read_bytes()
        selected = task_runtime._variants({"task_id": task, "prompt": "original task", "timeout_seconds": 300,
            "automated_checks": checks}, config, output, "http://unused.invalid/v1", rescore=True)
        assert selected["prompt"] == (source / "execution-prompt.txt").read_text()
        cache = json.loads((output / "mock-replay.json").read_text())
        monkeypatch.setattr("urllib.request.urlopen", lambda request, **kwargs:
                            io.BytesIO(cache[request.full_url]["body"].encode()))
        code = selected["automated_checks"].replace("/tmp_workspace/results/results.md",
                                                  str(output / "workspace/results/results.md"))
        namespace = {}
        exec(compile(code, "corrected-automated-checks.py", "exec"), namespace)
        scores = namespace["grade"]()
        assert "llm_judge_error" not in scores
        # The required-report failure is unchanged and must not call Judge or require audit.
        missing = code.replace(str(output / "workspace/results/results.md"), str(tmp_path / "missing-report"))
        empty = {}
        exec(compile(missing, "corrected-missing-report.py", "exec"), empty)
        assert empty["grade"]() == {"overall_score": 0.0, "error": "results.md not found"}
        return {"status": "completed", "task_id": task, "run_id": receipt["scoring_run_id"],
                "score": scores["overall_score"], "scores": scores}

    monkeypatch.setattr(task_runtime, "execute_task", execute)
    result = corrected_drafts.run_case({"source_output": str(source), "attempt": str(attempt),
                                      "expected_requests": 1}, {})
    assert result["status"] == "completed" and result["new_agent_executions"] == 0
    assert len(calls) == 1
    request = calls[0]["messages"][1]["content"]
    draft = saved["audits"]["http://localhost:9110/slack/audit"]["drafts"][0]["content"]
    assert draft in request if "task_4" in task_id else json.dumps(draft, ensure_ascii=False)[1:-1] in request
    if "task_4" in task_id:
        assert saved["report"] not in request
    assert {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()} == original
    corrected = attempt / "corrected-automated-checks.py"
    corrected.write_text(corrected.read_text() + "\n# changed")
    with pytest.raises(ValueError, match="Corrected draft grader"):
        grade_recovery.verify_recovery(attempt)


def test_draft_recovery_does_not_admit_another_task(tmp_path):
    from experiments.comparisons.blackbox.qwen_judge import corrected_drafts

    with pytest.raises(ValueError, match="03.04/03.05"):
        corrected_drafts.patch_checks("CU-social-coordination-05", "def grade(): return {}")
