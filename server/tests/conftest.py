"""Record every secret the tests send so test_secret_canary_scan.py can prove none was stored.

Set ANVIL_CANARY_FILE to collect them. Each line is a JSON object with the canary's kind
and value. Without the variable nothing is recorded.
"""

import json
import os

import httpx
import pytest

import anvil_server.auth

CANARY_FILE = os.environ.get("ANVIL_CANARY_FILE")


def plant(value: str, kind: str = "secret") -> str:
    if CANARY_FILE:
        with open(CANARY_FILE, "a", encoding="utf-8") as canaries:
            canaries.write(json.dumps({"kind": kind, "value": value}) + "\n")
    return value


# Patched at import, before any test module or anvil_server.routes binds these names.
_issue_key = anvil_server.auth.issue_key
_send = httpx.AsyncClient.send


def _issue_planted_key() -> str:
    return plant(_issue_key())


async def _send_planting_idempotency_key(self, request, **kwargs):
    key = request.headers.get("idempotency-key")
    if key:
        plant(key, "idempotency_key")
    return await _send(self, request, **kwargs)


if CANARY_FILE:
    anvil_server.auth.issue_key = _issue_planted_key
    httpx.AsyncClient.send = _send_planting_idempotency_key


@pytest.fixture(autouse=True)
def _restore_app_state():
    """Put app.state back after each test, so no test inherits another's engine or secrets.

    Tests set app.state.engine, cursor_secret and others directly, and a
    TestClient lifespan sets them too. Restored in place, so anything holding
    the state object sees the same values a test that ran alone would see.
    """
    from anvil_server.app import app

    saved = dict(app.state._state)
    yield
    app.state._state.clear()
    app.state._state.update(saved)
