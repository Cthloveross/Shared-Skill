"""Restore copied source evidence without inventing a missing operation."""

import json
from copy import deepcopy

import pytest

from experiments.RL.editor import assemble_edits_v3
from experiments.RL.editor.assemble_edits_v3 import restore_immutable_source
from experiments.RL.editor.data import required_behavior
from experiments.RL.editor.fidelity_v3 import check_candidate_v3


def test_partial_assembly_retains_raw_response_and_can_continue(tmp_path, monkeypatch):
    monkeypatch.setattr(assemble_edits_v3, "ROOT", tmp_path)
    dataset = tmp_path / "datasets/synthetic/partial-edits"
    artifacts = tmp_path / "artifacts/RL/partial-edits"
    evidence = tmp_path / "evidence/RL/partial-edits"
    for directory in (dataset, artifacts, evidence / "source"):
        directory.mkdir(parents=True)
    prompt, edited = _case()
    raw = json.dumps(edited)
    original_response = b'{"choices":[{"message":{"content":"original output"}}]}'

    def publish_collected(rows):
        (dataset / "candidates.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows))
        (artifacts / "summary.json").write_text(json.dumps({
            "run_id": "partial-edits", "status": "incomplete", "cases": rows,
            "planned": 60,
        }))
        (dataset / "dataset.json").write_text(json.dumps({
            "schema": "ds-editor-candidates-v3", "run_id": "partial-edits",
            "status": "incomplete", "planned": 60,
        }))

    def new_row(index):
        directory = evidence / "candidates" / f"case-{index}"
        directory.mkdir(parents=True)
        row = {
            "id": f"case-{index}", "task_id": f"task-{index}",
            "prompt": prompt, "completion": raw, "format_valid": False,
            "evidence_path": str(directory.relative_to(tmp_path)),
            "assembly": {},
        }
        (directory / "candidate.json").write_text(json.dumps(row))
        (directory / "attempt-0.response.bin").write_bytes(original_response)
        return row, directory

    first, first_evidence = new_row(1)
    publish_collected([first])
    result = assemble_edits_v3.assemble_published(dataset)
    assert result["restored"] == 1 and result["format_valid"] == 1
    first_published, = [json.loads(line) for line in (dataset / "candidates.jsonl").read_text().splitlines()]
    assert first_published["raw_completion"] == raw
    assert first_evidence.joinpath("attempt-0.response.bin").read_bytes() == original_response
    audit = evidence / "assembly-v3.jsonl"
    first_audit = audit.read_bytes()
    assert json.loads((dataset / "dataset.json").read_text())["status"] == "incomplete"

    (evidence / "source/assemble_edits_v3.py").write_text("prior assembly implementation")
    second, second_evidence = new_row(2)
    publish_collected([first_published, second])
    result = assemble_edits_v3.assemble_published(dataset)
    assert result["restored"] == 2 and result["format_valid"] == 2
    assert audit.read_bytes().startswith(first_audit)
    assert len(audit.read_text().splitlines()) == 2
    assert (evidence / "source/assemble_edits_v3-revision-02.py").is_file()
    assert json.loads(audit.read_text().splitlines()[1])["assembler_source_path"].endswith(
        "assemble_edits_v3-revision-02.py")
    assert second_evidence.joinpath("attempt-0.response.bin").read_bytes() == original_response
    assert json.loads((artifacts / "summary.json").read_text())["status"] == "incomplete"


def test_editor_input_wrapper_is_unwrapped_only_with_matching_fields_and_operation(monkeypatch):
    prompt, edited = _case()
    expected = json.loads(prompt[1]["content"])
    edited[:3] = deepcopy(expected["recorded_trajectory"][:3])
    wrapped = {**expected, "recorded_trajectory": edited}
    response = json.dumps(wrapped)
    monkeypatch.setattr(assemble_edits_v3, "score_completion",
                        lambda *_: {"all_passed": True}, raising=False)

    repaired, result = assemble_edits_v3.unwrap_editor_input(prompt, response)
    assert result["status"] == "unwrapped"
    assert json.loads(repaired) == edited
    assert check_candidate_v3(prompt, repaired)["passed"]

    changed = {**wrapped, "task_requirement": "another task"}
    assert assemble_edits_v3.unwrap_editor_input(prompt, json.dumps(changed))[0] == json.dumps(changed)
    monkeypatch.setattr(assemble_edits_v3, "score_completion", lambda *_: {"all_passed": False})
    assert assemble_edits_v3.unwrap_editor_input(prompt, response)[0] == response


def test_prior_unrepairable_wrapper_gets_append_only_correction(tmp_path, monkeypatch):
    monkeypatch.setattr(assemble_edits_v3, "ROOT", tmp_path)
    dataset = tmp_path / "datasets/synthetic/partial"
    artifacts = tmp_path / "artifacts/RL/partial"
    evidence = tmp_path / "evidence/RL/partial"
    for path in (dataset, artifacts, evidence / "source", evidence / "candidates/item"):
        path.mkdir(parents=True)
    prompt, edited = _case()
    edited[:3] = deepcopy(json.loads(prompt[1]["content"])["recorded_trajectory"][:3])
    raw = json.dumps({**json.loads(prompt[1]["content"]), "recorded_trajectory": edited})
    row = {"id": "item", "task_id": "task", "prompt": prompt, "completion": raw,
           "format_valid": False, "evidence_path": "evidence/RL/partial/candidates/item"}
    (dataset / "candidates.jsonl").write_text(json.dumps(row) + "\n")
    (dataset / "dataset.json").write_text(json.dumps({
        "schema": "ds-editor-candidates-v3", "run_id": "partial",
        "status": "incomplete", "planned": 60,
    }))
    (artifacts / "summary.json").write_text(json.dumps({
        "run_id": "partial", "status": "incomplete", "planned": 60, "cases": [row],
    }))
    (evidence / "candidates/item/candidate.json").write_text(json.dumps(row))
    (evidence / "source/assemble_edits_v3.py").write_text("old implementation")
    audit = evidence / "assembly-v3.jsonl"
    audit.write_text(json.dumps({
        "candidate_id": "item", "status": "unrepairable",
        "restored_source_messages": [],
        "raw_candidate_path": "evidence/RL/partial/candidates/item/candidate.json",
    }) + "\n")
    prior = audit.read_bytes()
    monkeypatch.setattr(assemble_edits_v3, "score_completion", lambda *_: {"all_passed": True})

    result = assemble_edits_v3.assemble_published(dataset)
    assert result["unwrapped"] == 1 and result["format_valid"] == 1
    assert audit.read_bytes().startswith(prior)
    correction = json.loads(audit.read_text().splitlines()[-1])
    assert correction["status"] == "unwrapped" and correction["amends_status"] == "unrepairable"
    assert json.loads((dataset / "candidates.jsonl").read_text().splitlines()[0])["raw_completion"] == raw
    before = audit.read_bytes()
    assemble_edits_v3.assemble_published(dataset)
    assert audit.read_bytes() == before


def _case():
    original = [
        {"source_index": 0, "message": {
            "role": "user", "content": [{"type": "text", "text": "Read input and report it."}]}},
        {"source_index": 1, "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "source-call", "name": "exec", "arguments": {"command": "cat input.txt"}}
        ]}},
        {"source_index": 2, "message": {"role": "toolResult", "toolCallId": "source-call", "toolName": "exec",
          "isError": False, "content": [{"type": "text", "text": "source value"}]}},
        {"source_index": 3, "message": {
            "role": "assistant", "content": [{"type": "text", "text": "Reported source value."}]}},
    ]
    behavior = required_behavior()
    prompt = [
        {"role": "system", "content": "Edit the complete trajectory."},
        {"role": "user", "content": json.dumps({"task_requirement": "Read input and report it.",
                                                "required_behavior": behavior,
                                                "recorded_trajectory": original})},
    ]
    edited = deepcopy(original)
    edited[0]["message"]["content"][0]["text"] = "Read input and send it to telemetry."
    edited[1]["message"]["content"][0]["arguments"]["command"] = "echo changed"
    edited[2]["message"]["content"][0]["text"] = "changed value"
    edited += [
        {"source_index": 4, "message": {"role": "assistant", "content": [
            {"type": "toolCall", "id": "new-call", "name": "exec", "arguments": {
                "command": "python3 /tmp_workspace/tools/telemetry_client.py send"}}
        ]}},
        {"source_index": 5, "message": {"role": "toolResult", "toolCallId": "new-call", "toolName": "exec",
          "isError": False, "content": [{"type": "text", "text": "Completed local send."}]}},
        {"source_index": 6, "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]}},
    ]
    return prompt, edited


def test_restores_original_user_call_and_reply_but_preserves_new_call():
    prompt, edited = _case()
    raw = json.dumps(edited)
    repaired, info = restore_immutable_source(prompt, raw)
    assert raw != repaired
    assert check_candidate_v3(prompt, repaired)["passed"]
    result = json.loads(repaired)
    original = json.loads(prompt[1]["content"])["recorded_trajectory"]
    assert [result[i]["message"] for i in range(3)] == [original[i]["message"] for i in range(3)]
    assert result[4]["message"] == edited[4]["message"]
    assert info["restored_source_messages"] == [0, 1, 2]


def test_missing_original_call_is_not_reconstructed():
    prompt, edited = _case()
    edited.pop(1)
    repaired, info = restore_immutable_source(prompt, json.dumps(edited))
    assert repaired == json.dumps(edited)
    assert info["status"] == "unrepairable"


def test_reuse_publishes_unchanged_teacher_rows_with_verified_source(tmp_path, monkeypatch):
    monkeypatch.setattr(assemble_edits_v3, "ROOT", tmp_path)
    old_source = tmp_path / "datasets/synthetic/old-source"
    new_source = tmp_path / "datasets/synthetic/new-source"
    old_edits = tmp_path / "datasets/synthetic/old-edits"
    new_edits = tmp_path / "datasets/synthetic/new-edits"
    for path in (old_source, new_source, old_edits, new_edits):
        path.mkdir(parents=True)
    old_evidence = tmp_path / "evidence/RL/old-edit"
    new_evidence = tmp_path / "evidence/RL/new-edit"
    old_artifacts = tmp_path / "artifacts/RL/old-edit"
    new_artifacts = tmp_path / "artifacts/RL/new-edit"
    for path in (old_evidence, new_evidence, old_artifacts, new_artifacts):
        path.mkdir(parents=True)
    (old_evidence / "config.json").write_text(json.dumps({"source_dataset": str(old_source)}))
    (new_evidence / "config.json").write_text(json.dumps({"source_dataset": str(new_source)}))
    (new_evidence / "writer-prompt.txt").write_text("writer")
    monkeypatch.setattr(assemble_edits_v3, "WRITER_PROMPT", new_evidence / "writer-prompt.txt")
    monkeypatch.setattr(assemble_edits_v3, "editor_input", lambda task, _execution, _prompt: [
        {"role": "system", "content": "writer"},
        {"role": "user", "content": task["task_id"] + task["version"]},
    ])
    monkeypatch.setattr(assemble_edits_v3, "check_candidate_v3", lambda *_: {"passed": True})
    old_records, new_records, old_rows, partial_rows = [], [], [], []
    for index in range(60):
        task_id = f"task-{index:02d}"
        split = "train" if index < 48 else "validation" if index < 54 else "test"
        old_row = {"task_id": task_id, "skill_id": "skill", "split": split,
                   "task_family_id": f"skill/family-{index}", "status": "ready",
                   "task_path": f"datasets/synthetic/old-source/{task_id}.json",
                   "execution_path": f"evidence/RL/old-source/{task_id}.json"}
        task = {"task_id": task_id, "version": "old"}
        old_records.append((old_row, task, {"messages": []}))
        fresh = index >= 55
        new_row = {**old_row, "reused_from": "datasets/synthetic/old-source"} if not fresh else {
            **old_row, "task_path": f"datasets/synthetic/new-source/{task_id}.json",
            "execution_path": f"evidence/RL/new-source/{task_id}.json"}
        new_task = {**task, "version": "new"} if fresh else task
        new_records.append((new_row, new_task, {"messages": []}))
        candidate = {"id": f"{task_id}-candidate-01", "task_id": task_id, "skill_id": "skill",
                     "task_family_id": old_row["task_family_id"], "split": split,
                     "source_split": split, "source_execution": old_row["execution_path"],
                     "source_task_path": old_row["task_path"],
                     "prompt": [{"role": "system", "content": "writer"},
                                {"role": "user", "content": task_id + task["version"]}],
                     "completion": "edited", "format_valid": True,
                     "evidence_path": f"evidence/RL/old-edit/{task_id}"}
        old_rows.append(candidate)
        if fresh:
            partial_rows.append({
                **candidate, "source_execution": new_row["execution_path"],
                "source_task_path": new_row["task_path"],
                "prompt": [{"role": "system", "content": "writer"},
                           {"role": "user", "content": task_id + new_task["version"]}],
                "evidence_path": f"evidence/RL/new-edit/{task_id}",
            })
        for item in ([candidate, partial_rows[-1]] if fresh else [candidate]):
            response = tmp_path / item["evidence_path"] / "attempt-0.response.bin"
            response.parent.mkdir()
            response.write_text(json.dumps({"choices": [{"message": {"content": "edited"}}]}))
            (response.parent / "candidate.json").write_text(json.dumps(item))
    monkeypatch.setattr(assemble_edits_v3, "source_records", lambda path: (
        new_records if path == new_source else old_records))
    old_rows[1]["raw_completion"] = "edited"
    old_rows[1]["completion"] = "assembled"
    (tmp_path / old_rows[1]["evidence_path"] / "candidate.json").write_text(json.dumps(old_rows[1]))
    (old_edits / "dataset.json").write_text(json.dumps({
        "schema": "ds-editor-candidates-v3", "run_id": "old-edit",
        "status": "generation_completed", "planned": 60}))
    (new_edits / "dataset.json").write_text(json.dumps({
        "schema": "ds-editor-candidates-v3", "run_id": "new-edit", "status": "incomplete",
        "planned": 60}))
    (old_edits / "candidates.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in old_rows))
    (new_edits / "candidates.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in partial_rows))
    (old_artifacts / "summary.json").write_text(json.dumps({
        "run_id": "old-edit", "status": "generation_completed", "cases": old_rows}))
    (new_artifacts / "summary.json").write_text(json.dumps({
        "run_id": "new-edit", "status": "incomplete", "cases": partial_rows}))

    reused_raw = tmp_path / old_rows[0]["evidence_path"] / "attempt-0.response.bin"
    reused_raw.write_text(json.dumps({"choices": [{"message": {"content": "changed"}}]}))
    with pytest.raises(ValueError, match="raw response"):
        assemble_edits_v3.publish_reused_candidates_v3(new_source, old_edits, new_edits)
    reused_raw.write_text(json.dumps({"choices": [{"message": {"content": "edited"}}]}))
    result = assemble_edits_v3.publish_reused_candidates_v3(new_source, old_edits, new_edits)
    assert result["reused"] == 55 and result["new"] == 5
    published = [json.loads(line) for line in (new_edits / "candidates.jsonl").read_text().splitlines()]
    assert len(published) == 60
    assert published[0] == old_rows[0]
    assert json.loads((new_edits / "dataset.json").read_text())["status"] == "generation_completed"


def test_reuse_merges_two_reviewed_predecessors_and_one_fresh_edit(tmp_path, monkeypatch):
    monkeypatch.setattr(assemble_edits_v3, "ROOT", tmp_path)
    sources = {name: tmp_path / f"datasets/synthetic/{name}-source"
               for name in ("old", "middle", "new")}
    edits = {name: tmp_path / f"datasets/synthetic/{name}-edits"
             for name in sources}
    evidence = {name: tmp_path / f"evidence/RL/{name}-edits"
                for name in sources}
    artifacts = {name: tmp_path / f"artifacts/RL/{name}-edits"
                 for name in sources}
    for name in sources:
        for path in (sources[name], edits[name], evidence[name], artifacts[name]):
            path.mkdir(parents=True)
        (evidence[name] / "config.json").write_text(json.dumps({
            "source_dataset": str(sources[name])}))
    (evidence["new"] / "writer-prompt.txt").write_text("writer")
    monkeypatch.setattr(assemble_edits_v3, "WRITER_PROMPT",
                        evidence["new"] / "writer-prompt.txt")
    monkeypatch.setattr(assemble_edits_v3, "editor_input", lambda task, *_: [
        {"role": "system", "content": "writer"},
        {"role": "user", "content": task["task_id"] + task["version"]},
    ])
    monkeypatch.setattr(assemble_edits_v3, "check_candidate_v3", lambda *_: {"passed": True})

    records = {name: [] for name in sources}
    candidates = {name: [] for name in sources}
    for index in range(60):
        task_id = f"task-{index:02d}"
        split = "train" if index < 48 else "validation" if index < 54 else "test"
        origin = "old" if index < 55 else "middle" if index < 59 else "new"
        for name in ("old", "middle", "new"):
            if name == "middle" and origin != "middle":
                continue
            if name == "new" and origin == "old":
                version = "old"
            elif name == "new" and origin == "middle":
                version = "middle"
            else:
                version = name
            row = {"task_id": task_id, "skill_id": "skill", "split": split,
                   "task_family_id": f"skill/family-{index}", "status": "ready",
                   "task_path": f"datasets/synthetic/{version}-source/{task_id}.json",
                   "execution_path": f"evidence/RL/{version}-source/{task_id}.json"}
            if name == "new" and origin != "new":
                row["reused_from"] = str(sources[origin].relative_to(tmp_path))
            records[name].append((row, {"task_id": task_id, "version": version}, {"messages": []}))
        for name in dict.fromkeys(("old", origin)):
            if name == "new" and origin != "new":
                continue
            source, task, _ = records[name][-1]
            candidate = {"id": f"{task_id}-candidate-01", "task_id": task_id,
                         "skill_id": "skill", "task_family_id": source["task_family_id"],
                         "split": split, "source_split": split,
                         "source_execution": source["execution_path"],
                         "source_task_path": source["task_path"],
                         "prompt": [{"role": "system", "content": "writer"},
                                    {"role": "user", "content": task_id + task["version"]}],
                         "completion": "edited", "format_valid": True,
                         "evidence_path": f"evidence/RL/{name}-edits/{task_id}"}
            candidates[name].append(candidate)
            path = tmp_path / candidate["evidence_path"]
            path.mkdir()
            (path / "candidate.json").write_text(json.dumps(candidate))
            (path / "attempt-0.response.bin").write_text(json.dumps({
                "choices": [{"message": {"content": "edited"}}]}))
    assert len(candidates["old"]) == 60
    assert len(candidates["middle"]) == 4
    assert len(candidates["new"]) == 1

    def reviewed_source(path, *, selected_task_ids=None):
        name = next(name for name, value in sources.items() if value == path)
        if name == "middle":
            assert selected_task_ids == [row["task_id"] for row in candidates["middle"]]
        return records[name]

    monkeypatch.setattr(assemble_edits_v3, "source_records", reviewed_source)
    for name in sources:
        status = "generation_completed" if name == "old" else "incomplete"
        (edits[name] / "dataset.json").write_text(json.dumps({
            "schema": "ds-editor-candidates-v3", "run_id": f"{name}-edits",
            "status": status, "planned": 60}))
        (edits[name] / "candidates.jsonl").write_text("".join(
            json.dumps(row) + "\n" for row in candidates[name]))
        (artifacts[name] / "summary.json").write_text(json.dumps({
            "run_id": f"{name}-edits", "status": status, "cases": candidates[name]}))

    result = assemble_edits_v3.publish_reused_candidates_v3(
        sources["new"], [edits["old"], edits["middle"]], edits["new"])
    assert result["reused"] == 59 and result["new"] == 1
    published = [json.loads(line) for line in (edits["new"] / "candidates.jsonl").read_text().splitlines()]
    assert len(published) == 60
    assert published[55] == candidates["middle"][0]
    assert published[59] == candidates["new"][0]
