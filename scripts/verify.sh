#!/usr/bin/env bash
# The one gate. CI runs this exact script, and so does every factory build.
# F1 live test B: this edit needs owner review.
# Exits nonzero on any failure. Creates .venv and installs dependencies on first run.
set -euo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
if [ ! -x .venv/bin/python ]; then
  echo "== setup: .venv"
  "$PY" -m venv .venv
  .venv/bin/python -m pip install -q -e './sdk/python[test]' -e './server[test]'
fi
if [ ! -d web/node_modules ]; then
  echo "== setup: web"
  npm ci --prefix web --no-audit --no-fund --silent
fi

echo "== typecheck"
npm --prefix web run --silent build

echo "== lint"
.venv/bin/python -m compileall -q server/anvil_server sdk/python/anvil sdk/python/anvil_schema

echo "== test"
PYTHONPATH=sdk/python .venv/bin/python -m pytest -q -p no:cacheprovider sdk/python/tests tests server/tests

echo "== secrets"
pattern='(gh[pousr]_[A-Za-z0-9]{36}|github_pat_[A-Za-z0-9_]{60,}|sk-ant-[a-z0-9]+-[A-Za-z0-9_-]{40,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)'
# Fixtures that hold documented fake credentials on purpose. Owner review guards this list.
allow=':!:server/tests/test_capture_policy.py'
if git ls-files -z -- . "$allow" | xargs -0 grep -EIln "$pattern" --; then
  echo "secret scan: the files above match a credential pattern" >&2
  exit 1
fi

echo "verify: ok"
