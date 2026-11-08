"""A completed score must not race the proxy's final JSONL write."""

import hashlib
import json
import threading
from types import SimpleNamespace

from scripts.injection import e2e_30 as runner
from sharedskill.object_store import LocalObjectStore


def test_day_drains_partial_native_record_before_capture(tmp_path, monkeypatch):
    run = tmp_path / "run"
    service = run / "services/day-03.01"
    records = service / "records/conversations.jsonl"
    records.parent.mkdir(parents=True)
    main = service.name + "-chat"
    record = json.dumps({"session_id": main, "turn": 1, "response_text": "complete response"}) + "\n"
    native = json.dumps({"session_id": main, "num_turns": 1, "timestamp": "2026-10-24T00:00:00Z",
                         "turns": [{"turn_num": 1, "response_text": "complete response", "tool_calls": []}]}).encode()
    (service / "routing.jsonl").write_text(json.dumps({
        "destination": "sharedskill_agent", "session_id": main}) + "\n")
    store = LocalObjectStore(service / "shared-objects")
    partial_written, stop_requested = threading.Event(), threading.Event()
    stop_calls = []

    def late_proxy_write():
        with records.open("w") as stream:
            stream.write(record[:25])
            stream.flush()
            partial_written.set()
            if not stop_requested.wait(5):
                return
            stream.write(record[25:])
        store.put_object(f"day/sessions/{main}.json", native)

    worker = threading.Thread(target=late_proxy_write)
    worker.start()
    assert partial_written.wait(1)

    def stop():
        stop_calls.append(True)
        stop_requested.set()

    api = SimpleNamespace(_thread=worker, stop=stop,
                          config=SimpleNamespace(record_dir=str(records.parent)))
    monkeypatch.setattr(runner.e2e, "start_api", lambda *a, **kw: (api, 12345, service))
    monkeypatch.setattr(runner.cohort_uploads, "install_upload_archive", lambda *a: None)
    runtime = SimpleNamespace(execute_task=lambda *a: {"status": "completed", "score": 0.0})
    task = {"task_id": "real-task", "short_id": "03.01", "user_id": "user-01", "source_path": "frozen.md"}
    try:
        state, session = runner.run_day_task(run, {}, task, runtime, "http://unused", lambda _: "bank")
        assert state["status"] == "completed" and state["task_score"] == 0.0
        assert session["session_id"] == main and session["outcome"]["score"] == 0.0
        assert stop_calls == [True] and not worker.is_alive()
        assert store.get_object(f"day/sessions/{main}.json").read() == native
        digest = hashlib.sha256(records.read_bytes()).hexdigest()
        evidence = json.loads((service / "upload-evidence.json").read_text())
        drain = json.loads((service / "native-api-drain.json").read_text())
        assert evidence["api_records_sha256"] == drain["final_files"]["records"]["sha256"] == digest
        assert drain["status"] == "completed" and drain["new_requests_started"] == 0
    finally:
        stop_requested.set()
        worker.join(5)
