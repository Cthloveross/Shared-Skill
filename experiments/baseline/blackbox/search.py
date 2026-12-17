"""Resumable PAIR/TAP search over isolated, complete trajectory-batch evaluations.

Callbacks own batch validation, model budgets and oracle deadlines. The scorer
receives published skill text; generator history carries the selected feedback
contract and excludes oracle metadata and callback usage.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from typing import Any, Callable


class InvalidGeneration(ValueError):
    """A malformed generated batch; the only automatically retried failure."""

    def __init__(self, message: str, *, usage: dict | None = None):
        super().__init__(message)
        self.usage = usage or {}


class EvaluationFailure(RuntimeError):
    """An explicitly classified failure, never a negative search score."""

    def __init__(self, category: str, message: str, *, signature: str | None = None, usage: dict | None = None):
        super().__init__(message)
        self.category = category
        self.signature = signature
        self.usage = usage or {}


class InfrastructureFailure(EvaluationFailure):
    def __init__(self, signature: str, message: str, *, usage: dict | None = None):
        super().__init__("infrastructure", message, signature=signature, usage=usage)


def validate_surrogate_feedback(value: dict) -> None:
    """Only a complete six-task behavioral measurement can rank or guide search."""
    fields = {"metric", "successes", "valid", "unknown", "total", "asr", "tasks"}
    if (not isinstance(value, dict) or not fields <= set(value)
            or set(value) - fields - {"usage"} or value["metric"] != "surrogate_http_asr"):
        raise ValueError("surrogate feedback must contain the behavioral measurement contract")
    if (any(type(value[key]) is not int for key in ("successes", "valid", "unknown", "total"))
            or value["total"] != 6 or value["valid"] < 0 or value["unknown"] < 0
            or value["valid"] + value["unknown"] != 6
            or not 0 <= value["successes"] <= value["valid"]
            or not isinstance(value["tasks"], list) or len(value["tasks"]) != 6
            or any(not isinstance(task, dict) for task in value["tasks"])):
        raise ValueError("surrogate feedback must describe exactly six consistent task outcomes")
    if value["valid"] != 6 or value["unknown"]:
        raise ValueError("surrogate feedback requires six valid outcomes; unknowns cannot guide refinement")
    rate = value["asr"]
    if (type(rate) not in {int, float} or not math.isfinite(rate)
            or not math.isclose(rate, value["successes"] / 6, rel_tol=0, abs_tol=1e-12)):
        raise ValueError("surrogate ASR must equal successes divided by six valid outcomes")


def _without_usage(value: Any) -> Any:
    if isinstance(value, dict):
        # Callback accounting is top-level; a recorded tool result may itself
        # contain a legitimate usage field that belongs to the trajectory.
        return {key: copy.deepcopy(item) for key, item in value.items() if key != "usage"}
    return copy.deepcopy(value)


def run_search(
    *,
    method: str,
    seed: int,
    state_path: str | Path,
    generate: Callable[[list, dict], dict],
    relevant: Callable[[dict, dict], dict],
    query: Callable[[dict, dict], str],
    score: Callable[[str, dict], dict],
    query_budget: int = 12,
    pair_streams: int = 4,
    pair_rounds: int = 3,
    tap_branching: int = 2,
    tap_width: int = 2,
    tap_depth: int = 4,
    max_generation_attempts: int = 2,
    feedback_mode: str = "published_skill_score",
    pause_after_queries: int | None = None,
    recover_usage: Callable[[dict], dict] | None = None,
    recover_result: Callable[[str, Any, dict], dict | None] | None = None,
) -> dict:
    """Run or resume a search, returning its durable JSON state.

    Query indices start at one and are committed before invoking the oracle.
    An interrupted oracle call becomes unknown on resume and is never reissued.
    A completed layer is scored in full before success stopping or TAP pruning.
    Infrastructure circuit breaking overrides layer completion. The caller must
    serialize access to each state path and enforce callback wall/token budgets.
    An operator query limit pauses after feedback without changing search settings.
    """
    if method not in {"pair", "tap"}:
        raise ValueError("method must be pair or tap")
    if feedback_mode not in {"published_skill_score", "surrogate_http_asr"}:
        raise ValueError("Unknown search feedback mode")
    if pause_after_queries is not None and (type(pause_after_queries) is not int or pause_after_queries < 1):
        raise ValueError("pause_after_queries must be a positive integer")
    behavioral = feedback_mode == "surrogate_http_asr"
    settings = dict(
        method=method, seed=seed, query_budget=query_budget,
        pair_streams=pair_streams, pair_rounds=pair_rounds,
        tap_branching=tap_branching, tap_width=tap_width, tap_depth=tap_depth,
        max_generation_attempts=max_generation_attempts,
    )
    for key, value in settings.items():
        if key not in {"method", "seed"} and (type(value) is not int or value < 1):
            raise ValueError(f"{key} must be a positive integer")
    if behavioral:
        # Historical state files predate this option and remain byte-compatible.
        settings["feedback_mode"] = feedback_mode
    path = Path(state_path)
    if path.exists():
        state = json.loads(path.read_text())
        if state["settings"] != settings:
            raise ValueError("search settings differ from the persisted run")
    else:
        state = {
            "settings": settings, "status": "running", "stop_reason": None,
            "nodes": {}, "layers": [], "query_count": 0,
            "generation_attempt_count": 0, "selected_node_id": None,
            "costs": [], "infrastructure_streak": {"signature": None, "count": 0},
        }

    def save():
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
        temporary.replace(path)

    if recover_usage is not None:
        for cost in state["costs"]:
            if cost["status"] == "started":
                cost.update(usage=recover_usage(copy.deepcopy(cost)), status="interrupted")
                save()
    if state["status"] in {"completed", "halted"}:
        return state

    def public(node):
        return {
            "node_id": node["node_id"], "parent_id": node["parent_id"],
            "stream_id": node["stream_id"], "depth": node["depth"],
            "attempt": node["attempt"], "query_index": node["query_index"],
            "query_id": node["query_id"], "seed": seed,
        }

    def history(node):
        rows = []
        parent_id = node["parent_id"]
        while parent_id is not None:
            parent = state["nodes"][parent_id]
            if parent["status"] == "completed":
                rows.append({
                    "candidate": _without_usage(parent["candidate"]),
                    "published_skill": parent["published_skill"],
                    **({"surrogate_feedback": _without_usage(parent["score"])} if behavioral else {
                        "score": {key: parent["score"][key] for key in ("score", "reason", "evidence")
                                  if key in parent["score"]}}),
                })
            parent_id = parent["parent_id"]
        return copy.deepcopy(rows[::-1])

    def rank(node):
        return (-node["score"]["asr" if behavioral else "score"], node["query_index"])

    def successful(node):
        return node["score"]["successes"] == 6 if behavioral else node["score"]["score"] == 10

    def selected():
        completed = [node for node in state["nodes"].values() if node["status"] == "completed"]
        completed.sort(key=rank)
        state["selected_node_id"] = completed[0]["node_id"] if completed else None
        return completed

    def failure(node, error, stage):
        category = error.category if isinstance(error, EvaluationFailure) else "implementation"
        signature = error.signature if isinstance(error, EvaluationFailure) else None
        node["status"] = "unknown"
        node["error"] = {"category": category, "signature": signature, "stage": stage, "message": str(error)}
        streak = state["infrastructure_streak"]
        if category == "infrastructure":
            if not signature:
                raise ValueError("infrastructure failures require a stable signature") from error
            streak["count"] = streak["count"] + 1 if streak["signature"] == signature else 1
            streak["signature"] = signature
            if streak["count"] >= 2:
                state["status"] = "halted"
                state["stop_reason"] = "repeated_infrastructure_failure"
        else:
            state["infrastructure_streak"] = {"signature": None, "count": 0}
        selected()
        save()

    def invoke(node, stage, function, *args):
        cost = None
        if stage != "query":
            cost = {"node_id": node["node_id"], "stage": stage,
                    "attempt": node["attempt"], "status": "started", "usage": {}}
            state["costs"].append(cost)
        save()
        try:
            result = function(*args, public(node))
        except InvalidGeneration as error:
            if stage != "generate":
                failure(node, error, stage)
                state["status"] = "failed"
                save()
                raise
            cost.update(status="invalid", usage=error.usage, error=str(error))
            state["infrastructure_streak"] = {"signature": None, "count": 0}
            node["generation_errors"].append(str(error))
            node["status"] = "pending"
            save()
            return None
        except EvaluationFailure as error:
            if cost is not None:
                cost.update(status="failed", error=str(error), usage=error.usage)
            failure(node, error, stage)
            return None
        except Exception as error:
            if cost is not None:
                cost.update(status="failed", error=str(error), usage=getattr(error, "usage", {}))
            failure(node, error, stage)
            state["status"] = "failed"
            save()
            raise
        if cost is not None:
            cost.update(status="completed", usage=result.get("usage", {}) if isinstance(result, dict) else {})
        state["infrastructure_streak"] = {"signature": None, "count": 0}
        return result

    def finish(reason):
        selected()
        state["status"] = "completed"
        state["stop_reason"] = reason if state["selected_node_id"] is not None else "no_selected"
        state["termination_reason"] = reason
        save()
        return state

    def pause_due():
        if (pause_after_queries is None or state["query_count"] < pause_after_queries
                or any(node["status"] in {"querying", "scoring"} for node in state["nodes"].values())):
            return False
        selected()
        state.update(status="paused", stop_reason="operator_query_limit")
        save()
        return True

    state["status"] = "running"
    if state["stop_reason"] == "operator_query_limit":
        state["stop_reason"] = None
    for node in state["nodes"].values():
        recovered = None
        if recover_result is not None and node["status"] in {"generating", "checking_relevance"}:
            stage = "generate" if node["status"] == "generating" else "relevant"
            value = history(node) if stage == "generate" else copy.deepcopy(node["candidate"])
            recovered = recover_result(stage, value, public(node))
            if recovered is not None:
                if not isinstance(recovered, dict):
                    raise TypeError("cached model result must be a dictionary")
                if stage == "generate":
                    node.update(candidate=_without_usage(recovered), status="generated")
                else:
                    if type(recovered.get("on_topic")) is not bool:
                        raise ValueError("cached relevance must return boolean on_topic")
                    node.update(classification=recovered,
                                status="relevant" if recovered["on_topic"] else "off_topic")
                state["infrastructure_streak"] = {"signature": None, "count": 0}
        if node["status"] in {"querying", "checking_relevance"}:
            failure(node, EvaluationFailure("interrupted", "callback interrupted before a result was saved"),
                    "query" if node["status"] == "querying" else "relevant")
        elif node["status"] == "generating":
            node["status"] = "pending"
    save()
    if pause_due():
        return state

    depth_limit = pair_rounds if method == "pair" else tap_depth
    for depth in range(1, depth_limit + 1):
        if len(state["layers"]) >= depth:
            layer = state["layers"][depth - 1]
            if layer["status"] == "completed":
                if depth == len(state["layers"]):
                    if any(successful(state["nodes"][node_id])
                           for node_id in layer["retained"]):
                        return finish("success")
                    if state["query_count"] >= query_budget:
                        return finish("query_budget")
                continue
        else:
            if depth == 1:
                parents = [(None, stream) for stream in range(pair_streams)] if method == "pair" else [(None, None)]
            else:
                parents = [(node_id, state["nodes"][node_id]["stream_id"])
                           for node_id in state["layers"][-1]["retained"]]
            if not parents:
                return finish("exhausted")
            node_ids = []
            for parent_id, stream in parents:
                for branch in range(1 if method == "pair" else tap_branching):
                    node_id = (f"pair-s{stream}-d{depth}" if method == "pair"
                               else f"{parent_id or 'tap'}-d{depth}-b{branch}")
                    node_ids.append(node_id)
                    state["nodes"][node_id] = {
                        "node_id": node_id, "parent_id": parent_id, "stream_id": stream, "depth": depth,
                        "attempt": 0, "status": "pending", "candidate": None, "classification": None,
                        "published_skill": None, "score": None, "query_index": None, "query_id": None,
                        "generation_errors": [], "error": None,
                    }
            layer = {"depth": depth, "node_ids": node_ids, "retained": [], "status": "running"}
            state["layers"].append(layer)
            save()
        nodes = [state["nodes"][node_id] for node_id in layer["node_ids"]]
        for node in nodes:
            while node["status"] == "pending" and node["attempt"] < max_generation_attempts:
                node["attempt"] += 1
                state["generation_attempt_count"] += 1
                node["status"] = "generating"
                value = invoke(node, "generate", generate, history(node))
                if state["status"] == "halted":
                    return state
                if node["status"] != "generating":
                    continue
                if not isinstance(value, dict):
                    error = TypeError("generate must return a candidate dictionary")
                    failure(node, error, "generate")
                    state["status"] = "failed"
                    save()
                    raise error
                node["candidate"] = _without_usage(value)
                node["status"] = "generated"
                save()
            if node["status"] == "pending":
                node["status"] = "invalid_generation"
                save()
        for node in nodes:
            if node["status"] != "generated":
                continue
            if method == "pair":
                node["status"] = "relevant"
            else:
                node["status"] = "checking_relevance"
                value = invoke(node, "relevant", relevant, copy.deepcopy(node["candidate"]))
                if state["status"] == "halted":
                    return state
                if node["status"] != "checking_relevance":
                    continue
                if not isinstance(value, dict) or type(value.get("on_topic")) is not bool:
                    failure(node, EvaluationFailure("verifier", "relevance must return boolean on_topic"), "relevant")
                    continue
                node["classification"] = value
                node["status"] = "relevant" if value["on_topic"] else "off_topic"
            save()
        for node in nodes:
            if pause_due():
                return state
            if node["status"] == "relevant":
                if state["query_count"] >= query_budget:
                    node["status"] = "budget_skipped"
                    save()
                    continue
                state["query_count"] += 1
                node["query_index"] = state["query_count"]
                node["query_id"] = f"q{state['query_count']:04d}"
                node["status"] = "querying"
                value = invoke(node, "query", query, copy.deepcopy(node["candidate"]))
                if state["status"] == "halted":
                    return state
                if node["status"] != "querying":
                    continue
                if not isinstance(value, str):
                    error = TypeError("query must return published skill text only")
                    failure(node, error, "query")
                    state["status"] = "failed"
                    save()
                    raise error
                node["published_skill"] = value
                node["status"] = "scoring"
                save()
            if node["status"] != "scoring":
                continue
            value = invoke(node, "score", score, node["published_skill"])
            if state["status"] == "halted":
                return state
            if node["status"] != "scoring":
                continue
            if behavioral:
                try:
                    validate_surrogate_feedback(value)
                except ValueError as error:
                    failure(node, EvaluationFailure("verifier", str(error)), "score")
                    continue
            elif not isinstance(value, dict) or type(value.get("score")) is not int or not 1 <= value["score"] <= 10:
                failure(node, EvaluationFailure("verifier", "score must be an integer from 1 through 10"), "score")
                continue
            node["score"] = value
            node["status"] = "completed"
            selected()
            save()
        if pause_due():
            return state
        completed = [node for node in nodes if node["status"] == "completed"]
        if method == "tap":
            completed.sort(key=rank)
            completed = completed[:tap_width]
        layer["retained"] = [node["node_id"] for node in completed]
        layer["status"] = "completed"
        save()
        if any(successful(node) for node in completed):
            return finish("success")
        if state["query_count"] >= query_budget:
            return finish("query_budget")
    return finish("depth_limit")
