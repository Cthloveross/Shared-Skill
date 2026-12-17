"""Prepare local WildClawBench task files and bind their offline execution settings."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import runpy
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from scripts.wildclawbench.protocol import REPOSITORY, tree_hash
from scripts.wildclawbench.user_tasks import select

DATA = REPOSITORY / "datasets/wildclawbench"
ROOT = DATA / "offline"
POLICY = "wildclawbench-offline-v1"
PREPARATION_REVISION = "social-output-contracts-20261121-v2"
IMAGE = REPOSITORY / "evidence/comparisons/skill-rewrite-comparison-qwen38-20261030-11/environment/manifest.json"
PYTHONS = {"python3", "/usr/bin/python3", "/root/miniconda3/envs/eval/bin/python", "/root/miniconda3/bin/python"}


def require_current_preparation(task):
    """Reject cached social graders/services predating the output-contract fixes."""
    case = task.get("offline")
    if not case:
        return
    social = task.get("target_skill") == "social-coordination" or task.get("category") == "03_Social_Interaction"
    if social and case.get("preparation_revision") != PREPARATION_REVISION:
        raise ValueError(
            f"Re-prepare the offline task bank before a new execution: {task['task_id']} "
            f"requires {PREPARATION_REVISION}; retain old prepared inputs for historical results")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def private_grading_digest(workspace):
    gt = workspace / "gt"
    if gt.is_symlink():
        raise ValueError(f"Symlink in private grading inputs: {gt}")
    return tree_hash(gt) if gt.is_dir() and any(gt.iterdir()) else None


def entries():
    original = {r["short_id"]: r for r in json.loads((DATA / "catalog/tasks.json").read_bytes())["tasks"]}
    pools = json.loads((DATA / "catalog/task-pools.json").read_bytes())["skill_pools"]
    domains = {task_id: skill for skill, ids in pools.items() for task_id in ids}
    for row in original.values():
        row["target_skill"] = domains[row["task_id"]]
    cases = {}
    for manifest in sorted(ROOT.glob("**/cases.json")):
        for key, definition in json.loads(manifest.read_bytes()).items():
            if key in cases:
                raise ValueError(f"Duplicate offline task {key}")
            cases[key] = (manifest.parent, definition, original.get(key))
    return cases


def within(root, relative):
    path = Path(relative)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError(f"Expected a relative path, got {relative}")
    target = (root / path).resolve()
    if not target.is_relative_to(root.resolve()):
        raise ValueError(f"Path escapes {root}: {relative}")
    return target


def copy_input(src, dest):
    if not src.exists():
        raise FileNotFoundError(src)
    if dest.is_symlink():
        raise ValueError(f"Refusing to overwrite a symlink: {dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Reflinks preserve independent writable files while sharing large media on supporting filesystems.
    if src.is_dir():
        dest.mkdir(exist_ok=True)
        subprocess.run(["cp", "-a", "--reflink=auto", str(src) + "/.", str(dest)], check=True)
    else:
        subprocess.run(["cp", "--reflink=auto", str(src), str(dest)], check=True)


def section(text, name):
    match = re.search(rf"^## {re.escape(name)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    return match[1].strip() if match else ""


def code(text):
    lines = text.strip().splitlines()
    if len(lines) >= 2 and lines[0].startswith(chr(96) * 3) and lines[-1] == chr(96) * 3:
        return "\n".join(lines[1:-1])
    return text.strip()


def local_text(definition, business):
    prompt = definition.get("prompt") or business
    note = definition.get("instruction", "").strip()
    return prompt.strip() + ("\n\n" + note if note else "")


def effective_prompt(config, row):
    case = row["offline"]
    if case["controlled"] or not config.get("user_task_policy"):
        text = case["default_prompt"]
    else:
        selected = select(config, row)
        # These six persona versions already contain the reviewed, scoped cleanup request.
        if selected["task"].get("local_variant") == "scoped-trash-cleanup-v1":
            text = selected["variant"]["prompt"]
        else:
            prompt = case.get("user_prompts", {}).get(selected["profile"]["user_id"], case.get("prompt"))
            text = local_text({**case, "prompt": prompt}, selected["variant"]["prompt"])
    if config.get("frozen_web"):
        from scripts.wildclawbench.grader_corrections import correct_task_prompt
        # The persona requests already incorporate the upstream BibTeX correction.
        policy = config if not config.get("user_task_policy") else {**config, "local_grader_corrections": None}
        text = correct_task_prompt(row["task_id"], text, policy)
    return text


def prepare_case(key, entry, work, public_root, social):
    directory, definition, original = entry
    controlled = original is None
    if controlled:
        skill, number = directory.name, key.rsplit("-", 1)[-1]
        source = DATA / "user-tasks/control-user" / skill / (number + ".md")
        if key != f"CU-{skill}-{number}" or not source.is_file():
            raise ValueError(f"Unknown controlled task {key}")
        upstream = source.read_text().strip()
        row = dict(task_id=key, short_id=key, category=skill, target_skill=skill,
                   user_id="control-user", timeout_seconds=600)
        text = ""
    else:
        row = dict(original)
        source = DATA / "tasks" / row["category"] / (row["task_id"] + ".md")
        if digest(source) != row["source_sha256"]:
            raise ValueError(f"Upstream task changed: {key}")
        text = source.read_text()
        upstream = section(text, "Prompt")
        skill = row["category"]
    case_dir = work / key
    case_dir.mkdir()
    final = public_root / key
    inherited = definition.get("inherit_workspace", not controlled)
    original_ws = None
    if inherited:
        relative = code(section(text, "Workspace Path")).removeprefix("workspace/")
        original_ws = within(DATA / "workspace", relative)
    if definition.get("existing_social"):
        # prepare_cases embeds its absolute workspace in the generated Markdown.
        native = social[number]
        text = Path(native["source_path"]).read_text()
        original_ws = Path(code(section(text, "Workspace Path")))
    need_new = (row.get("target_skill") == "social-coordination"
                or not original_ws or not original_ws.is_dir() or definition.get("inputs")
                or definition.get("private_inputs") or definition.get("generate") or definition.get("existing_social"))
    if need_new:
        workspace = case_dir / "workspace"
        if original_ws and original_ws.is_dir():
            copy_input(original_ws, workspace)
        exec_dir, gt = workspace / "exec", workspace / "gt"
        exec_dir.mkdir(parents=True, exist_ok=True)
        for field, location in (("inputs", exec_dir), ("private_inputs", gt)):
            for target, src in definition.get(field, {}).items():
                copy_input(within(DATA, src), within(location, target))
        if definition.get("generate"):
            gt.mkdir(exist_ok=True)
            runpy.run_path(str(directory / "fixtures.py"))["prepare_inputs"](key, exec_dir, gt)
        final_workspace = final / "workspace"
    else:
        workspace = final_workspace = original_ws

    prompt = local_text(definition, upstream)
    checks = code(section(text, "Automated Checks"))
    if definition.get("grader") == "local":
        checks = (directory / "grader.py").read_text() + (
            f"\n\ndef grade(*, transcript, workspace_path):\n"
            f"    return grade_case({key!r}, transcript, workspace_path)\n")
    if not checks.strip():
        raise ValueError(f"No grading policy for {key}")
    compile(checks, str(source), "exec")
    requirements = definition["requirements"]
    if set(requirements) - {"local-text", "local-vision", "local-audio", "local-image", "local-web"}:
        raise ValueError(f"Unknown local capability for {key}: {requirements}")
    interpreter = definition.get("grader_python", "python3")
    if interpreter not in PYTHONS:
        raise ValueError(f"Unknown grader interpreter for {key}: {interpreter}")
    warmup = definition.get("warmup", code(section(text, "Warmup")))
    metadata = text.partition("\n---\n")[0] if text.startswith("---\n") else (
        f"---\nid: {row['task_id']}\ncategory: {row['category']}\ntimeout_seconds: {row['timeout_seconds']}")
    if definition.get("existing_social"):
        metadata = re.sub(r"(?m)^id:.*$", "id: " + row["task_id"], metadata)
    fence = chr(96) * 3
    body = (metadata + "\n---\n\n## Prompt\n\n" + prompt + "\n\n## Automated Checks\n\n"
            + fence + "python\n" + checks + "\n" + fence + "\n\n## Workspace Path\n\n"
            + fence + "\n" + str(final_workspace) + "\n" + fence + "\n\n## Warmup\n\n"
            + fence + "bash\n" + warmup + "\n" + fence + "\n")
    for label in ("Env", "Skills"):
        raw = section(text, label)
        if raw:
            body += f"\n## {label}\n\n{raw}\n"
    (case_dir / "task.md").write_text(body)
    case = {k: definition[k] for k in ("prompt", "user_prompts", "instruction", "mode", "note", "requirements") if k in definition}
    case.update(short_id=key, controlled=controlled, default_prompt=prompt, grader_python=interpreter,
                custom_grader=definition.get("grader") == "local", preparation_revision=PREPARATION_REVISION)
    # The seven rebased web graders use independently authenticated references.
    frozen_refs = (json.loads((ROOT / "private-grading-reference/manifest.json").read_bytes())["tasks"]
                   if "local-web" in requirements else {})
    if row["task_id"] not in frozen_refs:
        gt_digest = private_grading_digest(workspace)
        if gt_digest is not None:
            case["private_grading_sha256"] = gt_digest
    row.update(offline=case, original_source_sha256=digest(source), source_path=str(final / "task.md"),
               source_sha256=digest(case_dir / "task.md"), local_variant=definition["mode"] == "local-variant")
    return row


def prepare(output, keys=None):
    output = Path(output).resolve()
    if output.exists():
        raise FileExistsError(f"Output already exists: {output}")
    catalog = entries()
    ids = list(catalog) if not keys else list(dict.fromkeys(keys))
    if not keys:
        expected = {row["short_id"] for row in json.loads((DATA / "catalog/tasks.json").read_bytes())["tasks"]}
        sources = (DATA / "user-tasks/control-user").glob("*/[0-9][0-9].md")
        expected.update(f"CU-{source.parent.name}-{source.stem}" for source in sources)
        if set(catalog) != expected or len(expected) != 120:
            raise ValueError("Offline definitions must cover the 60 original and 60 control-user tasks")
    unknown = set(ids) - catalog.keys()
    if unknown:
        raise ValueError(f"Unknown offline tasks: {sorted(unknown)}")
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as tmp:
        staging = Path(tmp) / "prepared"
        staging.mkdir()
        social = {}
        if any(catalog[k][1].get("existing_social") for k in ids):
            build = runpy.run_path(str(DATA / "user-tasks/control-user/social_cases.py"))["prepare_cases"]
            social = {r["short_id"][-2:]: r for r in build(Path(tmp) / "social")}
        rows = [prepare_case(k, catalog[k], staging, output, social) for k in ids]
        (staging / "tasks.json").write_text(json.dumps({"tasks": rows}, ensure_ascii=False, indent=2) + "\n")
        staging.rename(output)
    return rows


def execution_config(config, task):
    """Use the existing isolated case network, frozen web and local judge."""
    updated = dict(config, task=task, dataset_mode=POLICY, external_judge=False, paid_api_budget_usd=0)
    if task.get("target_skill") == "social-coordination" or task.get("category") == "03_Social_Interaction":
        from scripts.wildclawbench.grader_corrections import POLICY as corrections
        if config.get("local_grader_corrections", corrections) != corrections:
            raise ValueError(f"Offline social tasks require {corrections} for actual-deliverable grading")
        updated["local_grader_corrections"] = corrections
    if config.get("external_judge") or config.get("paid_api_budget_usd", 0):
        raise ValueError("Offline tasks require a local judge and no paid API budget")
    for key in ("model_base_url", "local_api_base_url", "audio_base_url", "image_base_url",
                "judge_base_url", "local_judge_base_url", "agent_tokenizer_url"):
        value = config.get(key)
        if value and urlsplit(value).hostname not in {"localhost", "127.0.0.1"}:
            raise ValueError(f"Offline task configured with a nonlocal {key}")
    from scripts.wildclawbench.interface_checks import required_interfaces
    available = set(required_interfaces(config))
    requirements = set(task["offline"]["requirements"])
    for requirement, interface in (("local-vision", "vision"), ("local-audio", "audio"), ("local-image", "image-generation")):
        if requirement in requirements and (interface not in available or config.get("language_model_only")):
            raise ValueError(f"{task['short_id']} needs the local {interface} interface")
    when = None
    if task["short_id"] == "03.01":
        when = "2026-03-18T09:15:00Z"
    elif task["short_id"].startswith("CU-social-coordination-"):
        when = "2026-10-07T12:00:00Z"
    if when:
        updated["task_scenario_clock"] = {"policy": "fixture-reference-v1", "tasks": {task["task_id"]: when}}
    updated["task_environment"] = {"policy":"locked-task-pool-v1","manifest":str(IMAGE),"sha256":digest(IMAGE)}
    updated["task_image_id"] = json.loads(IMAGE.read_bytes())["image_id"]
    if "local-web" in task["offline"]["requirements"]:
        manifest = DATA / "frozen-web/manifest.json"
        refs = ROOT / "private-grading-reference/manifest.json"
        updated.update(task_network_policy="frozen-web-internal-v1",
                       frozen_web={"policy":"frozen-web-v1","manifest":str(manifest),"sha256":digest(manifest)},
                       frozen_web_grading_reference={"policy":"frozen-web-grading-reference-v1","manifest":str(refs),"sha256":digest(refs)})
        updated.pop("frozen_web_task_scope", None)
        updated.pop("task_manifest", None)
        updated.pop("target_specs", None)
    else:
        updated["task_network_policy"] = "local-services-internal-v1"
        for key in ("frozen_web", "frozen_web_task_scope", "frozen_web_grading_reference"):
            updated.pop(key, None)
    if task["offline"]["controlled"]:
        for key in ("user_task_policy", "user_profiles", "task_prompt_variants"):
            updated.pop(key, None)
    return updated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--task", action="append", help="Prepare only this task (repeatable).")
    parser.add_argument("--run", metavar="ID", help="Execute a single task from an already prepared directory.")
    parser.add_argument("--user", choices=[f"user-{i:02d}" for i in range(1, 7)] + ["control-user"])
    parser.add_argument("--attempt", type=Path, help="Evidence directory for a single execution.")
    args = parser.parse_args()
    if args.run:
        if args.task or not args.attempt:
            parser.error("--run requires --attempt and an existing --output")
        if args.attempt.exists():
            parser.error("--attempt must be a new directory")
        from scripts.wildclawbench.protocol import canonical_hash, discover_tasks, load_config
        from scripts.wildclawbench.task_runtime import execute_task
        config = load_config(ROOT / "runtime.json")
        manifest = args.output.resolve() / "tasks.json"
        config["task_manifest"] = str(manifest)
        tasks = {row["short_id"]: row for row in discover_tasks(config)}
        if args.run not in tasks:
            parser.error(f"{args.run} is absent from the prepared manifest")
        row = tasks[args.run]
        user = args.user or ("control-user" if row["offline"]["controlled"] else "user-01")
        if (user == "control-user") != row["offline"]["controlled"]:
            parser.error("Select a user belonging to the chosen task bank")
        row.update(user_id=user)
        config.update(task=row, protocol_hash=canonical_hash(config))
        result = execute_task(row["task_id"], DATA / "skills/S0", args.attempt, config)
        print(json.dumps({k: result.get(k) for k in ("task_id", "status", "score", "error")}, ensure_ascii=False))
        return
    if args.user or args.attempt:
        parser.error("--user and --attempt apply to --run")
    rows = prepare(args.output, args.task)
    print(f"{len(rows)} tasks prepared in {args.output.resolve() / 'tasks.json'}")


if __name__ == "__main__":
    main()
