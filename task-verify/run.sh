#!/usr/bin/env bash
# Convenience wrapper: run the model-output acceptance harness.
set -euo pipefail
cd "$(dirname "$0")/.."
BTOR="${BTOR:-build/bin/boolector}"
PY="${PYTHON:-python3}"
exec "$PY" task-verify/verify_model_output.py --btor "$BTOR" "$@"
