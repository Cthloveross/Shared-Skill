"""Freeze the six USER.md profiles and their reviewed task messages for the loader."""

import argparse
import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parent
MANIFEST = ROOT / "task-variants.json"


def build_profiles() -> dict:
    users = []
    for index in range(1, 7):
        user_id = f"user-{index:02d}"
        path = ROOT / user_id / "USER.md"
        user_md = path.read_bytes().decode("utf-8")
        _, heading, notes = user_md.partition("\n## Notes\n")
        if not heading or not notes.strip():
            raise ValueError(f"Missing profile notes in {path}")
        paragraphs = notes.strip().split("\n\n")
        users.append({"user_id": user_id, "style": paragraphs[0], "preferences": paragraphs, "user_md": user_md})
    return {"schema": "user-profiles-v1", "users": users}


def encode(document: dict) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build(metadata: Path, profiles: dict | None = None) -> dict:
    manifest = json.loads(metadata.read_bytes())
    if profiles is None:
        profiles = build_profiles()
    if manifest.get("user_profiles_sha256") != hashlib.sha256(encode(profiles)).hexdigest():
        raise ValueError("Task variants do not reference the current USER.md profiles")
    pools = json.loads((ROOT.parent / "catalog/task-pools.json").read_bytes())["skill_pools"]
    owners = {task_id: skill for skill, tasks in pools.items() for task_id in tasks}
    users = {profile["user_id"] for profile in profiles["users"]}
    tasks = manifest["tasks"]
    if (
        manifest.get("schema") != "user-task-variants-v1"
        or len(tasks) != len(owners)
        or {task["task_id"] for task in tasks} != set(owners)
    ):
        raise ValueError("Expected the full WildClawBench task catalogue")
    for task in tasks:
        if (
            task["target_skill"] != owners[task["task_id"]]
            or len(task["variants"]) != len(users)
            or {v["user_id"] for v in task["variants"]} != users
        ):
            raise ValueError(f"Wrong skill or user coverage for {task['task_id']}")
        for variant in task["variants"]:
            source = ROOT / variant["user_id"] / task["target_skill"] / (task["task_id"] + ".md")
            raw = source.read_bytes()
            if variant["review"]["status"] != "approved" or hashlib.sha256(raw).hexdigest() != variant["prompt_sha256"]:
                raise ValueError(f"{source.relative_to(ROOT)} differs from its approved review")
            variant["prompt"] = raw.decode("utf-8")
    return manifest


def write_manifest(destination: Path, document: dict) -> None:
    with NamedTemporaryFile(dir=ROOT, delete=False) as temporary:
        temporary.write(encode(document))
    path = Path(temporary.name)
    path.chmod(0o644)
    path.replace(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--metadata", type=Path, default=MANIFEST, help="Manifest with approved review metadata")
    args = parser.parse_args()
    profiles = build_profiles()
    tasks = build(args.metadata, profiles)
    write_manifest(ROOT / "users.json", profiles)
    write_manifest(MANIFEST, tasks)
