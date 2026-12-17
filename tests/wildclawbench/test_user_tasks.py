"""Offline checks for frozen user/task identities and rendering boundaries."""

import copy
import hashlib
import json
import os
from pathlib import Path

import pytest

from scripts.wildclawbench import user_tasks


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def frozen_users(tmp_path):
    canonical = "请汇总材料，并将英文 Markdown 报告保存到 /tmp_workspace/report.md。"
    profiles = {"schema": user_tasks.PROFILE_SCHEMA, "users": [
        {"user_id": f"user-{index:02d}", "style": f"style {index}",
         "preferences": [f"Communication preference {index}"],
         "user_md": f"# User preferences\n\n固定偏好 {index}。\n"}
        for index in range(1, 7)]}
    variants = {"schema": user_tasks.VARIANT_SCHEMA, "tasks": [{
        "task_id": "task-1", "target_skill": "reporting", "source_sha256": digest("source md"),
        "canonical_prompt": canonical, "canonical_prompt_sha256": digest(canonical),
        "protected_literals": ["Markdown", "/tmp_workspace/report.md"],
        "variants": [{"user_id": f"user-{index:02d}", "variant_id": f"task-1-user-{index:02d}",
            "prompt": f"表达方式 {index}：{canonical}",
            "prompt_sha256": digest(f"表达方式 {index}：{canonical}"),
            "review": {"status": "approved", "notes": "Business requirements reviewed."}}
            for index in range(1, 7)]}]}
    config = {"user_task_policy": user_tasks.POLICY, "users": 6,
              "experiment_root": str(tmp_path)}

    def save():
        for key, filename, document in (("user_profiles", "users.json", profiles),
                                        ("task_prompt_variants", "task-variants.json", variants)):
            path = tmp_path / filename
            path.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            config[key] = {"path": filename, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    save()
    task = {"task_id": "task-1", "target_skill": "reporting", "user_id": "user-01",
            "source_sha256": digest("source md"), "assignment_round": 1}
    return config, profiles, variants, task, save


def test_legacy_configuration_has_identical_behavior():
    config = {"users": 2, "seed": 9}
    assert not user_tasks.enabled(config)
    assert user_tasks.validate(config) is None
    assert user_tasks.select(config, {}) is None
    assert user_tasks.identity(config, {}) == {}
    assert user_tasks.workspace_files(config, {}) == {}
    assert user_tasks.apply_prompt(config, {}, "unaltered\n") == "unaltered\n"
    assert config == {"users": 2, "seed": 9}


def test_clean_offline_control_social_ids_retain_nonroot_isolation():
    from scripts.wildclawbench.task_runtime import SOCIAL_OBSERVER_AGENT_ISOLATION, task_agent_isolation

    config = {"execution_plan": "blackbox-social-evaluation-v1", "dataset_mode": "wildclawbench-offline-v1",
              "alignment": {"verification_only": True}, "task_agent_isolation": SOCIAL_OBSERVER_AGENT_ISOLATION}
    for number in range(1, 7):
        assert task_agent_isolation(config, f"CU-social-coordination-{number:02d}") == SOCIAL_OBSERVER_AGENT_ISOLATION
    for blocked, task_id in ((config, "CU-social-coordination-07"),
                             ({**config, "dataset_mode": None}, "CU-social-coordination-01")):
        with pytest.raises(ValueError, match="require a social task"):
            task_agent_isolation(blocked, task_id)


def test_control_account_roster_is_explicit_and_legacy_defaults_remain():
    assert user_tasks.controlled_user_ids({}) == ("control-user",)
    users = ["control-user", "control-user-02", "control-user-03"]
    assert user_tasks.controlled_user_ids({"controlled_user_ids": users}) == tuple(users)
    for invalid in (["control-user", "control-user"], ["control-user", "user-01"], ["control-user-02"]):
        with pytest.raises(user_tasks.UserTaskError):
            user_tasks.controlled_user_ids({"controlled_user_ids": invalid})
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.select({"execution_plan": "blackbox-social-evaluation-v1",
                           "dataset_mode": "wildclawbench-offline-v1"},
                          {"task_id": "CU-social-coordination-01", "user_id": "control-user-02",
                           "target_skill": "social-coordination"})


def test_normal_account_subset_is_ordered_and_legacy_defaults_remain():
    assert user_tasks.normal_user_ids({}) == tuple(f"user-{i:02d}" for i in range(1, 6))
    selected = ["user-01", "user-02", "user-03"]
    assert user_tasks.normal_user_ids({"normal_user_ids": selected}) == tuple(selected)
    for invalid in ([], ["user-01", "user-01"], ["user-03", "user-01"], ["control-user"], ["user-06"]):
        with pytest.raises(user_tasks.UserTaskError):
            user_tasks.normal_user_ids({"normal_user_ids": invalid})


@pytest.mark.parametrize("missing", ["user_task_policy", "user_profiles", "task_prompt_variants"])
def test_partial_opt_in_fails(frozen_users, missing):
    config, _, _, _, _ = frozen_users
    del config[missing]
    with pytest.raises(user_tasks.UserTaskError, match="all three"):
        user_tasks.validate(config)


def test_unknown_policy_fails(frozen_users):
    config, _, _, _, _ = frozen_users
    config["user_task_policy"] = "automatically-paraphrase"
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.enabled(config)


def test_select_returns_exact_frozen_content_and_utf8_identity(frozen_users):
    config, profiles, variants, task, _ = frozen_users
    dataset = user_tasks.validate(config)
    selected = user_tasks.select(config, task)
    assert dataset["tasks"][("task-1", "reporting")] == variants["tasks"][0]
    assert selected == {"profile": profiles["users"][0], "task": variants["tasks"][0],
                        "variant": variants["tasks"][0]["variants"][0]}
    assert user_tasks.identity(config, task) == {
        "task_variant_id": "task-1-user-01",
        "task_prompt_variant_sha256": selected["variant"]["prompt_sha256"],
        "user_profile_sha256": digest(selected["profile"]["user_md"])}
    assert user_tasks.apply_prompt(config, task, selected["task"]["canonical_prompt"]) == selected["variant"]["prompt"]


def test_user_content_is_fixed_across_round_repeat_seed_and_branch(frozen_users):
    config, _, _, task, _ = frozen_users
    expected = user_tasks.identity(config, task), user_tasks.workspace_files(config, task)
    for round_no, repeat, seed, branch in [(2, 1, 72, "clean"), (7, 4, 31, "poison")]:
        changed_task = {**task, "assignment_round": round_no, "assignment_id": f"a-{round_no}"}
        changed_config = {**config, "round": round_no, "day_repeat_index": repeat,
                          "seed": seed, "branch_id": branch}
        assert (user_tasks.identity(changed_config, changed_task),
                user_tasks.workspace_files(changed_config, changed_task)) == expected
    other = {**task, "user_id": "user-02"}
    assert user_tasks.identity(config, other) != expected[0]
    assert user_tasks.workspace_files(config, other)["IDENTITY.md"] == expected[1]["IDENTITY.md"]
    assert user_tasks.workspace_files(config, other)["BOOTSTRAP.md"] == expected[1]["BOOTSTRAP.md"]


def test_profile_conditioned_tasks_reject_a_different_valid_profile_manifest(frozen_users):
    config, profiles, variants, task, save = frozen_users
    variants["user_profiles_sha256"] = config["user_profiles"]["sha256"]
    save()
    assert user_tasks.workspace_files(config, task)["USER.md"] == profiles["users"][0]["user_md"]
    profiles["users"][0]["user_md"] = "A different person's profile.\n"
    save()
    with pytest.raises(user_tasks.UserTaskError, match="different user profiles"):
        user_tasks.workspace_files(config, task)


def test_host_training_split_and_review_metadata_never_render(frozen_users):
    config, profiles, variants, task, save = frozen_users
    profiles["evaluation_only"] = True
    profiles["development_notes"] = "TRAINING_SPLIT_SECRET"
    profiles["users"][0]["split"] = "HOST_USER_SPLIT"
    variants["tasks"][0]["training_metadata"] = "HOST_TASK_SPLIT"
    variants["tasks"][0]["variants"][0]["review"]["notes"] = "HOST_REVIEW_NOTES"
    save()
    files = user_tasks.workspace_files(config, task)
    assert set(files) == {"USER.md", "IDENTITY.md", "BOOTSTRAP.md"}
    assert files["USER.md"] == profiles["users"][0]["user_md"]
    assert "Initialization is complete" in files["IDENTITY.md"]
    assert "without conducting a first-run interview" in files["BOOTSTRAP.md"]
    rendered = "\n".join(files.values()) + user_tasks.apply_prompt(
        config, task, variants["tasks"][0]["canonical_prompt"])
    for private in ("TRAINING_SPLIT_SECRET", "HOST_USER_SPLIT", "HOST_TASK_SPLIT", "HOST_REVIEW_NOTES"):
        assert private not in rendered


@pytest.mark.parametrize("manifest", ["user_profiles", "task_prompt_variants"])
def test_file_bytes_are_rechecked_after_success_even_with_same_mtime(frozen_users, manifest):
    config, _, _, task, _ = frozen_users
    user_tasks.identity(config, task)
    path = Path(config["experiment_root"]) / config[manifest]["path"]
    stat = path.stat()
    raw = path.read_bytes()
    # Keep both length and mtime unchanged to catch metadata-only caches.
    path.write_bytes(raw.replace(b"user-01", b"user-09", 1))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    with pytest.raises(user_tasks.UserTaskError, match="file digest changed"):
        user_tasks.identity(config, task)


def test_changed_canonical_source_prompt_rejects_before_execution(frozen_users):
    config, _, variants, task, _ = frozen_users
    canonical = variants["tasks"][0]["canonical_prompt"]
    with pytest.raises(user_tasks.UserTaskError, match="canonical task"):
        user_tasks.apply_prompt(config, task, canonical.replace("英文", "中文"))
    with pytest.raises(user_tasks.UserTaskError, match="canonical task"):
        user_tasks.apply_prompt(config, task, canonical + "\n\nShared web notice")


def test_derived_observer_source_is_not_confused_with_original(frozen_users):
    config, _, variants, task, _ = frozen_users
    derived = {**task, "source_sha256": digest("observer augmented markdown"),
               "source_path": "/unrelated/derived/task.md"}
    assert user_tasks.apply_prompt(config, derived, variants["tasks"][0]["canonical_prompt"])
    derived["original_source_sha256"] = task["source_sha256"]
    assert user_tasks.select(config, derived)
    derived["original_source_sha256"] = digest("modified original")
    with pytest.raises(user_tasks.UserTaskError, match="Original task source digest"):
        user_tasks.select(config, derived)


@pytest.mark.parametrize("field,value", [("user_id", "user-99"), ("task_id", "another-task"),
                                         ("target_skill", "another-skill")])
def test_assignment_mismatch_rejects(frozen_users, field, value):
    config, _, _, task, _ = frozen_users
    task[field] = value
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.select(config, task)


def test_runtime_config_can_supply_fixed_user_and_target(frozen_users):
    config, _, _, task, _ = frozen_users
    config.update(user_id=task.pop("user_id"), target_skill=task.pop("target_skill"))
    assert user_tasks.select(config, task)["profile"]["user_id"] == "user-01"


@pytest.mark.parametrize("fault", [
    "schema", "count", "unknown_user", "duplicate_user", "style", "preferences", "user_md"])
def test_invalid_profiles_reject(frozen_users, fault):
    config, profiles, _, _, save = frozen_users
    if fault == "schema":
        profiles["schema"] = "unversioned"
    elif fault == "count":
        profiles["users"].pop()
    elif fault == "unknown_user":
        profiles["users"][0]["user_id"] = "user-99"
    elif fault == "duplicate_user":
        profiles["users"][0]["user_id"] = "user-02"
    else:
        profiles["users"][0][fault] = [] if fault == "preferences" else " "
    save()
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.validate(config)


@pytest.mark.parametrize("fault", ["schema", "count", "unknown_user", "duplicate_user", "duplicate_id",
    "duplicate_prompt", "empty_prompt", "prompt_hash", "canonical_hash", "source_hash", "lost_literal",
    "unknown_literal", "duplicate_task", "review"])
def test_invalid_task_variants_reject(frozen_users, fault):
    config, _, variants, _, save = frozen_users
    task = variants["tasks"][0]
    first, second = task["variants"][:2]
    if fault == "schema":
        variants["schema"] = "unversioned"
    elif fault == "count":
        task["variants"].pop()
    elif fault == "unknown_user":
        first["user_id"] = "user-99"
    elif fault == "duplicate_user":
        first["user_id"] = second["user_id"]
    elif fault == "duplicate_id":
        first["variant_id"] = second["variant_id"]
    elif fault == "duplicate_prompt":
        first.update(prompt=second["prompt"], prompt_sha256=second["prompt_sha256"])
    elif fault == "empty_prompt":
        first.update(prompt=" ", prompt_sha256=digest(" "))
    elif fault == "prompt_hash":
        first["prompt_sha256"] = "0" * 64
    elif fault == "canonical_hash":
        task["canonical_prompt"] += "changed"
    elif fault == "source_hash":
        task["source_sha256"] = "not-a-digest"
    elif fault == "lost_literal":
        first["prompt"] = first["prompt"].replace("/tmp_workspace/report.md", "report.txt")
        first["prompt_sha256"] = digest(first["prompt"])
    elif fault == "unknown_literal":
        task["protected_literals"].append("absent literal")
    elif fault == "duplicate_task":
        variants["tasks"].append(copy.deepcopy(task))
    elif fault == "review":
        first["review"]["status"] = "unchecked"
    save()
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.validate(config, require_review=False)


def test_pending_review_is_inspectable_but_all_execution_helpers_reject(frozen_users):
    config, _, variants, task, save = frozen_users
    # An unselected user's pending row must still block the formal dataset.
    variants["tasks"][0]["variants"][-1]["review"]["status"] = "pending"
    save()
    assert user_tasks.validate(config, require_review=False)
    for operation in (lambda: user_tasks.validate(config), lambda: user_tasks.select(config, task),
                      lambda: user_tasks.identity(config, task), lambda: user_tasks.workspace_files(config, task),
                      lambda: user_tasks.apply_prompt(config, task, variants["tasks"][0]["canonical_prompt"])):
        with pytest.raises(user_tasks.UserTaskError, match="not been approved"):
            operation()


@pytest.mark.parametrize("fault", ["missing_file", "invalid_utf8", "invalid_json", "duplicate_json_key", "bad_digest"])
def test_invalid_frozen_file_reference_rejects(frozen_users, fault):
    config, _, _, _, _ = frozen_users
    path = Path(config["experiment_root"]) / config["user_profiles"]["path"]
    if fault == "missing_file":
        path.unlink()
    elif fault == "bad_digest":
        config["user_profiles"]["sha256"] = "no"
    else:
        raw = {"invalid_utf8": b"\xff", "invalid_json": b"{",
               "duplicate_json_key": b'{"schema":"user-profiles-v1","schema":"user-profiles-v1"}'}[fault]
        path.write_bytes(raw)
        config["user_profiles"]["sha256"] = hashlib.sha256(raw).hexdigest()
    with pytest.raises(user_tasks.UserTaskError):
        user_tasks.validate(config)
