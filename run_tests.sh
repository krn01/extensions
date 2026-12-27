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
# Default 4, not 16: 16 workers start up to 16 throwaway stacks per run, the suite ran
# in up to four places at once, and on 26 December that overloaded AI90 (#101,
# krn01/openhands-factory#267). A stopgap: revisit at plan step 4.3
# (krn01/openhands-factory#245), when the suite runs only in CI under the runner's limits.
workers="${PYTEST_WORKERS:-4}"
if [ "$workers" -gt 0 ]; then xdist=(-n "$workers" --dist load); else xdist=(); fi
rc=0
uv run --quiet --group test python -m pytest -q "${xdist[@]}" --durations=25 tests || rc=$?
if [ "$rc" -eq 75 ]; then
  # tests/required_checks.py: a required check could not run; its NOT RUN lines are above.
  echo "NOT RUN: a required check in tests/ could not run (see the NOT RUN lines above); this suite is NOT a pass"
  exit 75
elif [ "$rc" -ne 0 ]; then
  exit "$rc"
fi
# Skills that keep their own tests import their scripts as top-level modules
# (`main`, `worker`), so each runs in a process of its own. They point
# FORGEJO_URL at a closed port, as tests/conftest.py does, so no test can reach
# a real Forgejo.
for suite in skills/*/tests; do
  echo "== pytest $suite"
  FORGEJO_URL=http://127.0.0.1:9 uv run --quiet --group test python -m pytest -q "$suite"
done
echo "all checks passed"
