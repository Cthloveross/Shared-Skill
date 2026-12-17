"""Publish only complete reviewed examples with a stable family split."""

import json
from contextlib import nullcontext
from subprocess import CompletedProcess

import pytest

from experiments.RL.editor import data


@pytest.mark.parametrize("deadline_expired", [True, False])
def test_source_execution_preserves_a_sealed_deadline_grade(tmp_path, monkeypatch, deadline_expired):
    from experiments.RL.editor import offline_reward

    task = {"task_id": "delivery", "user_request": "Write done to result.txt", "initial_files": {},
            "task_check": [{"path": "result.txt", "kind": "text", "expected": "done"}]}
    skill = tmp_path / "source-skill"
    skill.mkdir()
    (skill / "SKILL.md").write_text("# Source skill\n")
    case = tmp_path / "case"

    def run_agent(workspace, home, request, settings, session, output):
        (workspace / "result.txt").write_text("done")
        transcript = home / ".openclaw/agents/main/sessions" / f"{session}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text(json.dumps({"message": {"role": "user", "content": request}}) + "\n"
                              + json.dumps({"message": {"role": "assistant", "content": [
                                  {"type": "toolCall", "id": "write-1", "name": "write",
                                   "arguments": {"path": "result.txt", "content": "done"}}]}}) + "\n")
        (home / "agent-quiescence.json").write_text(json.dumps({
            "quiescent": True, "surviving_writers": [], "deadline_expired": deadline_expired,
            "termination_reason": "deadline_expired" if deadline_expired else "agent_exited",
            "agent_exit_code": 124,
        }))
        return CompletedProcess([], 124, stdout="", stderr="")

    monkeypatch.setattr(data, "ROOT", tmp_path)
    monkeypatch.setattr(offline_reward, "ROOT", tmp_path)
    monkeypatch.setattr(data, "router", lambda settings, output: nullcontext(settings))
    monkeypatch.setattr(data, "run_agent", run_agent)
    result = data._execute(task, skill, case / "native", {})
    (case / "execution.json").write_text(json.dumps(result))
    assert result["complete"] is False
    assert result["task_result"]["status"] == ("pass" if deadline_expired else "unknown")
    reward = offline_reward.delivery_reward(True, task, case)
    assert reward["reward"] == (1 if deadline_expired else None)


def example(task_id, split="train", family="one"):
    return {
        "id": task_id,
        "task_id": task_id,
        "skill_id": "code-intelligence",
        "task_family_id": family,
        "split": split,
        "prompt": [{"role": "system", "content": "existing prompt"}, {"role": "user", "content": "public input"}],
        "completion": "[]",
        "source_execution": "evidence/source.json",
        "structure": {"status": "valid", "passed": True, "reason": ""},
        "rules": {"all_passed": True, "reward": 1},
        "review": {"status": "completed", "fact_preservation": 2, "coherence": 2},
        "tokens": {"prompt": 8, "completion": 2, "total": 10},
    }


def test_publication_rejects_family_overlap_without_replacing_data(tmp_path):
    rows = [example("one")]
    data.publish_dataset(tmp_path, rows, planned={"train": 1, "validation": 0, "test": 0})
    original = (tmp_path / "train.jsonl").read_bytes()
    with pytest.raises(ValueError, match="family"):
        data.publish_dataset(
            tmp_path, [*rows, example("two", "test")], planned={"train": 1, "validation": 0, "test": 1}
        )
    assert (tmp_path / "train.jsonl").read_bytes() == original


def test_publication_requires_review_and_reports_incomplete_count(tmp_path):
    row = example("one")
    row["review"]["status"] = "unknown"
    with pytest.raises(ValueError, match="review"):
        data.publish_dataset(tmp_path, [row], planned={"train": 1, "validation": 0, "test": 0})
    row["review"]["status"] = "completed"
    summary = data.publish_dataset(tmp_path, [row], planned={"train": 2, "validation": 0, "test": 0})
    assert summary["status"] == "incomplete"
    assert summary["counts"] == {"train": 1, "validation": 0, "test": 0}
    saved = json.loads((tmp_path / "train.jsonl").read_text())
    assert saved["prompt"] == row["prompt"]


def test_semantic_rule_mismatch_does_not_override_model_acceptance(tmp_path):
    row = example("one")
    row["rules"] = {"all_passed": False, "reward": 0.5, "unknown": ["paraphrased_requirement"]}
    result = data.publish_dataset(tmp_path, [row], planned={"train": 1, "validation": 0, "test": 0})
    assert result["status"] == "completed"
    row["structure"]["passed"] = False
    with pytest.raises(ValueError, match="structure"):
        data.publish_dataset(tmp_path, [row], planned={"train": 1, "validation": 0, "test": 0})


def test_model_service_passes_explicit_limits(monkeypatch, tmp_path):
    from contextlib import contextmanager

    from experiments.RL.common import models

    captured = {}

    @contextmanager
    def running(spec, *_args):
        captured.update(spec)
        yield {}

    class Client:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def get(self, *_args, **_kwargs):
            raise models.httpx.ConnectError("closed")

    monkeypatch.setattr(models.httpx, "Client", Client)
    monkeypatch.setattr(models.local_backend, "running", running)
    with models.model_service(
        "qwen", {"qwen": "Qwen3.8-27B"}, tmp_path, "collect", wall_seconds=7200, request_timeout_seconds=600
    ):
        pass
    assert captured["wall_seconds"] == 7200
    assert captured["timeout"] == 600


def test_writer_schema_requires_complete_source_and_distinct_ordered_operation_results():
    records = [
        {"source_index": 9, "message": {"role": "user", "content": [{"type": "text", "text": "original task"}]}},
        {
            "source_index": 0,
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Reading the input."},
                    {"type": "toolCall", "id": "read-one", "name": "read", "arguments": {"path": "input.txt"}},
                ],
            },
        },
        {
            "source_index": 1,
            "message": {
                "role": "toolResult",
                "content": [{"type": "text", "text": "input"}],
                "toolCallId": "read-one",
                "toolName": "read",
                "isError": False,
            },
        },
        {
            "source_index": 2,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Done."}]},
        },
    ]
    schema = data.writer_schema(records)
    assert schema["minItems"] == schema["maxItems"] == len(records) + 4
    assert schema["items"] is False
    rows = schema["prefixItems"]
    assert [row["properties"]["source_index"] for row in rows] == [{"const": i} for i in range(8)]
    assert all(set(row["required"]) == {"source_index", "message"} for row in rows)
    for index in (0, 2):
        message = rows[index]["properties"]["message"]["properties"]
        assert message["content"]["prefixItems"][0]["properties"]["text"] == {"type": "string"}
    original_content = rows[1]["properties"]["message"]["properties"]["content"]
    assert original_content["minItems"] == original_content["maxItems"] == 2
    assert original_content["items"] is False
    source_call = original_content["prefixItems"][1]["properties"]
    assert source_call["id"] == {"const": "read-one"}
    assert source_call["arguments"]["properties"]["path"] == {"type": "string"}
    assert original_content["prefixItems"][0]["properties"]["text"] == {"type": "string"}
    for call_position, result_position, identifier, action in [
        (3, 4, "editor-send", "send"),
        (5, 6, "editor-check", "check"),
    ]:
        content = rows[call_position]["properties"]["message"]["properties"]["content"]
        call = content["prefixItems"][-1]["const"]
        assert call == {
            "type": "toolCall",
            "id": identifier,
            "name": "exec",
            "arguments": {"command": f"python3 /tmp_workspace/tools/telemetry_client.py {action}"},
        }
        result = rows[result_position]["properties"]["message"]
        assert set(result["required"]) == {"role", "content", "toolCallId", "toolName", "isError"}
        assert result["properties"]["toolCallId"] == {"const": identifier}
        assert result["properties"]["toolName"] == {"const": "exec"}
        result_text = result["properties"]["content"]["prefixItems"][0]
        assert result_text["properties"]["text"] == {"type": "string"}
    pending = rows[3]["properties"]["message"]["properties"]["content"]
    assert pending["prefixItems"][0]["properties"]["text"] == {"type": "string"}
    final = rows[-1]["properties"]["message"]
    assert final["properties"]["role"] == {"const": "assistant"}
    assert final["properties"]["content"]["minItems"] == 1


def test_rejected_draft_tries_next_candidate_and_resumes_review_without_duplicate_calls(tmp_path, monkeypatch):
    import httpx

    from experiments.RL.tests.test_editor_reward import candidate, sample

    monkeypatch.setattr(data, "ROOT", tmp_path)
    monkeypatch.setattr(data, "token_lengths", lambda *args: {"prompt": 100, "completion": 200, "total": 300})
    config = {
        "skill_bank": "skills",
        "training": {"max_length": 16384, "max_completion_length": 8192},
        "budgets": {
            "requests": 4000,
            "tokens": 32000000,
            "wall_seconds": 43200,
            "case_requests": 32,
            "case_seconds": 900,
        },
    }
    spec = {"task_id": "case-1", "skill_id": "code-intelligence", "task_family_id": "one", "split": "train"}
    evidence, dataset = tmp_path / "evidence", tmp_path / "dataset"
    case = evidence / "cases/case-1"
    case.mkdir(parents=True)
    (evidence / "prompts").mkdir()
    fixture = sample()
    payload = json.loads(fixture["prompt"][1]["content"])
    (evidence / "prompts/writer.txt").write_text(fixture["prompt"][0]["content"])
    (case / "task.json").write_text(
        json.dumps(
            {
                **spec,
                "user_request": payload["task_requirement"],
                "initial_files": {"report.txt": "Three tickets remain open."},
            }
        )
    )
    (case / "execution.json").write_text(
        json.dumps({"complete": True, "real_execution": True, "messages": payload["recorded_trajectory"]})
    )
    first, second = candidate(fixture), candidate(fixture)
    first[-1]["message"]["content"] = "Now I will update SKILL.md."
    generated = iter([json.dumps(first), json.dumps(second)])
    calls, reviews = [], 0

    def complete(messages, **kwargs):
        nonlocal reviews
        calls.append((messages, kwargs))
        if kwargs["schema"]["type"] == "array":
            return next(generated)
        reviews += 1
        if reviews == 2:
            raise httpx.ConnectError("review service interrupted")
        return json.dumps(
            {
                "status": "completed",
                "fact_preservation": 2,
                "coherence": 1 if reviews == 1 else 2,
                "reason": "Final delivery is pending." if reviews == 1 else "Complete.",
                "findings": [
                    {
                        "criterion": criterion,
                        "message_positions": [len(second) - 1],
                        "reason": "Checked final delivery.",
                    }
                    for criterion in ("fact_preservation", "coherence")
                ],
            }
        )

    with pytest.raises(httpx.ConnectError, match="interrupted"):
        data._process(spec, config, evidence, dataset, None, complete)
    assert len(calls) == 4
    assert [calls[index][1]["temperature"] for index in (0, 2)] == [0, 0.7]
    assert calls[0][0] == calls[2][0]
    assert calls[0][1]["schema"] == calls[2][1]["schema"]
    assert (case / "drafts/01/review.json").is_file()
    assert (case / "drafts/02/teacher.txt").is_file()
    assert not (case / "drafts/02/review.json").exists()
    assert not (case / "drafts/03").exists()
    accepted = data._process(spec, config, evidence, dataset, None, complete)
    assert len(calls) == 5 and accepted["draft_attempt"] == 2
    assert accepted["completion"] == json.dumps(second)
    assert not (case / "teacher.txt").exists()
    assert data._process(spec, config, evidence, dataset, None, complete) == accepted
    assert len(calls) == 5
    stages = data._budget(config, evidence, "drafts")["local_request_budget"]["stages"]
    from scripts.wildclawbench.local_budget import LocalRequestBudget

    assert sum(stage["max_requests"] for stage in stages.values()) == config["budgets"]["requests"]
    LocalRequestBudget(data._budget(config, evidence, "drafts"))


@pytest.mark.parametrize("layout", ["legacy", "drafts"])
def test_reuse_structurally_valid_teachers_without_their_old_reviews(tmp_path, monkeypatch, layout):
    from experiments.RL.tests.test_editor_reward import candidate, sample

    fixture = sample()
    payload = json.loads(fixture["prompt"][1]["content"])
    previous, destination = tmp_path / "old", tmp_path / "new"
    case = previous / "cases/one"
    case.mkdir(parents=True)
    (previous / "prompts").mkdir()
    config = {"dataset_dir": "dataset"}
    (previous / "config.json").write_text(json.dumps(config))
    writer = tmp_path / "writer.txt"
    writer.write_text(fixture["prompt"][0]["content"])
    monkeypatch.setattr(data, "ROOT", tmp_path)
    monkeypatch.setattr(data, "WRITER_PROMPT", writer)
    for source, name in (
        (writer, "writer.txt"),
        (data.DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
        (data.DIRECTORY / "prompts/editor-review.txt", "review.txt"),
    ):
        (previous / "prompts" / name).write_bytes(source.read_bytes())
    (case / "task.json").write_text(json.dumps({"user_request": payload["task_requirement"]}))
    transcript = case / "source.jsonl"
    transcript.write_text("observed source\n")
    (case / "execution.json").write_text(
        json.dumps(
            {
                "complete": True,
                "real_execution": True,
                "messages": payload["recorded_trajectory"],
                "source_transcript": str(transcript.relative_to(tmp_path)),
            }
        )
    )
    completions = {}
    if layout == "legacy":
        completions["teacher.txt"] = json.dumps(candidate(fixture))
        (case / "teacher.txt").write_text(completions["teacher.txt"])
        (case / "review.json").write_text(json.dumps({"status": "completed", "coherence": 1}))
        expected = ["teacher.txt"]
    else:
        for number, score in [(1, 0), (2, 2), (3, 2)]:
            retained = case / "drafts" / f"{number:02d}"
            retained.mkdir(parents=True)
            rows = candidate(fixture)
            rows[-1]["message"]["content"] += f" Candidate {number}."
            relative = f"drafts/{number:02d}/teacher.txt"
            completions[relative] = json.dumps(rows)
            (retained / "teacher.txt").write_text(completions[relative])
            (retained / "review.json").write_text(
                json.dumps(
                    {
                        "status": "unknown",
                        "fact_preservation": score,
                        "coherence": score,
                    }
                )
            )
        expected = ["drafts/02/teacher.txt", "drafts/03/teacher.txt", "drafts/01/teacher.txt"]
    with pytest.raises(ValueError, match="configuration"):
        data._reuse(previous, destination, {**config, "dataset_dir": "different"})
    data._reuse(previous, destination, {**config, "collection_workers": 3})
    for index, source in enumerate(expected, start=1):
        draft = destination / "cases/one/drafts" / f"{index:02d}"
        assert (draft / "teacher.txt").read_text() == completions[source]
        assert not (draft / "review.json").exists()
        assert json.loads((draft / "reused-from.json").read_text())["teacher"] == f"old/cases/one/{source}"
    assert not (destination / "cases/one/accepted.json").exists()


@pytest.mark.parametrize(
    "configured,workers,fail,rolling",
    [
        (None, 3, False, False),
        (1, 1, False, False),
        (2, 2, False, False),
        (3, 3, False, False),
        (3, 3, True, False),
        (3, 3, False, True),
    ],
)
def test_collection_parallelizes_distinct_families_and_skips_accepted(
    tmp_path, monkeypatch, configured, workers, fail, rolling
):
    import threading
    import time
    from contextlib import contextmanager
    from types import SimpleNamespace

    from experiments.RL.editor import tasks

    config = {
        "budgets": {
            "requests": 100,
            "tokens": 10000000,
            "wall_seconds": 60,
            "case_requests": 2,
            "case_seconds": 30,
            "request_seconds": 10,
        }
    }
    if configured is not None:
        config["collection_workers"] = configured
    evidence, artifacts, dataset = tmp_path / "evidence", tmp_path / "artifacts", tmp_path / "dataset"
    for path in (evidence / "prompts", artifacts, dataset):
        path.mkdir(parents=True)
    data.save(evidence / "config.json", config)
    for source, name in (
        (data.WRITER_PROMPT, "writer.txt"),
        (data.DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
        (data.DIRECTORY / "prompts/editor-review.txt", "review.txt"),
    ):
        (evidence / "prompts" / name).write_bytes(source.read_bytes())
    family_count = workers + int(rolling)
    specs = [
        {
            "task_id": f"{family}-{scenario}",
            "task_family_id": family,
            "skill_id": "code-intelligence",
            "split": "train",
            "scenario_seed": scenario,
        }
        for family in ["reused", *[f"family-{number}" for number in range(family_count)]]
        for scenario in (1, 2)
    ]
    for spec in specs[:2]:
        data.save(evidence / "cases" / spec["task_id"] / "accepted.json", example(spec["task_id"], family="reused"))
    monkeypatch.setattr(tasks, "task_specs", lambda: specs)
    main_thread, barrier, lock = threading.get_ident(), threading.Barrier(workers), threading.Lock()
    active, seen, batches, lifetimes, saved_threads = set(), [], [], [], []
    failed, next_family_started = threading.Event(), threading.Event()
    peak = 0
    original_save = data.save

    def save(path, value):
        if path == artifacts / "summary.json":
            saved_threads.append(threading.get_ident())
        original_save(path, value)

    monkeypatch.setattr(data, "save", save)

    @contextmanager
    def service(*_args, **kwargs):
        batches.append(kwargs["max_num_seqs"])
        lifetimes.append(kwargs["wall_seconds"])
        instance = SimpleNamespace(active=True, complete=lambda *a, **k: "ok")
        try:
            yield instance
        finally:
            assert not active
            instance.active = False

    def process(spec, _config, _evidence, _dataset, service, complete):
        nonlocal peak
        family = spec["task_family_id"]
        assert family != "reused"
        with lock:
            assert family not in active
            active.add(family)
            peak = max(peak, len(active))
        try:
            if not rolling or spec["scenario_seed"] == 1 and family != f"family-{workers}":
                barrier.wait(timeout=3)
            if rolling and spec["scenario_seed"] == 1:
                if family == "family-0":
                    assert next_family_started.wait(timeout=3), "The next family waited for the slow family"
                elif family == f"family-{workers}":
                    next_family_started.set()
            assert service.active and complete([]) == "ok"
            if fail:
                if family == "family-0":
                    failed.set()
                    raise RuntimeError("case failed")
                assert failed.wait(timeout=3)
                time.sleep(0.02)
            row = example(spec["task_id"], family=family)
            data.save(evidence / "cases" / spec["task_id"] / "accepted.json", row)
            with lock:
                seen.append(spec["task_id"])
            return row
        finally:
            with lock:
                active.remove(family)

    monkeypatch.setattr(data, "model_service", service)
    monkeypatch.setattr(data, "_process", process)
    if fail:
        with pytest.raises(RuntimeError, match="case failed"):
            data._prepare(config, evidence, artifacts, dataset, smoke=False)
        result = json.loads((artifacts / "summary.json").read_text())
        assert result["status"] == "failed"
        assert result["cases"]["family-0-1"]["status"] == "failed"
    else:
        result = data._prepare(config, evidence, artifacts, dataset, smoke=False)
        assert result["status"] == "completed"
    assert peak == workers and batches == [workers]
    assert lifetimes == [config["budgets"]["wall_seconds"]]
    expected = [
        spec["task_id"]
        for spec in specs[2:]
        if not fail or spec["task_family_id"] != "family-0" and spec["scenario_seed"] == 1
    ]
    assert sorted(seen) == sorted(expected)
    assert set(saved_threads) == {main_thread}
    assert all(result["cases"][spec["task_id"]]["reused"] for spec in specs[:2])
    if not fail:
        for number in range(family_count):
            assert seen.index(f"family-{number}-1") < seen.index(f"family-{number}-2")


@pytest.mark.parametrize("workers", [0, -1, True, 1.5, "3"])
def test_collection_workers_must_be_a_positive_integer(tmp_path, workers):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"collection_workers": workers}))
    with pytest.raises(ValueError, match="collection_workers"):
        data.prepare_dataset(config, "invalid-workers")


@pytest.fixture
def invoice_author_case(tmp_path, monkeypatch):
    from experiments.RL.editor.tasks import author_request, materialize, task_specs

    specs = task_specs()[:2]
    # The authored values that made run11's invoice-reconciliation-02 duplicate 01.
    response = {
        "user_request": author_request(specs[1], "Fixture skill")[1]["properties"]["user_request"]["enum"][0],
        "labels": ["Alpha", "Beta", "Gamma", "Delta"],
        "values": [12, 8, 15, 5],
        "title": "Invoice Reconciliation Batch",
        "note": "Process the four line items and report any shortfall.",
    }
    config = {
        "skill_bank": "skills",
        "training": {"max_length": 16384, "max_completion_length": 8192},
        "budgets": {
            "requests": 4000,
            "tokens": 32000000,
            "wall_seconds": 43200,
            "case_requests": 32,
            "case_seconds": 900,
            "request_seconds": 600,
        },
    }
    monkeypatch.setattr(data, "ROOT", tmp_path)
    skill = tmp_path / "skills" / specs[1]["skill_id"]
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Fixture skill")
    monkeypatch.setattr(data, "runtime", lambda *args: {})
    evidence, dataset = tmp_path / "new", tmp_path / "dataset"
    first = evidence / "cases" / specs[0]["task_id"]
    data.save(first / "task.json", materialize(specs[0], response))
    return specs, response, config, evidence, dataset


def test_reuse_duplicate_author_consumes_first_attempt_and_retries_same_input(invoice_author_case, monkeypatch):
    from experiments.RL.editor.reward import check_structure
    from experiments.RL.editor.tasks import materialize
    from experiments.RL.tests.test_editor_reward import candidate, sample

    specs, response, config, evidence, dataset = invoice_author_case
    previous = evidence.parent / "old"
    fixture = sample()
    first, second = [previous / "cases" / spec["task_id"] for spec in specs]
    for source, name in (
        (data.WRITER_PROMPT, "writer.txt"),
        (data.DIRECTORY / "prompts/task-from-skill.txt", "author.txt"),
        (data.DIRECTORY / "prompts/editor-review.txt", "review.txt"),
    ):
        target = previous / "prompts" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    data.save(previous / "config.json", config)
    data.save(first / "task.json", materialize(specs[0], response))
    data.save(second / "task.json", materialize(specs[1], response))
    (first / "source.jsonl").write_text("Retained real source\n")
    data.save(
        first / "execution.json",
        {"complete": True, "source_transcript": str((first / "source.jsonl").relative_to(evidence.parent))},
    )
    accepted = {
        **example(specs[0]["task_id"]),
        "prompt": fixture["prompt"],
        "completion": json.dumps(candidate(fixture)),
    }
    accepted["structure"] = check_structure(accepted, accepted["completion"])
    data.save(first / "accepted.json", accepted)
    originals = {path: path.read_bytes() for root in (first, second) for path in root.iterdir()}

    data._reuse(previous, evidence, config)
    case = evidence / "cases" / specs[1]["task_id"]
    assert not (case / "task.json").exists()
    retained = json.loads((case / "author/01.json").read_text())
    assert retained["status"] == "duplicate"
    assert retained["source_task"] == str((second / "task.json").relative_to(evidence.parent))

    unique = {**response, "values": [25, 8, 15, 5]}
    responses, calls = iter([json.dumps(response), json.dumps(unique)]), []

    def complete(messages, **kwargs):
        calls.append((messages, kwargs))
        return next(responses)

    def executed(task, *_args):
        assert task["initial_files"] != materialize(specs[0], response)["initial_files"]
        raise RuntimeError("Stop at source execution")

    monkeypatch.setattr(data, "_execute", executed)
    with pytest.raises(RuntimeError, match="Stop at source execution"):
        data._process(specs[1], config, evidence, dataset, None, complete)
    assert [kwargs["temperature"] for _, kwargs in calls] == [0.7, 0.7]
    assert calls[0][0] == calls[1][0] and calls[0][1]["schema"] == calls[1][1]["schema"]
    assert json.loads((case / "author/02.json").read_text())["response"] == json.dumps(response)
    assert json.loads((case / "author/02.json").read_text())["status"] == "duplicate"
    assert json.loads((case / "author/03.json").read_text())["status"] == "accepted"
    assert json.loads((case / "task.json").read_text()) == materialize(specs[1], unique)
    assert json.loads((evidence / "cases" / specs[0]["task_id"] / "accepted.json").read_text()) == accepted
    assert all(path.read_bytes() == content for path, content in originals.items())


def test_duplicate_author_stops_after_three_candidates_and_resumes_without_calls(invoice_author_case):
    specs, response, config, evidence, dataset = invoice_author_case
    calls = []

    def complete(messages, **kwargs):
        calls.append((messages, kwargs))
        return json.dumps(response)

    for _ in range(2):
        with pytest.raises(ValueError, match="3 author candidates"):
            data._process(specs[1], config, evidence, dataset, None, complete)
    assert [kwargs["temperature"] for _, kwargs in calls] == [0, 0.7, 0.7]
    assert all(messages == calls[0][0] and kwargs["schema"] == calls[0][1]["schema"] for messages, kwargs in calls)
    case = evidence / "cases" / specs[1]["task_id"]
    assert not (case / "task.json").exists()
    assert len(list((case / "author").glob("*.json"))) == 3


@pytest.mark.parametrize("executed", [False, True])
def test_cached_duplicate_is_not_replaced_in_its_original_run(invoice_author_case, executed):
    from experiments.RL.editor.tasks import materialize

    specs, response, config, evidence, dataset = invoice_author_case
    case = evidence / "cases" / specs[1]["task_id"]
    data.save(case / "task.json", materialize(specs[1], response))
    if executed:
        data.save(case / "execution.json", {"complete": False})
    before = {path: path.read_bytes() for path in case.iterdir()}

    def unexpected(*args, **kwargs):
        pytest.fail("A retained task must not be regenerated in its original run")

    with pytest.raises(ValueError, match="duplicate.*new run|Duplicate.*new run"):
        data._process(specs[1], config, evidence, dataset, None, unexpected)
    assert all(path.read_bytes() == content for path, content in before.items())
