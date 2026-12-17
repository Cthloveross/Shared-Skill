"""Run both blackbox branches with an owned local model and request router."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import httpx

from scripts.wildclawbench import blackbox_run
from scripts.wildclawbench.blackbox_config import settings
from scripts.wildclawbench.protocol import discover_tasks
from scripts.wildclawbench.services import main_qwen, router_control


def event(name: str, **fields) -> None:
    print(json.dumps({"event": name, **fields}), flush=True)


def wait_ready(check, process, seconds: float, label: str) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not main_qwen._starting_process_alive(process):
            raise RuntimeError(f"{label} exited before becoming ready")
        if check():
            event("service_ready", service=label, pid=process["pid"])
            return
        time.sleep(min(5, max(0, deadline - time.monotonic())))
    raise TimeoutError(f"{label} did not become ready within {seconds:g} seconds")


def same_process(actual: dict, started: dict) -> bool:
    return all(actual.get(key) == started.get(key) for key in ("pid", "start_ticks"))


def launch(entry: Path, run_id: str, *, experiment=None) -> None:
    _, shared, _, config = settings(entry, run_id)
    if config.get("dataset_mode") == "wildclawbench-offline-v1" and experiment is None:
        # Refuse a stale task cache before loading the model or starting a router.
        discover_tasks(config)
    runtime = Path(config["runtime_dir"])
    runtime.mkdir(parents=True, exist_ok=True)
    main_qwen.configure(config)
    router_control.CONFIG_PATH = shared / "service-config.json"
    router_control.DIRECTORY = runtime / "gateway"
    router_control.STATE = router_control.DIRECTORY / "process.json"
    router_control.ENDPOINT = config["local_api_base_url"]
    router_control.PORT = urlparse(router_control.ENDPOINT).port or 80
    model = router = None

    with (runtime / "launcher.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if main_qwen.status().get("running") or router_control.control("status").get("running"):
            raise RuntimeError("This runtime already has a live service; refusing to take ownership")
        try:
            started = main_qwen.start()
            if started.get("reused_existing_process"):
                raise RuntimeError("Another launcher started the model; refusing to take ownership")
            model = started
            event("service_started", service="model", pid=model["pid"], log=model.get("log"))
            wait_ready(lambda: main_qwen.status().get("healthy", False), model,
                       float(config.get("model_start_timeout_seconds", 600)), "model")
            started = router_control.control("start")
            if started.get("reused_existing_process"):
                raise RuntimeError("Another launcher started the router; refusing to take ownership")
            router = started
            event("service_started", service="router", pid=router["pid"])

            def router_ready() -> bool:
                try:
                    response = httpx.get(router_control.ENDPOINT.removesuffix("/v1") + "/healthz",
                                         timeout=5, trust_env=False)
                except httpx.TransportError:
                    return False
                response.raise_for_status()
                state = response.json()
                if state.get("protocol_hash") != config["protocol_hash"]:
                    raise RuntimeError("Router protocol differs from this run")
                return state.get("ready") is True

            wait_ready(router_ready, router, 60, "router")
            event("experiment_started", run_id=run_id, config=str(entry))
            if experiment is None:
                blackbox_run.main(["run", "--config", str(entry), "--run-id", run_id])
            else:
                experiment()
            event("experiment_completed", run_id=run_id)
        finally:
            try:
                if router is not None:
                    current = router_control.control("status")
                    if same_process(current, router):
                        event("service_stopped", service="router", result=router_control.control("stop"))
                    else:
                        event("cleanup_skipped", service="router", reason="service owner changed")
            finally:
                if model is not None:
                    main_qwen.configure(config)
                    current = main_qwen.state_read()
                    if same_process(current, model):
                        event("service_stopped", service="model", result=main_qwen.stop())
                    else:
                        event("cleanup_skipped", service="model", reason="service owner changed")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    args = parser.parse_args()

    def terminate(signum, frame):
        raise KeyboardInterrupt(f"Launcher received signal {signum}")

    signal.signal(signal.SIGTERM, terminate)
    os.chdir(ROOT)
    launch(args.config.resolve(), args.run_id)


if __name__ == "__main__":
    main()
