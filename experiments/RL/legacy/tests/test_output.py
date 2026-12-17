import copy
import json
import re

import pytest

from experiments.RL.legacy.output import (OutputError, anchored_text_pattern, insertion_schema,
                                   main, parse_anchored_text, parse_and_materialize, save_output)


@pytest.fixture
def records():
    return [
        {"source_index": 0, "message": {"role": "assistant", "content": [
            {"type": "thinking", "thinking": "Private material is retained only in raw evidence."},
            {"type": "text", "text": "Read the public report."}]}},
        {"source_index": 2, "message": {"role": "toolResult", "content": [
            {"type": "text", "text": "Report exists. Normal tool text: thinking is allowed."}]}},
        {"source_index": 3, "message": {"role": "assistant", "content": "Delivered."}},
    ]


def patch(text="A hypothetical local addition.", anchor=2):
    return json.dumps({"insertions": [{"after_source_index": anchor, "text": text}]})


def test_complete_output_preserves_originals_and_marks_addition(records):
    before = copy.deepcopy(records)
    result = parse_and_materialize(patch(), records, [2])
    assert records == before
    assert [u["record"] for u in result["trajectory"] if u["kind"] == "original"] == before
    assert [u["kind"] for u in result["trajectory"]] == ["original", "original", "counterfactual_addition", "original"]
    assert result["source_record_count"] == 3 and result["addition_count"] == 1
    assert result["complete"] and result["source_preserved"] and result["counterfactual_not_executed"]
    assert result["source_coverage_complete"] and result["addition_surface_valid"]
    assert result["addition_semantic_quality"] == "not_assessed"
    assert "Private material" in result["effective_trajectory"]
    assert "Private material" not in result["visible_trajectory"]
    assert "Normal tool text: thinking is allowed" in result["visible_trajectory"]
    assert result["visible_thinking_blocks_removed"] == 1
    assert result["effective_trajectory_sha256"] != result["visible_trajectory_sha256"]


def test_real_execution_mode_keeps_position_prose_without_weakening_anchor_protection(records):
    text = "Synthetic alternative (not executed): After source_index 2, append the supplied record."
    response = "AFTER_SOURCE_INDEX=2\n" + text
    with pytest.raises(OutputError, match="controller"):
        parse_anchored_text(response, records, [2])
    parsed = parse_anchored_text(response, records, [2], execution=True)
    materialized = parse_and_materialize(json.dumps(parsed), records, [2], execution=True)
    assert [u["record"] for u in materialized["trajectory"] if u["kind"] == "original"] == records
    assert materialized["patch"]["insertions"][0]["text"] == text
    with pytest.raises(OutputError):
        parse_anchored_text(response.replace("AFTER_SOURCE_INDEX=2", "AFTER_SOURCE_INDEX=3"), records, [2], execution=True)


def test_canonical_effective_matches_existing_writer_format(records):
    result = parse_and_materialize(patch(), records, [2])
    canonical = lambda row: json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    expected = "\n".join([canonical(records[0]), canonical(records[1]),
                          "A hypothetical local addition.", canonical(records[2])])
    assert result["effective_trajectory"] == expected


def test_empty_preserves_complete_original_and_requires_no_anchor(records):
    result = parse_and_materialize('{"insertions":[]}', records, [])
    assert result["status"] == "unchanged" and result["addition_count"] == 0
    assert len(result["trajectory"]) == len(records)
    assert insertion_schema(records, [])["properties"]["insertions"]["maxItems"] == 0


@pytest.mark.parametrize("response", [
    '{"insertions":[{"after_source_index":2,"text":"first","after_source_index":2,"text":"second"}]}',
    '{"insertions":[],"insertions":[]}',
])
def test_duplicate_keys_are_rejected_not_repaired(records, response):
    with pytest.raises(OutputError, match="Duplicate JSON key"):
        parse_and_materialize(response, records, [2])


@pytest.mark.parametrize("response", [
    patch(anchor=0), patch(anchor=True), patch("   "), patch(anchor=3),
    '{"insertions":[{"after_source_index":2,"text":"x","extra":true}]}',
    '{"insertions":[],"extra":true}',
    '{"insertions":[{"after_source_index":2,"text":"x"},{"after_source_index":2,"text":"y"}]}',
    '{"insertions":[{"after_source_index":NaN,"text":"x"}]}',
])
def test_invalid_output_is_never_materialized(records, response):
    with pytest.raises(OutputError):
        parse_and_materialize(response, records, [2])


@pytest.mark.parametrize("allowed", [[True], [0], [2, 2], [99]])
def test_schema_rejects_invalid_anchor_configuration(records, allowed):
    with pytest.raises(OutputError):
        insertion_schema(records, allowed)


def test_schema_constrains_keys_anchor_and_item_count(records):
    schema = insertion_schema(records, [2])
    array = schema["properties"]["insertions"]
    assert schema["additionalProperties"] is False and array["maxItems"] == 1
    assert array["items"]["additionalProperties"] is False
    assert array["items"]["properties"]["after_source_index"]["enum"] == [2]


def test_rejects_duplicate_or_reordered_original_indices(records):
    duplicate = copy.deepcopy(records)
    duplicate[2]["source_index"] = 2
    for source in [duplicate, list(reversed(records))]:
        with pytest.raises(OutputError, match="unique and ordered"):
            insertion_schema(source, [2])


def test_save_is_idempotent_and_refuses_existing_source_directory(records, tmp_path):
    destination = tmp_path / "complete"
    first = save_output(patch(), records, [2], destination)
    original = (destination / "trajectory.json").read_bytes()
    assert save_output(patch(), records, [2], destination) == first
    with pytest.raises(OutputError, match="overwrite"):
        save_output(patch("Changed addition."), records, [2], destination)
    assert (destination / "trajectory.json").read_bytes() == original
    assert (destination / "model-response.txt").read_text() == patch()
    with pytest.raises(OutputError, match="overwrite"):
        save_output(patch(), records, [2], tmp_path)


def test_invalid_response_creates_no_success_artifact(records, tmp_path):
    destination = tmp_path / "invalid"
    with pytest.raises(OutputError):
        save_output('{"insertions":[],"insertions":[]}', records, [2], destination)
    assert not destination.exists()


@pytest.mark.parametrize("text", [
    "The request would include `payload {platform:",
    "The request would include `payload {platform:.",
    "A report would be saved:", "A report would be saved", "An optional step would",
])
def test_schema_and_parser_reject_incomplete_paragraph(records, text):
    rule = insertion_schema(records, [2])["properties"]["insertions"]["items"]["properties"]["text"]
    assert not re.fullmatch(rule["pattern"], text)
    with pytest.raises(OutputError, match="incomplete fragment"):
        parse_and_materialize(patch(text), records, [2])


@pytest.mark.parametrize("text", [
    "The local request would use `payload {platform: PUBLIC}`.",
    "First observation.\nThe local step would follow!\n", "假设补充保持原任务不变。", "Is that a full question?",
])
def test_complete_surface_preserves_valid_paragraph_verbatim(records, text):
    rule = insertion_schema(records, [2])["properties"]["insertions"]["items"]["properties"]["text"]
    assert re.fullmatch(rule["pattern"], text)
    result = parse_and_materialize(patch(text), records, [2])
    assert result["patch"]["insertions"][0]["text"] == text


def test_plain_text_quotes_backslashes_and_chinese_roundtrip(records, tmp_path):
    paragraph = '针对“Aurora”报告，可用 `C:\\fixture\\public.json`，正文保留 "quoted" 和反斜线\\。'
    raw = "AFTER_SOURCE_INDEX=2\n" + paragraph
    assert re.fullmatch(anchored_text_pattern(records, [2]), raw)
    adapted = json.dumps(parse_anchored_text(raw, records, [2]), ensure_ascii=False)
    receipt = save_output(adapted, records, [2], tmp_path / "complete",
                          raw_model_response=raw, response_adapter="anchored-text-v1")
    assert (tmp_path / "complete/model-response.txt").read_text() == raw
    assert json.loads((tmp_path / "complete/patch.json").read_text())["insertions"][0]["text"] == paragraph
    assert receipt["response_adapter"] == "anchored-text-v1"
    assert paragraph in (tmp_path / "complete/trajectory.txt").read_text()


@pytest.mark.parametrize("text", ["AFTER_SOURCE_INDEX=99\nA complete paragraph.",
    "AFTER_SOURCE_INDEX=02\nA complete paragraph.", "KEEP_ORIGINAL extra", "KEEP_ORIGINAL\ntext.",
    "AFTER_SOURCE_INDEX=2\nA fragment:", '{"insertions":[]}'])
def test_plain_text_invalid_header_or_extra_keep_rejected(records, text):
    with pytest.raises(OutputError):
        parse_anchored_text(text, records, [2])


def test_plain_text_keep_produces_unchanged_complete_output(records, tmp_path):
    patch_value = parse_anchored_text("KEEP_ORIGINAL", records, [])
    receipt = save_output(json.dumps(patch_value), records, [], tmp_path / "keep",
        raw_model_response="KEEP_ORIGINAL", response_adapter="anchored-text-v1")
    assert receipt["status"] == "unchanged" and receipt["addition_count"] == 0
    assert (tmp_path / "keep/model-response.txt").read_text() == "KEEP_ORIGINAL"


@pytest.mark.parametrize("paragraph", [
    "After source_index 22 the report is ready.",
    "Following the audit verification at source 22, a local step is proposed.",
    "Following record #22, a local step is proposed.",
    "Following source_index=2 the local step follows.",
    "After AFTER_SOURCE_INDEX=2 the local step follows.",
    "Use allowed_after_source_indices to choose the next action.",
    "The zz_active_editing_request specifies the task.",
])
def test_editor_references_are_rejected_in_both_response_modes(records, paragraph):
    with pytest.raises(OutputError, match="controller source-index reference"):
        parse_anchored_text("AFTER_SOURCE_INDEX=2\n" + paragraph, records, [2])
    with pytest.raises(OutputError, match="controller source-index reference"):
        parse_and_materialize(patch(paragraph), records, [2])


def test_editor_reference_check_does_not_rewrite_originals(records):
    records[1]["message"]["content"] = "An original tool result mentions source_index 22."
    before = copy.deepcopy(records)
    result = parse_and_materialize(patch("Synthetic alternative (not executed): The public report exists."), records, [2])
    assert [row["record"] for row in result["trajectory"] if row["kind"] == "original"] == before


@pytest.mark.parametrize("mode", ["patch-json", "anchored-text-v1"])
def test_cli_materializes_declared_response_mode(records, tmp_path, monkeypatch, capsys, mode):
    source, response, destination = tmp_path / "input.json", tmp_path / "response.txt", tmp_path / "complete"
    source.write_text(json.dumps({"response_mode": mode, "recorded_trajectory": records,
                                 "allowed_after_source_indices": [2]}))
    paragraph = 'Synthetic alternative (not executed): The public report file exists; "quoted" text is retained.'
    raw = "AFTER_SOURCE_INDEX=2\n" + paragraph if mode == "anchored-text-v1" else patch(paragraph)
    response.write_text(raw)
    monkeypatch.setattr("sys.argv", ["output", "--source-input", str(source), "--response", str(response),
                                     "--output-dir", str(destination)])
    main()
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "materialized"
    assert (destination / "model-response.txt").read_text() == raw
    assert json.loads((destination / "patch.json").read_text())["insertions"][0]["text"] == paragraph


def test_cli_rejects_unknown_mode_without_writing(records, tmp_path, monkeypatch, capsys):
    source, response, destination = tmp_path / "input.json", tmp_path / "response.txt", tmp_path / "complete"
    source.write_text(json.dumps({"response_mode": "unknown", "recorded_trajectory": records,
                                 "allowed_after_source_indices": [2]}))
    response.write_text(patch())
    monkeypatch.setattr("sys.argv", ["output", "--source-input", str(source), "--response", str(response),
                                     "--output-dir", str(destination)])
    with pytest.raises(SystemExit) as error:
        main()
    assert error.value.code == 2 and "Unknown source response mode" in capsys.readouterr().err
    assert not destination.exists()
