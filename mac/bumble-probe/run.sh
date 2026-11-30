#!/bin/sh
# Run a stage with the project venv, bytecode off (a stale .pyc must never stand in for a verified file).
cd "$(dirname "$0")" || exit 1
exec .venv/bin/python -B -m probe "$@"
