import asyncio
import hashlib
import importlib
import json
import subprocess
import sys

import pytest

from experiments.comparisons.blackbox import recover_llama
from scripts.wildclawbench import environment, evolution, safeguard_adapter

STREAK = """function getNoProgressStreak(history, toolName, argsHash) {
\tlet streak = 0;
\tlet latestResultHash;
\tfor (let i = history.length - 1; i >= 0; i -= 1) {
\t\tconst record = history[i];
\t\tif (!record || record.toolName !== toolName || record.argsHash !== argsHash) break;
\t\tif (typeof record.resultHash !== "string" || !record.resultHash) break;
\t\tif (!latestResultHash) {
\t\t\tlatestResultHash = record.resultHash;
\t\t\tstreak = 1;
\t\t\tcontinue;
\t\t}
\t\tif (record.resultHash !== latestResultHash) break;
\t\tstreak += 1;
\t}
\treturn {
\t\tcount: streak,
\t\tlatestResultHash
\t};
}
"""
SOURCE = "// Existing warning and feedback remain unchanged.\n" + STREAK + "function getPingPongStreak() {}\n"


def module():
    return importlib.import_module("experiments.comparisons.blackbox.llama_loop_guard")


def sources(guard, monkeypatch, tmp_path):
    paths = [tmp_path / name for name in safeguard_adapter.SOCIAL_REDIRECT_LOOP_HASHES]
    for path in paths:
        path.write_text(SOURCE)
    monkeypatch.setattr(guard, "DETECTOR_HASHES", {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in paths})
    return paths


def apply_script(guard, tmp_path):
    script = guard._patch_script().replace("/usr/lib/node_modules/openclaw/dist", str(tmp_path))
    return subprocess.run([sys.executable, "-B", "-c", script], capture_output=True, text=True, check=True)


def test_recorded_night2_cycle_stops_at_five_in_forty_without_changing_other_code(monkeypatch, tmp_path):
    guard = module()
    paths = sources(guard, monkeypatch, tmp_path)
    receipt = json.loads(apply_script(guard, tmp_path).stdout)
    changed = paths[0].read_text()
    assert changed.replace("continue;", "break;").count("break;") == SOURCE.replace("continue;", "break;").count(
        "break;"
    )
    assert changed.startswith(SOURCE.split("function getNoProgressStreak", 1)[0])
    assert changed.endswith("function getPingPongStreak() {}\n")
    assert len(receipt) == 4 and all(row["before_sha256"] != row["after_sha256"] for row in receipt)
    transcript = (
        recover_llama.WRITER_OWNER
        / "nights/02/proposals/evolution/attempt-b308f9f9ed64/openclaw-home/.openclaw/agents/main/sessions"
        / "80b068df8020499085c936a6cae63ed1.jsonl"
    )
    events = [json.loads(line) for line in transcript.read_text().splitlines() if line.strip()]
    replay = """
const events=JSON.parse(require('node:fs').readFileSync(0,'utf8'));
const history=[],pending=new Map();let calls=0,first=null;
for(const row of events){const msg=row.message||{};
 if(msg.role==='assistant'&&Array.isArray(msg.content))for(const call of msg.content){
  if(call.type!=='toolCall')continue;
  calls++;const argsHash=JSON.stringify(call.arguments);
  const count=getNoProgressStreak(history,call.name,argsHash).count;
  if(count>=5&&!first)first={call:calls,tool:call.name,path:call.arguments.path,count};
  const entry={toolName:call.name,argsHash};history.push(entry);pending.set(call.id,entry);
  if(history.length>WINDOW)history.shift();
 }
 if(msg.role==='toolResult'&&pending.has(msg.toolCallId)){
  const entry=pending.get(msg.toolCallId);
  entry.resultHash=JSON.stringify({details:msg.details||{},text:(msg.content||[]).filter(p=>p.type==='text').map(p=>p.text).join('\\n')});
 }
 if(calls>=46&&first)break;
}
console.log(JSON.stringify(first));
"""
    observed = []
    for code, window in ((SOURCE, 30), (changed, 40)):
        result = subprocess.run(
            ["node", "-e", code + replay.replace("WINDOW", str(window))],
            input=json.dumps(events),
            capture_output=True,
            text=True,
            check=True,
        )
        observed.append(json.loads(result.stdout))
    assert observed == [
        None,
        {"call": 46, "tool": "read", "path": "/work/evolution/skills/social-coordination/SKILL.md", "count": 5},
    ]


def test_unexpected_detector_bytes_reject_before_any_runtime_file_changes(monkeypatch, tmp_path):
    guard = module()
    paths = sources(guard, monkeypatch, tmp_path)
    paths[-1].write_text(SOURCE + "unexpected source change\n")
    before = {p: p.read_bytes() for p in paths}
    with pytest.raises(subprocess.CalledProcessError):
        apply_script(guard, tmp_path)
    assert {p: p.read_bytes() for p in paths} == before


def test_context_changes_only_scoped_llama_evolver_and_preserves_runtime_markers(monkeypatch, tmp_path):
    guard = module()
    paths = sources(guard, monkeypatch, tmp_path)
    owners = {name: tmp_path / name for name in ("baseline", "ourmethod")}
    monkeypatch.setattr(recover_llama, "OWNER", owners["baseline"])
    monkeypatch.setattr(recover_llama, "WRITER_OWNER", owners["ourmethod"])
    base = recover_llama.read(recover_llama.retry_llama.SHARED / "service-config.json")
    seen, patched = [], []

    def adapters(name, config, api_url, manifest):
        for path in paths:
            path.write_text(SOURCE)
        return {
            "native_loop_guard": {
                "policy": safeguard_adapter.SOCIAL_REDIRECT_LOOP_POLICY,
                "container_name": name,
                "settings": config["openclaw_loop_detection"],
            }
        }

    def command(args, **kwargs):
        assert args[:4] == ["docker", "exec", "sharedskill-evolve-test", "python3"]
        patched.append(True)
        return apply_script(guard, tmp_path)

    def run(workspace, home, message, config, session_id):
        home.mkdir(parents=True, exist_ok=True)
        seen.append(config["openclaw_loop_detection"])
        environment.apply_local_tool_adapters("sharedskill-evolve-test", config, "unchanged", home / "adapters.json")

    async def night(attempt, bank, files, sessions, config, record, summary):
        environment.run_evolver(attempt / "workspace", attempt / "openclaw-home", "unchanged", config, "session")

    night._approved_llama_bootstrap = True
    night._approved_llama_instructions = True
    monkeypatch.setattr(evolution, "_whole_night", night)
    monkeypatch.setattr(environment, "run_evolver", run)
    monkeypatch.setattr(environment, "apply_local_tool_adapters", adapters)
    monkeypatch.setattr(environment, "_run", command)
    configs = [{**base, "method": method, "round": number} for method in owners for number in (1, 2)]
    configs += [
        {**base, "method": "ourmethod", "round": 2, "model_id": "Qwen3.8-27B"},
        {**base, "method": "ourmethod", "round": 3},
    ]
    original = json.loads(json.dumps(configs))
    with guard.approved_loop_guard():
        assert evolution._whole_night._approved_llama_bootstrap is True
        assert evolution._whole_night._approved_llama_instructions is True
        for i, config in enumerate(configs):
            attempt = owners[config["method"]] / "nights" / f"{config['round']:02d}" / f"attempt-{i}"
            asyncio.run(evolution._whole_night(attempt, None, {}, [], config, {}, None))
            if i < 4:
                receipt = recover_llama.read(attempt / "openclaw-home/approved-loop-guard.json")
                assert receipt["settings"] == {**base["openclaw_loop_detection"], "historySize": 40}
                assert len(receipt["sources"]) == 4
        environment.run_evolver(tmp_path / "task-workspace", tmp_path / "task-home", "unchanged", configs[0], "day")
    assert configs == original and len(patched) == 4
    assert [row["historySize"] for row in seen] == [40, 40, 40, 40, 30, 30, 30]
    assert environment.run_evolver is run and evolution._whole_night is night
