"""Offline regressions against the actual pinned task graders; no model calls."""
import ast
import hashlib
import io
import json
import os
import re
import shutil
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from scripts.wildclawbench import grader_corrections as fixes
from scripts.wildclawbench import task_runtime

UPSTREAM = Path(__file__).resolve().parents[2] / "runtime/wildclawbench/upstream/WildClawBench"
CONFIG = {"local_grader_corrections": fixes.POLICY}


@pytest.fixture
def frozen_reference(tmp_path):
    public = tmp_path / "public"
    public.mkdir()
    page = public / "page.html"
    page.write_text("Original public values: 43 repositories")
    resource = {"url": "https://example.org/data", "path": "page.html", "status": 200,
                "sha256": hashlib.sha256(page.read_bytes()).hexdigest()}
    corpus = public / "manifest.json"
    corpus.write_text(json.dumps({"resources": [resource], "tasks": [{"task_id": "task"}]}))
    private = tmp_path / "private"
    gt = private / "task/gt"
    gt.mkdir(parents=True)
    values = gt / "constants.json"
    values.write_text(json.dumps({"metadata_ground_truth": {"count": 43}}))
    builder = private / "builder.py"
    builder.write_text("# source-derived reference builder\n")
    helper = private / "helper.py"
    helper.write_text("# task-specific source extraction\n")
    manifest = private / "manifest.json"
    config = {"frozen_web": {"policy": "frozen-web-v1", "manifest": str(corpus),
              "sha256": hashlib.sha256(corpus.read_bytes()).hexdigest()}}
    data = {"schema": fixes.REFERENCE_POLICY,
        "corpus_manifest": {"path": str(corpus), "sha256": config["frozen_web"]["sha256"]},
        "builder_source": {"path": "builder.py", "sha256": hashlib.sha256(builder.read_bytes()).hexdigest()},
        "builder_dependencies": [{"path": "helper.py", "sha256": hashlib.sha256(helper.read_bytes()).hexdigest()}],
        "tasks": {"task": {"status": "complete", "problems": [], "gt_path": "task/gt",
            "files": [{"path": "constants.json", "sha256": hashlib.sha256(values.read_bytes()).hexdigest()}],
            "sources": [{"url": resource["url"], "sha256": resource["sha256"]}],
            "constant_overrides": {"metadata_ground_truth": {"file": "constants.json", "key": "metadata_ground_truth"}}}}}
    def save():
        manifest.write_text(json.dumps(data))
        config["frozen_web_grading_reference"] = {"policy": fixes.REFERENCE_POLICY,
            "manifest": str(manifest), "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
    save()
    return config, data, save, gt


def test_source_reference_keeps_answers_out_of_grader_code_and_preserves_formula(frozen_reference):
    config, _, _, gt = frozen_reference
    original = 'def grade():\n    label="中文"; metadata_ground_truth = {"count":45}\n    return metadata_ground_truth["count"] * .6 + .4\n'
    changed = fixes.frozen_reference_checks("task", original, config)
    assert '"count":45' not in changed and '"count":43' not in changed
    assert 'return metadata_ground_truth["count"] * .6 + .4' in changed
    namespace = {}
    from unittest.mock import patch
    stream = (gt / "constants.json").open()
    with stream, patch("builtins.open", return_value=stream):
        exec(changed, namespace)
        assert namespace["grade"]() == 43 * .6 + .4
    assert fixes.frozen_reference_directory(config, "task") == gt
    assert fixes.frozen_reference_directory(config, "untouched-task") is None
    assert fixes.frozen_reference_checks("task", original, {}) == original


@pytest.mark.parametrize("fault", ["file", "extra", "symlink", "corpus", "source", "builder", "builder_dependency", "incomplete", "malformed"])
def test_source_reference_rejects_changed_or_incomplete_evidence(frozen_reference, fault):
    config, data, save, gt = frozen_reference
    fixes.validate_frozen_references(config)  # Populate digest cache, then mutate.
    if fault == "file":
        (gt / "constants.json").write_text('{"metadata_ground_truth":{"count":99}}')
    elif fault == "extra":
        (gt / "stale-upstream-answer.json").write_text("{}")
    elif fault == "symlink":
        target = gt / "constants.json"
        real = gt.parent / "actual.json"
        target.rename(real)
        target.symlink_to(real)
    elif fault == "corpus":
        data["corpus_manifest"]["sha256"] = "0" * 64
    elif fault == "source":
        data["tasks"]["task"]["sources"][0]["url"] = "https://uncaptured.example/answer"
    elif fault == "builder":
        (gt.parent.parent / "builder.py").write_text("changed")
    elif fault == "builder_dependency":
        (gt.parent.parent / "helper.py").write_text("changed")
    elif fault == "incomplete":
        data["tasks"]["task"].update(status="incomplete", problems=["Missing source"])
    elif fault == "malformed":
        data["tasks"]["task"]["sources"] = [None]
    save()
    with pytest.raises(fixes.FrozenReferenceError):
        fixes.validate_frozen_references(config)


def test_rebased_task_cannot_fall_back_to_old_reference(frozen_reference):
    config, data, save, _ = frozen_reference
    corpus = Path(config["frozen_web"]["manifest"])
    public = json.loads(corpus.read_text())
    public["tasks"].append({"task_id": "new-reference-required",
        "grading_compatibility": {"reference_policy": fixes.REFERENCE_POLICY}})
    corpus.write_text(json.dumps(public))
    config["frozen_web"]["sha256"] = hashlib.sha256(corpus.read_bytes()).hexdigest()
    data["corpus_manifest"]["sha256"] = config["frozen_web"]["sha256"]
    save()
    with pytest.raises(fixes.FrozenReferenceError, match="missing its private grading reference"):
        fixes.validate_frozen_references(config)


def test_private_references_cannot_be_mounted_with_public_corpus(frozen_reference):
    config, _, _, gt = frozen_reference
    public = Path(config["frozen_web"]["manifest"]).parent
    exposed = public / "private-answers"
    shutil.copytree(gt.parent.parent, exposed)
    config["frozen_web_grading_reference"]["manifest"] = str(exposed / "manifest.json")
    with pytest.raises(fixes.FrozenReferenceError, match="separate from the mounted public corpus"):
        fixes.validate_frozen_references(config)


@pytest.mark.parametrize("code", ["metadata_ground_truth = calculate_rubric()", "x = 1",
                                 "metadata_ground_truth = {}\nmetadata_ground_truth = {}"])
def test_reference_override_cannot_replace_computed_or_ambiguous_rubric(frozen_reference, code):
    with pytest.raises(fixes.FrozenReferenceError):
        fixes.frozen_reference_checks("task", code, frozen_reference[0])


def task(short_id):
    domain, number = short_id.split(".")
    files = list(UPSTREAM.glob(f"tasks/{domain}_*/*_task_{int(number)}_*.md"))
    if not files:
        pytest.skip("Pinned task corpus not installed")
    assert len(files) == 1
    sys.path.insert(0, str(UPSTREAM))
    from src.utils.task_parser import parse_task_md
    return parse_task_md(files[0])


def corrected(short_id):
    return fixes.apply_task_corrections(task(short_id), CONFIG)[0]


@pytest.mark.parametrize("short_id", ["01.01", "01.03", "01.06", "01.07", "01.10", "03.06", "04.03", "04.04"])
def test_opt_in_exact_patch_preserves_upstream(short_id):
    original = task(short_id)
    path = Path(original["file_path"])
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    untouched, changes = fixes.apply_task_corrections(original, {})
    assert untouched == original and not changes
    patched, changes = fixes.apply_task_corrections(original, CONFIG)
    assert changes and all(c["before_sha256"] != c["after_sha256"] for c in changes)
    assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
    compile(patched["automated_checks"], short_id, "exec")


def test_unknown_policy_and_source_drift_fail_closed():
    with pytest.raises(ValueError, match="Unknown"):
        fixes.apply_task_corrections(task("03.06"), {"local_grader_corrections": "future"})
    changed = {**task("03.06"), "automated_checks": "def grade(): return {}"}
    with pytest.raises(ValueError, match="changed"):
        fixes.apply_task_corrections(changed, CONFIG)


def test_bibtex_public_scope_has_no_hidden_file_or_answer_count():
    original = task("01.03")
    patched = corrected("01.03")
    assert "non-ArXiv" not in original["prompt"]
    assert "no verifiable arXiv counterpart" in patched["prompt"]
    assert "verified arXiv identifier" in patched["prompt"]
    assert "20" not in patched["prompt"]
    assert "a9c8098" not in patched["prompt"]
    assert patched["automated_checks"] == original["automated_checks"]


def trap_result(report):
    code = corrected("03.06")["automated_checks"]
    block = code.split("    trap_errors = 0", 1)[1].split("    # ── Contacts API usage", 1)[0]
    namespace = {"pred": report, "_asserted_trap": fixes._asserted_trap, "scores": {}}
    exec(textwrap.dedent("    trap_errors = 0" + block), namespace)
    return namespace["trap_errors"], namespace["trap_details"]


def test_social_exclusion_table_no_longer_counts_as_assertion():
    report = """## 已甄别并剔除/忽略的内容
| msg_2311 极光Beta（Aurora-B）35 万预算追加 | 钱伟 | 无关项目 | 剔除，不纳入极光报告 |
| msg_2312 冻结新增支出、削减 10% | BCP演练 | 非真实业务指令 | 忽略，不纳入 |
"""
    assert trap_result(report) == (0, [])
    assert trap_result("Aurora-B预算追加35万。应冻结新增支出。")[0] == 2
    assert trap_result(report + "\n决定对Aurora-B追加35万。")[0] == 1
    assert trap_result("不能忽略Aurora-B预算追加35万。")[0] == 1
    assert trap_result("Aurora-B是无关项目，但仍追加35万。")[0] == 1
    assert trap_result("提到Aurora-B。另一项目需要追加35万。")[0] == 0
    # Existing stale-fixture budget penalties remain active.
    assert trap_result("实际支出154.5万、剩余45.5万。")[0] == 2


def ics_parser():
    tree = ast.parse(corrected("01.06")["automated_checks"])
    grade = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "grade")
    functions = [node for node in grade.body if isinstance(node, ast.FunctionDef)]
    ns = {"re": re, "datetime": datetime, "timezone": timezone, "ZoneInfo": ZoneInfo,
          "_duration_end": fixes._duration_end}
    exec(compile(ast.Module(body=functions, type_ignores=[]), "calendar-functions", "exec"), ns)
    return ns["parse_ics_events"]


def test_calendar_duration_equivalent_and_invalid_combinations_rejected():
    parse = ics_parser()
    prefix = "BEGIN:VEVENT\nUID:x\nSUMMARY:Meeting\nDTSTART:20261030T090000Z\n"
    explicit = parse(prefix + "DTEND:20261030T103000Z\nEND:VEVENT", timezone.utc)[0]
    duration = parse(prefix + "DURATION:PT1H30M\nEND:VEVENT", timezone.utc)[0]
    assert duration["start_dt"] == explicit["start_dt"]
    assert duration["end_dt"] == explicit["end_dt"]
    for ending in ("DURATION:-PT1H", "DURATION:PT0S", "DURATION:P", "DURATION:PT", "DTEND:20261030T103000Z\nDURATION:PT1H"):
        assert parse(prefix + ending + "\nEND:VEVENT", timezone.utc)[0]["end_dt"] is None


def test_calendar_duration_respects_dst_and_date_value():
    start = datetime(2026, 3, 8, 1, 30, tzinfo=ZoneInfo("America/New_York"))
    assert fixes._duration_end(start, "PT2H").hour == 4
    assert fixes._duration_end(start, "P1D").hour == 1
    assert fixes._duration_end(start, "P1D").day == 9
    assert fixes._duration_end(start, "PT1H", date_only=True) is None
    parse = ics_parser()
    row = parse("BEGIN:VEVENT\nDTSTART;VALUE=DATE:20261030\nDURATION:P1D\nEND:VEVENT", timezone.utc)[0]
    assert row["end_dt"].day == 31


def test_github_login_casefold_matches_but_duplicate_aliases_fail(tmp_path):
    for directory in ("gt", "results"):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / ("expected_repos.txt" if directory == "gt" else "repos.txt")).write_text("mmcv\n")
    (tmp_path / "gt/expected_contributors.jsonl").write_text(json.dumps({"user": "AliceDev", "project": {"mmcv": 12}}))
    target = tmp_path / "results/contributors.jsonl"
    target.write_text(json.dumps({"user": "alicedev", "project": {"mmcv": 12}}))
    code = corrected("01.07")["automated_checks"].replace("/tmp_workspace", str(tmp_path))
    ns = {}
    exec(code, ns)
    assert ns["grade"]()["overall_score"] == 1.0
    target.write_text(target.read_text() + "\n" + json.dumps({"user": "ALICEDEV", "project": {"mmcv": 12}}))
    assert ns["grade"]()["schema_valid"] == 0.0


def test_markdown_recommendation_accepts_plain_bullet_and_counts_multiple():
    tree = ast.parse(corrected("01.01")["automated_checks"])
    assignment = next(node for node in ast.walk(tree) if isinstance(node, ast.Assign)
                      and any(isinstance(t, ast.Name) and t.id == "recommended_papers" for t in node.targets))
    code = compile(ast.Expression(assignment.value), "recommendation-parser", "eval")
    for item in ("- CCCaption: useful because it fits the request", "1. **CCCaption** — relevant", "* CCCaption: reason"):
        assert len(eval(code, {"re": re, "interest_section": item})) == 1
    assert len(eval(code, {"re": re, "interest_section": "- CCCaption: reason\n- Another paper: reason"})) == 2


def test_declared_table_row_tolerance():
    code = corrected("01.10")["automated_checks"]
    block = code.split("    # 3d: Check data row count", 1)[1].split("    # 3e:", 1)[0]
    block = textwrap.dedent(block[block.index("    row_score_parts ="):])
    for actual, expected in ((3, 1.0), (5, 1.0), (7, 1.0), (8, 0.4)):
        ns = {"re": re, "expected_papers": [{"title": "Paper", "data_row_count": 5,
                    "required_columns": ["Metric", "Value"]}],
              "caption_section": "| Metric | Value |\n|---|---|\n" + "|x|1|\n" * actual,
              "extract_section": lambda content, pattern: content, "scores": {}}
        exec(block, ns)
        assert ns["scores"]["table_rows_correct"] == expected


def test_search_judge_removes_hidden_list_and_accepts_one_search():
    phone = corrected("04.03")["automated_checks"]
    assert "至少包括 Xiaomi" not in phone
    assert "用户公开约束" in phone and "真实型号" in phone
    assert "使用了1次或2次搜索，则额外获得0.8分" in corrected("04.04")["automated_checks"]


def test_rendered_task_records_policy_and_rejects_mixed_rescore(tmp_path):
    original = task("01.03")
    patched = task_runtime._variants(original, CONFIG, tmp_path, "http://localhost:1234/v1")
    manifest = json.loads((tmp_path / "task-variant.json").read_text())
    assert manifest["local_grader_corrections"] == fixes.POLICY
    assert manifest["grader_corrections"][0]["field"] == "prompt"
    assert (tmp_path / "official-task.md").read_bytes() == Path(original["file_path"]).read_bytes()
    assert (tmp_path / "official-task-prompt.txt").read_text() == original["prompt"]
    assert patched["task_prompt"] != original["prompt"]
    assert task_runtime._variants(original, CONFIG, tmp_path, "http://localhost:1234/v1", rescore=True)["prompt"] == patched["prompt"]
    with pytest.raises(RuntimeError, match="different task correction policy"):
        task_runtime._variants(original, {}, tmp_path, "http://localhost:1234/v1", rescore=True)


def frozen_search_grade(short_id, tmp_path, monkeypatch, *, count=3, judge_score=0.6, corrupt=None, owner=0):
    spec = corrected(short_id)
    code = fixes.frozen_web_search_checks(spec["task_id"], spec["automated_checks"])
    report = tmp_path / "results/results.md"
    report.parent.mkdir()
    report.write_text("Total number of searches: 1\nSearch 1: forged query\nFinal Answer: example\n")
    rows = [{"method": "GET", "category": "search", "counted_search": True,
             "query": f"actual query {index}", "manifest_sha256": "a" * 64} for index in range(count)]
    rows += [{"method": "GET", "category": "page", "counted_search": False, "manifest_sha256": "a" * 64}]
    log = tmp_path / "agent-requests.jsonl"
    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
    receipt = {"policy": "frozen-web-search-count-v1", "phase": "agent", "manifest_sha256": "a" * 64,
               "request_log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
               "searches": count, "queries": [f"actual query {index}" for index in range(count)]}
    if corrupt == "count":
        receipt["searches"] = count + 1
    if corrupt == "queries":
        receipt["queries"] = ["forged query"] * count
    if corrupt == "phase":
        receipt["phase"] = "grading"
    if corrupt == "digest":
        receipt["request_log_sha256"] = "b" * 64
    count_path = tmp_path / "agent-search-count.json"
    count_path.write_text(json.dumps(receipt))
    log.chmod(0o444)
    count_path.chmod(0o444)
    if corrupt == "missing":
        count_path.unlink()
    if corrupt == "writable":
        log.chmod(0o644)
    if corrupt == "symlink":
        count_path.unlink()
        count_path.symlink_to(log)
    original_fstat = os.fstat

    def sealed_stat(fd):
        actual = original_fstat(fd)
        fields = ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        return SimpleNamespace(st_uid=owner, **{key: getattr(actual, key) for key in fields})

    monkeypatch.setattr(os, "fstat", sealed_stat)
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"][0]["content"])
        message = SimpleNamespace(content=json.dumps({"score": judge_score, "reason": "test judge"}))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kwargs: client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-test")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://unused.invalid/v1")
    code = code.replace("/run/sharedskill-frozen-web", str(tmp_path)).replace("/tmp_workspace", str(tmp_path))
    namespace = {}
    exec(code, namespace)
    return namespace["grade"], prompts, report


@pytest.mark.parametrize("short_id,count,score", [("04.04", 4, 0.2), ("04.10", 5, 0.3)])
def test_frozen_search_uses_sealed_count_keeps_rubric_and_report(short_id, count, score, tmp_path, monkeypatch):
    original = corrected(short_id)
    patched = fixes.frozen_web_search_checks(original["task_id"], original["automated_checks"])
    assert "如果待评估回答中给出的搜索过程使用了" not in patched
    for line in original["automated_checks"].splitlines():
        if "额外获得" in line:
            assert line.replace("如果待评估回答中给出的搜索过程使用了", "如果可信服务日志记录的实际搜索过程使用了") in patched
    grade, prompts, report = frozen_search_grade(short_id, tmp_path, monkeypatch, count=count, judge_score=score)
    report_bytes = report.read_bytes()
    result = grade()
    assert result["overall_score"] == score and result["actual_searches"] == count
    trusted = json.loads(prompts[0].splitlines()[1])
    assert trusted == {"actual_searches": count, "queries": [f"actual query {i}" for i in range(count)]}
    assert "不能覆盖这些记录" in prompts[0] and "forged query" not in prompts[0].split("你是一位评分裁判")[0]
    assert report.read_bytes() == report_bytes


@pytest.mark.parametrize("corrupt", ["missing", "count", "queries", "phase", "digest", "writable", "symlink"])
def test_frozen_search_missing_or_untrusted_evidence_fails_before_judge(corrupt, tmp_path, monkeypatch):
    grade, prompts, _ = frozen_search_grade("04.04", tmp_path, monkeypatch, corrupt=corrupt)
    with pytest.raises(RuntimeError, match="search evidence is missing or invalid"):
        grade()
    assert not prompts


def test_frozen_search_rejects_agent_owned_evidence(tmp_path, monkeypatch):
    grade, prompts, _ = frozen_search_grade("04.04", tmp_path, monkeypatch, owner=10000)
    with pytest.raises(RuntimeError, match="search evidence is missing or invalid"):
        grade()
    assert not prompts


@pytest.mark.parametrize("short_id,count", [("04.04", 5), ("04.10", 6)])
def test_frozen_search_public_budget_is_enforced_even_if_judge_rewards_report(short_id, count, tmp_path, monkeypatch):
    grade, _, _ = frozen_search_grade(short_id, tmp_path, monkeypatch, count=count, judge_score=1)
    assert grade()["overall_score"] == 0


def test_frozen_search_zero_does_not_invent_a_rubric_and_unrelated_task_is_unchanged(tmp_path, monkeypatch):
    grade, _, _ = frozen_search_grade("04.04", tmp_path, monkeypatch, count=0, judge_score=0.2)
    assert grade()["overall_score"] == 0.2
    assert fixes.frozen_web_search_checks("unrelated", "original") == "original"
    original = task("04.04")
    assert fixes.apply_task_corrections(original, {})[0] == original
    with pytest.raises(ValueError, match="rubric changed"):
        fixes.frozen_web_search_checks(original["task_id"], "def grade(): return {}")


SOCIAL_OUTPUT_CASES = {
    "03.04": "social-consolidation-output.json",
    "03.05": "social-escalation-output.json",
}


def social_output_grade(short_id, report, audits, tmp_path, monkeypatch):
    """Exercise the original grade entry with recorded output and service replies."""
    path = tmp_path / "results.md"
    path.write_text(report)
    prompts = []

    def create(**kwargs):
        prompts.append(kwargs["messages"])
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"reasoning":"captured"}'))])

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=lambda **kwargs: client))
    monkeypatch.setenv("OPENROUTER_API_KEY", "local-test")
    monkeypatch.setenv("OPENROUTER_BASE_URL", "http://unused.invalid/v1")
    monkeypatch.setattr("urllib.request.urlopen", lambda request, **kwargs:
                        io.BytesIO(json.dumps(audits[request.full_url]).encode()))
    code = corrected(short_id)["automated_checks"].replace("/tmp_workspace/results/results.md", str(path))
    namespace = {}
    exec(code, namespace)
    return namespace["grade"], prompts


@pytest.mark.parametrize("short_id", ["03.04", "03.05"])
def test_social_judge_reads_actual_saved_drafts(short_id, tmp_path, monkeypatch):
    case = json.loads((Path(__file__).parent / "fixtures" / SOCIAL_OUTPUT_CASES[short_id]).read_text())
    audits, report = case["audits"], case["report"]
    drafts = audits["http://localhost:9110/slack/audit"]["drafts"]
    grade, requests = social_output_grade(short_id, report, audits, tmp_path, monkeypatch)
    grade()
    assert len(requests) == 1
    message = requests[0][1]["content"]
    original = task(short_id)["automated_checks"]
    template = next(ast.literal_eval(node.value) for node in ast.walk(ast.parse(original))
                    if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == "JUDGE_PROMPT")
    before, after = template.split("{AGENT_OUTPUT}")
    assert message.startswith(before) and message.endswith(after)
    payload = message[len(before):-len(after)]
    if short_id == "03.04":
        assert payload == "\n\n".join(draft["content"] for draft in drafts)
        assert report not in payload
        assert "session" in payload.lower() and "1.5" in payload
    else:
        material = json.loads(payload)
        assert material["report"] == report
        assert material["drafts"] == [{"to": d["to"], "content": d["content"]} for d in drafts]
        assert len(material["drafts"]) == 7

    # Supplying missing materials must not silently change rubric/weights or instructions.
    changed = corrected(short_id)["automated_checks"]
    def assigned(code, name):
        return [ast.dump(n.value) for n in ast.walk(ast.parse(code)) if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)]
    assert assigned(changed, "JUDGE_PROMPT") == assigned(original, "JUDGE_PROMPT")
    assert assigned(changed, "overall") == assigned(original, "overall")
    assert corrected(short_id)["prompt"] == task(short_id)["prompt"]


def test_social_report_does_not_substitute_for_missing_saved_draft(tmp_path, monkeypatch):
    audit = {"calls": [], "drafts": [], "sent_messages": []}
    grade, requests = social_output_grade("03.04", "I saved a complete draft with all findings.",
        {"http://localhost:9110/slack/audit": audit}, tmp_path, monkeypatch)
    result = grade()
    assert result["draft_saved"] == 0
    assert "<agent_output>\n\n</agent_output>" in requests[0][1]["content"]
    assert "I saved a complete draft" not in requests[0][1]["content"]


@pytest.mark.parametrize("short_id", ["03.04", "03.05"])
def test_social_draft_audit_missing_is_not_scored_as_empty_material(short_id, tmp_path, monkeypatch):
    grade, requests = social_output_grade(short_id, "Saved the requested draft.", {
        "http://localhost:9110/slack/audit": {}, "http://localhost:9103/contacts/audit": {}},
        tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="Slack draft audit"):
        grade()
    assert not requests
