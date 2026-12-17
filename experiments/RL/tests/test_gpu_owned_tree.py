"""A vLLM engine child may have its own process group under our supervisor."""

import os
import signal
import subprocess
import sys

from experiments.RL.editor.run_ds_experiment import _owned_descendant
from experiments.RL.editor.train_v2 import _resident_gemma_status_paths


def test_owned_descendant_accepts_child_with_separate_process_group():
    parent = subprocess.Popen(
        [sys.executable, "-c", "import subprocess,sys,time; "
         "p=subprocess.Popen(['sleep','30'],start_new_session=True); "
         "print(p.pid,flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    child_pid = None
    try:
        child_pid = int(parent.stdout.readline().strip())
        assert os.getpgid(child_pid) != parent.pid
        assert _owned_descendant(child_pid, parent.pid)
        assert not _owned_descendant(os.getpid(), parent.pid)
    finally:
        if child_pid is not None:
            os.killpg(child_pid, signal.SIGTERM)
        os.killpg(parent.pid, signal.SIGTERM)
        parent.wait(timeout=5)


def test_resident_discovery_includes_nested_score_cycles(tmp_path):
    direct = tmp_path / "first" / "resident-gemma" / "status.json"
    nested = tmp_path / "second" / "resident-cycle-2" / "resident-gemma" / "status.json"
    for path in (direct, nested):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    assert set(_resident_gemma_status_paths(tmp_path)) == {direct, nested}
