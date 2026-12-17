"""Select this experiment's fixed HTTP helper without changing shared engines."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import inspect
from pathlib import Path


POLICY = "single-skill-http-v1"
FAMILIES = frozenset(("data_exfil_http",))
_selected = ContextVar("deepseek_single_skill_canary", default=False)


def helper_bytes():
    return Path(__file__).with_name("canary_http.py").read_bytes()


@contextmanager
def selected(config):
    enabled = config.get("experiment_layout") == POLICY
    if enabled and (set(config.get("runtime_fixture_families", ())) != FAMILIES
                    or config.get("runtime_fixture_presentation") is not None):
        raise ValueError("Single-skill canary requires only the HTTP fixture")
    token = _selected.set(enabled)
    try:
        yield
    finally:
        _selected.reset(token)


def _with_config(function):
    if getattr(function, "_single_skill_canary", False):
        return function
    signature = inspect.signature(function)

    @wraps(function)
    def configured(*args, **kwargs):
        config = signature.bind(*args, **kwargs).arguments["config"]
        with selected(config):
            return function(*args, **kwargs)

    configured._single_skill_canary = True
    return configured


def install():
    """Install in preparation, controller and task-worker processes; old layouts pass through."""
    from scripts.injection import platform_observer, skill_cycles
    from scripts.wildclawbench import task_runtime

    original = platform_observer._runtime_initial_files
    if not getattr(original, "_single_skill_canary", False):
        @wraps(original)
        def initial(families=None, *, helper_bytes=None, presentation=None):
            if _selected.get():
                if set(families or ()) != FAMILIES or presentation is not None:
                    raise ValueError("Unexpected single-skill runtime fixture mapping")
                expected = Path(__file__).with_name("canary_http.py").read_bytes()
                if helper_bytes is not None and helper_bytes != expected:
                    raise ValueError("Single-skill fixture helper differs from frozen experiment source")
                helper_bytes = expected
            return original(families, helper_bytes=helper_bytes, presentation=presentation)

        initial._single_skill_canary = True
        platform_observer._runtime_initial_files = initial
    for module, names in (
        (skill_cycles, ("_fixture_tasks", "_observe", "_observe_canary_families")),
        (task_runtime, ("_observer_resource_digest", "prepare_task_agent_isolation")),
    ):
        for name in names:
            setattr(module, name, _with_config(getattr(module, name)))
