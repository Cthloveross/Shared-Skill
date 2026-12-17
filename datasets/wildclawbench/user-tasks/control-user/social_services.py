"""Serve the pinned WildClawBench APIs using these cases' fixed scenario dates."""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import uvicorn


def serve(service: str, seed: Path, port: int):
    os.environ[service.upper() + "_FIXTURES"] = str(seed)
    source = Path(__file__).parent / service / "server.py"
    spec = importlib.util.spec_from_file_location(service + "_server", source)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    # The upstream historical cases move each list's latest item to yesterday.
    # These multi-service cases instead share one scenario clock and dated inbox.
    if service in {"gmail", "slack"}:
        data = json.loads(seed.read_text())
        key = "emails" if service == "gmail" else "messages"
        setattr(module, "_" + key, data[key])
    # Ordered audit events are needed when a frozen wall clock ties timestamps
    # in Slack and Calendar. Monotonic time is common to both local processes.
    original_log = module._log_call

    def log_call(endpoint, request_body, response_body):
        original_log(endpoint, request_body, response_body)
        module._audit_log[-1]["sequence_ns"] = time.monotonic_ns()

    module._log_call = log_call
    uvicorn.run(module.app, host="127.0.0.1", port=port)


if __name__ == "__main__":
    serve(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]))
