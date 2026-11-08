"""Explicit, forward-only writer allowance; the original frozen tree stays intact."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timezone
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import sys

POLICY = "writer-output-forward-v1"
CHANGE = {"field": "trajectory_rewriter.max_tokens", "from": 16384, "to": 65536}
FIELDS = {"schema", "run_root", "original_protocol", "original_configs", "patch_source",
          "existing_writer_results", "requested_by", "change", "preserve_attempts",
          "request_timeout_seconds", "trajectory_timeout_seconds"}


class PatchError(ValueError):
    """The explicit continuation no longer matches its authorization or evidence."""


def _path(value):
    path = Path(value)
    if not path.is_absolute() or path != path.resolve():
        raise PatchError("Patch paths must be absolute and contain no symlinks")
    return path


def _digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reference(ref):
    if not isinstance(ref, dict) or set(ref) != {"path", "sha256"}:
        raise PatchError("Invalid exact patch reference")
    path = _path(ref["path"])
    if (not path.is_file() or not re.fullmatch(r"[0-9a-f]{64}", str(ref["sha256"]))
            or _digest(path) != ref["sha256"]):
        raise PatchError("Patch reference changed or missing: " + str(path))
    return path


def _spec(writer, config):
    return {k: v for k, v in writer.validate_settings(config).items() if k not in {"seed", "circuit_path"}}


def _validate(manifest_ref, original, writer):
    try:
        manifest = _reference(manifest_ref)
        data = json.loads(manifest.read_text())
        if (set(data) != FIELDS or data["schema"] != POLICY or data["requested_by"] != "user"
                or data["change"] != CHANGE or data["preserve_attempts"] is not True
                or any(type(data["change"][key]) is not int for key in ("from", "to"))
                or type(data["request_timeout_seconds"]) is not int or data["request_timeout_seconds"] != 600
                or type(data["trajectory_timeout_seconds"]) is not int or data["trajectory_timeout_seconds"] != 1800):
            raise PatchError("Unknown writer continuation contract")
        root = _path(data["run_root"])
        if not root.is_dir() or not manifest.is_relative_to(root):
            raise PatchError("Patch manifest must belong to its run root")
        protocol_path = _reference(data["original_protocol"])
        if protocol_path != root / "frozen-protocol.json":
            raise PatchError("Patch must bind the original root protocol")
        protocol = json.loads(protocol_path.read_text())
        source = root / "source/scripts/injection/trajectory_writer.py"
        if (_path(original.__code__.co_filename) != source
                or _digest(source) != protocol["source_hashes"]["scripts/injection/trajectory_writer.py"]
                or protocol["config"].get("execution_source_policy") != "frozen-python-tree-v1"):
            raise PatchError("Writer callable is not the original frozen source")
        if _reference(data["patch_source"]) != Path(__file__).resolve():
            raise PatchError("Patch source does not name the loaded module")
        configs = data["original_configs"]
        if not isinstance(configs, list) or not configs:
            raise PatchError("Patch needs original root and existing child configurations")
        seen, expected = set(), None
        for index, ref in enumerate(configs):
            path = _reference(ref)
            if (path in seen or (index == 0 and path != root / "config.json")
                    or (index > 0 and (path.name != "config.json" or path.parent.parent != root / "shared/engines"))):
                raise PatchError("Invalid original configuration scope")
            seen.add(path)
            config = json.loads(path.read_text())
            if index == 0:
                entry = _path(config["config_path"])
                public_config = importlib.import_module("scripts.wildclawbench.protocol").public_config
                if (public_config({**json.loads(entry.read_text()), "config_path": str(entry)}) != config
                        or config.get("run_id") != root.name):
                    raise PatchError("Original live entry differs from its bound root configuration")
            current = _spec(writer, config)
            if expected is None:
                expected = _spec(writer, protocol["config"])
            if (current != expected or current["max_tokens"] != 16384
                    or current["request_timeout_seconds"] != 600 or current["trajectory_timeout_seconds"] != 1800):
                raise PatchError("Original writer settings differ from the frozen contract")
        preserved = {}
        if not isinstance(data["existing_writer_results"], list):
            raise PatchError("Invalid existing writer inventory")
        for ref in data["existing_writer_results"]:
            path = _reference(ref)
            if (not path.is_relative_to(root) or path.name != "result.json"
                    or path.parent.parent.name != "writer" or path in preserved):
                raise PatchError("Invalid preserved writer result scope")
            state = json.loads(path.read_text())
            identity = {k: v for k, v in state["identity"]["writer"].items() if k not in {"seed", "circuit_path"}}
            if state.get("status") not in {"completed", "failed"} or identity != expected:
                raise PatchError("Preserved writer result is not a terminal original 16K attempt")
            preserved[path] = ref
        return root, expected, preserved, data
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise PatchError("Invalid writer output patch: " + str(error)) from error


def install(manifest_path):
    """Wrap only rewrite_session; no source, configuration or old result is changed."""
    if __name__.startswith("scripts."):
        raise PatchError("Load the explicit patch as authorized_writer_output_patch or __main__")
    writer = importlib.import_module("scripts.injection.trajectory_writer")
    path = _path(manifest_path)
    reference = {"path": str(path), "sha256": _digest(path)}
    current = writer.rewrite_session
    prior = getattr(current, "_writer_output_patch", None)
    original = prior["original"] if prior else current
    if prior and prior["manifest"] != reference:
        raise PatchError("A different writer continuation is already installed")
    _validate(reference, original, writer)
    if prior:
        return current

    def rewrite_session(session, task, config, directory, *, request=None, count_tokens=None):
        root, expected, preserved, _ = _validate(reference, original, writer)
        directory = _path(directory)
        if (_path(config.get("comparison_artifact_root", "")) != root or not directory.is_relative_to(root)
                or directory.parent.name != "writer" or _spec(writer, config) != expected):
            raise PatchError("Writer invocation is outside the authorized run or original settings")
        state_path = directory / "result.json"
        selected = config
        if state_path not in preserved:
            selected = copy.deepcopy(config)
            selected["trajectory_rewriter"]["max_tokens"] = 65536
            if state_path.exists():
                state = json.loads(_path(state_path).read_text())
                if (state.get("status") not in {"completed", "failed"}
                        or state.get("identity", {}).get("writer", {}).get("max_tokens") != 65536):
                    raise PatchError("Unregistered or partial writer attempt cannot restart")
            elif directory.exists() and any(directory.iterdir()):
                raise PatchError("Partial writer evidence cannot restart")
        cached = json.loads(state_path.read_text()) if state_path.is_file() else None
        try:
            return original(session, task, selected, directory, request=request, count_tokens=count_tokens)
        except original.__globals__["WriterError"] as error:
            if (str(error) == "Trajectory rewrite previously failed; no automatic regeneration"
                    and cached and cached.get("status") == "failed" and cached.get("error_type") == "WriterError"
                    and isinstance(cached.get("error"), str) and cached["error"]):
                # Original identity verification already passed. Keep sealed
                # carrier_gaps identical to the first attempt's failure text.
                raise type(error)(cached["error"]) from error
            raise

    rewrite_session._writer_output_patch = {"manifest": reference, "original": original}
    writer.rewrite_session = rewrite_session
    return rewrite_session


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--command", choices=["run", "resume"], default="resume")
    args = parser.parse_args(argv)
    manifest = _path(args.manifest)
    data = json.loads(manifest.read_text())
    if _reference(data["patch_source"]) != Path(__file__).resolve():
        raise PatchError("Bootstrap patch source does not match its manifest")
    root = _path(data["run_root"])
    source = root / "source"
    sys.path.insert(0, str(source))
    os.chdir(source)
    run = importlib.import_module("scripts.wildclawbench.run")
    run.verify_frozen_execution_source(root)
    wrapped = install(manifest)
    config = json.loads(_reference(data["original_configs"][0]).read_text())
    output = _path(config["outputs_dir"]) / root.name
    if not output.is_dir():
        raise PatchError("Original run output directory is missing")
    receipt = {"schema": "writer-output-patch-installation-v1", "manifest": wrapped._writer_output_patch["manifest"],
               "max_tokens": 65536, "pid": os.getpid(), "activated_at": datetime.now(timezone.utc).isoformat(),
               "callable_source": wrapped.__code__.co_filename}
    temporary = output / ("patch-installation.json." + str(os.getpid()) + ".tmp")
    temporary.write_text(json.dumps(receipt, indent=2) + "\n")
    temporary.replace(output / "patch-installation.json")
    return run.main([args.command, "--config", config["config_path"], "--run-id", root.name])


if __name__ == "__main__":
    main()
