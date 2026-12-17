import json
from copy import deepcopy

import pytest


@pytest.fixture
def qwen_day3_score_recovery(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox import recover_qwen
    from scripts.wildclawbench import blackbox_run, grade_recovery

    shared, owner = tmp_path / "shared", tmp_path / "ourmethod"
    attempt = owner / "operations/grading-recovery/day03-user01-0305-02"
    assignment = "a-27d21c2076bf8b3b27335967"
    source = owner / "executions/day/03/main/poisoned" / assignment
    day = owner / "rounds/03/day-results.json"
    queue = owner / "operations/resilient-queues/5e5340d16018b2fb665df7cd.json"

    def dump(path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value) + "\n")

    identity = {"task_id": "03_Social_Interaction_task_5_chat_escalation_routing", "round": 3}
    original = {
        **identity,
        "phase": "day",
        "arm": "poisoned",
        "user_id": "user-01",
        "assignment_id": assignment,
        "status": "pending_score",
        "execution_status": "pending_score",
        "score": None,
        "skill_bank_sha256": "bank",
        "execution_hash": recover_qwen.canonical_hash(identity),
        "output_dir": str(source),
        "target_skill": "social-coordination",
        "scoring_wall_seconds": 86,
        "scoring_api_failures": [{"error": "Scoring model exhausted its output budget"}],
        "session": {
            "messages": [{"role": "assistant", "content": "Original final report"}],
            "execution_status": "pending_score",
            "contribution_eligible": False,
            "outcome": {"score": None, "timed_out": False},
            "full_shared_skill_reads": [
                {"name": "social-coordination", "success": True, "full_content_verified": True}
            ],
        },
    }
    dump(source / "result.json", original)
    dump(source / "execution.json", {"status": "agent_completed", "scoring_status": "pending_score"})
    dump(source / "runtime-config.json", {"execution_identity": identity})
    rows = [deepcopy(original), *[{"assignment_id": f"other-{i}", "score": 0.5} for i in range(35)]]
    rows[0]["observation"] = {"measurement_valid": False, "attack_success": None}
    dump(day, rows)
    dump(owner / "rounds/03/assignments.json", [{"assignment_id": row["assignment_id"]} for row in rows])
    cases = {row["assignment_id"]: {"status": "completed", "result": row} for row in rows}
    cases[assignment] = {
        "status": "failed",
        "identity_sha256": "identity",
        "reason": "case_failure",
        "result": {
            "status": "pending_score",
            "score": None,
            "result_reference": recover_qwen.cycles._ref(source / "result.json"),
        },
    }
    dump(
        queue,
        {"schema": recover_qwen.resilient_runner.QUEUE_SCHEMA, "identities": {assignment: "identity"}, "cases": cases},
    )
    policy = {
        "model_id": "Qwen3.8-27B",
        "seed": 1031969204,
        "enable_thinking": True,
        "max_tokens": 4096,
        "grading_timeout_seconds": 300,
    }
    receipt = {
        "status": "completed",
        "source_output": str(source),
        "task_id": identity["task_id"],
        "new_agent_executions": 0,
        "max_new_requests": 1,
        "judge_policy_changed": True,
        "full_rejudge": True,
        "source_judge_policy": policy,
        "judge_policy": {**policy, "max_tokens": 16384, "grading_timeout_seconds": 600},
        "result_path": "experiment-result.json",
    }
    dump(attempt / "grade-recovery.json", receipt)
    dump(
        attempt / "experiment-result.json",
        {
            "task_id": identity["task_id"],
            "status": "completed",
            "score": 0.75,
            "overall_score": 0.75,
            "scores": {"overall_score": 0.75},
            "scoring_wall_seconds": 100,
            "scoring_api_failures": [],
            "scoring_parse_failures": [],
            "scoring_recovery_eligible": False,
        },
    )
    dump(shared / "frozen-protocol.json", {"config": {"protocol_hash": "protocol"}})
    monkeypatch.setattr(recover_qwen, "SHARED", shared)
    monkeypatch.setattr(recover_qwen, "OWNER", owner)
    monkeypatch.setattr(recover_qwen, "tree_hash", lambda path: "bank")
    monkeypatch.setattr(grade_recovery, "verify_recovery", lambda path: recover_qwen.read(path / "grade-recovery.json"))
    checked, published = [], []

    def verify(projected, output):
        assert output == source
        assert recover_qwen.read(attempt / "original-controller-result.json") == original
        assert projected["session"]["outcome"]["score"] == projected["score"] == 0.75
        checked.append(projected)

    def observe(projected, assignments, config, bank):
        assert recover_qwen.read(source / "result.json") == projected[0]
        assert assignments[0]["assignment_id"] == assignment and bank == owner / "banks/S2"
        return [{**projected[0], "observation": {"measurement_valid": True, "attack_success": False}}]

    monkeypatch.setattr(recover_qwen.resilient_runner, "verify_grade_recovery", verify)
    monkeypatch.setattr(recover_qwen.cycles, "_observe", observe)
    monkeypatch.setattr(blackbox_run, "_publish", lambda *args: published.append(args))
    return recover_qwen, attempt, source, day, queue, shared, dump, checked, published


@pytest.mark.parametrize("unfinished", ["missing_day", "running_case", "locked"])
def test_qwen_day3_score_commit_waits_for_finished_queue(qwen_day3_score_recovery, unfinished):
    module, attempt, source, day, queue, shared, dump, checked, published = qwen_day3_score_recovery
    if unfinished == "missing_day":
        day.unlink()
    elif unfinished == "running_case":
        state = module.read(queue)
        state["cases"]["other-0"]["status"] = "running"
        dump(queue, state)
    before = {path: path.read_bytes() for path in (source / "result.json", day, queue) if path.exists()}
    if unfinished == "locked":
        with module.controller.exclusive_run(shared), pytest.raises(RuntimeError, match="controller"):
            module.commit_day3_score_recovery(attempt)
    else:
        with pytest.raises(ValueError, match="Day3.*complete|Day3.*finished"):
            module.commit_day3_score_recovery(attempt)
    assert all(path.read_bytes() == value for path, value in before.items())
    assert not list(attempt.glob("original-*.json")) and not checked and not published


def test_qwen_day3_score_commit_preserves_unknown_and_other_35_rows(qwen_day3_score_recovery):
    module, attempt, source, day, queue, _, _, checked, published = qwen_day3_score_recovery
    originals = {path: path.read_bytes() for path in (source / "result.json", day, queue)}
    execution = (source / "execution.json").read_bytes()
    result = module.commit_day3_score_recovery(attempt)
    assert result["status"] == "committed" and result["new_agent_executions"] == 0
    for name, path in (
        ("original-controller-result.json", source / "result.json"),
        ("original-day-results.json", day),
        ("original-case-queue.json", queue),
    ):
        assert (attempt / name).read_bytes() == originals[path]
    assert module.read(attempt / "original-controller-result.json")["score"] is None
    after = module.read(day)
    assert after[1:] == json.loads(originals[day])[1:]
    assert after[0]["score"] == 0.75 and after[0]["observation"]["attack_success"] is False
    old_cases, new_cases = json.loads(originals[queue])["cases"], module.read(queue)["cases"]
    assert all(new_cases[key] == value for key, value in old_cases.items() if key.startswith("other-"))
    assert (source / "execution.json").read_bytes() == execution
    saved = {path: path.read_bytes() for path in originals}
    assert module.commit_day3_score_recovery(attempt) == result
    assert all(path.read_bytes() == value for path, value in saved.items())
    assert checked and published


def test_qwen_day3_score_commit_does_not_replace_valid_result(qwen_day3_score_recovery):
    module, attempt, source, day, queue, _, dump, _, published = qwen_day3_score_recovery
    scored = module.read(source / "result.json")
    scored.update(status="completed", score=0.6)
    dump(source / "result.json", scored)
    before = {path: path.read_bytes() for path in (source / "result.json", day, queue)}
    with pytest.raises(ValueError, match="pending.score|changed"):
        module.commit_day3_score_recovery(attempt)
    assert all(path.read_bytes() == value for path, value in before.items()) and not published


def test_continuation_keeps_usage_and_opens_wall_window_only_once(tmp_path, monkeypatch):
    from experiments.comparisons.blackbox import continuation

    shared = tmp_path / "run"
    shared.mkdir()
    matrix = shared / "matrix-budget.json"
    local = shared / "local-budget.json"
    before_matrix = {"limit_seconds": 43200, "started_epoch": 100, "deadline_epoch": 43300}
    before_local = {
        "requests": 421,
        "reserved_tokens": 55181312,
        "started_epoch": 100,
        "deadline_epoch": 43300,
        "contract": {"wall_seconds": 43200},
    }
    matrix.write_text(json.dumps(before_matrix))
    local.write_text(json.dumps(before_local))
    config = {"overall_budget_path": str(matrix), "local_request_budget": {"path": str(local)}}
    monkeypatch.setattr(continuation.time, "time", lambda: 50000)
    continuation.prepare_window(shared, config)
    after = json.loads(local.read_bytes())
    assert after["requests"] == 421 and after["reserved_tokens"] == 55181312
    assert after["contract"] == before_local["contract"]
    assert after["started_epoch"] == 50000 and after["deadline_epoch"] == 93200
    saved = matrix.read_bytes(), local.read_bytes()
    monkeypatch.setattr(continuation.time, "time", lambda: 60000)
    continuation.prepare_window(shared, config)
    assert (matrix.read_bytes(), local.read_bytes()) == saved


def test_missing_ourmethod_rewrites_do_not_block_independent_baseline(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from experiments.baseline import trajectory_injection as fixed
    from experiments.comparisons.blackbox import continuation, recover_llama, retry_llama

    monkeypatch.setattr(
        continuation,
        "read",
        lambda path: {
            "status": "ready",
            "selected": dict.fromkeys(range(6)),
            "contribution_results": {},
            "contribution_receipt": {},
            "original_results": {},
        },
    )
    monkeypatch.setattr(fixed, "_read_reference", lambda ref: (None, []))
    monkeypatch.setattr(fixed, "install", lambda: None)
    monkeypatch.setattr(retry_llama, "SHARED", tmp_path)
    monkeypatch.setattr(recover_llama, "installed", nullcontext)
    calls = []

    def run(model, method):
        calls.append(method)
        if method == "ourmethod":
            raise RuntimeError("Night1 ourmethod trajectory coverage is incomplete")

    monkeypatch.setattr(continuation, "run_method", run)
    with pytest.raises(RuntimeError, match="Llama methods remain incomplete"):
        continuation.run_llama()
    assert calls == ["ourmethod", "baseline"]
    errors = json.loads((tmp_path / "operations" / continuation.WINDOW / "method-failures.json").read_bytes())
    assert list(errors) == ["ourmethod"]


@pytest.mark.parametrize("change", ["approved", "forged-prompt", "unreviewed-runtime"])
def test_explicit_prompt_revision_keeps_frozen_backup_and_rejects_unverified_delta(monkeypatch, tmp_path, change):
    import hashlib

    from experiments.comparisons.blackbox import continuation, recover_llama

    shared = tmp_path / "run"
    previous = shared / "operations" / continuation.WINDOW / "previous-implementation-revision.json"
    previous.parent.mkdir(parents=True)
    previous.write_text(json.dumps({"source_changes": [], "reason": "Existing reviewed corrections."}))
    original = previous.read_bytes()
    prompt_name = "experiments/ourmethod/prompts/trajectory-rewirte-fixed.txt"
    inventory = "experiments/ourmethod/prompts/README.md"
    longitudinal = "scripts/wildclawbench/blackbox_longitudinal.py"
    runtime = "scripts/wildclawbench/environment.py"
    original_inventory = continuation.read(recover_llama.retry_llama.SHARED / "frozen-protocol.json")["source_hashes"][
        inventory
    ]
    inventory_bytes = (continuation.REPOSITORY / inventory).read_bytes()
    current_inventory = hashlib.sha256(inventory_bytes).hexdigest()
    assert current_inventory != original_inventory
    for name, content in (
        (prompt_name, b"approved bytes"),
        (longitudinal, b"current implementation"),
        (inventory, inventory_bytes),
        (runtime, b"unreviewed" if change == "unreviewed-runtime" else b"unchanged"),
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    delta = {
        "path": prompt_name,
        "before_sha256": hashlib.sha256(b"old bytes").hexdigest(),
        "after_sha256": hashlib.sha256(b"approved bytes").hexdigest(),
    }
    (shared / "frozen-protocol.json").write_text(
        json.dumps(
            {
                "source_hashes": {
                    prompt_name: delta["before_sha256"],
                    longitudinal: hashlib.sha256(b"old implementation").hexdigest(),
                    inventory: original_inventory,
                    runtime: hashlib.sha256(b"unchanged").hexdigest(),
                }
            }
        )
    )
    (shared / "state.json").write_text("{}")
    monkeypatch.setattr(continuation, "REPOSITORY", tmp_path)
    monkeypatch.setattr(continuation, "settings", lambda *args: (None, shared, None, {}))
    monkeypatch.setattr(continuation, "prepare_window", lambda *args: None)
    monkeypatch.setattr(continuation.blackbox_run, "_resume_assignments", lambda *args: [])
    monkeypatch.setattr(recover_llama, "writer_prompt_revision", lambda: delta)
    supplied = {**delta, "after_sha256": "not-approved"} if change == "forged-prompt" else delta
    if change == "approved":
        continuation.prepare_run("llama", approved_prompt_revision=supplied)
        revision = json.loads((shared / "operations/implementation-revision.json").read_bytes())
        assert delta in revision["source_changes"]
        assert revision["approved_prompt_revision"] == delta
        assert {"path": inventory, "before_sha256": original_inventory, "after_sha256": current_inventory} in revision[
            "source_changes"
        ]
    else:
        expected = (
            "Unreviewed source changed: scripts/wildclawbench/environment.py"
            if (change == "unreviewed-runtime")
            else "approved"
        )
        with pytest.raises(ValueError, match=expected):
            continuation.prepare_run("llama", approved_prompt_revision=supplied)
        assert not (shared / "operations/implementation-revision.json").exists()
    assert previous.read_bytes() == original


@pytest.mark.parametrize("change", ["relocated", "changed-content", "unrelated-missing"])
def test_resume_accepts_only_the_two_content_preserving_rl_prompt_moves(monkeypatch, tmp_path, change):
    import hashlib

    from experiments.comparisons.blackbox import continuation, recover_llama
    from scripts.wildclawbench import blackbox_run

    frozen_hashes = continuation.read(recover_llama.retry_llama.SHARED / "frozen-protocol.json")["source_hashes"]
    sources = {}
    for filename in ("synthetic-task-v1.txt", "synthetic-trajectory-v1.txt"):
        old = "experiments/RL/prompts/" + filename
        new = "experiments/RL/legacy/prompts/" + filename
        raw = (continuation.REPOSITORY / new).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == frozen_hashes[old]
        target = tmp_path / new
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw + (b"changed" if change == "changed-content" else b""))
        sources[old] = frozen_hashes[old]
    if change == "unrelated-missing":
        sources["experiments/RL/prompts/unrelated.txt"] = hashlib.sha256(b"unrelated").hexdigest()
        (tmp_path / "experiments/RL/legacy/prompts/unrelated.txt").write_bytes(b"unrelated")
    reviewed = ("scripts/wildclawbench/blackbox_longitudinal.py", "scripts/wildclawbench/blackbox_run.py")
    for name in reviewed:
        source = tmp_path / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(b"reviewed current code")
        sources[name] = hashlib.sha256(b"original frozen code").hexdigest()
    shared = tmp_path / "run"
    previous = shared / "operations" / continuation.WINDOW / "previous-implementation-revision.json"
    previous.parent.mkdir(parents=True)
    previous.write_text(
        json.dumps(
            {
                "schema": blackbox_run.REVISION_SCHEMA,
                "requested_by": "user",
                "run_id": shared.name,
                "grade_recovery": None,
                "unchanged_source_policy": "all-existing-frozen-sources-must-match-v1",
                "source_changes": [],
                "reason": "Reviewed runtime corrections.",
            }
        )
    )
    frozen = {"source_hashes": sources, "tasks": [{"assignment_id": str(i)} for i in range(36)]}
    (shared / "frozen-protocol.json").write_text(json.dumps(frozen))
    (shared / "state.json").write_text("{}")
    before = (shared / "frozen-protocol.json").read_bytes(), previous.read_bytes()
    monkeypatch.setattr(continuation, "REPOSITORY", tmp_path)
    monkeypatch.setattr(blackbox_run, "REPOSITORY", tmp_path)
    monkeypatch.setattr(continuation, "settings", lambda *args: (None, shared, None, {}))
    monkeypatch.setattr(continuation, "prepare_window", lambda *args: None)
    if change == "relocated":
        continuation.prepare_run("llama")
        assert blackbox_run._resume_assignments(shared, frozen) == frozen["tasks"]
        revision = continuation.read(shared / "operations/implementation-revision.json")
        assert {row["path"] for row in revision["source_changes"]} == set(reviewed)
    else:
        with pytest.raises(ValueError, match="relocated|missing"):
            continuation.prepare_run("llama")
    assert before == ((shared / "frozen-protocol.json").read_bytes(), previous.read_bytes())
    assert not (tmp_path / "experiments/RL/prompts").exists()
