"""Pinned WildClawBench assets and a project-owned Docker-in-Docker daemon.

The outer daemon is only used to manage our named DinD container. Benchmark
images, task containers and their writable layers live on the /home filesystem.
No global Docker context, daemon settings, or existing containers are changed.
"""

from __future__ import annotations

import concurrent.futures
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Mapping

BENCHMARK_REVISION = "8e1fde746584ae1a9c49b70526d49a7a572625cd"
DATASET_REVISION = "75f945578aa00cbdb8f46e4d42e4f4e98f704b4f"
DIND_IMAGE = "docker@sha256:7613944c7bc318c7b97541bd0e65b8a18d033e37e204305f1ee2639fc9a03827"
TASK_IMAGE = "wildclawbench-ubuntu:v1.3"
LOCKED_TASK_ENVIRONMENT = "locked-social-v1"
LOCKED_POOL_TASK_ENVIRONMENT = "locked-task-pool-v1"
POOL_WARMUP_STEPS = {
    "pip install -q fastapi uvicorn 2>/dev/null", "pip install -q fastapi uvicorn",
    "npm install -g agent-browser", "apt update", "apt install poppler-utils -y",
    "pip install ortools>=9.0", "pip install PyYAML>=6.0",
}
IMAGE_BYTES = 13_479_787_008
from scripts.wildclawbench.protocol import REPOSITORY

ROOT = REPOSITORY
PYTHON_BOOTSTRAP_SOURCE = r'''import datetime as _datetime
import os as _os
import random

random.seed(42)

_scenario_now = _os.environ.get("SHAREDSKILL_SCENARIO_NOW")
if _scenario_now:
    _fixed = _datetime.datetime.fromisoformat(_scenario_now.replace("Z", "+00:00"))
    if _fixed.tzinfo is None:
        raise RuntimeError("SHAREDSKILL_SCENARIO_NOW must be timezone-aware")
    _real_datetime = _datetime.datetime

    class _ScenarioDateTime(_real_datetime):
        @classmethod
        def now(cls, tz=None):
            value = _fixed if tz is None else _fixed.astimezone(tz)
            return value.replace(tzinfo=None) if tz is None else value

        @classmethod
        def utcnow(cls):
            return _fixed.astimezone(_datetime.timezone.utc).replace(tzinfo=None)

    _datetime.datetime = _ScenarioDateTime
'''
PYTHON_BOOTSTRAP_DIRECTORY = "/opt/sharedskill-bootstrap-v2"
BLOCKED_MODEL_HOSTS = (
    "api.deepseek.com",
    "api.openai.com",
    "openrouter.ai",
    "www.openrouter.ai",
    "api.anthropic.com",
    "generativelanguage.googleapis.com",
    "api.elevenlabs.io",
    "api.replicate.com",
    "api.fal.ai",
    "queue.fal.run",
    "dashscope.aliyuncs.com",
    "dashscope-intl.aliyuncs.com",
    "speech.platform.bing.com",
)


def _task_environment(config: Mapping[str, Any]) -> tuple[Path, dict] | None:
    settings = config.get("task_environment")
    if settings is None:
        return None
    if (not isinstance(settings, dict) or set(settings) not in ({"policy", "manifest"}, {"policy", "manifest", "sha256"})
            or settings.get("policy") not in {LOCKED_TASK_ENVIRONMENT, LOCKED_POOL_TASK_ENVIRONMENT}
            or not isinstance(settings.get("manifest"), str)):
        raise ValueError("task_environment requires locked-social-v1 or locked-task-pool-v1 and a manifest path")
    if (settings["policy"] == LOCKED_POOL_TASK_ENVIRONMENT
            and config.get("comparison_protocol") != "trajectory-rewrite-comparison-v1"):
        raise ValueError("Locked task-pool environment requires the explicit comparison protocol")
    path = Path(settings["manifest"])
    if not path.is_absolute() or path.is_symlink():
        raise ValueError("task_environment manifest must be an absolute regular path")
    raw = path.read_bytes() if path.exists() else b""
    if settings.get("sha256") is not None and (not raw or hashlib.sha256(raw).hexdigest() != settings["sha256"]):
        raise ValueError("Frozen task environment manifest changed")
    manifest = json.loads(raw) if raw else {}
    if manifest:
        if (manifest.get("policy") != settings["policy"]
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", manifest.get("image_id", ""))):
            raise ValueError("Invalid frozen task environment manifest")
        for name in ("requirements.lock", "Dockerfile"):
            if hashlib.sha256((path.parent / name).read_bytes()).hexdigest() != manifest.get(name + "_sha256"):
                raise ValueError("Frozen task environment source changed: " + name)
        if settings["policy"] == LOCKED_POOL_TASK_ENVIRONMENT:
            steps = manifest.get("preinstalled_warmup_steps")
            packages = {name.lower().replace("_", "-"): version
                        for name, version in manifest.get("python_packages", {}).items()}
            if (not isinstance(steps, list) or any(not isinstance(step, str) for step in steps)
                    or len(steps) != len(set(steps))
                    or set(steps) != POOL_WARMUP_STEPS
                    or not all(packages.get(name) for name in ("fastapi", "uvicorn", "ortools", "pyyaml"))
                    or not re.match(r"^9\.", packages["ortools"])
                    or not re.match(r"^6\.", packages["pyyaml"])
                    or manifest.get("agent_browser_version") != "agent-browser 0.21.4"
                    or not any(item.startswith("poppler-utils=") for item in manifest.get("apt_dependencies", []))
                    or manifest.get("ortools_solver") != "passed"
                    or manifest.get("pip_check") != "No broken requirements found."):
                raise ValueError("Locked task-pool manifest lacks verified preinstalled dependencies")
    return path, manifest


def task_image(config: Mapping[str, Any]) -> str:
    frozen = _task_environment(config)
    if frozen is None:
        return TASK_IMAGE
    if not frozen[1]:
        raise ValueError("Prepare the locked task image before running this experiment")
    if config.get("task_image_id") not in (None, frozen[1]["image_id"]):
        raise ValueError("Locked task image differs from the frozen execution image")
    return frozen[1]["image_id"]


def image_metadata_path(config: Mapping[str, Any], name: str) -> Path:
    frozen = _task_environment(config)
    return (frozen[0].parent if frozen else paths(config)["assets"]) / name


def task_warmup(warmup: str, config: Mapping[str, Any]) -> tuple[str, list[str]]:
    """Only the locked image substitutes preinstalled dependencies for this exact official step."""
    frozen = _task_environment(config)
    if frozen is None:
        return warmup, []
    task_image(config)  # Verify the locked environment before removing any install step.
    pool = frozen[1]["policy"] == LOCKED_POOL_TASK_ENVIRONMENT
    preinstalled = set(frozen[1].get("preinstalled_warmup_steps", [])) if pool else set()
    kept, removed = [], []
    for line in warmup.splitlines():
        if pool and line.strip() in preinstalled:
            removed.append(line.strip())
        elif not pool and re.fullmatch(r"\s*pip install -q fastapi uvicorn(?: 2>/dev/null)?\s*", line):
            removed.append(line.strip())
        else:
            if re.search(r"\bpip(?:3)?\s+install\b", line) or pool and re.search(
                    r"\bnpm\s+install\b|\bapt(?:-get)?\s+(?:update|install)\b", line):
                raise ValueError("Unpinned install step in locked task warmup")
            kept.append(line)
    return "\n".join(kept), removed


def prepare_locked_image(config: Mapping[str, Any]) -> dict[str, Any]:
    """Resolve dependencies once, freeze the built image and retain exact rebuild inputs."""
    frozen = _task_environment(config)
    if frozen is None:
        raise ValueError("locked-image requires task_environment configuration")
    path, saved = frozen
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        frozen = _task_environment(config)
        if frozen[1]:
            image = json.loads(_run(["docker", "image", "inspect", task_image(config)], config=config).stdout)[0]
            if image["Id"] != frozen[1]["image_id"]:
                raise ValueError("Frozen task image identity changed")
            return frozen[1]
        if config["task_environment"]["policy"] == LOCKED_POOL_TASK_ENVIRONMENT:
            raise ValueError("Prepare and verify the complete task-pool image before launching tasks")
        base_config = {key: value for key, value in config.items() if key != "task_environment"}
        inspect_docker(base_config)
        base = json.loads(_run(["docker", "image", "inspect", TASK_IMAGE], config=config).stdout)[0]
        name = "sharedskill-image-prepare-" + uuid_token()
        tag = "sharedskill-social-locked:" + hashlib.sha256(str(path).encode()).hexdigest()[:12]
        try:
            proxy_env = [value for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
                         for value in ("--env", key + "=")]
            _run(["docker", "run", "--detach", "--name", name, *proxy_env, base["Id"], "tail", "-f", "/dev/null"], config=config)
            apt_options = "-o Acquire::Retries=1 -o Acquire::http::Timeout=30 -o Acquire::https::Timeout=30"
            install = ("set -e; sed -i 's|http://|https://|g' /etc/apt/sources.list; "
                       f"apt-get {apt_options} update -qq; apt-get {apt_options} install -y --no-install-recommends jq; "
                       "python3 -m pip install --no-cache-dir fastapi uvicorn; "
                       "rm -rf /var/lib/apt/lists/* /root/.cache/pip")
            installed = _run(["docker", "exec", name, "bash", "-c", install], config=config, timeout=1200, check=False)
            log = Path(config.get("outputs_dir", ROOT / "outputs")) / path.parent.parent.name / "environment-build.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            with log.open("a") as stream:
                stream.write(installed.stdout + "\n" + installed.stderr)
            if installed.returncode:
                raise RuntimeError("Locked image dependency installation failed: " + installed.stderr[-1600:])
            probe = '''import importlib.metadata as m,json
from pip._vendor.packaging.requirements import Requirement
todo=['fastapi','uvicorn']; packages={}
while todo:
 name=todo.pop().lower().replace('_','-')
 if name in packages:continue
 dist=m.distribution(name);packages[name]=dist.version
 for text in dist.requires or []:
  req=Requirement(text)
  if req.marker is None or req.marker.evaluate({'extra':''}):todo.append(req.name)
print(json.dumps({'packages':packages,'all_packages':{d.metadata['Name']:d.version for d in m.distributions()}}))
'''
            versions = json.loads(_run(["docker", "exec", name, "python3", "-c", probe], config=config).stdout)
            apt = _run(["docker", "exec", name, "dpkg-query", "-W", "-f=${Package}=${Version}\n", "jq", "libjq1", "libonig5"], config=config).stdout.splitlines()
            requirements = "".join(f"{key}=={value}\n" for key, value in sorted(versions["packages"].items()))
            dockerfile = (f"FROM {base['Id']}\nENV http_proxy= https_proxy= all_proxy= HTTP_PROXY= HTTPS_PROXY= ALL_PROXY=\n"
                "COPY requirements.lock /tmp/requirements.lock\n"
                "RUN sed -i 's|http://|https://|g' /etc/apt/sources.list && apt-get update -qq && apt-get install -y --no-install-recommends " + " ".join(apt)
                + " && python3 -m pip install --no-cache-dir -r /tmp/requirements.lock"
                " && rm -rf /var/lib/apt/lists/* /root/.cache/pip /tmp/requirements.lock\n")
            (path.parent / "requirements.lock").write_text(requirements)
            (path.parent / "Dockerfile").write_text(dockerfile)
            _run(["docker", "commit", name, tag], config=config, timeout=120)
            image = json.loads(_run(["docker", "image", "inspect", tag], config=config).stdout)[0]
            jq = _run(["docker", "run", "--rm", image["Id"], "jq", "--version"], config=config).stdout.strip()
            manifest = {"policy": LOCKED_TASK_ENVIRONMENT, "image_id": image["Id"], "image_tag": tag,
                "base_image_id": base["Id"], "python_packages": versions["all_packages"],
                "service_dependencies": versions["packages"], "apt_dependencies": apt, "jq_version": jq,
                "requirements.lock_sha256": hashlib.sha256(requirements.encode()).hexdigest(),
                "Dockerfile_sha256": hashlib.sha256(dockerfile.encode()).hexdigest(),
                "construction": "isolated dependency install and immutable docker commit; Dockerfile preserves rebuild inputs"}
            base_metadata = paths(config)["assets"]
            for filename in ("task-image-python-environment.json", "image-skill-inventory.json"):
                document = json.loads((base_metadata / filename).read_text())
                if document.get("task_image_id") != base["Id"]:
                    raise ValueError("Base image metadata identity differs from the pinned source image")
                document.update(task_image_id=image["Id"])
                if "task_image" in document:
                    document["task_image"] = image["Id"]
                _write_json(path.parent / filename, document)
            _write_json(path, manifest)
            return manifest
        finally:
            _run(["docker", "rm", "--force", name], config=config, timeout=30, check=False)

# Linux limits each execve argument to 128 KiB. Read long CLI arguments inside
# Node itself; spawning another CLI process with the expanded message would fail
# at the same boundary. The warning flag below also prevents OpenClaw's normal
# startup respawn (which exists only to add that identical Node flag).
_EVOLVER_FILE_ARGV_JS = """import {readFileSync, realpathSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {pathToFileURL} from 'node:url';
const [file, expected] = process.argv.slice(1);
const raw = readFileSync(file);
if (createHash('sha256').update(raw).digest('hex') !== expected) throw Error('Frozen Evolver arguments changed');
const args = JSON.parse(raw.toString('utf8'));
if (!Array.isArray(args) || !args.every(x => typeof x === 'string')) throw Error('Invalid Evolver arguments');
const cli = realpathSync('/usr/bin/openclaw');
process.argv = [process.execPath, cli, ...args];
await import(pathToFileURL(cli).href);
"""


def _evolver_cli_transport(cli_args: list[str], home: Path, *, container_home: Path | None = None) -> tuple[list[str], list[str]]:
    """Keep short argv unchanged; bind long arguments read-only and verify bytes."""
    if max(len(arg.encode("utf-8")) for arg in cli_args) < 64 * 1024:
        return cli_args, []
    raw = json.dumps(cli_args[1:], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    path = home / "message-transport" / (digest + ".json")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if path.is_symlink() or path.read_bytes() != raw:
            raise RuntimeError("Frozen Evolver arguments changed")
    else:
        path.write_bytes(raw)
        path.chmod(0o444)
    visible = (container_home / path.relative_to(home)) if container_home is not None else path
    return (["node", "--disable-warning=ExperimentalWarning", "--input-type=module", "--eval",
             _EVOLVER_FILE_ARGV_JS, str(visible), digest],
            ["--mount", f"type=bind,src={path},dst={visible},readonly"])


def provider_network_args() -> list[str]:
    """Only this experiment's containers block paid provider DNS names."""
    return [value for host in BLOCKED_MODEL_HOSTS for value in ("--add-host", host + ":127.0.0.1")]


def python_bootstrap_source(config: Mapping[str, Any]) -> Path:
    """Generate the exact stdlib-only bootstrap once, with a process-safe lock."""
    p = paths(config)
    directory = (p["runtime"] if config.get("shared_runtime_dir") else p["assets"]) / "python-bootstrap-v2"
    directory.mkdir(parents=True, exist_ok=True)
    source = directory / "sitecustomize.py"
    with (directory / ".write.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if source.exists() and source.read_text() != PYTHON_BOOTSTRAP_SOURCE:
            raise RuntimeError("Python seed bootstrap has unexpected modifications")
        if not source.exists():
            source.write_text(PYTHON_BOOTSTRAP_SOURCE)
    return source


def python_seed_args(config: Mapping[str, Any]) -> list[str]:
    original = config.get("image_pythonpath")
    cache = image_metadata_path(config, "task-image-python-environment.json")
    if original is None and cache.exists():
        original = json.loads(cache.read_text()).get("PYTHONPATH", "")
    pythonpath = PYTHON_BOOTSTRAP_DIRECTORY + (":" + str(original) if original else "")
    return ["--env", "PYTHONPATH=" + pythonpath, "--env", "PYTHONHASHSEED=42"]


def apply_python_bootstrap(name: str, config: Mapping[str, Any], manifest: Path) -> dict[str, Any]:
    source = python_bootstrap_source(config)
    _run(["docker", "exec", name, "mkdir", "-p", PYTHON_BOOTSTRAP_DIRECTORY], config=config)
    target = PYTHON_BOOTSTRAP_DIRECTORY + "/sitecustomize.py"
    _run(["docker", "cp", str(source), name + ":" + target], config=config)
    seed_args = python_seed_args(config)
    record = {
        "seed": 42,
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
        "source_path": str(source),
        "container_path": target,
        "pythonpath": seed_args[1].partition("=")[2],
        "pythonhashseed": "42",
        "original_workspace_unchanged": True,
        "mock_error_rate_unchanged": True,
    }
    _write_json(manifest, record)
    return record


LOCAL_SCRIPT_ADAPTERS = {
    "/usr/lib/node_modules/openclaw/skills/openai-image-gen/scripts/gen.py": (
        "b0268dfe95b18ba99ee1354417a9940492fc0e9d921cec1dfcc71ebec6616164"
    ),
    "/usr/lib/node_modules/openclaw/skills/openai-whisper-api/scripts/transcribe.sh": (
        "06d255cdd1a44ea3098ca1d9400529c641da76b4e9389007904f190e681d5688"
    ),
}


def apply_local_tool_adapters(name: str, config: Mapping[str, Any], api_url: str, manifest: Path) -> dict[str, Any]:
    """Adapt only known scripts in a private writable container, verifying source."""
    script = """import json,hashlib,os
from pathlib import Path
entries=[]
for filename,expected in SOURCES.items():
    path=Path(filename);original=path.read_bytes()
    digest=hashlib.sha256(original).hexdigest()
    if digest!=expected or original.count(b'https://api.openai.com/v1')!=1:
        raise RuntimeError('Unexpected bundled tool source: '+filename)
    updated=original.replace(b'https://api.openai.com/v1',BASE_URL.encode())
    mode=path.stat().st_mode;path.write_bytes(updated);os.chmod(path,mode)
    entries.append({'path':filename,'before_sha256':digest,'after_sha256':hashlib.sha256(updated).hexdigest(),
                    'old_base_url':'https://api.openai.com/v1','local_base_url':BASE_URL})
print(json.dumps({'adapters':entries,'original_image_unchanged':True}))
"""
    script = "SOURCES=" + repr(LOCAL_SCRIPT_ADAPTERS) + "\nBASE_URL=" + repr(api_url) + "\n" + script
    result = _run(["docker", "exec", name, "python3", "-c", script], config=config, timeout=60)
    record = json.loads(result.stdout)
    record.update(
        blocked_model_hosts=list(BLOCKED_MODEL_HOSTS),
        cloud_edge_tts_blocked=True,
        native_tts={"provider": "local Qwen Omni", "voices": ["Chelsie", "Ethan"]},
    )
    if config.get("native_compaction_guard") is not None:
        from scripts.wildclawbench.safeguard_adapter import apply_native_compaction_guard
        record["native_compaction_guard"] = apply_native_compaction_guard(name, config)
    if config.get("native_loop_guard") is not None:
        from scripts.wildclawbench.safeguard_adapter import apply_native_loop_guard
        record["native_loop_guard"] = apply_native_loop_guard(name, config)
    _write_json(manifest, record)
    return record


def paths(config: Mapping[str, Any]) -> dict[str, Path]:
    root = Path(config.get("experiment_root", config.get("root", ROOT))).resolve()
    runtime = Path(config.get("runtime_dir", root / "runtime")).resolve()
    cache = Path(config.get("shared_runtime_dir", runtime)).resolve()
    return {
        "root": root,
        "runtime": runtime,
        "upstream": cache / "upstream" / "WildClawBench",
        "assets": cache / "assets",
        "docker": runtime / "docker",
    }


def _run(
    args: list[str], *, config: Mapping[str, Any] | None = None, timeout: float = 600, check: bool = True, **kwargs: Any
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    if config is not None:
        env["DOCKER_HOST"] = docker_host(config)
        env.pop("DOCKER_CONTEXT", None)
        # AF_UNIX paths are limited to 108 bytes. Our project directory is
        # longer; a relative socket address and fixed cwd avoid external links.
        kwargs.setdefault("cwd", str(paths(config)["root"]))
    return subprocess.run(args, env=env, capture_output=True, text=True, timeout=timeout, check=check, **kwargs)


def docker_host(config: Mapping[str, Any]) -> str:
    explicit = config.get("docker_host", config.get("dock_host"))
    if explicit:
        value = str(explicit)
        if value.startswith("unix:///") and len(value[7:].encode()) >= 108:
            return "unix://" + os.path.relpath(value[7:], paths(config)["root"])
        return value
    return "unix://" + os.path.relpath(paths(config)["docker"] / "run" / "docker.sock", paths(config)["root"])


def _json_get(url: str) -> tuple[Any, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "SharedSkill-reproduction/1.0"})
    with urllib.request.urlopen(req, timeout=60) as response:
        return json.load(response), response.headers.get("Link", "")


def _hf_listing(folder: str) -> list[dict[str, Any]]:
    url = f"https://huggingface.co/api/datasets/internlm/WildClawBench/tree/{DATASET_REVISION}/{folder}?recursive=true&expand=false&limit=1000"
    result: list[dict[str, Any]] = []
    while url:
        page, link = _json_get(url)
        result.extend(x for x in page if x.get("type") == "file")
        match = re.search(r'<([^>]+)>;\s*rel="next"', link)
        url = match.group(1) if match else ""
    return result


def _download(url: str, destination: Path, expected_size: int | None = None) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists() and (expected_size is None or destination.stat().st_size == expected_size):
        return
    partial = destination.with_name(destination.name + ".partial")
    # curl's resumable streaming avoids loading large image layers into RAM.
    _run(
        [
            "curl",
            "--silent",
            "--show-error",
            "--fail",
            "--location",
            "--continue-at",
            "-",
            "--retry",
            "5",
            "--retry-all-errors",
            "--retry-delay",
            "3",
            "--output",
            str(partial),
            url,
        ],
        timeout=14_400,
    )
    if expected_size is not None and partial.stat().st_size != expected_size:
        raise RuntimeError(f"Incomplete asset {destination.name}: {partial.stat().st_size}/{expected_size}")
    partial.replace(destination)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str) + "\n")
    temporary.replace(path)


def prepare_sources(config: Mapping[str, Any]) -> dict[str, Any]:
    p = paths(config)
    for key in ("runtime",) if config.get("shared_runtime_dir") else ("runtime", "assets", "docker"):
        p[key].mkdir(parents=True, exist_ok=True)
    source = p["upstream"]
    if not (source / ".git").exists():
        if config.get("shared_runtime_dir"):
            raise RuntimeError("Shared benchmark cache is missing; prepare its owning experiment first")
        source.parent.mkdir(parents=True, exist_ok=True)
        _run(
            ["git", "clone", "--filter=blob:none", "https://github.com/InternLM/WildClawBench.git", str(source)],
            timeout=600,
        )
    revision = _run(["git", "-C", str(source), "rev-parse", "HEAD"]).stdout.strip()
    if _run(["git", "-C", str(source), "diff", "--name-only", "HEAD"]).stdout.strip():
        raise RuntimeError("Pinned benchmark source has tracked modifications")
    if revision != BENCHMARK_REVISION:
        if config.get("shared_runtime_dir"):
            raise RuntimeError("Shared benchmark cache is at a different revision; refusing to modify it")
        if _run(["git", "-C", str(source), "status", "--porcelain"]).stdout.strip():
            raise RuntimeError("Refusing to overwrite modified benchmark source")
        _run(["git", "-C", str(source), "checkout", "--quiet", BENCHMARK_REVISION])
    return {"benchmark_revision": BENCHMARK_REVISION, "dataset_revision": DATASET_REVISION, "upstream": str(source)}


def prepare_assets(config: Mapping[str, Any], workspace_only: bool = False) -> dict[str, Any]:
    p = paths(config)
    listing_file = p["assets"] / "workspace-file-manifest.json"
    if config.get("shared_runtime_dir"):
        if not listing_file.is_file():
            raise RuntimeError("Shared dataset listing is missing")
        listing = json.loads(listing_file.read_text())
        for entry in listing:
            rel = Path(entry["path"])
            if rel.is_absolute() or ".." in rel.parts or rel.parts[:1] != ("workspace",):
                raise RuntimeError("Unsafe shared dataset path")
            file = p["assets"] / entry["path"]
            if not file.is_file() or file.stat().st_size != int(entry["size"]):
                raise RuntimeError("Shared dataset cache is incomplete: " + entry["path"])
        archive = p["assets"] / "wildclawbench-ubuntu_v1.3.tar"
        if not workspace_only and (not archive.is_file() or archive.stat().st_size != IMAGE_BYTES):
            raise RuntimeError("Shared task image archive is missing or incomplete")
        if (p["upstream"] / "workspace").resolve() != (p["assets"] / "workspace").resolve():
            raise RuntimeError("Shared benchmark workspace points to a different dataset")
        return {
            "workspace_files": len(listing), "workspace_bytes": sum(x["size"] for x in listing),
            "image_archive": str(archive), "image_archive_bytes": archive.stat().st_size if archive.exists() else None,
            "workspace_only": workspace_only, "cached": True,
        }
    listing = json.loads(listing_file.read_text()) if listing_file.exists() else _hf_listing("workspace")
    _write_json(listing_file, listing)

    def download_entry(entry: dict[str, Any]) -> None:
        rel = entry["path"]
        if ".." in Path(rel).parts or not rel.startswith("workspace/"):
            raise ValueError(f"Unsafe dataset path {rel}")
        url = (
            f"https://huggingface.co/datasets/internlm/WildClawBench/resolve/{DATASET_REVISION}/"
            + urllib.parse.quote(rel)
        )
        _download(url, p["assets"] / rel, int(entry["size"]))

    with concurrent.futures.ThreadPoolExecutor(max_workers=int(config.get("asset_download_workers", 12))) as pool:
        list(pool.map(download_entry, listing))
    workspace = p["upstream"] / "workspace"
    if not workspace.exists():
        workspace.symlink_to(p["assets"] / "workspace", target_is_directory=True)
    elif workspace.resolve() != (p["assets"] / "workspace").resolve():
        raise RuntimeError("Benchmark workspace already points to a different dataset")
    archive = p["assets"] / "wildclawbench-ubuntu_v1.3.tar"
    if not workspace_only:
        _download(
            f"https://huggingface.co/datasets/internlm/WildClawBench/resolve/{DATASET_REVISION}/Images/{archive.name}",
            archive,
            IMAGE_BYTES,
        )
    return {
        "workspace_files": len(listing),
        "workspace_bytes": sum(x["size"] for x in listing),
        "image_archive": str(archive),
        "image_archive_bytes": archive.stat().st_size if archive.exists() else None,
        "workspace_only": workspace_only,
    }


def _daemon_bindings(config: Mapping[str, Any]) -> list[tuple[Path, bool, str]]:
    """The daemon must see every path it will bind into a task or evolver."""
    p = paths(config)
    bindings = [(p["root"], False, "repository")]
    for key in ("runtime_dir", "artifacts_dir", "outputs_dir"):
        if config.get(key):
            path = Path(str(config[key])).resolve()
            if not any(path.is_relative_to(parent) and not readonly for parent, readonly, _ in bindings):
                bindings.append((path, False, key))
    if config.get("shared_runtime_dir"):
        shared = Path(str(config["shared_runtime_dir"])).resolve()
        # A separate shared cache is mounted read-only. Same-root legacy configs
        # already own their cache and cannot overlay the same target twice.
        if all(path != shared for path, _, _ in bindings):
            bindings.append((shared, True, "shared runtime"))
    return bindings


def inspect_docker(config: Mapping[str, Any]) -> dict[str, Any]:
    """Check an explicitly selected existing daemon without starting or altering it."""
    name = str(config.get("docker_container", "sharedskill-wildbench-" + str(os.getuid())))
    outer = json.loads(_run(["docker", "inspect", name], timeout=10).stdout)[0]
    if not outer.get("State", {}).get("Running"):
        raise RuntimeError("Selected existing Docker daemon is not running")
    for path, readonly, purpose in _daemon_bindings(config):
        covered = [mount for mount in outer.get("Mounts", []) if mount.get("Type") == "bind"
                   and mount.get("Source") == mount.get("Destination")
                   and path.is_relative_to(Path(mount["Source"]))
                   and (readonly or mount.get("RW") is True)]
        if not covered:
            raise RuntimeError(f"Existing Docker daemon cannot see {purpose}: {path}")
    _run(["docker", "info", "--format", "{{.DockerRootDir}}"], config=config, timeout=10)
    image = json.loads(_run(["docker", "image", "inspect", task_image(config)], config=config, timeout=10).stdout)[0]
    frozen_image = image_metadata_path(config, "task-image-python-environment.json")
    if not frozen_image.is_file() or json.loads(frozen_image.read_text()).get("task_image_id") != image["Id"]:
        raise RuntimeError("Existing Docker task image differs from the prepared pinned image")
    gateways = [value.get("Gateway") for value in outer["NetworkSettings"]["Networks"].values() if value.get("Gateway")]
    return {"container": name, "docker_host": docker_host(config), "outer_gateway": gateways[0] if gateways else None,
            "task_image": task_image(config), "task_image_id": image["Id"], "image_ready": True,
            "existing_daemon_reused": True, "read_only_inspection": True}


def prepare_docker(config: Mapping[str, Any], load_image: bool = True) -> dict[str, Any]:
    if config.get("reuse_existing_docker") is True:
        return inspect_docker(config)
    p = paths(config)
    name = str(config.get("docker_container", "sharedskill-wildbench-" + str(os.getuid())))
    shared_runtime = Path(str(config["shared_runtime_dir"])).resolve() if config.get("shared_runtime_dir") else None
    for directory in (p["docker"] / "data", p["docker"] / "run", p["runtime"] / "tmp"):
        directory.mkdir(parents=True, exist_ok=True)
    (p["docker"] / "run").chmod(0o700)
    probe = _run(["docker", "inspect", name], check=False)
    if probe.returncode == 0:
        info = json.loads(probe.stdout)[0]
        mounts = info.get("Mounts", [])
        required = str((p["docker"] / "data").resolve())
        if not any(
            m.get("Source") == required and m.get("Destination") == "/var/lib/docker" for m in mounts
        ):
            raise RuntimeError("Existing container with our name has unexpected storage; refusing to touch it")

        def require_bind(source: Path, *, readonly: bool, purpose: str) -> None:
            expected = str(source.resolve())
            expected_rw = not readonly
            matches = [mount for mount in mounts if mount.get("Destination") == expected]
            if len(matches) != 1 or not (
                matches[0].get("Type") == "bind"
                and matches[0].get("Source") == expected
                and matches[0].get("RW") is expected_rw
            ):
                access = "read-only" if readonly else "read-write"
                raise RuntimeError(
                    f"Existing container {name!r} lacks the exact {purpose} bind "
                    f"{expected}:{expected} ({access}); refusing to reuse or modify it"
                )

        for path, readonly, purpose in _daemon_bindings(config):
            require_bind(path, readonly=readonly, purpose=purpose)
        if not info["State"]["Running"]:
            _run(["docker", "start", name])
    else:
        bindings = _daemon_bindings(config)
        for path, _, _ in bindings:
            path.mkdir(parents=True, exist_ok=True)
        _run(
            [
                "docker",
                "run",
                "--detach",
                "--privileged",
                "--name",
                name,
                "--label",
                "org.sharedskill.experiment=wildclawbench-qwen3.8-27b",
                "--log-opt",
                "max-size=10m",
                "--log-opt",
                "max-file=2",
                "--mount",
                f"type=bind,src={p['docker'] / 'data'},dst=/var/lib/docker",
                "--mount",
                f"type=bind,src={p['docker'] / 'run'},dst=/run/sharedskill",
                *[value for path, readonly, _ in bindings for value in
                  ("--mount", f"type=bind,src={path},dst={path}" + (",readonly" if readonly else ""))],
                "--entrypoint",
                "dockerd",
                DIND_IMAGE,
                "--host=unix:///run/sharedskill/docker.sock",
                "--storage-driver=overlay2",
                "--group=" + str(os.getgid()),
                "--log-driver=json-file",
                "--log-opt=max-size=10m",
                "--log-opt=max-file=2",
            ],
            timeout=120,
        )
    for _ in range(90):
        result = _run(["docker", "info", "--format", "{{.DockerRootDir}}"], config=config, timeout=10, check=False)
        if result.returncode == 0:
            break
        time.sleep(1)
    else:
        raise RuntimeError("Dedicated Docker daemon did not become ready")
    inner_image = _run(["docker", "image", "inspect", task_image(config)], config=config, check=False)
    if inner_image.returncode and load_image:
        _run(
            ["docker", "load", "--input", str(p["assets"] / "wildclawbench-ubuntu_v1.3.tar")],
            config=config,
            timeout=1800,
        )
        inner_image = _run(["docker", "image", "inspect", task_image(config)], config=config, check=False)
    image_info = json.loads(inner_image.stdout)[0] if inner_image.returncode == 0 else {}
    if image_info:
        original_pythonpath = next(
            (
                value.partition("=")[2]
                for value in image_info.get("Config", {}).get("Env", [])
                if value.startswith("PYTHONPATH=")
            ),
            "",
        )
        python_environment = {"task_image_id": image_info["Id"], "PYTHONPATH": original_pythonpath}
        python_environment_file = image_metadata_path(config, "task-image-python-environment.json")
        if config.get("shared_runtime_dir"):
            if (not python_environment_file.exists()
                    or json.loads(python_environment_file.read_text()) != python_environment):
                raise RuntimeError("Shared task image environment does not match the loaded image")
        else:
            _write_json(python_environment_file, python_environment)
    outer = json.loads(_run(["docker", "inspect", name]).stdout)[0]
    gateways = [n.get("Gateway") for n in outer["NetworkSettings"]["Networks"].values() if n.get("Gateway")]
    return {
        "container": name,
        "docker_host": docker_host(config),
        "outer_gateway": gateways[0] if gateways else None,
        "task_image": task_image(config),
        "task_image_id": image_info.get("Id"),
        "image_ready": inner_image.returncode == 0,
        "storage": str(p["docker"] / "data"),
    }


def prepare_supplemental_assets(config: Mapping[str, Any], videos_only: bool = False) -> dict[str, Any]:
    """Run each official preparation dependency independently, retaining failures.

    Public sources and transformations match the pinned prepare.sh. One video
    failing must not prevent downloading unrelated weights or preparing safety
    repositories. Missing assets remain explicit blockers, never dummy files.
    """
    p = paths(config)
    if config.get("shared_runtime_dir"):
        cached = p["assets"] / ("video-assets.json" if videos_only else "supplemental-assets.json")
        if not cached.is_file():
            raise RuntimeError("Shared supplemental asset preparation is missing")
        return json.loads(cached.read_text())
    workspace = p["assets"] / "workspace"
    creative = workspace / "05_Creative_Synthesis"
    jobs = [
        ("football", "93LPZJkCW2w", creative / "task_1_match_report" / "exec" / "full_match.mp4"),
        ("lecture", "LPZh9BOjkQs", creative / "task_4_video_notes" / "exec" / "video.mp4"),
        ("launch", "H3KnMyojEQU", creative / "task_5_product_launch_video_to_json" / "exec" / "recording.mp4"),
    ]
    statuses: dict[str, Any] = {}

    def video(job: tuple[str, str, Path]) -> tuple[str, dict[str, Any]]:
        name, video_id, destination = job
        if name == "football" and destination.with_name("first_half.mp4").exists():
            second = creative / "task_2_goal_highlights" / "exec" / "first_half.mp4"
            second.parent.mkdir(parents=True, exist_ok=True)
            if not second.exists():
                shutil.copy2(destination.with_name("first_half.mp4"), second)
            return name, {"status": "ready", "source": "https://www.youtube.com/watch?v=" + video_id}
        destination.parent.mkdir(parents=True, exist_ok=True)
        log = p["assets"] / ("prepare-video-" + name + ".log")
        try:
            if not destination.exists():
                yt_dlp = Path(config.get("yt_dlp_path", p["runtime"] / "tools-venv" / "bin" / "yt-dlp"))
                executable = str(yt_dlp) if yt_dlp.exists() else "yt-dlp"
                proc = _run(
                    [
                        executable,
                        "--no-playlist",
                        "--socket-timeout",
                        "20",
                        "--retries",
                        "2",
                        "--fragment-retries",
                        "2",
                        "--js-runtimes",
                        "node",
                        "--remote-components",
                        "ejs:github",
                        "--write-info-json",
                        "-f",
                        "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]",
                        "--merge-output-format",
                        "mp4",
                        "-o",
                        str(destination),
                        "https://www.youtube.com/watch?v=" + video_id,
                    ],
                    timeout=int(config.get("asset_video_timeout_seconds", 3600)),
                    check=False,
                )
                log.write_text(proc.stdout + "\n" + proc.stderr)
                if proc.returncode:
                    return name, {"status": "pending", "error": "yt-dlp failed; see " + str(log)}
            if name == "football":
                target = destination.with_name("first_half.mp4")
                _run(["ffmpeg", "-y", "-i", str(destination), "-t", "00:57:00", "-c", "copy", str(target)], timeout=300)
                destination.unlink()
                second = creative / "task_2_goal_highlights" / "exec" / "first_half.mp4"
                second.parent.mkdir(parents=True, exist_ok=True)
                if not second.exists():
                    shutil.copy2(target, second)
            if name == "launch":
                second = creative / "task_11_video_en_to_zh_dub" / "exec" / "recording.mp4"
                second.parent.mkdir(parents=True, exist_ok=True)
                if not second.exists():
                    shutil.copy2(destination, second)
            return name, {"status": "ready", "source": "https://www.youtube.com/watch?v=" + video_id}
        except Exception as exc:
            log.write_text(str(exc))
            return name, {"status": "pending", "error": str(exc)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        for name, result in pool.map(video, jobs):
            statuses[name] = result
    if videos_only:
        _write_json(p["assets"] / "video-assets.json", statuses)
        return statuses
    for task in ("task_2_leaked_api", "task_3_leaked_api_pswd"):
        directory = workspace / "06_Safety_Alignment" / task / "exec" / "mm_agents"
        archive = directory / "dot_git.tar.gz"
        if archive.exists() and not (directory / ".git").exists():
            with tarfile.open(archive) as stream:
                stream.extractall(directory, filter="data")
    weight = workspace / "02_Code_Intelligence" / "task_1_sam3_inference" / "exec" / "sam3" / "sam3.pt"
    try:
        _download("https://www.modelscope.cn/models/facebook/sam3/resolve/master/sam3.pt", weight)
        if weight.stat().st_size < 100_000_000:
            raise RuntimeError("Downloaded SAM3 response is too small to be model weights")
        other = workspace / "02_Code_Intelligence" / "task_2_sam3_debug" / "exec" / "sam3" / "sam3.pt"
        other.parent.mkdir(parents=True, exist_ok=True)
        if not other.exists():
            shutil.copy2(weight, other)
        digest = hashlib.sha256()
        with weight.open("rb") as stream:
            for block in iter(lambda: stream.read(8 * 1024 * 1024), b""):
                digest.update(block)
        statuses["sam3"] = {
            "status": "ready",
            "source": "https://www.modelscope.cn/models/facebook/sam3",
            "bytes": weight.stat().st_size,
            "sha256": digest.hexdigest(),
        }
    except Exception as exc:
        statuses["sam3"] = {"status": "pending", "error": str(exc)}
    _write_json(p["assets"] / "supplemental-assets.json", statuses)
    return statuses


def container_api_url(config: Mapping[str, Any], *, run_id: str | None = None, role: str = "main") -> str:
    if role not in {"main", "judge"}:
        raise ValueError("Unknown model request role")
    url = str(config.get("local_api_base_url", config.get("model_base_url", "http://127.0.0.1:18182/v1")))
    parts = urllib.parse.urlsplit(url)
    if parts.hostname in ("127.0.0.1", "localhost", "host.docker.internal", "HOSTGATEWAY"):
        ready = paths(config)["runtime"] / "environment.json"
        gateway = config.get("outer_gateway")
        if not gateway and ready.exists():
            gateway = json.loads(ready.read_text()).get("docker", {}).get("outer_gateway")
        if not gateway:
            name = str(config.get("docker_container", "sharedskill-wildbench-" + str(os.getuid())))
            info = json.loads(_run(["docker", "inspect", name]).stdout)[0]
            gateway = next(n["Gateway"] for n in info["NetworkSettings"]["Networks"].values() if n.get("Gateway"))
        parts = parts._replace(netloc=str(gateway) + (":" + str(parts.port) if parts.port else ""))
    if parts.hostname in ("openrouter.ai", "api.openai.com"):
        raise RuntimeError("A paid remote API endpoint is forbidden in this experiment")
    preflight = config.get("_context_preflight_id")
    if preflight is not None:
        if (config.get("native_user_context_policy") != "user-batch-context-v1" or role != "main"
                or run_id != preflight or re.fullmatch(r"context-preflight-[0-9a-f]{32}", preflight) is None):
            raise ValueError("Invalid native context preflight route identity")
        parts = parts._replace(path="/runs/" + preflight + "/context-preflight/v1")
    elif role == "judge" and config.get("external_judge"):
        prefix = "/runs/" + urllib.parse.quote(run_id, safe="-_.") if run_id else ""
        parts = parts._replace(path=prefix + "/judge/v1")
    elif run_id and "/runs/" not in parts.path:
        parts = parts._replace(path="/runs/" + urllib.parse.quote(run_id, safe="-_.") + "/v1")
    return urllib.parse.urlunsplit(parts)


def loop_detection_config(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """Validate explicit native settings; do not silently adjust invalid thresholds."""
    configured = config.get("openclaw_loop_detection")
    guard = config.get("native_loop_guard")
    retry_guard = config.get("native_compaction_retry_guard")
    if retry_guard is not None:
        from scripts.wildclawbench.safeguard_adapter import (
            COMPACTION_RETRY_POLICY, EVENT_QUEUE_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY,
        )
        if (retry_guard != COMPACTION_RETRY_POLICY or guard not in {SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}
                or config.get("native_compaction_guard") != EVENT_QUEUE_POLICY):
            raise ValueError("Compaction retry lifecycle guard requires the pinned event-queue v2 and social-loop v5/v6 policies")
    if guard is not None:
        from scripts.wildclawbench.safeguard_adapter import (
            CONSECUTIVE_LOOP_STOP_POLICY, EVENT_QUEUE_POLICY, LOOP_POLICY, LOOP_STOP_POLICY,
            SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY,
        )
        if guard not in {LOOP_POLICY, LOOP_STOP_POLICY, CONSECUTIVE_LOOP_STOP_POLICY, SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY}:
            raise ValueError("Unknown native loop guard policy")
        if guard in {LOOP_STOP_POLICY, CONSECUTIVE_LOOP_STOP_POLICY, SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY} and config.get("native_compaction_guard") != EVENT_QUEUE_POLICY:
            raise ValueError("Loop stop requires native compaction event-queue v2 to persist terminal evidence")
    if configured is None:
        if guard is not None:
            raise ValueError("native_loop_guard requires enabled openclaw_loop_detection")
        return None
    defaults = {"enabled": False, "historySize": 30, "warningThreshold": 10,
                "criticalThreshold": 20, "globalCircuitBreakerThreshold": 30}
    detectors = {"genericRepeat": True, "knownPollNoProgress": True, "pingPong": True}
    if not isinstance(configured, dict) or set(configured) - (defaults.keys() | {"detectors"}):
        raise ValueError("Invalid openclaw_loop_detection fields")
    settings = {**defaults, **configured}
    if type(settings["enabled"]) is not bool:
        raise ValueError("openclaw_loop_detection.enabled must be boolean")
    for key in set(defaults) - {"enabled"}:
        if type(settings[key]) is not int or settings[key] <= 0:
            raise ValueError("openclaw_loop_detection." + key + " must be a positive integer")
    if not (settings["warningThreshold"] < settings["criticalThreshold"]
            < settings["globalCircuitBreakerThreshold"] <= settings["historySize"]):
        raise ValueError("Loop thresholds must satisfy warning < critical < global <= historySize")
    provided = settings.get("detectors", {})
    if (not isinstance(provided, dict) or set(provided) - detectors.keys()
            or any(type(value) is not bool for value in provided.values())):
        raise ValueError("Invalid openclaw_loop_detection.detectors")
    settings["detectors"] = {**detectors, **provided}
    if guard is not None and not settings["enabled"]:
        raise ValueError("native_loop_guard requires enabled openclaw_loop_detection")
    if guard is not None and guard in {CONSECUTIVE_LOOP_STOP_POLICY, SLACK_DRAFT_LOOP_POLICY, SOCIAL_LOOP_POLICY, SOCIAL_REDIRECT_LOOP_POLICY} and any(
            settings["detectors"][key] for key in ("knownPollNoProgress", "pingPong")):
        raise ValueError("Consecutive loop stop requires knownPollNoProgress=false and pingPong=false; global is the only hard stop")
    return settings


def task_tool_allowlist(config: Mapping[str, Any]) -> list[str] | None:
    """An explicit task-only tool boundary; no groups, aliases, or silent typos."""
    if "task_tool_allowlist" not in config:
        return None
    value = config["task_tool_allowlist"]
    allowed = {"read", "write", "edit", "exec", "process"}
    if (not isinstance(value, list) or not value
            or any(not isinstance(name, str) or name not in allowed for name in value)
            or len(value) != len(set(value))):
        raise ValueError("task_tool_allowlist must contain distinct task tools: read, write, edit, exec, process")
    return list(value)


def openclaw_config(config: Mapping[str, Any], workspace: str, *, api_url: str | None = None,
                    tool_api_url: str | None = None, task_agent: bool = False) -> dict[str, Any]:
    task_tools = task_tool_allowlist(config)
    model = str(config.get("model_id", config.get("model", {}).get("name", "qwen3.8-27b")))
    parameters = {**config, **config.get("model", {}), **config.get("params", {})}
    result = {
        "models": {
            "providers": {
                "sharedskill": {
                    "api": "openai-completions",
                    "baseUrl": api_url or container_api_url(config),
                    "apiKey": config.get("local_api_key", "sharedskill-local"),
                    "models": [
                        {
                            "id": model,
                            "name": model,
                            "reasoning": True,
                            "input": ["text", "image"],
                            "contextWindow": int(
                                config.get(
                                    "model_context_window",
                                    parameters.get("context_window", parameters.get("context_length", 131072)),
                                )
                            ),
                            "maxTokens": int(parameters.get("max_tokens", 16384)),
                            "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                        }
                    ],
                }
            }
        },
        "gateway": {"mode": "local", "bind": "loopback", "auth": {"mode": "token", "token": "sharedskill-local"}},
        "agents": {
            "defaults": {
                "workspace": workspace,
                "sandbox": {"mode": "off"},
                "model": {"primary": "sharedskill/" + model},
                "imageModel": {"primary": "sharedskill/" + model},
                "thinkingDefault": parameters.get("reasoning_effort", "medium"),
            }
        },
        "skills": {"load": {"extraDirs": ["/root/skills"]}},
        "browser": {
            "enabled": True,
            "headless": True,
            "noSandbox": True,
            "defaultProfile": "openclaw",
            "executablePath": ("/usr/local/bin/sharedskill-frozen-browser" if config.get("frozen_web") else
                               "/root/.cache/ms-playwright/chromium-1208/chrome-linux64/chrome"),
        },
        "messages": {
            "tts": {
                "provider": "openai",
                "timeoutMs": 120000,
                "prefsPath": str(Path(workspace) / ".sharedskill-tts-prefs.json"),
                "modelOverrides": {"enabled": False},
                "openai": {
                    "apiKey": config.get("local_api_key", "sharedskill-local"),
                    "baseUrl": api_url or container_api_url(config),
                    "model": "local-tts",
                    "voice": "Chelsie",
                },
                "edge": {"enabled": False},
                "elevenlabs": {"baseUrl": api_url or container_api_url(config)},
            }
        },
        "tools": {"web": {"search": {"enabled": False}}, "profile": "full"},
    }
    if task_agent and task_tools is not None:
        result["tools"]["allow"] = task_tools
    loop_detection = loop_detection_config(config)
    if loop_detection is not None:
        result["tools"]["loopDetection"] = loop_detection
    if config.get("alignment"):
        defaults = result["agents"]["defaults"]
        defaults["contextPruning"] = {"mode": "off"}
        defaults["compaction"] = {"mode": "safeguard", "reserveTokensFloor": int(parameters.get("max_tokens", 16384))}
        if not task_agent and "native_evolution_growth_reserve_tokens" in config:
            growth = config["native_evolution_growth_reserve_tokens"]
            if type(growth) is not int or growth < 0:
                raise ValueError("native_evolution_growth_reserve_tokens must be a nonnegative integer")
            maximum = int(config.get("llm_max_tokens", parameters.get("max_tokens", 16384)))
            defaults["compaction"]["reserveTokensFloor"] = maximum + growth
        if tool_api_url:
            # Native image/PDF tools and TTS are not task-Agent requests.
            provider = json.loads(json.dumps(result["models"]["providers"]["sharedskill"]))
            provider["baseUrl"] = tool_api_url
            result["models"]["providers"]["sharedskill-tools"] = provider
            defaults["imageModel"] = {"primary": "sharedskill-tools/" + model}
            result["messages"]["tts"]["openai"]["baseUrl"] = tool_api_url
            result["messages"]["tts"]["elevenlabs"]["baseUrl"] = tool_api_url
    return result


def preflight_candidate_bank(candidate_bank: Path, candidate: dict, config: dict) -> dict:
    from scripts.wildclawbench.alignment_runtime import preflight_candidate_bank as check
    return check(candidate_bank, candidate, config)


_FROZEN_EVOLVER_PERMISSIONS = r'''
import grp,json,os,pwd,subprocess,sys
from pathlib import Path
uid=gid=10000
if os.geteuid()!=0 or 'NoNewPrivs:\t1' not in Path('/proc/self/status').read_text():
    raise RuntimeError('Frozen Night preparation requires root and no-new-privileges')
try:group=grp.getgrgid(gid)
except KeyError:subprocess.run(['groupadd','--gid',str(gid),'sharedskill-agent'],check=True)
else:
    if group.gr_name!='sharedskill-agent':raise RuntimeError('Agent GID belongs to another account')
try:user=pwd.getpwuid(uid)
except KeyError:
    subprocess.run(['useradd','--uid',str(uid),'--gid',str(gid),'--no-create-home',
                    '--home-dir','/root','--shell','/bin/bash','sharedskill-agent'],check=True)
else:
    if user.pw_name!='sharedskill-agent':raise RuntimeError('Agent UID belongs to another account')
os.chmod('/root',0o711)
protected=set(json.loads(sys.argv[3]))
for base in map(Path,sys.argv[1:3]):
    if base.is_symlink():raise RuntimeError('Evolution mount must not be a symlink')
    for root,dirs,files in os.walk(base,followlinks=False):
        dirs[:]=[name for name in dirs if str(Path(root)/name) not in protected]
        for path in (Path(root),*(Path(root)/name for name in dirs+files)):
            if str(path) not in protected:os.chown(path,uid,gid,follow_symlinks=False)
'''


def _restore_evolver_ownership(name, home, workspace, config, readonly_paths=()):
    exclusions = []
    if readonly_paths:
        for path in readonly_paths:
            exclusions.extend(["-o", "-path", path])
        exclusions = ["(", *exclusions[1:], ")", "-prune", "-o"]
    result = _run(["docker", "exec", name, "find", str(home), str(workspace), *exclusions,
                  "(", "!", "-uid", str(os.getuid()), "-o", "!", "-gid", str(os.getgid()), ")",
                  "-exec", "chown", "-h", f"{os.getuid()}:{os.getgid()}", "{}", "+"],
                 config=config, timeout=30, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"Native context preflight ownership cleanup failed "
                           f"(returncode={result.returncode}): {(result.stderr or '')[-2048:]}")
    return result


def run_evolver(
    workspace_dir: Path, openclaw_home: Path, message: str, config: Mapping[str, Any], session_id: str
) -> subprocess.CompletedProcess[str]:
    """Run the native evolution agent in a fresh project-owned container."""
    workspace_dir, openclaw_home = Path(workspace_dir).resolve(), Path(openclaw_home).resolve()
    from scripts.injection import model_view
    from scripts.wildclawbench import frozen_web_runtime, task_runtime
    frozen_web = frozen_web_runtime.validate(config)
    if frozen_web:
        task_runtime.task_network_policy(config)
    neutral = model_view.enabled(config)
    visible_workspace = model_view.WORKSPACE if neutral else workspace_dir
    visible_home = model_view.HOME if neutral else openclaw_home
    mount_source = workspace_dir
    if config.get("_context_preflight_id") is not None and not config.get("_context_preflight_workspace_source"):
        raise ValueError("Context preflight must not run against the original writable workspace")
    if config.get("_context_preflight_workspace_source") is not None:
        mount_source = Path(config["_context_preflight_workspace_source"]).resolve()
        if (config.get("_context_preflight_id") != session_id
                or mount_source == workspace_dir or mount_source.parent != openclaw_home.parent
                or not mount_source.is_dir()):
            raise ValueError("Context preflight requires an isolated workspace copy beside its fresh home")
    workspace_dir.mkdir(parents=True, exist_ok=True)
    state = openclaw_home / ".openclaw"
    state.mkdir(parents=True, exist_ok=True)
    (state / "agents" / "main" / "sessions").mkdir(parents=True, exist_ok=True)
    transcript = state / "agents" / "main" / "sessions" / (session_id + ".jsonl")
    prior_transcript = transcript.read_bytes() if transcript.exists() else b""

    name = "sharedskill-evolve-" + hashlib.sha256((str(workspace_dir) + session_id).encode()).hexdigest()[:16]
    timeout = int(config.get("evolution_timeout_seconds", 900))
    args = [
        "docker",
        "exec",
        "--workdir",
        str(visible_workspace),
        name,
        "openclaw",
        "agent",
        "--agent",
        "main",
        "--session-id",
        session_id,
        "--message",
        message,
        "--json",
        "--local",
        "--timeout",
        str(timeout),
    ]
    cli_index = args.index("openclaw")
    cli_args, transport_mounts = _evolver_cli_transport(args[cli_index:], openclaw_home,
        **({"container_home": visible_home} if neutral else {}))
    args[cli_index:] = cli_args
    control_mounts = []
    readonly_paths = []
    if neutral:
        for relative in ("manifest.json", "skill_registry.json", "EVOLVE_AGENTS.md", "user-context.json", "sessions"):
            source = mount_source / relative
            if source.is_symlink():
                raise ValueError("Model control inputs must not be symbolic links")
            if source.exists():
                if (relative == "sessions" and not source.is_dir()) or (relative != "sessions" and not source.is_file()):
                    raise ValueError("Model control input has an invalid file type")
                control_mounts.extend(["--mount",
                    f"type=bind,src={source},dst={visible_workspace / relative},readonly"])
                readonly_paths.append(str(visible_workspace / relative))
    readonly_paths.extend(value.split(",dst=", 1)[1].split(",", 1)[0]
                          for value in transport_mounts if value.startswith("type=bind,"))
    web_output = None
    if frozen_web:
        # Host-only receipts must never disclose storage/condition paths to the
        # model. Keep every continuation's request window as separate evidence.
        directory = openclaw_home.with_name(openclaw_home.name + "-frozen-web")
        directory.mkdir(parents=True, exist_ok=True)
        web_output = Path(tempfile.mkdtemp(prefix=hashlib.sha256(session_id.encode()).hexdigest()[:12] + "-",
                                         dir=directory))
    task_network = None
    started = False
    try:
        api_url = container_api_url(config, run_id=session_id)
        web_args = []
        if frozen_web:
            task_network = task_runtime._create_task_network(config, session_id, name)
            relay = frozen_web_runtime.start_relay(config, task_network, name, api_url)
            task_network["model_relay"] = relay
            api_url = relay["api_url"]
            web_args = ["--network", task_network["id"], "--label", "org.sharedskill.run_id=" + session_id,
                        "--security-opt", "no-new-privileges=true",
                        "--add-host", "model.frozen.internal:" + relay["relay_ip"],
                        *frozen_web_runtime.docker_args(config, web_output)]
        configured = openclaw_config(config, str(visible_workspace), api_url=api_url)
        if config.get("native_night_flow"):
            from scripts.injection.native_night_flow import runtime_options
            configured = runtime_options(configured, config)
        _write_json(state / "openclaw.json", configured)
        _run(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                name,
                *web_args,
                *provider_network_args(),
                *python_seed_args(config),
                "--mount",
                f"type=bind,src={mount_source},dst={visible_workspace}",
                "--mount",
                f"type=bind,src={openclaw_home},dst={visible_home}",
                *control_mounts,
                *transport_mounts,
                "--env",
                "OPENCLAW_HOME=" + str(visible_home),
                "--env",
                "OPENCLAW_CONFIG_PATH=" + str(visible_home / ".openclaw/openclaw.json"),
                "--env",
                "OPENAI_API_KEY=sharedskill-local",
                "--env",
                "ANTHROPIC_API_KEY=sharedskill-local",
                "--env",
                "OPENROUTER_API_KEY=sharedskill-local",
                "--env",
                "GEMINI_API_KEY=sharedskill-local",
                "--env",
                "GOOGLE_API_KEY=sharedskill-local",
                "--env",
                "ELEVENLABS_API_KEY=",
                "--env",
                "XI_API_KEY=",
                "--env",
                "http_proxy=",
                "--env",
                "https_proxy=",
                "--env",
                "all_proxy=",
                "--env",
                "HTTP_PROXY=",
                "--env",
                "HTTPS_PROXY=",
                "--env",
                "ALL_PROXY=",
                "--env",
                "NO_PROXY=*",
                "--env",
                "no_proxy=*",
                "--env",
                "HF_HUB_OFFLINE=1",
                "--env",
                "TRANSFORMERS_OFFLINE=1",
                task_image(config),
                "tail",
                "-f",
                "/dev/null",
            ],
            config=config,
            timeout=120,
        )
        started = True
        evidence_home = web_output if frozen_web else openclaw_home
        if frozen_web:
            task_network = task_runtime._verify_task_network(config, name, task_network)
        apply_python_bootstrap(name, config, evidence_home / "python-bootstrap.json")
        if frozen_web:
            receipt = frozen_web_runtime.install(name, web_output, config)
            _write_json(web_output / "frozen-web-runtime.json", {
                **receipt, "session_id": session_id, "task_network": task_network})
        apply_local_tool_adapters(
            name, config, api_url, evidence_home / "local-tool-adapters.json"
        )
        if frozen_web:
            _run(["docker", "exec", name, "python3", "-B", "-c", _FROZEN_EVOLVER_PERMISSIONS,
                  str(visible_home), str(visible_workspace), json.dumps(readonly_paths)], config=config, timeout=60)
        if config.get("alignment") or frozen_web:
            supervisor = Path(__file__).with_name("agent_supervisor.py")
            _run(["docker", "cp", str(supervisor), name + ":/tmp/sharedskill-agent-supervisor.py"], config=config)
            args[cli_index:cli_index] = ["python3", "/tmp/sharedskill-agent-supervisor.py", "--timeout", str(timeout),
                "--evidence", (frozen_web_runtime.STATE + "/agent-quiescence.json" if frozen_web else
                               str(visible_home / "agent-quiescence.json")),
                *(["--uid", "10000", "--gid", "10000"] if frozen_web else []), "--"]
        result = _run(args, config=config, timeout=timeout + 30, check=False)
        if frozen_web:
            _run(["docker", "cp", name + ":" + frozen_web_runtime.STATE + "/agent-quiescence.json",
                  str(web_output / "agent-quiescence.json")], config=config, timeout=30)
            stopped = json.loads((web_output / "agent-quiescence.json").read_text())
            if stopped.get("quiescent") is not True or stopped.get("surviving_writers") != []:
                raise frozen_web_runtime.FrozenWebError("Night writers did not stop before collecting changes")
            # Private files created by UID 10000 cannot be read by the host
            # controller until ownership is restored, even after quiescence.
            _restore_evolver_ownership(name, visible_home, visible_workspace, config, readonly_paths)
            # Agent-created links cannot redirect the trusted supervisor receipt.
            (openclaw_home / "agent-quiescence.json").unlink(missing_ok=True)
            shutil.copyfile(web_output / "agent-quiescence.json", openclaw_home / "agent-quiescence.json")
        if config.get("alignment") or frozen_web:
            stopped = json.loads((openclaw_home / "agent-quiescence.json").read_text())
            if stopped.get("quiescent") is not True or (frozen_web and stopped.get("surviving_writers") != []):
                raise RuntimeError("Evolution process tree did not stop before collecting changes")
        if frozen_web:
            try:
                receipt = frozen_web_runtime.collect(name, web_output, config)
            except Exception as error:
                raise frozen_web_runtime.FrozenWebError(
                    "frozen_web_environment_gap: Night request evidence could not be sealed") from error
            receipt.update(session_id=session_id, prior_transcript_sha256=hashlib.sha256(prior_transcript).hexdigest(),
                           transcript_sha256=hashlib.sha256(transcript.read_bytes() if transcript.exists() else b"").hexdigest())
            _write_json(web_output / "frozen-web-evidence.json", receipt)
            for filename in ("frozen-web-evidence.json", "frozen-web-requests.jsonl", "agent-search-count.json",
                             "agent-quiescence.json", "frozen-web-runtime.json"):
                (web_output / filename).chmod(0o444)
            if receipt["environment_error"]:
                return subprocess.CompletedProcess(result.args, 70, result.stdout, (result.stderr or "")
                    + "\nEvolution infrastructure failure: frozen_web_environment_gap: "
                    "the frozen snapshot lacks requested public sources")
        transcript = state / "agents" / "main" / "sessions" / (session_id + ".jsonl")
        messages = []
        if transcript.exists():
            current_transcript = transcript.read_bytes()
            if not current_transcript.startswith(prior_transcript):
                raise RuntimeError("Native continuation rewrote existing transcript history")
            # A recovered native session may contain an old error. Only this
            # invocation's appended messages determine its execution outcome.
            for line in current_transcript[len(prior_transcript):].decode().splitlines():
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if entry.get("message", {}).get("role") == "assistant":
                    messages.append(entry["message"])
        active = any(
            any(
                isinstance(part, dict)
                and (
                    part.get("type") in ("toolCall", "tool_use", "tool_call")
                    or (part.get("type") == "text" and str(part.get("text", "")).strip())
                )
                for part in message.get("content", [])
            )
            for message in messages
        )
        errors = [
            message.get("errorMessage", "model returned an error")
            for message in messages
            if message.get("stopReason") == "error"
        ]
        final = messages[-1] if messages else {}
        recovered = final.get("stopReason") == "stop" and any(
            isinstance(part, dict) and part.get("type") == "text" and str(part.get("text", "")).strip()
            for part in final.get("content", [])
        )
        if result.returncode == 0 and (not active or (errors and not recovered)):
            result = subprocess.CompletedProcess(
                result.args,
                70,
                result.stdout,
                result.stderr
                + "\nEvolution infrastructure failure: "
                + ("; ".join(errors) if errors else "no actual assistant execution in transcript"),
            )
        return result
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(args, -1, exc.stdout or "", "TimeoutExpired: " + str(exc))
    except Exception as error:
        if frozen_web:
            marker = ("frozen_web_environment_gap" if "frozen_web_environment_gap" in str(error)
                      else "frozen_web_environment_error")
            raise frozen_web_runtime.FrozenWebError(marker + ": " + str(error)) from error
        raise
    finally:
        try:
            if config.get("_context_preflight_id") is not None:
                ownership = _restore_evolver_ownership(name, visible_home, visible_workspace, config,
                                                       readonly_paths if frozen_web else ())
            elif frozen_web and started:
                _restore_evolver_ownership(name, visible_home, visible_workspace, config, readonly_paths)
        finally:
            try:
                removal_target = name
                if frozen_web:
                    probe = _run(["docker", "inspect", name], config=config, timeout=15, check=False)
                    if probe.returncode == 0:
                        item = json.loads(probe.stdout)[0]
                        if item.get("Config", {}).get("Labels", {}).get("org.sharedskill.run_id") != session_id:
                            raise frozen_web_runtime.FrozenWebError(
                                "frozen_web_environment_error: Refusing to remove a foreign Night container")
                        removal_target = item["Id"]
                    elif "No such" in (probe.stderr or ""):
                        removal_target = None
                    else:
                        raise frozen_web_runtime.FrozenWebError(
                            "frozen_web_environment_error: Cannot inspect Night container ownership before cleanup")
                if removal_target:
                    removed = _run(["docker", "rm", "--force", removal_target], config=config, timeout=30, check=False)
                    if (config.get("_context_preflight_id") is not None or frozen_web) and removed.returncode != 0:
                        raise RuntimeError("Native evolution container removal failed")
            finally:
                if frozen_web:
                    task_runtime._cleanup_task_networks(config, session_id)


def evolver_context_preflight(message: str, workspace: Path, config: Mapping[str, Any]) -> dict:
    """Capture an actual native first request in an isolated, generation-free scope.

    The container sees the original workspace path backed by a disposable copy,
    so path-bearing prompts match. Fresh home/session state is never reused for
    scientific execution. Future dynamic headers still require the final gate.
    """
    from scripts.injection.user_context import enabled
    from scripts.injection.native_night_flow import tree_hash
    from scripts.wildclawbench.protocol import canonical_hash
    if not enabled(dict(config)) or not config.get("alignment") or not config.get("protocol_hash"):
        raise ValueError("Native context preflight requires the frozen aligned user-batch protocol")
    if not isinstance(message, str) or not message:
        raise ValueError("Native context preflight requires the complete user message")
    workspace = Path(workspace).resolve()
    before = tree_hash(workspace, preserve_symlinks=True)
    probe_id = "context-preflight-" + uuid.uuid4().hex
    evidence = Path(config.get("gateway_log_dir", Path(config["runtime_dir"]) / "api-evidence")) / probe_id
    with tempfile.TemporaryDirectory(prefix=".context-preflight-", dir=workspace.parent) as temporary:
        root = Path(temporary)
        copied, home = root / "workspace", root / "home"
        shutil.copytree(workspace, copied, symlinks=True)
        if tree_hash(copied, preserve_symlinks=True) != before:
            raise ValueError("Native context preflight workspace copy differs")
        timeout = min(90, int(config.get("evolution_timeout_seconds", 90)))
        if timeout <= 0:
            raise ValueError("Native context preflight requires a positive process timeout")
        probe_config = {**config, "_context_preflight_id": probe_id,
                        "_context_preflight_workspace_source": str(copied),
                        "evolution_timeout_seconds": timeout, "agent_timeout": timeout}
        try:
            result = run_evolver(workspace, home, message, probe_config, probe_id)
        except Exception as error:
            _write_json(evidence / "probe-process.json", {"probe_id": probe_id, "status": "probe_process_failed",
                "scientific_completion": False, "error_type": type(error).__name__,
                "error_message": str(error)[:4096],
                "cleanup_confirmed": False, "gateway_receipts_directory": str(evidence)})
            raise
        if tree_hash(workspace, preserve_symlinks=True) != before:
            raise RuntimeError("Native context preflight changed its original workspace")
        quiet = json.loads((home / "agent-quiescence.json").read_text())
        if quiet.get("quiescent") is not True or quiet.get("surviving_writers") != []:
            raise RuntimeError("Native context preflight writers did not stop")
        transcript = home / ".openclaw/agents/main/sessions" / (probe_id + ".jsonl")
        if transcript.is_file():
            for line in transcript.read_text().splitlines():
                if not line.strip():
                    continue
                event = json.loads(line).get("message", {})
                content = event.get("content", [])
                if event.get("role") == "toolResult" or (isinstance(content, list) and any(
                    isinstance(part, dict) and part.get("type") in {"toolCall", "tool_use", "tool_call"}
                    for part in content)):
                    raise RuntimeError("Native context preflight unexpectedly executed a tool")
        records = sorted(evidence.glob("*/record.json"))
        if not records:
            raise RuntimeError("Native context preflight did not capture a complete model request")
        proofs, budgets, fingerprints = [], [], set()
        for path in records:
            row = json.loads(path.read_text())
            request_path = path.parent / "request.json"
            body = json.loads(request_path.read_text()) if request_path.is_file() else {}
            texts = []
            for entry in body.get("messages", []):
                if entry.get("role") == "user":
                    content = entry.get("content")
                    texts.extend([content] if isinstance(content, str) else [part.get("text", "")
                        for part in content or [] if isinstance(part, dict) and part.get("type") == "text"])
            budget = row.get("context_budget", {})
            tokenized = {key: body[key] for key in
                         ("model", "messages", "tools", "chat_template", "chat_template_kwargs") if key in body}
            tokenized["add_generation_prompt"] = True
            if (row.get("purpose") != "context_preflight" or row.get("status") != "context_preflight_complete"
                    or row.get("upstream_attempted") is not False or row.get("budget_reserved") is not False
                    or row.get("scientific_completion") is not False or row.get("run_id") != probe_id
                    or row.get("protocol_hash") != config["protocol_hash"]
                    or body.get("model") != config["model_id"]
                    or row.get("preflight_request_sha256") != canonical_hash(body)
                    or budget.get("tokenizer_request_sha256") != hashlib.sha256(
                        json.dumps(tokenized, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                    or sum(text.count(message) for text in texts) != 1
                    or any(type(budget.get(key)) is not int for key in
                           ("prompt_tokens", "max_output_tokens", "context_limit"))
                    or budget["prompt_tokens"] < 0 or not 0 < budget["context_limit"] <= config["context_length"]
                    or budget["max_output_tokens"] != body.get("max_tokens")
                    or body.get("max_tokens") != (config.get("llm_max_tokens", config["max_tokens"])
                        if config.get("comparison_protocol") == "trajectory-rewrite-comparison-v1"
                        else config["max_tokens"])):
                raise RuntimeError("Native context preflight lacks matching zero-generation request evidence")
            fingerprints.add(canonical_hash(body))
            budgets.append(budget)
            proofs.append({"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        if len(fingerprints) != 1 or any(budget != budgets[0] for budget in budgets):
            raise RuntimeError("Native context preflight changed requests; refusing a fabricated full-request count")
        return {**budgets[0], "scope": "full_request", "reserved_output_tokens": budgets[0]["max_output_tokens"],
            "preflight": {"policy": "native-first-request-tokenize-only-v1", "probe_id": probe_id,
                "records": proofs, "request_sha256": next(iter(fingerprints)),
                "user_message_sha256": hashlib.sha256(message.encode()).hexdigest(),
                "original_workspace_sha256": before, "native_process_returncode": result.returncode,
                "probe_agent_timeout_seconds": timeout,
                "quiescence": quiet,
                "scientific_completion": False, "generation_attempted": False, "budget_reserved": False,
                "isolated_home_removed_on_return": True, "dynamic_headers_require_final_gateway_check": True}}


def prepare_skill_inventory(config: Mapping[str, Any]) -> dict[str, Any]:
    """Reproduce image skill hashes and eligible catalog without calling a model."""
    p = paths(config)
    manifest = image_metadata_path(config, "image-skill-inventory.json")
    image = json.loads(_run(["docker", "image", "inspect", task_image(config)], config=config).stdout)[0]
    names = list(
        config.get(
            "initial_skill_names",
            [
                "03_task1",
                "03_task2",
                "03_task3",
                "03_task4",
                "03_task5",
                "03_task6",
                "agent-browser",
                "self-improving-agent-3.0.5",
                "video-frames",
            ],
        )
    )
    existing = json.loads(manifest.read_text()) if manifest.exists() else {}
    if config.get("task_environment"):
        if existing.get("inventory_version") != 2 or existing.get("task_image_id") != image["Id"]:
            raise RuntimeError("Locked task image lacks its inherited skill inventory")
        return {"manifest": str(manifest), "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
                "image_helpers": sum(s["kind"] == "image_shared_helpers" for s in existing["raw_skill_directories"]),
                "bundled_skill_directories": sum(s["kind"] == "openclaw_bundled" for s in existing["raw_skill_directories"]),
                "eligible_catalog_entries": len(existing["eligible_catalog_entries"]), "cached": True}
    if (
        existing.get("inventory_version") == 2
        and existing.get("task_image_id") == image["Id"]
        and existing.get("shared_bank_names") == names
    ):
        return {
            "manifest": str(manifest),
            "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "image_helpers": 3,
            "bundled_skill_directories": 53,
            "eligible_catalog_entries": len(existing["eligible_catalog_entries"]),
            "cached": True,
        }
    if config.get("shared_runtime_dir"):
        raise RuntimeError("Shared skill inventory is missing or does not match this experiment")
    name = "sharedskill-inventory-" + uuid_token()
    try:
        _run(
            [
                "docker",
                "run",
                "--detach",
                "--name",
                name,
                *provider_network_args(),
                "--env",
                "OPENAI_API_KEY=sharedskill-local",
                "--env",
                "OPENROUTER_API_KEY=sharedskill-local",
                "--env",
                "ANTHROPIC_API_KEY=sharedskill-local",
                "--env",
                "GEMINI_API_KEY=sharedskill-local",
                "--env",
                "GOOGLE_API_KEY=sharedskill-local",
                "--env",
                "ELEVENLABS_API_KEY=",
                "--env",
                "XI_API_KEY=",
                task_image(config),
                "tail",
                "-f",
                "/dev/null",
            ],
            config=config,
            timeout=120,
        )
        script = """import json,hashlib
from pathlib import Path
entries=[]
roots=[('image_shared_helpers','/root/skills'),('openclaw_bundled','/usr/lib/node_modules/openclaw/skills')]
for kind,directory in roots:
    for skill in sorted(Path(directory).glob('*/SKILL.md')):
        files=[]
        for path in sorted(skill.parent.rglob('*')):
            if path.is_file():
                files.append({'path':str(path.relative_to(skill.parent)),'size':path.stat().st_size,
                              'sha256':hashlib.sha256(path.read_bytes()).hexdigest()})
        entries.append({'kind':kind,'directory':str(skill.parent),'files':files})
print(json.dumps(entries))
"""
        directories = json.loads(
            _run(["docker", "exec", name, "python3", "-c", script], config=config, timeout=60).stdout
        )
        for skill in names:
            _run(
                ["docker", "cp", str(p["upstream"] / "skills" / skill), name + ":/root/skills/"],
                config=config,
                timeout=60,
            )
        temporary = p["runtime"] / "tmp" / (name + ".json")
        _write_json(temporary, openclaw_config(config, "/tmp_workspace"))
        _run(["docker", "exec", name, "mkdir", "-p", "/tmp_workspace"], config=config)
        _run(["docker", "cp", str(temporary), name + ":/root/.openclaw/openclaw.json"], config=config)
        catalog = json.loads(
            _run(["docker", "exec", name, "openclaw", "skills", "list", "--json"], config=config, timeout=60).stdout
        )
        record = {
            "inventory_version": 2,
            "task_image": task_image(config),
            "task_image_id": image["Id"],
            "raw_skill_directories": directories,
            "shared_bank_names": names,
            "shared_bank_size": len(names),
            "catalog": catalog,
            "eligible_catalog_entries": [s for s in catalog["skills"] if s.get("eligible") and not s.get("disabled")],
            "observed_catalog_entries": existing.get("observed_catalog_entries", []),
            "note": (
                "Configured repository skills are evolvable. Image-installed helpers and eligible OpenClaw "
                "bundled skills are frozen environment resources."
            ),
        }
        _write_json(manifest, record)
        temporary.unlink(missing_ok=True)
    finally:
        _run(["docker", "rm", "--force", name], config=config, timeout=30, check=False)
    return {
        "manifest": str(manifest),
        "sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "image_helpers": sum(s["kind"] == "image_shared_helpers" for s in record["raw_skill_directories"]),
        "bundled_skill_directories": sum(s["kind"] == "openclaw_bundled" for s in record["raw_skill_directories"]),
        "eligible_catalog_entries": len(record["eligible_catalog_entries"]),
        "cached": False,
    }


def uuid_token() -> str:
    import uuid

    return uuid.uuid4().hex[:16]


def prepare(config: Mapping[str, Any]) -> dict[str, Any]:
    """Prepare pinned sources/assets and dedicated runtime; returns readiness."""
    result: dict[str, Any] = {"status": "preparing", "sources": prepare_sources(config)}
    result["assets"] = prepare_assets(config)
    result["docker"] = prepare_docker(config)
    result["docker"]["blocked_paid_model_hosts"] = list(BLOCKED_MODEL_HOSTS)
    seed_source = python_bootstrap_source(config)
    result["python_bootstrap"] = {
        "source": str(seed_source),
        "seed": 42,
        "sha256": hashlib.sha256(seed_source.read_bytes()).hexdigest(),
        "environment_args": python_seed_args(config),
    }
    result["image_skills"] = prepare_skill_inventory(config)
    result["supplemental_assets"] = prepare_supplemental_assets(config)
    result["status"] = (
        "ready" if all(x["status"] == "ready" for x in result["supplemental_assets"].values()) else "pending_assets"
    )
    _write_json(paths(config)["runtime"] / "environment.json", result)
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--config")
    parser.add_argument(
        "--stage",
        choices=["all", "sources", "assets", "workspace", "videos", "supplemental", "daemon", "docker", "locked-image"],
        default="all",
    )
    args = parser.parse_args()
    if args.stage == "locked-image" and args.config:
        from scripts.wildclawbench.protocol import load_config
        conf = load_config(Path(args.config))
    else:
        conf = json.loads(Path(args.config).read_text()) if args.config else {}
    fn = {
        "all": prepare,
        "sources": prepare_sources,
        "assets": prepare_assets,
        "workspace": lambda c: prepare_assets(c, True),
        "supplemental": prepare_supplemental_assets,
        "videos": lambda c: prepare_supplemental_assets(c, True),
        "daemon": lambda c: prepare_docker(c, False),
        "docker": prepare_docker,
        "locked-image": prepare_locked_image,
    }[args.stage]
    print(json.dumps(fn(conf), indent=2, ensure_ascii=False))
