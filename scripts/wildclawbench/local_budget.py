"""Persist local model accounting and optional admission limits across restarts."""

from __future__ import annotations

import fcntl
import json
import math
import time
from pathlib import Path

from scripts.wildclawbench.paid_judge import BudgetExceeded
from scripts.wildclawbench.protocol import write_json


def _valid_limit(value) -> bool:
    return value is None or type(value) is int and value > 0


class LocalRequestBudget:
    def __init__(self, config: dict):
        self.spec = config.get("local_request_budget")
        self.context = config.get("context_length")
        self.stage = config.get("local_request_budget_stage")
        if self.spec is None:
            return
        required = {"path", "max_requests", "max_tokens"}
        if not isinstance(self.spec, dict) or not required <= set(self.spec) or set(self.spec) - required - {"stages", "wall_seconds"}:
            raise ValueError("local_request_budget requires path, max_requests and max_tokens")
        if type(self.context) is not int or self.context <= 0:
            raise ValueError("Local model context length must be a positive integer")
        if any(not _valid_limit(self.spec[key]) for key in ("max_requests", "max_tokens")):
            raise ValueError("Local model limits must be null or positive integers")
        self.path = Path(self.spec["path"])
        if not self.path.is_absolute():
            raise ValueError("Local model budget path must be absolute")
        self.stages = self.spec.get("stages")
        if self.stages is not None:
            if not isinstance(self.stages, dict) or self.stage not in self.stages:
                raise ValueError("Staged budget requires a declared local_request_budget_stage")
            for stage, limits in self.stages.items():
                if (not isinstance(stage, str) or not isinstance(limits, dict)
                        or set(limits) != {"max_requests", "max_tokens", "wall_seconds"}
                        or any(not _valid_limit(v) for v in limits.values())):
                    raise ValueError("Invalid stage request/token/wall budget")
            for key in ("max_requests", "max_tokens"):
                if (self.spec[key] is not None
                        and sum(v[key] for v in self.stages.values() if v[key] is not None) > self.spec[key]):
                    raise ValueError("Stage caps exceed the global budget")
        elif self.stage is not None:
            raise ValueError("Budget stage requires stage caps")
        if "wall_seconds" in self.spec and not _valid_limit(self.spec["wall_seconds"]):
            raise ValueError("wall_seconds must be null or a positive integer")

    def start(self) -> dict | None:
        """Start the durable wall clock without reserving a model request."""
        return self._update(reserve=False)

    def reserve(self) -> dict | None:
        return self._update(reserve=True)

    def _update(self, *, reserve: bool) -> dict | None:
        if self.spec is None:
            return None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            contract = {"max_requests": self.spec["max_requests"], "max_tokens": self.spec["max_tokens"],
                        "tokens_reserved_per_request": self.context}
            contract.update({key: self.spec[key] for key in ("stages", "wall_seconds") if key in self.spec})
            clock = time.time()
            existing = self.path.exists()
            state = json.loads(self.path.read_text()) if existing else {
                "schema": "local-context-reservation-v1", "contract": contract,
                "requests": 0, "reserved_tokens": 0}
            if (state.get("schema") != "local-context-reservation-v1" or state.get("contract") != contract
                    or any(type(state.get(key)) is not int or state[key] < 0
                           for key in ("requests", "reserved_tokens"))
                    or state["reserved_tokens"] != state["requests"] * self.context):
                raise ValueError("Local model budget checkpoint changed or is corrupt")
            if "wall_seconds" in self.spec:
                if existing and not {"started_epoch", "deadline_epoch"} <= set(state):
                    raise ValueError("Budget wall-clock checkpoint missing")
                state.setdefault("started_epoch", clock)
                if type(state["started_epoch"]) not in {int, float} or not math.isfinite(state["started_epoch"]):
                    raise ValueError("Budget wall-clock checkpoint changed")
                deadline = (None if self.spec["wall_seconds"] is None
                            else state["started_epoch"] + self.spec["wall_seconds"])
                state.setdefault("deadline_epoch", deadline)
                if (state["deadline_epoch"] != deadline or state["deadline_epoch"] is not None
                        and (type(state["deadline_epoch"]) not in {int, float}
                             or not math.isfinite(state["deadline_epoch"]))):
                    raise ValueError("Budget wall-clock checkpoint changed")
                if deadline is not None and clock >= deadline:
                    raise BudgetExceeded("Global local-model wall-clock budget exhausted")
            if self.stages is not None:
                if "by_stage" not in state and state["requests"]:
                    raise ValueError("Stage accounting is missing")
                counters = state.setdefault("by_stage", {name: {"requests": 0, "reserved_tokens": 0}
                                                        for name in self.stages})
                if (set(counters) != set(self.stages)
                        or any(type(row.get("requests")) is not int or row["requests"] < 0
                               or row.get("reserved_tokens") != row["requests"] * self.context
                               for row in counters.values())
                        or sum(row["requests"] for row in counters.values()) != state["requests"]):
                    raise ValueError("Stage budget checkpoint is corrupt")
                counter, limit = counters[self.stage], self.stages[self.stage]
                if counter["requests"] and not {"started_epoch", "deadline_epoch"} <= set(counter):
                    raise ValueError("Stage wall-clock checkpoint missing")
                if ("started_epoch" in counter) != ("deadline_epoch" in counter):
                    raise ValueError("Stage wall-clock checkpoint incomplete")
                counter.setdefault("started_epoch", clock)
                if type(counter["started_epoch"]) not in {int, float} or not math.isfinite(counter["started_epoch"]):
                    raise ValueError("Stage wall-clock checkpoint changed")
                deadlines = [value for value in (
                    None if limit["wall_seconds"] is None else counter["started_epoch"] + limit["wall_seconds"],
                    state.get("deadline_epoch")) if value is not None]
                deadline = min(deadlines) if deadlines else None
                counter.setdefault("deadline_epoch", deadline)
                if (counter["deadline_epoch"] != deadline or counter["deadline_epoch"] is not None
                        and (type(counter["deadline_epoch"]) not in {int, float}
                             or not math.isfinite(counter["deadline_epoch"]))):
                    raise ValueError("Stage wall-clock checkpoint changed")
                if deadline is not None and clock >= deadline:
                    raise BudgetExceeded("Local model stage wall-clock budget exhausted")
                if reserve and (limit["max_requests"] is not None and counter["requests"] >= limit["max_requests"]
                        or limit["max_tokens"] is not None and counter["reserved_tokens"] + self.context > limit["max_tokens"]):
                    raise BudgetExceeded("Local model stage request/token budget exhausted")
            if not reserve:
                write_json(self.path, state)
                return state
            if (contract["max_requests"] is not None and state["requests"] >= contract["max_requests"]
                    or contract["max_tokens"] is not None and state["reserved_tokens"] + self.context > contract["max_tokens"]):
                raise BudgetExceeded("Local model request/token reservation budget exhausted")
            state["requests"] += 1
            state["reserved_tokens"] += self.context
            if self.stages is not None:
                counter["requests"] += 1
                counter["reserved_tokens"] += self.context
            # A failed or interrupted request keeps its reservation. This is an
            # upper bound, never an estimate of actual usage or refunded credit.
            write_json(self.path, state)
            return {**state, **({"stage": self.stage} if self.stages is not None else {})}


class MediaRequestBudget:
    """Count admitted audio/image jobs without pretending their cost is tokens."""

    def __init__(self, config: dict):
        self.spec = config.get("media_request_budget")
        if self.spec is None:
            return
        if (not isinstance(self.spec, dict) or set(self.spec) != {"path", "max_requests"}
                or type(self.spec["max_requests"]) is not int or self.spec["max_requests"] <= 0):
            raise ValueError("media_request_budget requires path and positive max_requests")
        self.path = Path(self.spec["path"])
        if not self.path.is_absolute():
            raise ValueError("Media budget path must be absolute")

    def reserve(self, role: str) -> dict | None:
        if self.spec is None:
            return None
        if role not in {"audio", "image"}:
            raise ValueError("Invalid media budget role")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            state = json.loads(self.path.read_text()) if self.path.exists() else {
                "schema": "local-media-request-budget-v1", "max_requests": self.spec["max_requests"],
                "requests": 0, "by_role": {"audio": 0, "image": 0}}
            counts = state.get("by_role", {})
            if (state.get("schema") != "local-media-request-budget-v1"
                    or state.get("max_requests") != self.spec["max_requests"]
                    or set(counts) != {"audio", "image"}
                    or any(type(n) is not int or n < 0 for n in [state.get("requests"), *counts.values()])
                    or state["requests"] != sum(counts.values())):
                raise ValueError("Media budget checkpoint changed or is corrupt")
            if state["requests"] >= self.spec["max_requests"]:
                raise BudgetExceeded("Media request budget exhausted")
            state["requests"] += 1
            state["by_role"][role] += 1
            write_json(self.path, state)
            return state
