"""Keep the exact local Gemma evolver resident during v2 downstream scoring."""

from __future__ import annotations

import argparse
import signal
from pathlib import Path
from threading import Event

from experiments.RL.common import local_backend
from experiments.RL.common.models import _spec
from experiments.RL.common.runtime import save


def serve(evidence: Path) -> None:
    stop = Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    spec = _spec("evolver", "Gemma-4-31B-it")
    spec["wall_seconds"] = 43200
    base = evidence.resolve() / "resident-gemma"
    base.mkdir(parents=True, exist_ok=False)
    with local_backend.running(spec, base / "backend", base / "logs") as identity:
        save(base / "status.json", {"status": "ready", **identity})
        print("Gemma resident ready", flush=True)
        stop.wait(43100)
    save(base / "status.json", {"status": "stopped", **identity})


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path)
    args = parser.parse_args()
    serve(args.evidence)


if __name__ == "__main__":
    main()
