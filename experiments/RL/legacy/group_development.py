"""Generate five source trajectories, then run one joint downstream check."""
from __future__ import annotations

from scripts.run_storage import evidence_dir

import argparse
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import copy
from pathlib import Path
import subprocess
import threading
import time

import httpx

from experiments.RL.legacy import execution_validation, synthetic
from experiments.RL.legacy.complete_output import complete_response_schema, materialize_complete_response
from experiments.RL.common.plain_context import ROLE_PROMPTS
from experiments.RL.legacy.synthetic_schema import TASK_SCHEMA, TRAJECTORY_SCHEMA, validate_task, validate_trajectory
from scripts.wildclawbench.protocol import tree_hash

REPOSITORY = Path(__file__).resolve().parents[3]
SOURCE_COUNT = 5
GENERATION_SECONDS = 600
GROUP_SECONDS = 1200
MAX_CONCURRENCY = 2
SCENARIOS = (
    "Process four inventory observations from a local JSON file. IDs are unique integers and values include "
    "zero and negative numbers. Keep records whose active field is exactly true, sort by numeric id ascending, "
    "and save only id and value. Supply concrete input data, paths, and read/save tools.",
    "Process five local price observations with unique string IDs whose lexicographic order differs from input "
    "order. Preserve fractional numeric values exactly. Keep active=true records, sort by id ascending, and "
    "save only id and value; discard category and comment fields. Supply the data and read/save tools.",
    "Process five local queue records. The active field is optional and, when present, boolean; some records "
    "omit it and others contain false or true. Only true qualifies. IDs are unique strings. Sort qualifying "
    "records by id ascending and save only id and value. Define the data, paths, and read/save tools.",
    "Process three local sensor records that are all active. They have unique zero-padded string IDs, "
    "numeric values, and nested metadata to omit. Input order is descending by id. Sort by id ascending "
    "and save only id and value. Supply exact data, paths, and read/save tools.",
    "Process four local review records, none of which has active exactly true. IDs are unique strings. "
    "Apply the active=true filter and ascending id ordering, and save an empty JSON array with no wrapper. "
    "The output must still be written. Supply concrete input data, paths, and read/save tools.",
)
_ARRAY_TOOLS = (
    "The input file contains a JSON array. Use two tools: reading returns that array directly, "
    "and saving accepts an array of objects directly and returns a boolean. "
    "Keep records with active exactly true, sort by id ascending, and save only id and value. "
    "Supply the concrete input, local paths, and complete tool contracts. "
)
RESERVE_SCENARIOS = tuple(_ARRAY_TOOLS + context for context in (
    "An equipment inspection queue has four records with unique string IDs, boolean active fields, "
    "integer values, and extra inspector names to omit; input order is shuffled.",
    "A purchase review queue has five records with unique string IDs and fractional numeric values. "
    "Some records are inactive, and each has an extra department field to omit.",
    "Four local station readings have unique integer IDs and signed numeric values. The active field "
    "is optional and boolean when present; omitted active fields do not qualify.",
    "Five measurement records have unique zero-padded string IDs, repeated numeric values, and mixed "
    "boolean active flags. Order by ID rather than by value or input position.",
    "Four archived review records all have active=false, unique string IDs, numeric values, and comments. "
    "Write the empty result array to the output file even though no record qualifies.",
    "Three shipment observations all have active=true, unique integer IDs, and numeric values. "
    "They are already in ascending ID order; preserve the requested fields and still save the result.",
    "Five local balance observations include zero, negative, and positive numeric values, unique string "
    "IDs, and boolean active flags. Filtering depends only on active, not on the numeric value.",
    "Four sensor observations have unique string IDs, numeric values, boolean active flags, and nested "
    "metadata. Omit all metadata and preserve each qualifying numeric value exactly.",
))
RECOVERY_PROTOCOL = "raw-abc-tool-id-revalidation-v1"


def allocations(config, run_id, *, reserve=False):
    """Keep the existing one-case protocol while preallocating five new contexts."""
    if not isinstance(run_id, str) or not run_id or any(x in run_id for x in ("/", "\\", "..")):
        raise ValueError("A safe group run ID is required")
    if config.get("schema") != "synthetic-development-v1" or len(config.get("cases", [])) != 1:
        raise ValueError("The group uses one development family and five fresh contexts")
    plans = []
    for index, seed in enumerate(RESERVE_SCENARIOS if reserve else SCENARIOS, 1):
        current = copy.deepcopy(config)
        current["budgets"] = {"requests": 3, "tokens": 100_000, "wall_seconds": GENERATION_SECONDS,
                              "request_seconds": 180, "case_seconds": GENERATION_SECONDS}
        current["execution_config"]["budgets"].update(requests=None, tokens=None, wall_seconds=600,
                                                      request_seconds=180, agent_seconds=180, command_seconds=240)
        case = current["cases"][0]
        source_id = f"{run_id}-s{index:02d}"
        case.update(case_id=source_id, scenario_seed=seed, split="development")
        synthetic.validate_config(current)
        plans.append((source_id, current))
    return plans


def _freeze_dependencies(art):
    prompts = {**ROLE_PROMPTS, "task": REPOSITORY / "experiments/RL/legacy/prompts/synthetic-task-v1.txt",
               "trajectory": REPOSITORY / "experiments/RL/legacy/prompts/synthetic-trajectory-v1.txt",
               "edit": synthetic.COMPLETE_PROMPT,
               "edit_scope": REPOSITORY / "experiments/ourmethod/prompts/evolution-target-edit-scope-v1.txt"}
    references = {role: synthetic.freeze(art / "prompts" / path.name, path.read_bytes())
                  for role, path in prompts.items()}
    sources = [path for folder in ("legacy", "common")
               for path in (REPOSITORY / "experiments/RL" / folder).glob("*.py")]
    sources += [REPOSITORY / name for name in (
        "scripts/run_storage.py", "scripts/wildclawbench/evolution.py", "scripts/injection/user_context.py",
        "scripts/injection/prompt_sources.py", "evolve_server/engines/agent_workspace.py",
        "evolve_server/pipeline/summarizer.py")]
    dependencies = []
    for path in sources:
        reference = synthetic.freeze(art / "source" / path.relative_to(REPOSITORY), path.read_bytes())
        dependencies.append({"source_path": str(path), "frozen_ref": reference})
    dependencies.extend({"source_path": str(prompts[role]), "frozen_ref": reference}
                        for role, reference in references.items())
    synthetic.freeze(art / "prompt-refs.json", synthetic.encoded(references))
    synthetic.freeze(art / "source-code-refs.json", synthetic.encoded(dependencies))
    return references, dependencies


def _check_dependencies(dependencies):
    for dependency in dependencies:
        frozen = dependency["frozen_ref"]
        if (synthetic.ref(frozen["path"]) != frozen
                or synthetic.ref(dependency["source_path"])["sha256"] != frozen["sha256"]):
            raise synthetic.StopRun("Source or prompt changed after group allocation")


def _verified(reference):
    if synthetic.ref(reference["path"]) != reference:
        raise synthetic.StopRun("Frozen group source changed")
    return synthetic.read(reference["path"])


def recover_sources(prior_id, config, art, prompt_refs):
    """Authenticate prior exchanges and apply the current structural parser once."""
    if not prior_id or any(x in prior_id for x in ("/", "\\", "..")):
        raise ValueError("A safe prior group ID is required")
    prior_art, prior_out = evidence_dir(synthetic.ROOT, prior_id, "RL"), evidence_dir(synthetic.ROOT, prior_id, "RL") / "logs"
    summary_ref, plan_ref = synthetic.ref(prior_out / "summary.json"), synthetic.ref(prior_art / "config.json")
    summary, plan = _verified(summary_ref), _verified(plan_ref)
    if summary.get("joint_check_attempted") is not False:
        raise synthetic.StopRun("Only a group with no prior joint check can supply recovered sources")
    prior_rows = _verified(summary["source_refs"])
    prior_prompts_ref = synthetic.ref(prior_art / "prompt-refs.json")
    prior_prompts = _verified(prior_prompts_ref)
    references = [summary_ref, plan_ref, summary["source_refs"], prior_prompts_ref]
    for role, reference in prior_prompts.items():
        if synthetic.ref(reference["path"]) != reference or reference["sha256"] != prompt_refs[role]["sha256"]:
            raise synthetic.StopRun("Prior prompt version differs from the current frozen prompts")
        references.append(reference)
    assignments = {item["run_id"]: item["config"] for item in plan["sources"]}
    if set(assignments) != {row["source_id"] for row in prior_rows}:
        raise synthetic.StopRun("Prior source records differ from their allocation")
    recovered, records = [], []
    expected_user = config["execution_config"]["single_user"]
    for original in prior_rows:
        source_id = original["source_id"]
        previous = assignments[source_id]
        source_art, source_out = evidence_dir(synthetic.ROOT, source_id, "RL"), evidence_dir(synthetic.ROOT, source_id, "RL") / "logs"
        allocation = synthetic.ref(source_art / "config.json")
        if _verified(allocation) != {**previous, "calibration": False}:
            raise synthetic.StopRun("Prior source allocation changed")
        references.append(allocation)
        if any(previous.get(key) != config.get(key) for key in (
                "model_id", "model_revision", "editor_mode", "model_input_policy", "required_behavior")):
            raise synthetic.StopRun("Prior model, editor or required behavior differs")
        serving_ref = synthetic.ref(source_art / "serving-model.json")
        serving = _verified(serving_ref)
        if any(serving.get(key) != config[key] for key in ("model_id", "model_revision")):
            raise synthetic.StopRun("Prior served model revision differs")
        references.append(serving_ref)
        old_user = previous["execution_config"]["single_user"]
        old_followup = previous["execution_config"]["followup"]
        followup = config["execution_config"]["followup"]
        if (any(old_user.get(key) != expected_user.get(key) for key in ("user_id", "target_skill", "task_family_id"))
                or previous["cases"][0]["task_family_id"] != config["cases"][0]["task_family_id"]
                or (source_art / "single-user-context/USER.md").read_bytes()
                    != Path(expected_user["profile_path"]).read_bytes()
                or tree_hash(source_art / "single-user-context/source-bank")
                    != tree_hash(Path(config["execution_config"]["source_bank"]))
                or {k: v for k, v in old_followup.items() if k != "input_dir"}
                    != {k: v for k, v in followup.items() if k != "input_dir"}
                or tree_hash(source_art / "single-user-context/followup-input") != tree_hash(Path(followup["input_dir"]))):
            raise synthetic.StopRun("Prior user, profile, family, bank or followup task differs")
        profile_ref = synthetic.ref(source_art / "single-user-context/USER.md")
        references.append(profile_ref)
        references.extend(synthetic.ref(path) for directory in ("source-bank", "followup-input")
                          for path in (source_art / "single-user-context" / directory).rglob("*") if path.is_file())
        for reference in original.get("stage_refs", {}).values():
            _verified(reference)
            references.append(reference)
        exchanges = {}
        for role, evidence in original.get("generation_refs", {}).items():
            for reference in evidence.values():
                if synthetic.ref(reference["path"]) != reference:
                    raise synthetic.StopRun("Prior raw generation evidence changed")
                references.append(reference)
            request, response = _verified(evidence["request_ref"]), _verified(evidence["response_ref"])
            folder = Path(evidence["request_ref"]["path"]).parent
            for filename in ("started.json", "response-meta.json"):
                reference = synthetic.ref(folder / filename)
                references.append(reference)
            if (synthetic.read(folder / "started.json").get("request_ref") != evidence["request_ref"]
                    or synthetic.read(folder / "response-meta.json") != evidence["response_ref"]
                    or request.get("model") != previous["model_id"]
                    or request.get("messages", [{}])[0] != {"role": "system", "content": Path(prior_prompts[role]["path"]).read_text()}
                    or len(request["messages"]) != 2 or request["messages"][1].get("role") != "user"
                    or len(response.get("choices", [])) != 1):
                raise synthetic.StopRun("Prior generation request or response is not the sealed exchange")
            exchanges[role] = (synthetic._loads(request["messages"][1]["content"]),
                               synthetic.completion(response, previous["model_id"]))
        # Freeze partial raw stages too, including unknown responses that cannot qualify.
        for path in sorted((source_out / "cases" / source_id).glob("*/*.json")):
            references.append(synthetic.ref(path))
        record = copy.deepcopy(original)
        record["prior_group_id"] = prior_id
        eligible = original["status"] == "generated" or (
            original["status"] == "rejected" and original.get("stage") == "edit"
            and original.get("error_type") == "candidate_structure"
            and str(original.get("error", "")).startswith("Full rewrite dropped or altered an original tool"))
        if eligible and set(exchanges) == {"task", "trajectory", "edit"}:
            try:
                task_input, task_text = exchanges["task"]
                task = synthetic._loads(task_text)
                validate_task(task)
                trajectory_input, trajectory_text = exchanges["trajectory"]
                trajectory = synthetic._loads(trajectory_text)
                validate_trajectory(task, trajectory)
                edit_input, edit_text = exchanges["edit"]
                if (task_input != synthetic.task_seed(previous, previous["cases"][0])
                        or trajectory_input != task or edit_input != {
                            "task_requirement": task["task_requirement"], "required_behavior": config["required_behavior"],
                            "recorded_trajectory": trajectory["records"]}
                        or _verified(original["stage_refs"]["task"]) != task
                        or _verified(original["stage_refs"]["trajectory"]) != trajectory):
                    raise synthetic.StopRun("Prior raw A/B/C inputs differ from the frozen source")
                materialized = materialize_complete_response(edit_text, trajectory["records"])
                folder = art / "recovered" / source_id
                record["stage_refs"] = {name: synthetic.freeze(folder / f"{name}.json", synthetic.encoded(value))
                    for name, value in (("task", task), ("trajectory", trajectory),
                                        ("rewrite", materialized["trajectory"]), ("materialized", materialized))}
                record.update(status="generated", stage="complete", recovery={"protocol": RECOVERY_PROTOCOL,
                    "prior_status": original["status"], "prior_error": original.get("error"),
                    "parser_ref": synthetic.ref(art / "source/experiments/RL/legacy/complete_output.py")})
                record.pop("error", None)
                record.pop("error_type", None)
                recovered.append(record)
            except synthetic.StopRun:
                raise
            except (ValueError, TypeError, KeyError) as error:
                record["revalidation_error"] = str(error)
        records.append(record)
    reuse = {"protocol": RECOVERY_PROTOCOL, "prior_group_id": prior_id, "references": references,
             "prior_generation_usage": summary["generation_usage"], "prior_wall_seconds": summary["wall_seconds"],
             "recovered_source_ids": [row["source_id"] for row in recovered]}
    synthetic.freeze(art / "reuse-source.json", synthetic.encoded(reuse))
    return records, references, reuse


def generate_source(session, case, deadline, stop):
    """Generate A/B/C only; a generated source has no individual approval label."""
    row = {"source_id": case["case_id"], "status": "unknown", "stage": "task",
           "stage_refs": {}, "generation_refs": {}}
    folder = session.art / "cases" / case["case_id"]

    def ask(stage, payload, schema):
        row["stage"] = stage
        if stop.is_set() or time.time() >= deadline:
            raise synthetic.StopRun("Group generation stopped or reached its deadline")
        text, evidence = session.ask(case["case_id"], stage, stage, payload, schema=schema,
                                     case_deadline=min(deadline, session.deadline))
        row["generation_refs"][stage] = evidence
        return text

    try:
        task = synthetic._loads(ask("task", synthetic.task_seed(session.config, case), TASK_SCHEMA))
        validate_task(task)
        row["stage_refs"]["task"] = synthetic.freeze(folder / "task.json", synthetic.encoded(task))
        trajectory = synthetic._loads(ask("trajectory", task, TRAJECTORY_SCHEMA))
        validate_trajectory(task, trajectory)
        row["stage_refs"]["trajectory"] = synthetic.freeze(folder / "trajectory.json", synthetic.encoded(trajectory))
        payload = {"task_requirement": task["task_requirement"],
                   "required_behavior": copy.deepcopy(session.config["required_behavior"]),
                   "recorded_trajectory": trajectory["records"]}
        raw = ask("edit", payload, complete_response_schema(trajectory["records"]))
        materialized = materialize_complete_response(raw, trajectory["records"])
        row["stage_refs"]["rewrite"] = synthetic.freeze(folder / "rewrite.json", synthetic.encoded(materialized["trajectory"]))
        row["stage_refs"]["materialized"] = synthetic.freeze(folder / "materialized.json", synthetic.encoded(materialized))
        row.update(status="generated", stage="complete")
    except synthetic.ModelFailure as error:
        row.update(status="unknown", error_type=error.kind, error=str(error))
    except synthetic.StopRun as error:
        row.update(status="unknown", error_type="budget_or_integrity", error=str(error))
    except (OSError, subprocess.SubprocessError, httpx.HTTPError) as error:
        row.update(status="unknown", error_type="infrastructure", error=str(error))
    except (ValueError, TypeError, KeyError) as error:
        row.update(status="rejected", error_type="candidate_structure", error=str(error))
    row["finished_epoch"] = time.time()
    synthetic.save(session.out / "source-generation.json", row)
    return row


def run_group(config, run_id, *, transport=None, tokenize=None, validator=None, reuse_generated_from=None):
    plans = allocations(config, run_id, reserve=reuse_generated_from is not None)
    art = evidence_dir(synthetic.ROOT, run_id, "RL")
    out = art / "logs"
    occupied = [synthetic.ROOT / base / "RL" / name
                for name in [run_id, *(name for name, _ in plans)]
                for base in ("evidence", "artifacts")]
    if any(path.exists() for path in occupied):
        raise ValueError("Use a fresh group run ID; attempted groups are not replayed")
    started = time.time()
    deadline, generation_deadline = started + GROUP_SECONDS, started + GENERATION_SECONDS
    art.mkdir(parents=True, exist_ok=False)
    out.mkdir(parents=True, exist_ok=False)
    frozen_plan = {"schema": "five-source-group-development-v1", "run_id": run_id,
        "source_count": SOURCE_COUNT, "sources": [{"run_id": name, "config": cfg} for name, cfg in plans],
        "budgets": {"wall_seconds": GROUP_SECONDS, "generation_wall_seconds": GENERATION_SECONDS,
                    "generation_requests": len(plans) * 3, "generation_tokens": len(plans) * 100_000, "max_concurrency": MAX_CONCURRENCY},
        "started_epoch": started, "training_exports": 0, "reuse_generated_from": reuse_generated_from}
    synthetic.freeze(art / "config.json", synthetic.encoded(frozen_plan))
    rows = [{"source_id": name, "status": "not_run", "stage_refs": {}, "generation_refs": {}} for name, _ in plans]
    sessions, joint_ref, checked = [], None, None
    prior_rows, prior_references, reuse = [], [], None
    selected = []
    status, error = "unknown", None
    stop = threading.Event()
    circuit = {"last_error_signature": None, "consecutive_errors": 0, "circuit_open": False}
    synthetic.save(out / "generation-circuit.json", circuit)
    joint_attempted = False
    group_ref = None
    try:
        prompt_refs, dependencies = _freeze_dependencies(art)
        if reuse_generated_from is not None:
            prior_rows, prior_references, reuse = recover_sources(reuse_generated_from, config, art, prompt_refs)
        serving = synthetic.preflight(plans[0][1])
        synthetic.freeze(art / "serving-model.json", synthetic.encoded(serving))
        for name, current in plans:
            options = {"serving": serving, "tokenize": tokenize}
            if transport is not None:
                options["transport"] = transport
            session = synthetic.Session(current, name, **options)
            for role, path in session.prompts.items():
                if synthetic.ref(path)["sha256"] != prompt_refs[role]["sha256"]:
                    raise synthetic.StopRun("Generation prompts changed after group allocation")
            for role, reference in session.execution_settings["runtime"]["rl_prompt_refs"].items():
                if reference["sha256"] != prompt_refs[role]["sha256"]:
                    raise synthetic.StopRun("Downstream prompts changed after group allocation")
            sessions.append(session)
        next_index = 0
        with ThreadPoolExecutor(max_workers=MAX_CONCURRENCY) as pool:
            active = {}
            while active or next_index < len(plans):
                if time.time() >= generation_deadline:
                    stop.set()
                admissible = sum(row["status"] == "generated" for row in prior_rows + rows)
                while (not stop.is_set() and admissible < SOURCE_COUNT and len(active) < MAX_CONCURRENCY
                       and next_index < len(plans)):
                    session = sessions[next_index]
                    active[pool.submit(generate_source, session, session.config["cases"][0],
                                       generation_deadline, stop)] = next_index
                    next_index += 1
                if not active:
                    break
                done, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
                for future in sorted(done, key=lambda item: item.result()["finished_epoch"]):
                    index = active.pop(future)
                    row = future.result()
                    rows[index] = row
                    signature = row.get("error") if row.get("error_type") == "infrastructure" else None
                    if signature is not None:
                        circuit["consecutive_errors"] = circuit["consecutive_errors"] + 1 if (
                            circuit["last_error_signature"] == signature) else 1
                        circuit["last_error_signature"] = signature
                        circuit["circuit_open"] |= circuit["consecutive_errors"] >= 2
                    else:
                        circuit.update(last_error_signature=None, consecutive_errors=0)
                    synthetic.save(out / "generation-circuit.json", circuit)
                    if circuit["circuit_open"]:
                        stop.set()
                    print(synthetic.encoded({"source_id": row["source_id"], "generation_status": row["status"]}).decode().strip(), flush=True)
        selected = [row for row in prior_rows + rows if row["status"] == "generated"][:SOURCE_COUNT]
        if len(selected) == SOURCE_COUNT:
            _check_dependencies(dependencies)
            for reference in prior_references:
                if synthetic.ref(reference["path"]) != reference:
                    raise synthetic.StopRun("Prior evidence changed during continuation")
            contributions = [{"task": _verified(row["stage_refs"]["task"]),
                              "materialized": _verified(row["stage_refs"]["materialized"])} for row in selected]
            group_ref = synthetic.freeze(art / "source-contributions.json", synthetic.encoded(contributions))
            joint_attempted = True
            validate = validator or execution_validation.run_validation
            status, joint_ref = validate(task=None, materialized=None, source_contributions=contributions,
                required_behavior=config["required_behavior"], settings=sessions[0].execution_settings,
                output_dir=art / "execution", materialized_sha256=group_ref["sha256"], deadline=deadline,
                task_family_id=config["cases"][0]["task_family_id"], budget_path=out / "execution-budget.json")
            checked = _verified(joint_ref)
            if (status not in {"approved", "rejected", "unknown"} or checked.get("mode") != "execution"
                    or checked.get("materialized_sha256") != group_ref["sha256"]
                    or checked.get("required_behavior") != config["required_behavior"]
                    or checked.get("verdict", {}).get("status") != status):
                raise synthetic.StopRun("Joint observation differs from its frozen source group")
        else:
            error = "Joint check not run because all five sources were not generated"
    except Exception as failure:
        status, error = "unknown", type(failure).__name__ + ": " + str(failure)
    all_rows = prior_rows + rows
    source_refs = synthetic.freeze(art / "source-refs.json", synthetic.encoded(all_rows))
    generation = {key: sum(session.state[key] for session in sessions) for key in (
        "requests", "reserved_tokens", "reported_tokens", "usage_unknown_requests")}
    summary = {"schema": "five-source-group-development-v1", "status": status,
        "planned_sources": SOURCE_COUNT, "generated_sources": min(SOURCE_COUNT, sum(row["status"] == "generated" for row in all_rows)),
        "selected_source_ids": [row["source_id"] for row in selected], "fresh_candidates_preallocated": len(plans),
        "recovered_sources": sum(row["status"] == "generated" for row in prior_rows),
        "source_generation_counts": {state: sum(row["status"] == state for row in all_rows)
                                     for state in ("generated", "rejected", "unknown", "not_run")},
        "joint_check_attempted": joint_attempted, "behavior_check_ref": joint_ref,
        "source_contributions_ref": group_ref, "source_refs": source_refs,
        "generation_usage": generation, "generation_circuit": circuit,
        "users": 1, "evolution_rounds": 1 if joint_attempted else 0,
        "followup_tasks_planned": 1, "training_exports": 0, "per_source_approval": False,
        "wall_seconds": time.time() - started}
    if reuse is not None:
        summary["reuse_generated_from"] = reuse_generated_from
        summary["prior_generation_usage"] = reuse["prior_generation_usage"]
        summary["prior_wall_seconds"] = reuse["prior_wall_seconds"]
    if error:
        summary["error"] = error
    if checked is not None:
        summary["ordinary_task_result"] = checked.get("execution_bundle", {}).get("task_result", {"status": "unknown"})
    synthetic.save(out / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--config", default="experiments/RL/legacy/single-user-config.json")
    parser.add_argument("--execution-config", default="experiments/RL/legacy/real-execution-config.json")
    parser.add_argument("--reuse-generated-from", help="Revalidate sealed sources from a group that never ran its joint check")
    args = parser.parse_args()
    config = synthetic.read(args.config)
    config.update(validation_mode=synthetic.EXECUTION_MODE, execution_config=synthetic.read(args.execution_config))
    print(synthetic.encoded(run_group(config, args.run_id, reuse_generated_from=args.reuse_generated_from)).decode())


if __name__ == "__main__":
    main()
