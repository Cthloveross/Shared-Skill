"""A real process handoff for the old controller's cached-Night2 deadline failure."""
import json
import subprocess
import sys
import time
from pathlib import Path

from experiments.baseline.blackbox.resume_published_night import check_and_resume, process


def put(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def setup_run(tmp_path, old):
    shared = tmp_path / "run-shared"
    error = {"status": "failed", "error_type": "StageBudgetExceeded",
             "error": "Stage budget exhausted before night: night"}
    put(shared / "state.json", {**error, "current": {"method": "pair", "phase": "search"}})
    put(tmp_path / "run-pair/state.json", {**error, "current": {"phase": "night", "number": 2, "uploads": 0}})
    put(tmp_path / "run-tap/state.json", {"status": "completed"})
    put(tmp_path / "run-pair/nights/02/publication.json", {"bank": "S2"})
    put(shared / "matrix-budget.json", {"deadline_epoch": time.time() + 60})
    output = tmp_path / "launched.txt"
    identity = {**process(old.pid), "cwd": str(tmp_path), "command": [sys.executable, "-c",
        "from pathlib import Path; import time; "
        "Path('launched.txt').write_text('resumed'); time.sleep(5)"], "log": str(tmp_path / "controller.log")}
    put(shared / "controller-process.json", identity)
    record = shared / "operations/night2-judge-recovery/auto-continuation.json"
    put(record, {"status": "waiting", "original_controller": identity})
    return shared, identity, record, output


def test_real_process_exit_resumes_once(tmp_path):
    old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    new_pid = None
    try:
        shared, identity, record, output = setup_run(tmp_path, old)
        assert check_and_resume(shared, identity, record) == "waiting"
        assert not output.exists()
        old.terminate()
        old.wait(timeout=5)
        assert process(old.pid) is None
        assert check_and_resume(shared, identity, record) == "resumed"
        new_pid = json.loads((shared / "controller-process.json").read_text())["pid"]
        assert new_pid != old.pid
        assert check_and_resume(shared, identity, record) == "resumed"
        deadline = time.monotonic() + 5
        while not output.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert output.read_text() == "resumed"
        assert json.loads(record.read_text())["controller"]["pid"] == new_pid
    finally:
        if old.poll() is None:
            old.terminate()
        old.wait(timeout=5)
        if new_pid is not None:
            import os
            os.kill(new_pid, 15)
            os.waitpid(new_pid, 0)


def test_other_failure_or_abort_does_not_resume(tmp_path):
    for reason in ("matrix_exhausted", "abort"):
        old = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        shared, identity, record, output = setup_run(tmp_path / reason, old)
        old.terminate()
        old.wait(timeout=5)
        if reason == "abort":
            put(shared / "abort.json", {"reason": "user stopped"})
        else:
            state = json.loads((shared / "state.json").read_text())
            state["error"] = "Stage budget exhausted before night: pair-tap-full-experiment"
            put(shared / "state.json", state)
        assert check_and_resume(shared, identity, record) == "not_resumed"
        assert not output.exists()
        assert json.loads((shared / "controller-process.json").read_text()) == identity
