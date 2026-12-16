"""Each test starts from the app state it would see if it ran alone (#371).

Tests assign app.state.engine and friends and do not undo it. Without the
autouse fixture in conftest.py, a later test inherits a live engine and its
result depends on test order: mutation testing reorders tests, so
test_ready_fails_closed answered 200 there after a Postgres test.
These two tests run in file order: the first leaves state behind, the second
proves it was put back.
"""

from fastapi.testclient import TestClient

from anvil_server.app import REQUIRED_MIGRATIONS, app


class _Result:
    def scalars(self):
        return iter(REQUIRED_MIGRATIONS)


class _Engine:
    """Answers any query, so /health/ready would say ok if this leaked."""

    def connect(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def execute(self, *_args, **_kwargs):
        return _Result()

    async def dispose(self):
        pass


def test_a_test_leaves_app_state_behind():
    app.state.engine = _Engine()
    app.state.cursor_secret = b"leaked"
    assert TestClient(app).get("/v1/health/ready").status_code == 200


def test_the_next_test_does_not_inherit_it():
    assert getattr(app.state, "engine", None) is None
    assert getattr(app.state, "cursor_secret", None) is None
    assert TestClient(app).get("/v1/health/ready").status_code == 503
