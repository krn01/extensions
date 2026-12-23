#!/usr/bin/env bash
# Tests for the krn01/extensions fork, the way the factory's acceptance station runs them:
# the Python test suite under tests/ with the project's pinned environment. Needs `uv`.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
echo "== pytest tests/"
uv run --quiet --group test python -m pytest -q tests
# Skills that keep their own tests import their scripts as top-level modules
# (`main`, `worker`), so each runs in a process of its own. They point
# FORGEJO_URL at a closed port, as tests/conftest.py does, so no test can reach
# a real Forgejo.
for suite in skills/*/tests; do
  echo "== pytest $suite"
  FORGEJO_URL=http://127.0.0.1:9 uv run --quiet --group test python -m pytest -q "$suite"
done
echo "all checks passed"
