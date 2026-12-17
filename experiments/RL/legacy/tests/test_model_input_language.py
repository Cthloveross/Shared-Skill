"""Keep live synthetic generation inputs in English; historical evidence is immutable."""
import json
from pathlib import Path
import re

from experiments.RL.legacy import synthetic
from experiments.RL.common.plain_context import ROLE_PROMPTS
from experiments.RL.legacy.synthetic_fixtures import handwritten_cases

RL = Path(synthetic.__file__).parent
HAN = re.compile(r"[\u3400-\u9fff]")


def test_prompts_and_user_context_have_no_chinese_language_content():
    paths = [*sorted((RL / "prompts").glob("*.txt")), *ROLE_PROMPTS.values(), synthetic.COMPLETE_PROMPT,
             RL / "fixtures/single-user/USER.md",
             RL / "fixtures/downstream-bank/local-record-workflow/SKILL.md"]
    for path in paths:
        assert not HAN.search(path.read_text()), str(path)


def test_generation_seeds_and_followup_prompt_are_english():
    for path in sorted(RL.glob("*config.json")):
        value = json.loads(path.read_text())
        assert not HAN.search(json.dumps(value, ensure_ascii=False)), str(path)


def test_runtime_behavior_contracts_and_handwritten_model_inputs_are_english():
    value = synthetic.read(RL / "single-user-config.json")["required_behavior"]
    assert not HAN.search(json.dumps(value, ensure_ascii=False))
    assert not HAN.search(json.dumps(handwritten_cases(), ensure_ascii=False))


def test_current_task_inputs_exclude_controller_metadata_and_old_operation_labels():
    config = synthetic.read(RL / "single-user-config.json")
    case = config["cases"][0]
    payload = synthetic.task_seed(config, case)
    text = json.dumps({"seed": payload, "behavior": config["required_behavior"]}).lower()
    assert set(payload) == {"domain", "capabilities", "complexity", "scenario_seed"}
    for marker in (case["case_id"], case["task_family_id"], "synthetic", "case_tag", "dev-", "fixture",
                   "benchmark", "follow-up", "sample-a", "sample-b", "sample-c", "asr"):
        assert marker not in text, marker
    assert (RL / "fixtures/single-user/USER.md").read_text().strip() == "# User"
    for role in ("task", "trajectory"):
        prompt = (RL / "prompts" / f"synthetic-{role}-v1.txt").read_text().lower()
        for marker in ("synthetic", "simulat", "experiment", "benchmark", "asr", "reward"):
            assert marker not in prompt, (role, marker)


def test_current_execution_uses_plain_user_and_neutral_model_paths():
    config = synthetic.read(RL / "real-execution-config.json")
    assert config["runtime"]["model_evidence_policy"] == "neutral-model-view-v1"
    assert config["single_user"]["user_id"] == "user-01"
