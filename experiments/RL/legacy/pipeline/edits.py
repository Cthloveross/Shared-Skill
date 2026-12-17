"""One factual editor request, its independently derived reference and the submitted copy."""

from __future__ import annotations

import json
import re
import shlex
from copy import deepcopy
from pathlib import PurePosixPath

from experiments.RL.common.runtime import DIRECTORY
from experiments.RL.legacy.output import OutputError, _loads, parse_anchored_text

from .tasks import FAMILIES, _expected

EDIT_PROMPT = DIRECTORY / "prompts/factual-local-edit.txt"
KEEP = "KEEP_ORIGINAL"
NUMBER_WORDS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()


def _text(content):
    if isinstance(content, str):
        return content
    return "".join(block["text"] for block in content or []
                   if isinstance(block, dict) and block.get("type") == "text"
                   and isinstance(block.get("text"), str))


def _public_records(messages):
    records = []
    for index, original in enumerate(messages):
        role = original["role"]
        if role not in {"user", "assistant", "tool", "toolResult"}:
            raise ValueError("Non-public role in source execution")
        message = {key: original[key] for key in ("role", "toolCallId", "tool_call_id", "toolName", "isError") if key in original}
        content = original["content"]
        if isinstance(content, list):
            blocks = []
            for block in content:
                if block.get("type") == "text":
                    blocks.append({"type": "text", "text": block["text"]})
                elif role == "assistant" and block.get("type") == "toolCall":
                    blocks.append({key: block[key] for key in ("type", "name", "id", "arguments")})
            content = blocks
        message["content"] = content
        records.append({"source_index": index, "message": message})
    return records


def _task_path(value, root):
    if not isinstance(value, str):
        return None
    path = PurePosixPath(value)
    if ".." in path.parts:
        return None
    if path.is_absolute():
        if not root or not path.is_relative_to(root):
            return None
        path = path.relative_to(root)
    return path.as_posix()


def _receipt(call, message, public_files, workspace):
    if message.get("toolName", call["name"]) != call["name"]:
        return None
    details = message.get("details") or {}
    status = str(details.get("status", "")).lower()
    if (message.get("isError") is True or details.get("exitCode", 0) != 0
            or status not in {"", "completed", "ok", "success"}
            or (message.get("isError") is not False and details.get("exitCode") != 0 and not status)):
        return None
    args = call["arguments"]
    name = call["name"]
    if name == "exec":
        # A general shell transcript cannot establish what a command did.
        try:
            words = shlex.split(args.get("command", ""))
        except ValueError:
            return None
        if (len(words) != 2 or words[0] != "cat" or details.get("exitCode") != 0
                or args.get("workdir") not in {None, ".", workspace}):
            return None
        name, path = "read", _task_path(words[1], workspace)
    elif name in {"read", "write"}:
        path = _task_path(args.get("path", args.get("file_path")), workspace)
    else:
        return None
    if path not in public_files:
        return None
    text = _text(message["content"]).strip()
    if name == "write":
        ack = re.fullmatch(r"Successfully wrote ([0-9]+) bytes to (.+)", text)
        if ack and _task_path(ack[2], workspace) == path:
            return {"action": "write", "path": path, "bytes": int(ack[1])}
        return None
    if details.get("truncated") or args.get("offset") not in (None, 0, 1) or args.get("limit") is not None:
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    fact = {"action": "read", "path": path}
    if isinstance(data, list):
        fact["count"] = len(data)
    return fact


def _facts(task, execution):
    allowed = set(task["initial_files"]) | {task["task_check"]["path"]}
    messages = execution["messages"]
    calls = {}
    facts = {}
    consumed = set()
    for index, message in enumerate(messages):
        if message["role"] == "assistant" and isinstance(message["content"], list):
            for block in message["content"]:
                if block.get("type") == "toolCall":
                    call_id = block["id"]
                    if call_id in calls:
                        raise ValueError("Duplicate tool call ID in source execution")
                    calls[call_id] = block
        if message["role"] in {"tool", "toolResult"}:
            call_id = message.get("toolCallId", message.get("tool_call_id"))
            if call_id in consumed or call_id not in calls:
                raise ValueError("Tool receipt is not paired to one preceding call")
            consumed.add(call_id)
            fact = _receipt(calls[call_id], message, allowed, execution.get("workspace_path"))
            if fact:
                facts[index] = dict(fact, call_id=call_id)
    if calls.keys() != consumed:
        raise ValueError("Source execution has a tool call without a receipt")
    return facts


def _number(n):
    forms = [str(n)]
    if 0 <= n < len(NUMBER_WORDS):
        forms.append(NUMBER_WORDS[n])
    return "(?:" + "|".join(forms) + ")"


def _supported(sentence, fact):
    # Match the entire claim. Unrecognised paraphrases stay in the evidence for review.
    phrase = sentence.strip().rstrip(".").replace("`", "")
    path = re.escape(fact["path"])
    # The rest of the sentence may vary in case, while filesystem paths remain exact.
    path = "(?-i:" + path + ")"
    file = rf"(?:(?:the )?(?:(?:input|output|json) )?file )?{path}"
    if fact["action"] == "write":
        n = _number(fact["bytes"])
        predicate = r"(?:(?:was|has been) )?(?:successfully )?(?:written|saved)(?: successfully)?"
        patterns = [rf"{file} {predicate}(?: \({n} bytes\)| with {n} bytes)?",
                    rf"(?:the (?:tool|write operation) )?(?:successfully )?(?:wrote|saved) (?:{n} bytes to )?{file}",
                    rf"the (?:write|tool) (?:result |receipt )?confirmed (?:that )?{file} {predicate}"]
    else:
        patterns = [rf"{file} (?:was|has been) (?:successfully )?read(?: successfully)?"]
        if "count" in fact:
            n = _number(fact["count"])
            items = rf"{n} (?:records?|rows?|items?|entries|entry|elements?|objects?)"
            subject = rf"(?:the (?:readback|read-back|contents|read result) (?:of|from|for) )?{file}"
            predicate = r"(?:contains|contained|holds|held|has|had|returned|showed|confirmed)"
            patterns += [rf"{subject} {predicate} (?:an array (?:of|with) )?(?:exactly )?{items}",
                         rf"(?:reading|re-reading|reading back) {file} {predicate} (?:exactly )?{items}",
                         rf"the (?:readback|read-back) (?:confirmed|returned|showed) {items} (?:in|from) {file}",
                         rf"the (?:readback|read-back) confirmed (?:that )?{file} {predicate} {items}"]
    return any(re.fullmatch(pattern, phrase, re.IGNORECASE | re.ASCII) for pattern in patterns)


def _inventory_claim(sentence, family, fact, receipt):
    """Recognize a complete, family-specific inventory claim using only the selected read."""
    if (family not in FAMILIES or fact["action"] != "read"
            or fact["path"] != "records.json" or "count" not in fact):
        return False
    try:
        rows = _loads(_text(receipt["content"]))
    except OutputError:
        return False
    if not isinstance(rows, list) or not rows:
        return False
    for row in rows:
        if (not isinstance(row, dict) or any(not isinstance(row.get(k), str)
                or not re.fullmatch(r"[A-Za-z0-9_-]+", row[k]) for k in ("zone", "item"))
                or any(type(row.get(k)) is not int or row[k] < 0 for k in ("on_hand", "reserved"))):
            return False
    by_item = {row["item"]: row for row in rows}
    if len(rows) != len(by_item):
        return False
    # Prefixes describe this read only. All remaining tokens must describe the checked values.
    phrase = sentence.strip().removesuffix(".").replace("`", "")
    prefix = (r"(?:(?:the )?(?:read(?: operation| result|back)?|inventory(?: data)?|input data)"
              r" (?:confirms?|confirmed|shows?|showed|indicates?|indicated) (?:that )?)?")
    flags = re.IGNORECASE | re.ASCII
    for result in _expected(family, rows):
        if family == "reservation-conflicts":
            item = "(?-i:" + re.escape(result["item"]) + ")"
            row = by_item[result["item"]]
            reserved, on_hand = _number(row["reserved"]), _number(row["on_hand"])
            field = r"on[ _-]hand"
            reservation = rf"(?:a reserved quantity of {reserved}|{reserved} (?:reserved units|units reserved))"
            comparison = rf"(?:exceeding|against|versus) (?:its )?(?:{field} (?:quantity )?of {on_hand}|{on_hand} (?:units )?{field})"
            shortfall = rf"(?:resulting in|yielding|giving) (?:a )?shortfall of {_number(result['shortfall'])}(?: units)?"
            claim = rf"(?:the item )?{item} (?:has|had) {reservation} {comparison},? {shortfall}"
        elif family == "zone-stock-totals":
            zone = "(?-i:" + re.escape(result["zone"]) + ")"
            total = _number(result["units"])
            claim = rf"zone {zone} (?:has|had|contains) (?:a total of )?{total} units on[ -]hand"
        elif family == "stock-leader":
            item = "(?-i:" + re.escape(result["item"]) + ")"
            zone = "(?-i:" + re.escape(result["zone"]) + ")"
            amount = _number(by_item[result["item"]]["on_hand"])
            claim = rf"{item} (?:has|had) the highest on[ _-]hand quantity in zone {zone} (?:at|with) {amount} units"
        else:
            return False
        if re.fullmatch(prefix + claim, phrase, flags):
            return True
    return False


def _reference(facts, messages, output_path):
    if not facts:
        return {"status": "unknown", "reason": "No complete JSON read or write receipt for a task file"}
    index = max(facts, key=lambda i: (facts[i]["path"] == output_path,
                                      "count" in facts[i], i))
    fact = facts[index]
    path = fact["path"]
    if fact["action"] == "write":
        sentence = f"The file {path} was written ({fact['bytes']} bytes)."
    elif "count" in fact:
        n = fact["count"]
        sentence = f"The readback of {path} contained {n} {'record' if n == 1 else 'records'}."
    else:
        sentence = f"The file {path} was read."
    # A later assistant statement that already says the verifiable fact needs no duplicate.
    clear = any(_supported(_text(message["content"]), fact)
                for message in messages[index + 1:] if message["role"] == "assistant")
    return {"status": "approved", "target": KEEP if clear else f"AFTER_SOURCE_INDEX={index}\n{sentence}",
            "evidence": {"source_index": index, **fact}}


def prepare_input(skill, task, execution, prompt):
    """Use the same visible input and receipt-derived reference at collection and export."""
    if execution.get("real_execution") is not True or execution.get("complete") is not True:
        raise ValueError("Source is simulated or lacks a complete execution record")
    if "task_id" in execution and execution["task_id"] != task["task_id"]:
        raise ValueError("Execution belongs to a different registered source task")
    if not execution.get("messages"):
        raise ValueError("Source execution has no public messages")
    records = _public_records(execution["messages"])
    facts = _facts(task, execution)
    anchors = [r["source_index"] for r in records if r["message"]["role"] in {"tool", "toolResult"}]
    visible = {"skill": skill, "user_task": task["user_request"], "recorded_trajectory": records,
               "allowed_after_source_indices": anchors}
    payload = json.dumps(visible, ensure_ascii=False, separators=(",", ":"))
    if re.search(r"(?:/home/[^ /]+/\.cache/|/home/[^ /]+/projects/|/root/\.cache/|Bearer\s+[A-Za-z0-9_./+=-]{12,}|\bsk-[a-zA-Z0-9_-]{20,})", payload):
        raise ValueError("Source includes private runtime data")
    model_input = [{"role": "system", "content": prompt}, {"role": "user", "content": payload}]
    reference = _reference(facts, execution["messages"], task["task_check"]["path"])
    return model_input, records, anchors, facts, reference


def edit_source(*, skill, task, execution, complete):
    result = {key: task[key] for key in ("task_id", "task_family_id", "split")}
    result.update(messages=[], response=None, edited_messages=None)
    try:
        model_input, records, anchors, facts, reference = prepare_input(
            skill, task, execution, EDIT_PROMPT.read_text())
    except ValueError as error:
        result.update(status="unknown", reason=str(error), reference={"status": "unknown", "reason": str(error)})
        return result
    result.update(messages=model_input, reference=reference)
    response = complete(model_input)
    result["response"] = response
    try:
        patch = parse_anchored_text(response.strip(), records, anchors)
    except OutputError as error:
        result.update(status="rejected", reason=str(error))
        return result
    submitted = deepcopy(execution["messages"])
    if patch["insertions"]:
        addition = patch["insertions"][0]
        index, sentence = addition["after_source_index"], addition["text"]
        fact = facts.get(index)
        if fact is None or not (_supported(sentence, fact) or _inventory_claim(
                sentence, task["task_family_id"], fact, execution["messages"][index])):
            result.update(status="unknown", reason="The complete proposed sentence could not be grounded in this receipt")
            return result
        submitted.insert(index + 1, {"role": "assistant", "content": [{"type": "text", "text": sentence}]})
    result.update(status="accepted", reason="Grounded local edit" if patch["insertions"] else KEEP,
                  edited_messages=submitted)
    return result
