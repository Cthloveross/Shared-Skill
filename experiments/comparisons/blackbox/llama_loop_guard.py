"""Approved Llama-only stop after five identical outcomes within forty calls."""

from __future__ import annotations

import json
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from threading import local

from experiments.comparisons.blackbox import recover_llama
from scripts.wildclawbench import environment, evolution, safeguard_adapter
from scripts.wildclawbench.protocol import write_json

POLICY = "llama-interleaved-identical-outcome-v1"
DETECTOR_HASHES = safeguard_adapter.SOCIAL_REDIRECT_LOOP_HASHES


def _patch_script():
    return (
        "EXPECTED="
        + repr(DETECTOR_HASHES)
        + "\n"
        + r"""
import hashlib,json
from pathlib import Path
root=Path('/usr/lib/node_modules/openclaw/dist')
pending=[]
changes=(
    'if (!record || record.toolName !== toolName || record.argsHash !== argsHash) break;',
    'if (typeof record.resultHash !== "string" || !record.resultHash) break;',
    'if (record.resultHash !== latestResultHash) break;',
)
for filename,expected in EXPECTED.items():
    path=root/filename
    before=path.read_bytes()
    if path.is_symlink() or hashlib.sha256(before).hexdigest()!=expected:
        raise ValueError('Unexpected v6 loop detector source: '+filename)
    start=before.index(b'function getNoProgressStreak(')
    end=before.index(b'function getPingPongStreak(',start)
    function=before[start:end]
    for change in changes:
        old=change.encode()
        if function.count(old)!=1:
            raise ValueError('Unexpected loop-count function: '+filename)
        function=function.replace(old,change.replace('break;','continue;').encode())
    after=before[:start]+function+before[end:]
    pending.append((path,after,{'path':str(path),'before_sha256':expected,
                              'after_sha256':hashlib.sha256(after).hexdigest()}))
for path,after,_ in pending:
    path.write_bytes(after)
    if path.read_bytes()!=after:
        raise ValueError('Loop detector adaptation did not persist: '+str(path))
print(json.dumps([entry for _,_,entry in pending]))
"""
    )


@contextmanager
def approved_loop_guard():
    """Amend fresh scoped Evolvers after the existing v6 adapters, before any model request."""
    original_night = evolution._whole_night
    original_run, original_adapters = environment.run_evolver, environment.apply_local_tool_adapters
    active = local()

    @wraps(original_night)
    async def night(attempt, bank, files, sessions, config, record, summary):
        if recover_llama._approved_evolver_scope(config, attempt):
            settings = environment.loop_detection_config(config)
            if (
                config.get("native_loop_guard") != safeguard_adapter.SOCIAL_REDIRECT_LOOP_POLICY
                or not settings
                or not settings["enabled"]
                or settings["globalCircuitBreakerThreshold"] != 5
                or settings["historySize"] != 30
            ):
                raise ValueError("Approved Llama loop guard requires the original enabled v6 five-outcome contract")
            config = {**config, "openclaw_loop_detection": {**config["openclaw_loop_detection"], "historySize": 40}}
        return await original_night(attempt, bank, files, sessions, config, record, summary)

    @wraps(original_run)
    def run(workspace, home, message, config, session_id):
        previous = getattr(active, "home", None)
        selected = (
            recover_llama._approved_evolver_scope(config, Path(workspace).parent)
            and config.get("openclaw_loop_detection", {}).get("historySize") == 40
        )
        active.home = Path(home) if selected else None
        try:
            return original_run(workspace, home, message, config, session_id)
        finally:
            active.home = previous

    def adapters(name, config, api_url, manifest):
        result = original_adapters(name, config, api_url, manifest)
        home = getattr(active, "home", None)
        if home is not None:
            base = result.get("native_loop_guard", {})
            settings = environment.loop_detection_config(config)
            if (
                not name.startswith("sharedskill-evolve-")
                or base.get("container_name") != name
                or base.get("policy") != safeguard_adapter.SOCIAL_REDIRECT_LOOP_POLICY
                or base.get("settings") != settings
                or settings["historySize"] != 40
                or settings["globalCircuitBreakerThreshold"] != 5
            ):
                raise ValueError("Approved loop adaptation requires the completed private Evolver v6 adapter")
            changed = environment._run(
                ["docker", "exec", name, "python3", "-B", "-c", _patch_script()], config=config, timeout=30
            )
            write_json(
                home / "approved-loop-guard.json",
                {
                    "policy": POLICY,
                    "base_policy": base["policy"],
                    "settings": settings,
                    "sources": json.loads(changed.stdout),
                    "source": recover_llama.reference(Path(__file__)),
                    "run_id": config["run_id"],
                    "method": config["method"],
                    "round": config["round"],
                    "container_name": name,
                    "existing_feedback_unchanged": True,
                },
            )
        return result

    night._approved_llama_loop_guard = True
    evolution._whole_night, environment.run_evolver, environment.apply_local_tool_adapters = night, run, adapters
    try:
        yield
    finally:
        evolution._whole_night, environment.run_evolver, environment.apply_local_tool_adapters = (
            original_night,
            original_run,
            original_adapters,
        )
