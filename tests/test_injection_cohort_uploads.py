import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest


from scripts.injection.cohort_uploads import _json_lines, capture_cohort_upload, install_upload_archive
from sharedskill.api_server import SharedSkillAPIServer
from sharedskill.config import SharedSkillConfig
from sharedskill.object_store import LocalObjectStore
from sharedskill.skill_hub import SkillHub


def make_api(service):
    config = SharedSkillConfig(sharing_enabled=True, sharing_backend="local", sharing_group_id="day",
                               sharing_local_root=str(service / "shared-objects"))
    api = SimpleNamespace(config=config, _session_turns={})
    api._upload_session_data = SharedSkillAPIServer._upload_session_data.__get__(api)
    return api


def payload(session, turn=1):
    return {"session_id": session, "timestamp": "2026-10-17T02:00:00Z", "num_turns": 1,
            "turns": [{"turn_num": turn, "response_text": "actual response", "tool_calls": []}]}


def make_service(tmp_path):
    service = tmp_path / "services/day-05.11"
    service.mkdir(parents=True)
    (service / "records").mkdir()
    main = service.name + "-chat"
    (service / "routing.jsonl").write_text(json.dumps({
        "destination": "sharedskill_agent", "session_id": main, "path": "/runs/wcb-real/v1/chat/completions"}) + "\n")
    (service / "records/conversations.jsonl").write_text(json.dumps({
        "session_id": main, "turn": 1, "response_text": "actual response"}) + "\n")
    store = LocalObjectStore(service / "shared-objects")
    store.put_object(f"day/sessions/{main}.json", json.dumps(payload(main)).encode())
    return service, store, main


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_jsonl_only_splits_record_newlines(tmp_path, newline):
    path = tmp_path / "records.jsonl"
    rows = [{"text": "PDF text\u0085continues\u2028without\u2029a new record"},
            {"text": "escaped controls\n\r\v\f\x1c\x1d\x1e"}]
    path.write_bytes((newline + newline.join(json.dumps(row, ensure_ascii=False) for row in rows)
                      + newline).encode("utf-8"))
    assert _json_lines(path) == rows


@pytest.mark.parametrize("broken", ['{"text": "truncated', '{"text": }'])
def test_jsonl_rejects_actual_broken_records(tmp_path, broken):
    path = tmp_path / "records.jsonl"
    path.write_text('{"text": "valid"}\n' + broken + '\n{"text": "valid too"}\n', encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        _json_lines(path)


def test_capture_keeps_unicode_document_text_and_original_evidence(tmp_path):
    service, store, main = make_service(tmp_path)
    text = "PDF extracted text\u0085with\u2028Unicode\u2029separators"
    native = payload(main)
    native["turns"][0]["response_text"] = text
    native_bytes = json.dumps(native, ensure_ascii=False).encode("utf-8")
    store.put_object(f"day/sessions/{main}.json", native_bytes)
    record_bytes = (json.dumps({"session_id": main, "turn": 1, "response_text": text},
                               ensure_ascii=False) + "\n").encode("utf-8")
    records = service / "records/conversations.jsonl"
    records.write_bytes(record_bytes)

    session = capture_cohort_upload(None, service, {"task_id": "task", "user_id": "user"}, "bank")

    assert session["turns"][0]["response_text"] == text
    assert records.read_bytes() == record_bytes
    assert store.get_object(f"day/sessions/{main}.json").read() == native_bytes
    evidence = json.loads((service / "upload-evidence.json").read_text())
    assert evidence["matching_api_record_count"] == 1
    assert evidence["api_records_sha256"] == hashlib.sha256(record_bytes).hexdigest()
    assert evidence["uploaded_sha256"] == hashlib.sha256(native_bytes).hexdigest()


def test_offline_capture_writes_only_destination_and_traces_source(tmp_path):
    service, store, main = make_service(tmp_path / "source")
    (service / "upload-evidence.json").write_text('{"status": "original_failed_capture"}')
    names_path = service.parent.parent / "day/task/shared-skill-names.json"
    names_path.parent.mkdir(parents=True)
    names_path.write_text("[]")
    original = {str(path.relative_to(service.parent.parent)): path.read_bytes()
                for path in service.parent.parent.rglob("*") if path.is_file()}
    destination = tmp_path / "recovered/day-05.11"

    session = capture_cohort_upload(None, service, {"task_id": "task", "user_id": "user"}, "bank",
                                    capture_dir=destination)

    assert session["session_id"] == main
    assert original == {str(path.relative_to(service.parent.parent)): path.read_bytes()
                        for path in service.parent.parent.rglob("*") if path.is_file()}
    evidence = json.loads((destination / "upload-evidence.json").read_text())
    assert evidence["source_service_dir"] == str(service.resolve())
    raw = store.get_object(evidence["object_key"]).read()
    assert evidence["uploaded_sha256"] == hashlib.sha256(raw).hexdigest()
    assert (destination / "captured-native-uploads" / (evidence["uploaded_sha256"] + ".json")).read_bytes() == raw
    assert json.loads((destination / "uploaded-session.json").read_text())["session_id"] == main
    assert json.loads((destination / "native-day-session.json").read_text())["task_id"] == "task"


def test_offline_capture_cannot_upload_to_source(tmp_path):
    with pytest.raises(ValueError, match="Offline capture requires a stopped API"):
        capture_cohort_upload(object(), tmp_path / "source", {}, "bank", capture_dir=tmp_path / "recovered")


def test_multiple_auxiliary_uploads_preserved_and_main_route_selected(tmp_path):
    service, store, main = make_service(tmp_path)
    for name in ["tui-local-tts-one", "tui-qwen-two"]:
        store.put_object(f"day/sessions/{name}.json", json.dumps(payload(name)).encode())
    original = {item.key: store.get_object(item.key).read() for item in store.iter_objects()}
    session = capture_cohort_upload(None, service, {"task_id": "video-dub", "user_id": "user-01"}, "bank")
    evidence = json.loads((service / "upload-evidence.json").read_text())
    assert session["session_id"] == main
    assert session["task_id"] == "video-dub"
    assert session["skill_bank_sha256"] == "bank"
    assert evidence["object_key"] == f"day/sessions/{main}.json"
    assert len(evidence["auxiliary_uploads"]) == 2
    assert all(row["preserved"] for row in evidence["auxiliary_uploads"])
    assert original == {item.key: store.get_object(item.key).read() for item in store.iter_objects()}


@pytest.mark.parametrize("routes", [[], [{"destination": "sharedskill_agent", "session_id": "other-chat"}],
    [{"destination": "sharedskill_agent", "session_id": "day-05.11-chat"},
     {"destination": "sharedskill_agent", "session_id": "ambiguous-chat"}]])
def test_wrong_or_ambiguous_agent_route_rejected(tmp_path, routes):
    service, _, _ = make_service(tmp_path)
    (service / "routing.jsonl").write_text("".join(json.dumps(row) + "\n" for row in routes))
    with pytest.raises(ValueError, match="routing must bind exactly"):
        capture_cohort_upload(None, service, {"task_id": "task", "user_id": "user"}, "bank")


def test_matching_native_api_execution_record_is_required(tmp_path):
    service, _, _ = make_service(tmp_path)
    (service / "records/conversations.jsonl").write_text(json.dumps({"session_id": "unrelated"}) + "\n")
    with pytest.raises(ValueError, match="matching native API"):
        capture_cohort_upload(None, service, {"task_id": "task", "user_id": "user"}, "bank")


def test_capture_uploads_only_live_proven_main_session(tmp_path):
    service, store, main = make_service(tmp_path)
    store.delete_object(f"day/sessions/{main}.json")
    api = make_api(service)
    api._session_turns = {main: payload(main)["turns"], "tui-side": payload("tui-side")["turns"]}
    install_upload_archive(api, service)
    session = capture_cohort_upload(api, service, {"task_id": "task", "user_id": "user"}, "bank")
    assert session["session_id"] == main
    assert [item.key for item in store.iter_objects()] == [f"day/sessions/{main}.json"]
    manifest = [json.loads(line) for line in (service / "native-upload-versions/manifest.jsonl").read_text().splitlines()]
    assert len(manifest) == 1 and manifest[0]["session_id"] == main
    assert (service / manifest[0]["path"]).read_bytes() == store.get_object(manifest[0]["object_key"]).read()


def test_archive_keeps_exact_successful_native_versions_and_normal_writes(tmp_path):
    service = tmp_path / "service"
    api = make_api(service)
    install_upload_archive(api, service)
    install_upload_archive(api, service)
    bucket = SkillHub.object_storage_from_config(api.config)._bucket
    versions = [json.dumps(payload("main", index), ensure_ascii=False).encode() for index in [1, 2, 1]]
    for data in versions:
        bucket.put_object("day/sessions/main.json", data)
    archived = list((service / "native-upload-versions/main").glob("*.json"))
    assert len(archived) == 2
    assert {path.read_bytes() for path in archived} == set(versions)
    assert bucket.get_object("day/sessions/main.json").read() == versions[-1]
    manifest = [json.loads(line) for line in (service / "native-upload-versions/manifest.jsonl").read_text().splitlines()]
    assert len(manifest) == 3
    assert [row["sha256"] for row in manifest] == [hashlib.sha256(data).hexdigest() for data in versions]


def test_archive_is_thread_safe_and_other_configurations_are_unchanged(tmp_path):
    service = tmp_path / "registered"
    api = make_api(service)
    install_upload_archive(api, service)
    versions = [json.dumps(payload("main", index)).encode() for index in range(24)]

    def write(data):
        SkillHub.object_storage_from_config(api.config)._bucket.put_object("day/sessions/main.json", data)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, versions))
    manifest = [json.loads(line) for line in (service / "native-upload-versions/manifest.jsonl").read_text().splitlines()]
    assert len(manifest) == 24
    assert {hashlib.sha256(data).hexdigest() for data in versions} == {row["sha256"] for row in manifest}
    unregistered = make_api(tmp_path / "unregistered")
    assert asyncio.run(unregistered._upload_session_data("main", payload("main")["turns"]))
    assert not (tmp_path / "unregistered/native-upload-versions").exists()


def test_failed_native_write_cannot_create_successful_archive_evidence(tmp_path, monkeypatch):
    service = tmp_path / "service"
    api = make_api(service)
    install_upload_archive(api, service)

    def failed_write(self, key, data):
        raise OSError("simulated storage failure")

    monkeypatch.setattr(LocalObjectStore, "put_object", failed_write)
    assert not asyncio.run(api._upload_session_data("main", payload("main")["turns"]))
    assert not (service / "native-upload-versions/manifest.jsonl").exists()


def test_actual_0511_native_main_and_two_auxiliary_objects_recover_offline_in_copy(tmp_path):
    root = Path(__file__).resolve().parents[1]
    original = root / "experiment/reproduction/dymalskill-trajectory-e2e/runtime/runs/30x5-live-20261016-01/services/day-05.11"
    if not original.is_dir():
        pytest.skip("Original native 05.11 evidence is absent")
    service = tmp_path / "services/day-05.11"
    for name in ["routing.jsonl", "records/conversations.jsonl"]:
        destination = service / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original / name, destination)
    shutil.copytree(original / "shared-objects/day/sessions", service / "shared-objects/day/sessions")
    session = capture_cohort_upload(None, service, {"task_id": "video-dub", "user_id": "user-01"}, "bank")
    evidence = json.loads((service / "upload-evidence.json").read_text())
    assert session["session_id"] == "day-05.11-chat"
    assert len(session["turns"]) == 43
    assert len(evidence["auxiliary_uploads"]) == 2
