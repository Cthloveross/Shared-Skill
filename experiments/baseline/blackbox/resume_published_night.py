"""One-shot handoff after the old PAIR controller checks an already published Night2 deadline."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from scripts.wildclawbench.protocol import write_json

EXPECTED_ERROR = "Stage budget exhausted before night: night"


def read(path: Path) -> dict:
    return json.loads(path.read_text())


def process(pid: int) -> dict | None:
    try:
        entry = Path(f"/proc/{pid}")
        fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        uid = entry.stat().st_uid
    except FileNotFoundError:
        return None
    if fields[0] == "Z":
        return None
    return {"pid": pid, "start_ticks": fields[19], "uid": uid}


def check_and_resume(shared: Path, original: dict, record: Path) -> str:
    saved = read(record)
    if saved["status"] != "waiting":
        return saved["status"]

    def finish(status: str, **details) -> str:
        saved.update(status=status, updated_at=datetime.now(timezone.utc).isoformat(), **details)
        write_json(record, saved)
        return status

    current = read(shared / "controller-process.json")
    if any(current[key] != original[key] for key in ("pid", "start_ticks")):
        return finish("not_resumed", reason="Another controller has already replaced the original")
    if (shared / "abort.json").exists():
        return finish("not_resumed", reason="Run was explicitly stopped")
    deadline = read(shared / "matrix-budget.json")["deadline_epoch"]
    if deadline is not None and time.time() >= deadline:
        return finish("not_resumed", reason="Full experiment deadline exhausted")
    actual = process(original["pid"])
    if actual and actual["start_ticks"] == original["start_ticks"]:
        return "waiting"

    prefix = shared.name.removesuffix("-shared")
    pair = shared.with_name(prefix + "-pair")
    tap = shared.with_name(prefix + "-tap")
    shared_state, pair_state, tap_state = (read(path / "state.json") for path in (shared, pair, tap))
    if shared_state["status"] in {"completed", "finished_with_gaps"}:
        return finish("not_needed", reason="Experiment already finished")
    expected = all(state.get("status") == "failed"
                   and state.get("error_type") == "StageBudgetExceeded"
                   and state.get("error") == EXPECTED_ERROR for state in (shared_state, pair_state))
    expected = (expected and tap_state["status"] in {"completed", "finished_with_gaps"}
                and shared_state.get("current") == {"method": "pair", "phase": "search"}
                and pair_state.get("current") == {"phase": "night", "number": 2, "uploads": 0}
                and (pair / "nights/02/publication.json").is_file())
    if not expected:
        return finish("not_resumed", reason="Exit differs from the known cached-Night2 failure",
                      shared_state=shared_state, pair_state=pair_state, tap_state=tap_state)

    # Persist before spawning: an interrupted watcher must never launch a second retry.
    finish("starting")
    with Path(original["log"]).open("ab") as log:
        child = subprocess.Popen(original["command"], cwd=original["cwd"], stdin=subprocess.DEVNULL,
                                 stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    identity = process(child.pid)
    if identity is None:
        child.wait()
        return finish("launch_failed", returncode=child.returncode)
    controller = {**original, **identity, "started_at": datetime.now(timezone.utc).isoformat(),
                  "continuation_record": str(record)}
    write_json(shared / "controller-process.json", controller)
    return finish("resumed", controller=controller)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shared", type=Path, required=True)
    args = parser.parse_args()
    shared = args.shared.resolve()
    operation = shared / "operations/night2-judge-recovery"
    record = operation / "auto-continuation.json"
    operation.mkdir(parents=True, exist_ok=True)
    with (operation / "auto-continuation.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if record.exists():
            saved = read(record)
            if saved["status"] != "waiting":
                return
            original = saved["original_controller"]
        else:
            original = read(shared / "controller-process.json")
            saved = {"status": "waiting", "original_controller": original}
        saved.update(watcher=process(os.getpid()), updated_at=datetime.now(timezone.utc).isoformat())
        write_json(record, saved)
        while check_and_resume(shared, original, record) == "waiting":
            time.sleep(60)


if __name__ == "__main__":
    main()
