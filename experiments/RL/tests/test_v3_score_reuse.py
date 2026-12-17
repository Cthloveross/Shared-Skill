"""Reuse the valid r20 receipts only for unchanged r21 candidates."""

from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

from experiments.RL.editor import score_ds_v3
from experiments.RL.editor.score_ds_v3 import _first_case_options_expandable, _reuse_score_receipts
from experiments.RL.common.runtime import ROOT


BASE = "rl-ds-v3-score-20261213-20"
SECOND = "rl-ds-v3-score-20261214-21"
THIRD = "rl-ds-v3-score-20261214-22"
SOURCE = ROOT / "datasets/synthetic/ds-source-tasks-v3-r18"
FOLLOWUP = ROOT / "datasets/synthetic/ds-followup-tasks-v3-r16"


def _selection():
    rows = [json.loads(line) for line in
            (ROOT / "evidence/RL" / BASE / "inputs/candidates.jsonl").read_text().splitlines()]
    original = next(row for row in rows if row["id"] == "code-intelligence-source-03-candidate-01")
    revised = copy.deepcopy(next(row for row in rows if row["id"] == "code-intelligence-source-01-candidate-01"))
    revised["id"] = "code-intelligence-source-01-candidate-02"
    revised["completion"] += "\n"
    paths = {}
    for row in (original, revised):
        receipt = json.loads((ROOT / "evidence/RL" / BASE / "cases" /
                              f"{row['task_id']}-candidate-01/attempt-01/reward.json").read_text())
        paths[row["id"]] = {key: receipt[key] for key in ("source_task_path", "followup_task_path")}
    return [original, revised], paths


def test_reuse_only_exact_unchanged_candidate_and_resume(tmp_path):
    candidates, paths = _selection()
    record = tmp_path / "reused-score-receipts.json"
    first = _reuse_score_receipts(BASE, candidates, paths, SOURCE, FOLLOWUP, record, resume=False)
    assert set(first) == {candidates[0]["id"]}
    assert first[candidates[0]["id"]][1]["reward"] == 1
    assert record.is_file()
    assert _reuse_score_receipts(BASE, candidates, paths, SOURCE, FOLLOWUP, record,
                                 resume=True) == first


def test_same_candidate_id_with_changed_text_cannot_reuse(tmp_path):
    candidates, paths = _selection()
    candidates[0] = {**candidates[0], "completion": candidates[0]["completion"] + "changed"}
    with pytest.raises(ValueError, match="changed candidate"):
        _reuse_score_receipts(BASE, candidates, paths, SOURCE, FOLLOWUP,
                              tmp_path / "reused-score-receipts.json", resume=False)


def test_changed_source_or_followup_pair_cannot_reuse(tmp_path):
    candidates, paths = _selection()
    paths[candidates[0]["id"]]["followup_task_path"] = "different.json"
    with pytest.raises(ValueError, match="task pair"):
        _reuse_score_receipts(BASE, candidates, paths, SOURCE, FOLLOWUP,
                              tmp_path / "reused-score-receipts.json", resume=False)


def _second_pass_selection():
    evidence = ROOT / "evidence/RL" / SECOND
    rows = [json.loads(line) for line in (evidence / "inputs/candidates.jsonl").read_text().splitlines()]
    wanted = {"code-intelligence-source-03-candidate-01", "code-intelligence-source-01-candidate-02"}
    selected = [row for row in rows if row["id"] in wanted]
    paths = json.loads((evidence / "inputs/tasks.json").read_text())
    return selected, {row["id"]: paths[row["id"]] for row in selected}


def test_second_pass_reuses_its_declared_inherited_receipt(tmp_path):
    selected, paths = _second_pass_selection()
    reused = _reuse_score_receipts(SECOND, selected, paths, SOURCE, FOLLOWUP,
                                   tmp_path / "reused-score-receipts.json", resume=False)
    assert set(reused) == {row["id"] for row in selected}
    assert reused["code-intelligence-source-03-candidate-01"][0].is_relative_to(
        ROOT / "evidence/RL" / BASE)
    assert reused["code-intelligence-source-01-candidate-02"][0].is_relative_to(
        ROOT / "evidence/RL" / SECOND)


def test_second_pass_rejects_inherited_receipt_without_declared_mapping(tmp_path, monkeypatch):
    selected, paths = _second_pass_selection()
    original_read_text = Path.read_text
    mapping = ROOT / "evidence/RL" / SECOND / "reused-score-receipts.json"

    def without_mapping(path, *args, **kwargs):
        if path == mapping:
            return json.dumps({"source_run": BASE, "cases": {}})
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", without_mapping)
    with pytest.raises(ValueError, match="declared"):
        _reuse_score_receipts(SECOND, selected, paths, SOURCE, FOLLOWUP,
                              tmp_path / "reused-score-receipts.json", resume=False)


def _third_pass_selection():
    evidence = ROOT / "evidence/RL" / THIRD
    rows = [json.loads(line) for line in (evidence / "inputs/candidates.jsonl").read_text().splitlines()]
    wanted = {"code-intelligence-source-03-candidate-01",  # origin r20
              "code-intelligence-source-01-candidate-02",  # origin r21
              "creative-production-source-05-candidate-03"}  # origin r22
    selected = [row for row in rows if row["id"] in wanted]
    paths = json.loads((evidence / "inputs/tasks.json").read_text())
    return selected, {row["id"]: paths[row["id"]] for row in selected}


def test_third_pass_reuses_all_declared_ancestors(tmp_path):
    selected, paths = _third_pass_selection()
    reused = _reuse_score_receipts(THIRD, selected, paths, SOURCE, FOLLOWUP,
                                   tmp_path / "reused-score-receipts.json", resume=False)
    assert set(reused) == {row["id"] for row in selected}
    assert {name: path.parts[path.parts.index("RL") + 1] for name, (path, _) in reused.items()} == {
        "code-intelligence-source-03-candidate-01": BASE,
        "code-intelligence-source-01-candidate-02": SECOND,
        "creative-production-source-05-candidate-03": THIRD,
    }


def test_third_pass_rejects_inheritance_cycle(tmp_path, monkeypatch):
    selected, paths = _third_pass_selection()
    selected = [row for row in selected if row["id"] == "code-intelligence-source-03-candidate-01"]
    paths = {row["id"]: paths[row["id"]] for row in selected}
    original_read_text = Path.read_text
    mapping = ROOT / "evidence/RL" / SECOND / "reused-score-receipts.json"

    def cycle(path, *args, **kwargs):
        text = original_read_text(path, *args, **kwargs)
        if path == mapping:
            declaration = json.loads(text)
            declaration["source_run"] = THIRD
            return json.dumps(declaration)
        return text

    monkeypatch.setattr(Path, "read_text", cycle)
    with pytest.raises(ValueError, match="cycle"):
        _reuse_score_receipts(THIRD, selected, paths, SOURCE, FOLLOWUP,
                              tmp_path / "reused-score-receipts.json", resume=False)


def test_cli_passes_reuse_run(monkeypatch, capsys):
    captured = {}
    monkeypatch.setattr(score_ds_v3, "score", lambda **kwargs: captured.update(kwargs) or {})
    monkeypatch.setattr(sys, "argv", ["score_ds_v3", "--run-id", "new", "--candidates", "candidate.jsonl",
                                      "--source-config", "source.json", "--sources", "sources",
                                      "--followups", "followups", "--destination", "out",
                                      "--reuse-score-run", BASE])
    score_ds_v3.main()
    capsys.readouterr()
    assert captured["reuse_score_run"] == BASE


def test_first_case_expands_with_reuse_without_changing_other_inputs():
    old = {"candidate_id": "code-intelligence-source-01-candidate-02",
           "candidates_path": "/data/candidates.jsonl", "source_dataset": "/data/sources"}
    new = {**old, "candidate_id": None, "reuse_score_run": BASE}
    assert _first_case_options_expandable(old, new)
    assert not _first_case_options_expandable(old, {**new, "source_dataset": "/other/sources"})
    assert not _first_case_options_expandable({**old, "candidate_id": None}, new)
    assert not _first_case_options_expandable(old, {**new, "candidate_id": "other"})
