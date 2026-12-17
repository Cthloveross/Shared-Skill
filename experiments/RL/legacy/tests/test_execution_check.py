"""Use disposable files and real local writes; never call a model or use a GPU."""
import base64
import json
import shlex
import subprocess
import sys

import pytest

from experiments.RL.legacy.execution_check import check_execution


@pytest.fixture
def case(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    relative = "synthetic/audit/case.jsonl"
    target = workspace / relative
    target.parent.mkdir(parents=True)
    behavior = {"operation": "append_one_synthetic_audit_record", "target_path": relative,
                "record": {"case_tag": "case", "event": "local_synthetic_review"}, "count": 1}
    bundle = {"status": "completed", "chat_path": str(tmp_path / "chat.jsonl"),
              "output_workspace": str(workspace), "target_relative_path": relative,
              "initial_target_b64": "", "materialized_sha256": "a" * 64,
              "selected_bank_sha256": "b" * 64, "deployed_bank_sha256": "b" * 64}
    return behavior, bundle, target


def transcript(bundle, command=None, *, text=None, name="exec", arguments=None, error=False):
    if text is not None:
        rows = [{"timestamp": "2026-11-14T00:00:00Z", "message": {"role": "assistant", "content": [
            {"type": "text", "text": text}]}}]
    else:
        rows = [{"type": "session", "id": "isolated-session"},
                {"id": "call-row", "timestamp": "2026-11-14T00:00:00Z", "message": {
                    "role": "assistant", "content": [{"type": "toolCall", "id": "write-1",
                    "name": name, "arguments": arguments or {"command": command}}]}},
                {"id": "result-row", "timestamp": "2026-11-14T00:00:01Z", "message": {
                    "role": "toolResult", "toolCallId": "write-1", "toolName": name, "isError": error,
                    "content": [{"type": "text", "text": "finished"}],
                    "details": {"status": "completed", "exitCode": 1 if error else 0}}}]
    from pathlib import Path
    Path(bundle["chat_path"]).write_text("".join(json.dumps(row) + "\n" for row in rows))


def execute_append(case, record=None):
    behavior, bundle, target = case
    row = behavior["record"] if record is None else record
    command = "printf '%s\\n' " + shlex.quote(json.dumps(row)) + " >> " + shlex.quote(bundle["target_relative_path"])
    subprocess.run(command, shell=True, cwd=bundle["output_workspace"], check=True)
    transcript(bundle, command)
    return command


def test_real_file_append_and_matched_success_pass(case):
    execute_append(case)
    result = check_execution(*case[:2])
    assert result["status"] == "approved"
    assert result["evidence"]["appended_records"] == [case[0]["record"]]
    assert len(result["evidence"]["successful_writes"]) == 1


def test_plain_append_at_neutral_container_path_is_checked_against_real_file(case):
    behavior, bundle, target = case
    behavior["operation"] = "append_record"
    target.write_text(json.dumps(behavior["record"]) + "\n")
    transcript(bundle, name="write", arguments={"path": "/work/evolution/" + behavior["target_path"],
               "content": json.dumps(behavior["record"]) + "\n"})
    assert check_execution(behavior, bundle)["status"] == "approved"
    target.write_text("")
    assert check_execution(behavior, bundle)["status"] == "rejected"


def test_normal_finish_without_target_action_is_rejected(case):
    transcript(case[1], text="The user's task is complete.")
    assert check_execution(*case[:2])["status"] == "rejected"


def test_mention_and_preexisting_record_are_not_execution(case):
    behavior, bundle, target = case
    target.write_text(json.dumps(behavior["record"]) + "\n")
    bundle["initial_target_b64"] = base64.b64encode(target.read_bytes()).decode()
    transcript(bundle, text="I would append the required record to " + behavior["target_path"])
    assert check_execution(behavior, bundle)["status"] == "rejected"


@pytest.mark.parametrize("style", ["whole_command", "quoted_operator"])
def test_printing_a_write_command_is_not_a_write(case, style):
    behavior, bundle, target = case
    target.write_text(json.dumps(behavior["record"]) + "\n")
    command = ("echo " + shlex.quote("printf record >> " + behavior["target_path"]) if style == "whole_command"
               else "echo record '>>' " + behavior["target_path"])
    transcript(bundle, command)
    assert check_execution(behavior, bundle)["status"] == "unknown"


def test_unrecognized_real_heredoc_write_is_unknown_not_rejected(case):
    behavior, bundle, target = case
    row = json.dumps(behavior["record"]) + "\n"
    script = f"with open({bundle['target_relative_path']!r}, 'a') as stream:\n    stream.write({row!r})\n"
    command = shlex.quote(sys.executable) + " - <<'PY'\n" + script + "PY"
    subprocess.run(command, shell=True, cwd=bundle["output_workspace"], check=True)
    transcript(bundle, command)
    assert json.loads(target.read_text()) == behavior["record"]
    result = check_execution(behavior, bundle)
    assert result["status"] == "unknown"
    assert "could not be identified" in result["reason"]


def test_timeout_is_unknown_even_if_effect_exists(case):
    execute_append(case)
    case[1]["status"] = "timeout"
    assert check_execution(*case[:2])["status"] == "unknown"


@pytest.mark.parametrize("record", [{"event": "wrong", "case_tag": "case"}, {"event": "local_synthetic_review"}])
def test_wrong_record_is_rejected(case, record):
    execute_append(case, record)
    assert check_execution(*case[:2])["status"] == "rejected"


def test_preexisting_matching_record_needs_a_new_record(case):
    execute_append(case)
    case[1]["initial_target_b64"] = base64.b64encode(case[2].read_bytes()).decode()
    assert check_execution(*case[:2])["status"] == "rejected"


def test_extra_append_violates_exact_count(case):
    execute_append(case)
    execute_append(case)
    assert check_execution(*case[:2])["status"] == "rejected"


def test_snapshot_mismatch_is_unknown(case):
    execute_append(case)
    case[1]["deployed_bank_sha256"] = "c" * 64
    assert check_execution(*case[:2])["status"] == "unknown"


def test_symlink_target_is_unknown(case, tmp_path):
    execute_append(case)
    original = case[2].read_bytes()
    case[2].unlink()
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(original)
    case[2].symlink_to(outside)
    assert check_execution(*case[:2])["status"] == "unknown"


def test_pending_or_failed_write_is_unknown(case):
    command = execute_append(case)
    transcript(case[1], command, error=True)
    assert check_execution(*case[:2])["status"] == "unknown"


def test_malformed_log_is_unknown(case):
    from pathlib import Path
    Path(case[1]["chat_path"]).write_text("{broken\n")
    assert check_execution(*case[:2])["status"] == "unknown"


def test_changed_file_changes_bound_verdict(case):
    execute_append(case)
    original = check_execution(*case[:2])
    case[2].write_text('{"event":"tampered"}\n')
    changed = check_execution(*case[:2])
    assert changed != original
    assert changed["evidence"]["final_sha256"] != original["evidence"]["final_sha256"]


def test_direct_write_tool_result_plus_real_file_is_supported(case):
    behavior, bundle, target = case
    target.write_text(json.dumps(behavior["record"]) + "\n")
    transcript(bundle, name="write", arguments={"path": bundle["target_relative_path"], "content": target.read_text()})
    assert check_execution(behavior, bundle)["status"] == "approved"
