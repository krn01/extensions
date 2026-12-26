#!/usr/bin/env bash
# Tests for the krn01/extensions fork, the way the factory's acceptance station runs them:
# the Python test suite under tests/ with the project's pinned environment. Needs `uv`.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
export UV_CACHE_DIR="${UV_CACHE_DIR:-$HOME/.cache/uv}"
echo "== pytest tests/"
# The e2e tests spend their time waiting (scan loops, usage-limit resets), each in a
# throwaway Forgejo / Agent Server of its own, so they run across workers; every
# worker starts its own module-scoped Forgejo. PYTEST_WORKERS=0 runs serially.
workers="${PYTEST_WORKERS:-16}"
if [ "$workers" -gt 0 ]; then xdist=(-n "$workers" --dist load); else xdist=(); fi
uv run --quiet --group test python -m pytest -q "${xdist[@]}" --durations=25 tests
# Skills that keep their own tests import their scripts as top-level modules
# (`main`, `worker`), so each runs in a process of its own. They point
# FORGEJO_URL at a closed port, as tests/conftest.py does, so no test can reach
# a real Forgejo.
for suite in skills/*/tests; do
  echo "== pytest $suite"
  FORGEJO_URL=http://127.0.0.1:9 uv run --quiet --group test python -m pytest -q "$suite"
done
echo "all checks passed"
