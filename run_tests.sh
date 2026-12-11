#!/usr/bin/env bash
# Tests for the krn01/extensions fork, the way the factory's acceptance station runs them:
# the Python test suite under tests/ with the project's pinned environment. Needs `uv`.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
echo "== pytest tests/"
uv run --quiet --group test python -m pytest -q tests
echo "all checks passed"
