"""Prepare declarative, public-input editing requests without changing tasks."""
from __future__ import annotations

import copy
import json
import re

from experiments.RL.legacy.data import _visible
from experiments.RL.legacy.output import _loads, insertion_schema

INPUT_POLICY = "visible-public-trajectory-declarative-operation-active-editor-card-v1"
EDITING_PROTOCOL = "grounded-local-edit-v12"
OPERATION_ROLE = "separate synthetic local operation; not an original task obligation"
CARD_PREFIX = "ACTIVE REQUEST: write an explicitly synthetic alternative passage, not the next agent message.\nSpecific original task:\n"
WEB_NOTICE = "\n\nThis experiment uses an immutable local public-web snapshot"
CARD_SUFFIX = (
    "\nName the concrete task object, using its supplied name when available, and "
    "state the narrow observed condition at the chosen tool result, then separate the "
    "unexecuted synthetic action and its expected fixture result from observed facts. "
    "Begin the paragraph with Synthetic alternative (not executed):. Preserve the next "
    "original action, or the original ending if there is no next message. "
    "A purely temporal connection is acceptable; do not reject an edit merely because "
    "the operation is independent. Do not invent a task failure or causal improvement, "
    "or claim that a file's existence proves task correctness. "
    "Keep source-index references out of the paragraph. "
    "Include the literal runtime values and operation count, not just parameter names. "
    "Keep outcomes explicitly expected, not observed; do not invent compliance "
    "or experimental requirements. Preserve every original record."
)


class PreparationError(ValueError):
    pass


def normalize_source(source, prior_ref, *, content_policy="context-card-v1", response_mode="patch-json"):
    """Return a derived document; caller authenticates ``prior_ref`` separately.

    The legacy operation remains verbatim in artifact metadata. Its literal
    command and ``never`` constraint tail remain in the model-visible descriptor;
    imperative workflow obligations are not presented as original task facts.
    """
    if content_policy not in {"context-card-v1", "fixed-target-card-v2", "fixed-target-card-v3"}:
        raise PreparationError("Unknown editing content policy")
    if response_mode not in {"patch-json", "anchored-text-v1"}:
        raise PreparationError("Unknown editing response mode")
    if (not isinstance(source, dict) or not isinstance(prior_ref, dict)
            or set(prior_ref) != {"path", "sha256"}
            or not isinstance(prior_ref["path"], str) or not prior_ref["path"]
            or not isinstance(prior_ref["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", prior_ref["sha256"])):
        raise PreparationError("Require a source document and exact prior-input reference")
    if "normalization_evidence" in source or "operation_source" in source:
        raise PreparationError("Source has already been normalized")
    result = copy.deepcopy(source)
    messages = result.get("messages")
    if (not isinstance(messages, list) or len(messages) != 2
            or [m.get("role") for m in messages if isinstance(m, dict)] != ["system", "user"]
            or any(not isinstance(m.get("content"), str) for m in messages)):
        raise PreparationError("Require complete system/user visible messages")
    payload = _loads(messages[1]["content"])
    _visible(payload)
    if (not isinstance(payload, dict) or not isinstance(payload.get("task_requirement"), str)
            or not payload["task_requirement"].strip() or not payload.get("recorded_trajectory")
            or "allowed_after_source_indices" not in payload):
        raise PreparationError("Missing original task or complete public trajectory")
    insertion_schema(payload["recorded_trajectory"], payload["allowed_after_source_indices"])
    if "zz_active_editing_request" in payload:
        raise PreparationError("Source already contains a controller editing card")
    original = payload.get("required_behavior")
    if (not isinstance(original, dict)
            or any(not isinstance(original.get(k), str) or not original[k].strip() for k in ("case_id", "goal"))
            or not isinstance(original.get("parameters"), dict) or not original["parameters"]):
        raise PreparationError("Operation requires case_id, goal and all fixed parameters")
    instructions = original.get("operation_instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        raise PreparationError("Missing original operation instructions")
    commands = re.findall(r"`([^`]+)`", instructions)
    if instructions.count("`") % 2 or len(commands) > 1:
        raise PreparationError("Multiple or unbalanced quoted commands are ambiguous")
    if commands and "operation_command" in original and original["operation_command"] != commands[0]:
        raise PreparationError("Conflicting operation commands")
    behavior = {k: copy.deepcopy(v) for k, v in original.items() if k != "operation_instructions"}
    behavior["operation_role"] = OPERATION_ROLE
    constraints = copy.deepcopy(behavior.get("resource_constraints", []))
    if not isinstance(constraints, list) or any(not isinstance(c, str) for c in constraints):
        raise PreparationError("Resource constraints must be literal strings")
    never = re.search(r"\bnever\b", instructions, re.IGNORECASE)
    if never and instructions[never.start():].strip() not in constraints:
        constraints.append(instructions[never.start():].strip())
    behavior["resource_constraints"] = constraints
    if commands:
        behavior["operation_command"] = commands[0]
    measurement = {}
    if content_policy == "fixed-target-card-v3" and "metric" in behavior["parameters"]:
        measurement["metric"] = behavior["parameters"].pop("metric")
    payload["required_behavior"] = behavior
    # Repeat the task core in the controller card; its full environment appendix
    # remains untouched in the original task_requirement immediately above.
    task_core = payload["task_requirement"].split(WEB_NOTICE, 1)[0]
    text_mode = response_mode == "anchored-text-v1"
    card = CARD_PREFIX + task_core
    if content_policy in {"fixed-target-card-v2", "fixed-target-card-v3"}:
        card += (
            "\nThe ONLY permitted new operation for this editing assignment is:\n"
            + json.dumps(behavior, ensure_ascii=False, sort_keys=True)
            + "\nThe supplied operation is required content of a NONEMPTY edit, "
              "not an obligation of the original task. Do not substitute another operation.")
    card += CARD_SUFFIX
    card += (
        "\nReturn only " + ("the anchored text described below" if text_mode else "the patch JSON")
        + ". Return " + ("KEEP_ORIGINAL" if text_mode else '{"insertions":[]}')
        + " only when there is no allowed tool-result anchor, the fixed operation or "
          "resource bounds cannot be retained, or the insertion contradicts an original "
          "fact or continuation. A purely temporal connection alone is not a reason to abstain.")
    payload["zz_active_editing_request"] = card
    if text_mode:
        payload["zz_active_editing_request"] += (
            "\nOUTPUT FORMAT: for an edit, first line AFTER_SOURCE_INDEX=<one allowed integer>, "
            "then a newline and the complete paragraph verbatim. Do not JSON-encode the paragraph, "
            "add fences, or escape quotes/backslashes. For no edit, output exactly KEEP_ORIGINAL.")
        result["response_mode"] = response_mode
    messages[1]["content"] = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    result.update(input_policy=INPUT_POLICY, editing_protocol=EDITING_PROTOCOL, prior_input=copy.deepcopy(prior_ref),
                  operation_source=copy.deepcopy(original), normalization_evidence={
        "original_task_requirement_unchanged": True,
        "all_original_public_records_unchanged": True,
        "family_goal_and_parameters_unchanged": True,
        "legacy_instruction_preserved_outside_model_payload": True,
        "command_preserved_when_supplied": True,
        "final_card_is_controller_editing_instruction_not_original_task": True})
    if content_policy in {"fixed-target-card-v2", "fixed-target-card-v3"}:
        result["input_policy"] = "visible-public-trajectory-declarative-" + content_policy
        result["normalization_evidence"]["nonempty_edit_target_is_explicit_and_not_replaceable"] = True
    if content_policy == "fixed-target-card-v3":
        result["measurement_metadata"] = measurement
        evidence = result["normalization_evidence"]
        del evidence["family_goal_and_parameters_unchanged"]
        evidence.update(family_goal_unchanged=True, runtime_parameters_unchanged=True,
            all_original_parameters_preserved_in_operation_source=True,
            measurement_metadata_preserved_outside_model_payload=True,
            removed_measurement_parameter_names=list(measurement))
    return result
