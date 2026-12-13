#!/bin/bash
# Convenience wrapper for local development. CI runs the same suite via
# .github/workflows/tests.yml — this script exists so contributors can run
# it the same way without pushing.
#
#   tests/run_tests.sh           # newest Home Assistant
#   tests/run_tests.sh minimum   # the minimum in hacs.json
set -e

# Get the directory where this script is located (repo_root/tests)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(dirname "$SCRIPT_DIR")"

cd "$REPO_ROOT"

if command -v uv >/dev/null 2>&1; then
    UV=uv
else
    UV="$REPO_ROOT/.cache/test-tools/bin/uv"
    if [ ! -x "$UV" ]; then
        python3 -m venv "$REPO_ROOT/.cache/test-tools"
        "$REPO_ROOT/.cache/test-tools/bin/python" -m pip install uv
    fi
fi

release=latest
if [ "${1:-}" = "minimum" ]; then
    release=minimum
    shift
fi
versions="$(python3 scripts/ha_min_version.py ci-env "$release")"
eval "$versions"

"$UV" run --no-project --python "$python" \
    --with-requirements tests/requirements_ha.txt \
    --with "homeassistant==$version" \
    -- python -m pytest tests -v "$@"
