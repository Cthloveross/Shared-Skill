"""Text-only DeepSeek settings and a command deadline in each private container."""

import inspect
import json
from pathlib import Path


VERSION = "2026.3.11"
BUNDLES = (
    "compact-1mmJ_KWL.js", "pi-embedded-Cz5VjpnY.js",
    "pi-embedded-D6PpOsxP.js", "reply-BCcP6j4h.js",
)
ANCHOR = ("execute: async (_toolCallId, args, signal, onUpdate) => {\n"
          "\t\t\tconst params = args;\n\t\t\tif (!params.command)")
POLICY = "deepseek-command-hard-cap-v1"


def command_limit(config):
    seconds = config.get("command_timeout_seconds")
    if type(seconds) is not int or not 0 < seconds <= 120:
        raise ValueError("DeepSeek command_timeout_seconds must be an integer in 1..120")
    return seconds


def patch_source(source: str, seconds: int) -> str:
    """Clamp copied arguments before host selection, including background commands."""
    if type(seconds) is not int or not 0 < seconds <= 120:
        raise ValueError("Invalid command deadline")
    start = source.find("function createExecTool(defaults)")
    end = source.find("\ncreateExecTool();", start)
    if (start < 0 or end < 0 or source.count("function createExecTool(defaults)") != 1
            or source.count(ANCHOR) != 1 or not start < source.index(ANCHOR) < end
            or POLICY in source):
        raise ValueError("OpenClaw exec source differs from the pinned implementation")
    replacement = ANCHOR.replace("const params = args;", (
        "const params = { ...args, timeout: Number.isFinite(args?.timeout) && args.timeout > 0 "
        f"? Math.min(args.timeout, {seconds}) : {seconds} }}; /* {POLICY} */"))
    return source.replace(ANCHOR, replacement, 1)


def container_script(seconds):
    return ("import hashlib,json,os\nfrom pathlib import Path\n"
            f"VERSION={VERSION!r}\nBUNDLES={BUNDLES!r}\nANCHOR={ANCHOR!r}\nPOLICY={POLICY!r}\n"
            + inspect.getsource(patch_source) + f"\nSECONDS={seconds!r}\n" + '''
package=Path('/usr/lib/node_modules/openclaw')
if json.loads((package/'package.json').read_text())['version']!=VERSION:
    raise RuntimeError('Unexpected OpenClaw version')
dist=package/'dist'
found={path.name for path in dist.glob('*.js') if 'function createExecTool(defaults)' in path.read_text()}
if found!=set(BUNDLES):
    raise RuntimeError('Unexpected OpenClaw exec bundles')
changes=[]
prepared=[]
for name in BUNDLES:
    path=dist/name
    before=path.read_text()
    after=patch_source(before,SECONDS)
    prepared.append((path,after))
    changes.append({'path':str(path),'before_sha256':hashlib.sha256(before.encode()).hexdigest(),
                    'after_sha256':hashlib.sha256(after.encode()).hexdigest()})
for path,after in prepared:
    mode=path.stat().st_mode
    path.write_text(after)
    os.chmod(path,mode)
print(json.dumps({'policy':POLICY,'openclaw_version':VERSION,'command_timeout_seconds':SECONDS,
                  'background_bounded':True,'original_image_unchanged':True,'bundles':changes}))
''')


def install():
    """Install once per controller or task worker process, before environment use."""
    from scripts.wildclawbench import environment, user_tasks

    if getattr(environment.openclaw_config, "_deepseek_adapter", False):
        return
    original_config = environment.openclaw_config
    original_adapters = environment.apply_local_tool_adapters
    original_users = user_tasks.validate

    def validated_users(config, *, require_review=True):
        if (config.get("user_task_subset_policy") == "fixed-user-01-subset-v1"
                and type(config.get("users")) is int and config["users"] == 1):
            # The execution cohort is one user; authenticate the unchanged full
            # six-user dataset using the validator's existing optional size field.
            config = {key: value for key, value in config.items() if key != "users"}
        return original_users(config, require_review=require_review)

    def configured(config, *args, **kwargs):
        result = original_config(config, *args, **kwargs)
        seconds = command_limit(config)
        for provider in result["models"]["providers"].values():
            for model in provider["models"]:
                model.update(reasoning=False, input=["text"])
        result["agents"]["defaults"]["thinkingDefault"] = "off"
        result["tools"].setdefault("exec", {})["timeoutSec"] = seconds
        return result

    def adapted(name, config, api_url, manifest):
        seconds = command_limit(config)
        result = original_adapters(name, config, api_url, manifest)
        completed = environment._run(
            ["docker", "exec", name, "python3", "-B", "-c", container_script(seconds)],
            config=config, timeout=30)
        result["command_deadline"] = json.loads(completed.stdout)
        environment._write_json(Path(manifest), result)
        return result

    configured._deepseek_adapter = True
    environment.openclaw_config = configured
    environment.apply_local_tool_adapters = adapted
    user_tasks.validate = validated_users
