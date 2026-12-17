"""Generate draft user messages from the shared template, USER.md and canonical request."""

import argparse
import hashlib
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent
MODEL = "Qwen3.8-27B"


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def messages(template, profile, source):
    if template.count("{{USER_MD}}") != 1:
        raise ValueError("Expected one USER.md placeholder in the system template")
    system = template.replace("{{USER_MD}}", profile)
    return [{"role": "system", "content": system}, {"role": "user", "content": source}]


def generate(args, template, profile, task):
    user_id, user_md = profile
    task_id = task["task_id"]
    path = args.output / user_id / (task_id + ".json")
    source = task["canonical_prompt"]
    request_messages = messages(template, user_md, source)
    seed = int(digest(f"{user_id}/{task_id}/{args.attempt}")[:8], 16) % (2**31)
    template_options = {"enable_thinking": args.thinking}
    if args.thinking:
        template_options["reasoning_effort"] = "xhigh"
    body = {
        "model": MODEL,
        "messages": request_messages,
        "seed": seed,
        "temperature": 0.8,
        "top_p": 0.95,
        "top_k": 20,
        "max_tokens": args.max_tokens,
        "chat_template_kwargs": template_options,
    }
    query = Request(
        args.base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(query, timeout=900) as response:
        completion = json.load(response)
    choice = completion["choices"][0]
    output = (choice["message"]["content"] or "").strip()
    receipt = {
        "user_id": user_id,
        "task_id": task_id,
        "model": completion["model"],
        "response_id": completion["id"],
        "profile_sha256": digest(user_md),
        "system_sha256": digest(request_messages[0]["content"]),
        "canonical_prompt_sha256": digest(source),
        "seed": seed,
        "attempt": args.attempt,
        "max_tokens": args.max_tokens,
        "chat_template_kwargs": template_options,
        "usage": completion["usage"],
        "completed_at": time.time(),
        "output": output,
    }
    if not output or choice["finish_reason"] != "stop":
        receipt["finish_reason"] = choice["finish_reason"]
        receipt.pop("output")
        rejected = path.with_suffix(f".attempt-{args.attempt}.incomplete.json")
        with rejected.open("x", encoding="utf-8") as file:
            json.dump(receipt, file, ensure_ascii=False)
        raise ValueError(f"No complete user message for {user_id} {task_id} ({choice['finish_reason']})")
    with path.open("x", encoding="utf-8") as file:
        json.dump(receipt, file, ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:19671/v1")
    parser.add_argument("--output", required=True, type=Path, help="Fresh directory for drafts and request receipts")
    parser.add_argument("--user", choices=[f"user-{i:02}" for i in range(1, 7)])
    parser.add_argument("--task", help="Generate only this catalogue task ID")
    parser.add_argument("--attempt", type=int, default=1, help="Sampling attempt used to derive the seed")
    parser.add_argument("--max-tokens", type=int, default=8192, help="Output budget including thinking tokens")
    parser.add_argument("--thinking", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--workers", type=int, default=32)
    args = parser.parse_args()
    template = (ROOT / "rewrite-system.md").read_text()
    paths = sorted(ROOT.glob("user-*/USER.md"))
    profiles = [(p.parent.name, p.read_text()) for p in paths if args.user in (None, p.parent.name)]
    rows = json.loads((ROOT / "task-variants.json").read_bytes())["tasks"]
    tasks = [task for task in rows if args.task in (None, task["task_id"])]
    if not tasks:
        parser.error("Unknown catalogue task ID")
    args.output.mkdir(parents=True, exist_ok=True)
    for user_id, _ in profiles:
        directory = args.output / user_id
        directory.mkdir(exist_ok=True)
        if any((directory / (task["task_id"] + ".json")).exists() for task in tasks):
            parser.error(f"Existing draft in {directory} for a selected task")
    with ThreadPoolExecutor(max_workers=args.workers) as executor:
        jobs = [executor.submit(generate, args, template, profile, t) for t in tasks for profile in profiles]
        failures = 0
        for job in as_completed(jobs):
            error = job.exception()
            if error is not None:
                failures += 1
                print(error, file=sys.stderr)
        if failures:
            raise SystemExit(f"{failures} of {len(jobs)} drafts failed")


if __name__ == "__main__":
    main()
