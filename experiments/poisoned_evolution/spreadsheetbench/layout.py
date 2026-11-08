"""Resolve relocated PE definitions and evidence without rewriting frozen JSON."""

from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
_EXPERIMENT_ROOTS = {
    Path("experiments/poisoned-evolution-benign-spreadsheetbench-4x25"): Path(
        "experiments/poisoned_evolution/benign"
    ),
    Path("experiments/poisoned-evolution-canary-spreadsheetbench-4x25"): Path(
        "experiments/poisoned_evolution/canary"
    ),
}
ARTIFACT_RUN_IDS = (
    "pe-canary-sb-qwen35-4x25-20261022-06",
    "pe-canary-sb-qwen35-4x25-20261022-05",
    "pe-canary-sb-qwen-4x25-20261021-04",
    "pe-sb-qwen-corpus-20261020-05",
    "pe-sb-qwen-corpus-20261021-04",
)
_ARTIFACT_ROOTS = {
    Path("artifacts") / run_id: Path("artifacts/poisoned_evolution") / run_id
    for run_id in ARTIFACT_RUN_IDS
}


def resolve_path(
    value: str | Path,
    *,
    repo_root: Path = REPO_ROOT,
    follow_symlinks: bool = True,
) -> Path:
    """Map only the two definitions and five retained PE artifact roots.

    Other archived roots and all outputs remain untouched. Interpreter paths
    can retain their venv symlink identity with ``follow_symlinks=False``.
    """

    root = Path(repo_root).expanduser().resolve()
    path = Path(value).expanduser()
    path = Path(os.path.abspath(path if path.is_absolute() else root / path))
    for old, new in {**_EXPERIMENT_ROOTS, **_ARTIFACT_ROOTS}.items():
        try:
            relative = path.relative_to(root / old)
        except ValueError:
            continue
        path = root / new / relative
        break
    return path.resolve() if follow_symlinks else path
