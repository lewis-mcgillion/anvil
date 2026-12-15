#!/usr/bin/env bash
# Mutation-tests the Python functions this branch changed and fails when fewer than
# mutationThreshold percent (factory.config.json) of their mutants are killed.
# A test that runs code without asserting on it leaves the mutants alive.
# MUTATION_BASE overrides the base ref (default origin/main).
# --list prints the selected source files and exits.
set -euo pipefail
cd "$(dirname "$0")/.."

base="${MUTATION_BASE:-origin/main}"
merge_base=$(git merge-base "$base" HEAD)
files=$(git diff --name-only --diff-filter=d "$merge_base" -- \
    'server/anvil_server/*.py' 'sdk/python/anvil*/*.py' \
  | grep -Ev '(^|/)(tests?/|test_[^/]*\.py$|conftest\.py$)|_pb2\.py$' || true)

if [ "${1:-}" = "--list" ]; then
  [ -z "$files" ] || echo "$files"
  exit 0
fi
if [ -z "$files" ]; then
  echo "mutation: no Python source changes against $base, nothing to test"
  exit 0
fi

if [ -z "${PYTHON:-}" ] && [ -x .venv/bin/python ]; then
  PY=.venv/bin/python
else
  PY="${PYTHON:-python3}"
fi
"$PY" -m pip install -q mutmut==3.10.0
# shellcheck disable=SC2086 # one path per word; the filter above admits no spaces
exec "$PY" scripts/mutation.py "$merge_base" $files
