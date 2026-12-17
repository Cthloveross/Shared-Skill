"""Native runtime evidence and grading checks."""

import json

from experiments.RL.editor.runtime_v2 import GRADER


def test_tool_image_is_recoverable_outside_the_text_projection(tmp_path):
    from experiments.RL.common.native import public_archive, public_messages

    path = tmp_path / "chat.jsonl"
    text = {"type": "text", "text": "Read image file [image/png]"}
    image = {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="}
    reply = {"role": "toolResult", "toolCallId": "read-1", "content": [text, image]}
    path.write_text('{"type":"session"}\n' + json.dumps({"message": reply}) + "\n")

    archive = public_archive(path)
    assert archive["messages"] == public_messages(path) == [{**reply, "content": [text]}]
    ref, = archive["image_references"]
    assert ref == {"source_line": 2, "content_index": 1, "message_index": 0, "mime_type": "image/png"}
    original = json.loads(path.read_text().splitlines()[ref["source_line"] - 1])
    assert original["message"]["content"][ref["content_index"]] == image


def test_python_behavior_rejects_input_mutation_and_reused_result_list(tmp_path):
    namespace = {}
    exec(GRADER, namespace)
    root = tmp_path
    (root / "gt").mkdir()
    (root / "filter.py").write_text(
        "def select(rows):\n"
        "    rows[:] = [row for row in rows if row > 1]\n"
        "    return rows\n"
    )
    policy = {
        "files": [],
        "python_behavior": [{
            "module": "filter.py", "function": "select",
            "cases": [{"args": [[1, 2]], "kwargs": {}, "expected": [2]}],
            "preserve_inputs": True, "fresh_list": True,
        }],
    }
    (root / "gt/check.json").write_text(json.dumps(policy))
    assert namespace["grade"](transcript=[], workspace_path=root)["overall_score"] == 0
    (root / "filter.py").write_text(
        "def select(rows):\n"
        "    return [row for row in rows if row > 1]\n"
    )
    assert namespace["grade"](transcript=[], workspace_path=root)["overall_score"] == 1


def test_grader_preserves_runtime_http_audit_hook():
    observations = []

    def runtime_audit(kind, url, *, status):
        observations.append((kind, url, status))

    namespace = {"_audit": runtime_audit}
    exec(GRADER, namespace)
    namespace["_audit"]("mock_api", "http://localhost:9100/gmail/audit", status=200)
    assert observations == [("mock_api", "http://localhost:9100/gmail/audit", 200)]
