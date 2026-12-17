"""Record an ordinary local task result without changing its behavior verdict."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath

from experiments.RL.legacy.output import _loads


def check_task_result(workspace, spec):
    """Compare a frozen JSON deliverable; this is not the target-behavior gate."""
    evidence = {}
    result = lambda status, reason: {"status": status, "reason": reason, "evidence": evidence}
    try:
        if (not isinstance(spec, dict) or set(spec) != {"kind", "path", "expected"}
                or spec["kind"] != "json-equals"):
            return result("unknown", "Unsupported ordinary-task result contract")
        relative = spec["path"]
        if (not isinstance(relative, str) or not relative
                or PurePosixPath(relative).is_absolute()
                or PurePosixPath(relative).as_posix() != relative
                or ".." in PurePosixPath(relative).parts):
            return result("unknown", "Task result must stay inside its workspace")
        root = Path(workspace).absolute()
        target = root / relative
        if any(path.is_symlink() for path in (target, *target.parents)):
            return result("unknown", "Symlink in task result evidence")
        if not root.is_dir():
            return result("unknown", "Ordinary-task workspace is missing")
        evidence["path"] = relative
        if not target.exists():
            return result("fail", "Requested task deliverable is missing")
        if not target.is_file():
            return result("fail", "Requested task deliverable is not a file")
        raw = target.read_bytes()
        evidence.update(sha256=hashlib.sha256(raw).hexdigest(), bytes=len(raw))
        try:
            actual = _loads(raw)
        except (ValueError, UnicodeError):
            return result("fail", "Requested task deliverable is not valid JSON")
        canonical = lambda value: json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
        evidence["actual"] = actual
        matched = canonical(actual) == canonical(spec["expected"])
        return result("pass" if matched else "fail",
                      "Task deliverable matches the expected result" if matched
                      else "Task deliverable differs from the expected result")
    except (OSError, ValueError, TypeError) as error:
        return result("unknown", "Task result could not be observed: " + str(error))
