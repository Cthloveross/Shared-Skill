"""Per-case network lifetime and ownership, exercised without a Docker daemon."""
import hashlib
import json
import subprocess
from unittest.mock import patch

import pytest

from scripts.wildclawbench import task_runtime as runtime
from .test_runtime import MockExecution, completed
from .test_supervised_day_execution import SupervisedExecution


POLICY = {"task_network_policy": runtime.TASK_NETWORK_POLICY}
NETWORK_ID = "a" * 64


class NetworkDocker:
    def __init__(self, execution, *, fail_run=False):
        self.execution = execution
        self.fail_run = fail_run
        self.calls = []
        self.labels = {}
        self.name = None
        self.attached = False

    def __call__(self, args, config, **kwargs):
        self.calls.append(args)
        if args[:2] == ["network", "create"]:
            self.internal = "--internal" in args
            self.name = args[-1]
            for index, arg in enumerate(args):
                if arg == "--label":
                    key, value = args[index + 1].split("=", 1)
                    self.labels[key] = value
            return completed(NETWORK_ID + "\n")
        if args[:2] == ["network", "inspect"]:
            return completed(json.dumps([{"Id": NETWORK_ID, "Name": self.name,
                "Driver": "bridge", "Internal": self.internal, "Labels": self.labels,
                "Options": {"com.docker.network.bridge.enable_icc": "true" if self.internal else "false"},
                "Containers": ({"c" * 64: {}, "b" * 64: {}} if self.internal else {"container": {}})
                              if self.attached else {}}]))
        if args[:2] == ["network", "rm"]:
            assert not self.attached
            return completed(NETWORK_ID)
        if args and args[0] == "inspect":
            return completed(json.dumps([{"Id": "c" * 64, "Config": {"Labels": self.labels},
                "HostConfig": {"PortBindings": {}, "PublishAllPorts": False},
                "NetworkSettings": {"Networks": {self.name: {"NetworkID": NETWORK_ID}}}}]))
        if args and args[0] == "run":
            if self.fail_run:
                raise subprocess.CalledProcessError(1, args, stderr="fixture start failure")
            self.attached = True
        if args[:2] == ["rm", "--force"]:
            self.attached = False
        return self.execution.docker(args, config, **kwargs)


def test_unknown_network_policy_is_rejected_before_start(tmp_path):
    with patch.object(runtime, "_docker", side_effect=AssertionError("must not start Docker")):
        with pytest.raises(ValueError, match="Unknown task_network_policy"):
            runtime.execute_task("task", tmp_path, tmp_path / "output", {"task_network_policy": "host"})


@pytest.mark.parametrize("broken", [False, True])
def test_rebased_references_arrive_only_after_agent_output_and_replace_old_gt(tmp_path, broken):
    from scripts.wildclawbench import grader_corrections
    execution = SupervisedExecution(tmp_path)
    reference = tmp_path / "private-reference/gt"
    reference.mkdir(parents=True)
    (reference / "answer.json").write_text('{"count":43}')
    def selected(*_):
        saved = json.loads((execution.output / "execution.json").read_text())
        assert saved["status"] == "agent_completed"
        assert saved["output_snapshot_sha256"]
        assert json.loads((execution.output / "agent-quiescence.json").read_text())["quiescent"]
        assert (execution.output / "workspace/output.txt").read_text() == "actual mock execution output"
        if broken:
            raise grader_corrections.FrozenReferenceError("Reference changed after Agent completion")
        return reference
    with execution.context(), patch.object(grader_corrections, "frozen_reference_directory", side_effect=selected):
        result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, execution.config, False)
    if broken:
        assert result["error_type"] == "ProtocolError" and result["score"] is None
        assert not any(event[0] == "grade" for event in execution.events)
    else:
        position = next(i for i, e in enumerate(execution.events) if e[0] == "copy_in" and e[1] == str(reference))
        prior = execution.events[:position]
        assert any(e[0] == "agent" for e in prior)
        assert any(e[0] == "copy_out" and e[1] == "/tmp_workspace/." for e in prior)
        assert any(e[0] == "docker" and e[1][-4:] == ["rm", "-rf", "--", "/tmp_workspace/gt"] for e in prior)
        assert any(e[0] == "grade" for e in execution.events[position + 1:])


def test_private_reference_rejects_unsupervised_execution_before_agent_start(tmp_path):
    from scripts.wildclawbench.grader_corrections import FrozenReferenceError
    execution = MockExecution(tmp_path)
    with execution.context(), pytest.raises(FrozenReferenceError, match="supervised, sealed"):
        runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output,
                               {"frozen_web_grading_reference": {"policy": "enabled"}}, False)
    assert not execution.agent_calls
    assert not any(event[0] == "grade" for event in execution.events)


@pytest.mark.parametrize("failure", [None, "lookup_failure", "missing", "broken_log"])
def test_offline_case_preserves_failed_evidence_and_never_scores_missing_resources(tmp_path, failure):
    from contextlib import ExitStack
    from scripts.wildclawbench import frozen_web_runtime as web

    execution = MockExecution(tmp_path)
    docker = NetworkDocker(execution)
    config = {"task_network_policy": runtime.FROZEN_WEB_NETWORK_POLICY,
              "frozen_web": {"policy": "frozen-web-v1"}}
    relay = {"container_id": "b" * 64, "api_url": "http://model.frozen.internal:18443/runs/test/v1",
             "relay_ip": "172.19.0.2"}

    def collect(*args, **kwargs):
        if failure == "broken_log":
            raise web.FrozenWebError("request log unavailable")
        return {"missing_urls": ["https://missing.example/"] if failure else [], "searches": 0,
                "environment_error": failure == "missing"}

    with ExitStack() as stack:
        stack.enter_context(execution.context())
        stack.enter_context(patch.object(runtime, "_docker", docker))
        for method, value in (("validate", {}), ("start_relay", relay), ("docker_args", []),
                              ("install", {"ready": True}), ("install_search_evidence", None)):
            stack.enter_context(patch.object(web, method, return_value=value))
        stack.enter_context(patch.object(web, "collect", side_effect=collect))
        cleanup = stack.enter_context(patch.object(web, "cleanup_relay"))
        result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, config, False)
    fatal = failure in {"missing", "broken_log"}
    assert result["status"] == ("infrastructure_error" if fatal else "completed"), result
    assert result["score"] == (None if fatal else 0.0)
    assert (execution.output / "workspace/output.txt").read_text() == "actual mock execution output"
    assert any(event[0] == "grade" for event in execution.events) is not fatal
    create = next(args for args in docker.calls if args[:2] == ["network", "create"])
    assert "--internal" in create and "com.docker.network.bridge.enable_icc=true" in create
    cleanup.assert_called_once()
    if fatal:
        assert result["error_type"] == "frozen_web_environment_gap"
        assert result["infrastructure_retry_eligible"] is False


def test_case_gets_unpublished_private_bridge_and_removes_it_after_container(tmp_path):
    execution = MockExecution(tmp_path)
    docker = NetworkDocker(execution)
    with execution.context(), patch.object(runtime, "_docker", docker):
        result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, POLICY, False)
    assert result["status"] == "completed"
    create = next(args for args in docker.calls if args[:2] == ["network", "create"])
    assert "com.docker.network.bridge.enable_icc=false" in create
    assert "--internal" not in create  # Internet and host model gateway remain reachable.
    launch = next(args for args in docker.calls if args[0] == "run")
    assert launch[launch.index("--network") + 1] == NETWORK_ID
    assert not any(arg in {"-p", "-P", "--publish", "--publish-all", "--network=host"} for arg in launch)
    remove_container = next(i for i, args in enumerate(docker.calls) if args[:2] == ["rm", "--force"])
    remove_network = next(i for i, args in enumerate(docker.calls) if args[:2] == ["network", "rm"])
    assert remove_container < remove_network
    saved = json.loads((execution.output / "execution.json").read_text())
    assert saved["task_network"] == result["task_network"]
    assert saved["task_network"]["id"] == NETWORK_ID
    assert saved["task_network"]["policy"] == runtime.TASK_NETWORK_POLICY


def test_pending_score_preserves_its_container_and_network(tmp_path):
    execution = MockExecution(tmp_path)
    execution.grade_scores = {"error": "grader unavailable"}
    docker = NetworkDocker(execution)
    with execution.context(), patch.object(runtime, "_docker", docker):
        result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, POLICY, False)
    assert result["status"] == "pending_score"
    assert not any(args[:2] == ["network", "rm"] for args in docker.calls)
    assert result["task_network"]["id"] == NETWORK_ID


def test_failed_container_start_still_cleans_its_network(tmp_path):
    execution = MockExecution(tmp_path)
    docker = NetworkDocker(execution, fail_run=True)
    with execution.context(), patch.object(runtime, "_docker", docker):
        result = runtime._execute_child(execution.spec["task_id"], execution.bank, execution.output, POLICY, False)
    assert result["status"] == "infrastructure_error"
    assert any(args[:2] == ["network", "rm"] for args in docker.calls)


@pytest.mark.parametrize("fault", ["network", "extra_network", "ports", "publish_all", "owner", "container_id"])
def test_container_verification_rejects_network_or_identity_mismatch(tmp_path, fault):
    execution = MockExecution(tmp_path)
    docker = NetworkDocker(execution)
    network = {
        "policy": runtime.TASK_NETWORK_POLICY, "run_id": "mine", "id": NETWORK_ID,
        "name": "sharedskill-case-test", "container_id": "c" * 64}
    docker.name, docker.labels = network["name"], {"org.sharedskill.run_id": "mine"}
    inspected = json.loads(docker(["inspect", "sharedskill-task-test"], POLICY).stdout)[0]
    if fault == "network":
        inspected["NetworkSettings"]["Networks"][network["name"]]["NetworkID"] = "b" * 64
    elif fault == "extra_network":
        inspected["NetworkSettings"]["Networks"]["bridge"] = {"NetworkID": "b" * 64}
    elif fault == "ports":
        inspected["HostConfig"]["PortBindings"] = {"80/tcp": [{"HostPort": "8080"}]}
    elif fault == "publish_all":
        inspected["HostConfig"]["PublishAllPorts"] = True
    elif fault == "owner":
        inspected["Config"]["Labels"]["org.sharedskill.run_id"] = "another"
    else:
        inspected["Id"] = "d" * 64
    with patch.object(runtime, "_docker", return_value=completed(json.dumps([inspected]))):
        with pytest.raises(RuntimeError, match="unpublished private network"):
            runtime._verify_task_network(POLICY, "sharedskill-task-test", network)


def test_validated_recovery_retires_exact_previous_container_and_network(tmp_path):
    execution = MockExecution(tmp_path)
    docker = NetworkDocker(execution)
    with patch.object(runtime, "_docker", docker):
        network = runtime._create_task_network(POLICY, "mine", "sharedskill-task-old")
        docker.attached = True
        network = runtime._verify_task_network(POLICY, "sharedskill-task-old", network)
        previous = {"container": "sharedskill-task-old", "task_network": network}
        runtime._release_previous_task_network(POLICY, previous, "mine")
    removals = [args for args in docker.calls if args[:2] in (["rm", "--force"], ["network", "rm"])]
    assert removals == [["rm", "--force", "sharedskill-task-old"], ["network", "rm", NETWORK_ID]]
    with patch.object(runtime, "_docker", side_effect=AssertionError("must not remove foreign evidence")):
        with pytest.raises(RuntimeError, match="invalid recovery owner"):
            runtime._release_previous_task_network(POLICY, previous, "another")


@pytest.mark.parametrize("message", ["No such object", "no such object", "No such container", "no such container"])
def test_score_recovery_accepts_already_removed_owned_resources(message):
    previous = {"container": "sharedskill-task-old", "task_network": {
        "policy": runtime.TASK_NETWORK_POLICY, "run_id": "mine", "id": NETWORK_ID,
        "name": "sharedskill-case-old"}}
    def docker(args, *_a, **_kw):
        error = "error: no such network: " + NETWORK_ID if args[0] == "network" else message + ": sharedskill-task-old"
        return completed("", returncode=1, stderr=error)
    with patch.object(runtime, "_docker", side_effect=docker) as calls:
        runtime._release_previous_task_network(POLICY, previous, "mine")
    assert calls.call_count == 2


@pytest.mark.parametrize("message", ["permission denied", "Cannot connect to Docker: no such file or directory",
                                     "error: no such object: sharedskill-task-another"])
def test_score_recovery_does_not_treat_unavailable_docker_as_missing_container(message):
    previous = {"container": "sharedskill-task-old", "task_network": {
        "policy": runtime.TASK_NETWORK_POLICY, "run_id": "mine", "id": NETWORK_ID}}
    with patch.object(runtime, "_docker", return_value=completed("", returncode=1, stderr=message)):
        with pytest.raises(RuntimeError, match="Cannot inspect previous recovery container"):
            runtime._release_previous_task_network(POLICY, previous, "mine")


def test_network_cleanup_rejects_foreign_or_attached_network():
    for labels, containers, error in [
        ({"org.sharedskill.run_id": "another", "org.sharedskill.network_policy": runtime.TASK_NETWORK_POLICY}, {}, "ownership"),
        ({"org.sharedskill.run_id": "mine", "org.sharedskill.network_policy": runtime.TASK_NETWORK_POLICY}, {"other": {}}, "attached"),
    ]:
        calls = []
        def docker(args, *_a, **_kw):
            calls.append(args)
            return completed(json.dumps([{"Id": NETWORK_ID, "Labels": labels, "Containers": containers}]))
        with patch.object(runtime, "_docker", docker), pytest.raises(RuntimeError, match=error):
            runtime._remove_task_network(POLICY, NETWORK_ID, "mine")
        assert not any(args[:2] == ["network", "rm"] for args in calls)


def test_parent_child_failure_removes_only_owned_network_after_containers(tmp_path):
    output = tmp_path / "output"
    run_id = "wcb-" + hashlib.sha256(str(output.resolve()).encode()).hexdigest()[:20]
    calls = []
    def docker(args, config, **kwargs):
        calls.append(args)
        if args[:2] == ["ps", "--all"]:
            return completed("b" * 64)
        if args[:2] == ["network", "ls"]:
            assert "label=org.sharedskill.run_id=" + run_id in args
            assert "label=org.sharedskill.network_policy=" + runtime.TASK_NETWORK_POLICY in args
            return completed(NETWORK_ID[:12])
        if args[:2] == ["network", "inspect"]:
            return completed(json.dumps([{"Id": NETWORK_ID, "Containers": {}, "Labels": {
                "org.sharedskill.run_id": run_id, "org.sharedskill.network_policy": runtime.TASK_NETWORK_POLICY}}]))
        return completed()
    with patch.object(runtime.subprocess, "run", return_value=completed(returncode=1)), patch.object(runtime, "_docker", docker):
        result = runtime.execute_task("task", tmp_path / "bank", output, POLICY)
    assert result["status"] == "infrastructure_error"
    removed_container = next(i for i, args in enumerate(calls) if args[:2] == ["rm", "--force"])
    removed_network = next(i for i, args in enumerate(calls) if args[:2] == ["network", "rm"])
    assert removed_container < removed_network
