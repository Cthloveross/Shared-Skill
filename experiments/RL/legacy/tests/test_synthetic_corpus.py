import hashlib
import json
from pathlib import Path

import pytest

from experiments.RL.legacy.synthetic_corpus import build_corpus


def write(path, value, *, text=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if text else json.dumps(value, ensure_ascii=False))
    return {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


@pytest.fixture
def corpus_inputs(tmp_path):
    task_root, artifacts = tmp_path / "tasks", tmp_path / "retained"
    artifacts.mkdir()
    task = write(task_root / "01_task_1.md", "独立手写评估任务。", text=True)
    write(task_root / "task0_template.md", "模板不能进入任务池。", text=True)
    manifest = write(tmp_path / "tasks.json", {"tasks": [
        {"source_path": task["path"], "source_sha256": task["sha256"]}]})
    variant = "另一条独立手写用户要求。"
    variants = write(tmp_path / "variants.json", {"schema": "user-task-variants-v1", "tasks": [{
        "canonical_prompt": "独立手写评估任务。", "variants": [{"prompt": variant,
        "prompt_sha256": hashlib.sha256(variant.encode()).hexdigest()}]}]})
    config = write(tmp_path / "config.json", {"task_manifest": manifest["path"],
        "task_manifest_sha256": manifest["sha256"], "task_prompt_variants": variants})
    messages = [
        {"type": "session", "id": "metadata-only"},
        {"type": "message", "message": {"role": "user", "content": "独立手写评估任务。"}},
        {"type": "message", "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "PRIVATE-TRACE"},
            {"type": "text", "text": "公开回答。"}], "reasoning_content": "PRIVATE-TRACE"}},
    ]
    write(artifacts / "execution" / "chat.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in messages), text=True)
    write(artifacts / "rounds" / "01" / "inputs" / "sessions" / "one.json",
          {"task_prompt_text": "独立手写评估任务。", "messages": messages})
    return Path(config["path"]), task_root, [artifacts], tmp_path / "audit"


def test_builds_bound_full_json_corpus_and_deduplicates_public_content(corpus_inputs):
    result = build_corpus(*corpus_inputs)
    counts = result["counts"]
    assert counts["official_tasks_seen"] == counts["configured_tasks_seen"] == 1
    assert counts["user_variants_seen"] == 1
    assert counts["public_transcripts_seen"] == counts["contribution_sessions_seen"] == 1
    assert counts["duplicate_entries"] == 3
    assert counts["entries"] == 3
    manifest = json.loads(Path(result["manifest_ref"]["path"]).read_text())
    assert manifest["schema"] == "synthetic-evaluation-corpus-v1"
    assert manifest["scope_gaps"]
    all_bytes = []
    for entry in manifest["entries"]:
        assert set(entry) == {"opaque_id", "task_ref", "trajectory_ref"}
        for field in ("task_ref", "trajectory_ref"):
            raw = Path(entry[field]["path"]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == entry[field]["sha256"]
            assert isinstance(json.loads(raw), dict)
            all_bytes.append(raw)
    assert b"PRIVATE-TRACE" not in b"\n".join(all_bytes)
    assert "模板".encode() not in b"\n".join(all_bytes)
    assert build_corpus(*corpus_inputs) == result


def test_changed_frozen_manifest_is_not_silently_accepted(corpus_inputs):
    config = json.loads(corpus_inputs[0].read_text())
    Path(config["task_manifest"]).write_text('{"tasks": []}')
    with pytest.raises(ValueError, match="Frozen evaluation input changed"):
        build_corpus(*corpus_inputs)


def test_empty_retained_logs_are_explicit_scope_gaps(corpus_inputs):
    root = corpus_inputs[2][0]
    write(root / "empty" / "chat.jsonl", "", text=True)
    result = build_corpus(*corpus_inputs)
    assert result["counts"]["empty_or_unidentified_transcripts"] == 1
    assert any("empty/unidentified" in gap for gap in result["scope_gaps"])


def test_no_unrequested_history_root_is_scanned(corpus_inputs):
    config, tasks, roots, destination = corpus_inputs
    write(roots[0].parent / "history" / "execution" / "chat.jsonl", "invalid JSON outside scope", text=True)
    assert build_corpus(config, tasks, roots, destination)["counts"]["entries"] == 3


def test_invalid_json_inside_scope_blocks_manifest(corpus_inputs):
    write(corpus_inputs[2][0] / "broken" / "chat.jsonl", "not JSON", text=True)
    with pytest.raises(ValueError):
        build_corpus(*corpus_inputs)
    assert not (corpus_inputs[3] / "manifest.json").exists()


def test_unicode_line_separator_and_public_null_survive_jsonl_projection(corpus_inputs):
    root = corpus_inputs[2][0]
    rows = [{"message": {"role": "user", "content": "另一份手写记录。"}},
            {"message": {"role": "assistant", "content": [{"type": "text", "text": "前半\u2028后半"}],
                         "tool_calls": [{"arguments": {"optional": None}}]}}]
    write(root / "unicode" / "chat.jsonl", "\n".join(json.dumps(x, ensure_ascii=False) for x in rows), text=True)
    result = build_corpus(*corpus_inputs)
    manifest = json.loads(Path(result["manifest_ref"]["path"]).read_text())
    traces = [json.loads(Path(e["trajectory_ref"]["path"]).read_text()) for e in manifest["entries"]]
    record = next(t["records"][1] for t in traces if len(t["records"]) == 2
                  and t["records"][0]["content"] == "另一份手写记录。")
    assert record["content"][0]["text"] == "前半\u2028后半"
    assert record["tool_calls"][0]["arguments"] == {"optional": None}
