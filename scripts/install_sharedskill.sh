#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)"
PYTHON_BIN="${PYTHON_BIN:-python3}"
ENTRY="${0##*/}"
INSTALLER="${ENTRY%.sh}"
TARGET=client
# The server installation command is a symlink to this script.
if [[ "$ENTRY" == install_sharedskill_server.sh ]]; then
  TARGET=server
  VENV_DIR="${SHAREDSKILL_SERVER_VENV_DIR:-$ROOT_DIR/.venv-server}"
  INSTALL_EXTRAS=server
else
  VENV_DIR="${SHAREDSKILL_VENV_DIR:-$ROOT_DIR/.venv}"
  INSTALL_EXTRAS="${SHAREDSKILL_INSTALL_EXTRAS:-evolve,sharing,server}"
fi
RUN_SETUP=0
RUN_START=0
RUN_HELP=0

usage() {
  if [[ "$TARGET" == server ]]; then
    cat <<EOF
Usage: $ENTRY [--venv-dir PATH] [--python BIN] [--run-help]

Install the evolve server from this checkout with pip install -e ".[server]".
The agent engine also requires the OpenClaw binary (npm install -g openclaw).
EOF
  else
    cat <<EOF
Usage: $ENTRY [--venv-dir PATH] [--python BIN] [--extras LIST] [--run-setup] [--run-start]

Install the client from this checkout with pip install -e ".[evolve,sharing,server]".

Examples:
  bash scripts/$ENTRY --venv-dir ~/.venvs/sharedskill --run-setup
  bash scripts/$ENTRY --extras all --run-setup --run-start
EOF
  fi
}

while (( $# )); do
  case "$TARGET:$1" in
    *:--venv-dir)
      VENV_DIR="$2"
      shift 2 ;;
    *:--python)
      PYTHON_BIN="$2"
      shift 2 ;;
    client:--extras)
      INSTALL_EXTRAS="$2"
      shift 2 ;;
    client:--run-setup)
      RUN_SETUP=1
      shift ;;
    client:--run-start)
      RUN_START=1
      shift ;;
    server:--run-help)
      RUN_HELP=1
      shift ;;
    *:-h|*:--help)
      usage
      exit 0 ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 2 ;;
  esac
done

if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  echo "Python executable not found: $PYTHON_BIN" >&2
  exit 1
fi

echo "[$INSTALLER] repo root: $ROOT_DIR"
echo "[$INSTALLER] python: $PYTHON_BIN"
echo "[$INSTALLER] venv: $VENV_DIR"
echo "[$INSTALLER] extras: $INSTALL_EXTRAS"

cd "$ROOT_DIR"
"$PYTHON_BIN" -m venv "$VENV_DIR"
# shellcheck disable=SC1090
source "$VENV_DIR/bin/activate"
python -m pip install -U pip
python -m pip install -e ".[$INSTALL_EXTRAS]"

echo "[$INSTALLER] install complete"
echo "  source \"$VENV_DIR/bin/activate\""
if [[ "$TARGET" == server ]]; then
  echo "  sharedskill-evolve-server --help"
  echo "  sharedskill-evolve-server --port 8787 --interval 300"
  echo "  sharedskill-evolve-server --engine agent --help   # requires openclaw installed separately"
else
  echo "  sharedskill setup"
  echo "  sharedskill start"
fi

if (( RUN_SETUP )); then
  sharedskill setup
fi
if (( RUN_START )); then
  sharedskill start
fi
if (( RUN_HELP )); then
  sharedskill-evolve-server --help
  if command -v openclaw >/dev/null 2>&1; then
    sharedskill-evolve-server --engine agent --help
  else
    echo "[$INSTALLER] skipping agent help: openclaw is not installed"
  fi
fi
