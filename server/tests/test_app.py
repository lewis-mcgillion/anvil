import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from anvil_server.app import app


def test_chunked_request_body_limit():
    from httpx import ASGITransport, AsyncClient
    import asyncio

    async def check():
        async def chunks():
            for _ in range(5):
                yield b"x" * (1024 * 1024)

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/projects", content=chunks())
            assert response.status_code == 413
            assert response.json()["code"] == "payload_too_large"
            assert response.json()["request_id"] == response.headers["X-Request-ID"]

    asyncio.run(check())


def test_declared_oversized_body_rejected_before_handler():
    response = client.post("/v1/projects", content=b"x" * (5 * 1024 * 1024))
    assert response.status_code == 413
    assert response.json()["status"] == 413
    assert response.json()["request_id"] == response.headers["X-Request-ID"]


def test_archive_import_has_its_own_bounded_request_limit():
    from anvil_server.bundles import MAX_BUNDLE

    url = "/v1/projects/0199b167-0000-7000-8000-000000000011/imports:verified"
    allowed = client.post(url, content=b"x" * (8 * 1024 * 1024),
                          headers={"Authorization": "Bearer not-checked-by-the-limit"})
    assert allowed.status_code != 413
    from anvil_server.app import BodyLimitMiddleware
    import asyncio

    async def check_declared_size():
        messages = []

        async def downstream(scope, receive, send):
            raise AssertionError("oversized import reached handler")

        async def receive():
            raise AssertionError("oversized import body was read")

        async def send(message):
            messages.append(message)

        scope = {"type": "http", "path": url, "headers": [(b"content-length", str(MAX_BUNDLE * 2).encode())]}
        await BodyLimitMiddleware(downstream)(scope, receive, send)
        assert messages[0]["status"] == 413

    asyncio.run(check_declared_size())


client = TestClient(app)
PUBLISHED = Path(__file__).parents[2] / "api/openapi.yaml"


def test_live_health():
    response = client.get("/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"]


def test_ready_fails_closed():
    response = client.get("/v1/health/ready")
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"


def test_shutdown_disposes_database_engine(monkeypatch):
    import asyncio
    from importlib import import_module

    class Engine:
        disposals = 0

        async def dispose(self):
            self.disposals += 1

    engine = Engine()
    monkeypatch.setenv("ANVIL_DATABASE_URL", "postgresql+asyncpg://test/test")
    app_module = import_module("anvil_server.app")
    monkeypatch.setattr(app_module, "engine_for", lambda _: engine)

    async def check():
        async with app_module.lifespan(app):
            assert app.state.engine is engine
            assert engine.disposals == 0

    asyncio.run(check())
    assert engine.disposals == 1


def test_mutation_does_not_fake_success():
    response = client.post("/v1/projects", json={"name": "example"},
                           headers={"Authorization": "Bearer anv_example"})
    assert response.status_code == 501
    assert response.json()["code"] == "not_implemented"


class TestCreateProject:
    """Project creation over HTTP is not offered; the route must say so, behind authentication."""

    @pytest.mark.parametrize("headers", [{}, {"Authorization": "anv_example"},
                                         {"Authorization": "Basic dXNlcjpwYXNz"},
                                         {"Authorization": "Bearer"}])
    def test_a_request_without_a_bearer_credential_is_unauthenticated(self, headers):
        response = client.post("/v1/projects", json={"name": "p"}, headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"
        assert response.json()["code"] == "unauthenticated"

    @pytest.mark.parametrize("token", ["anv_example", "eyJhbGciOiJSUzI1NiJ9.e30.sig"])
    def test_a_bearer_credential_is_told_creation_is_not_available(self, token):
        response = client.post("/v1/projects", json={"name": "p"},
                               headers={"Authorization": f"bearer {token}"})
        assert response.status_code == 501
        assert response.headers["content-type"] == "application/problem+json"
        body = response.json()
        assert body["code"] == "not_implemented"
        assert body["code"] != "not_ready"
        assert "not available over HTTP" in body["detail"]

    def test_the_returned_statuses_are_published(self):
        operation = yaml.safe_load(PUBLISHED.read_text())["paths"]["/projects"]["post"]
        assert {"401", "501"} <= set(operation["responses"])

    def test_the_not_implemented_problem_is_published(self):
        published = yaml.safe_load(PUBLISHED.read_text())
        response = published["components"]["responses"]["NotImplemented"]
        assert response["content"]["application/problem+json"]["example"]["code"] == "not_implemented"
        assert "not_implemented" in published["components"]["schemas"]["Problem"]["properties"]["code"]["enum"]


def test_invalid_project_rejected():
    response = client.post("/v1/projects", json={"name": "example", "unknown": 1})
    assert response.status_code == 400


def test_python_capture_routes_are_published():
    paths = client.get("/openapi.json").json()["paths"]
    assert "/v1/projects/{project_id}/runs" in paths
    assert "/v1/projects/{project_id}/runs/{run_id}/events:batch" in paths
    assert "/v1/projects/{project_id}/recordings/{recording_id}/archive" in paths


def test_capture_without_credentials_is_rejected(monkeypatch):
    # Configured persistence, so the missing credentials are what is refused,
    # not the missing database. The engine is never reached.
    monkeypatch.setattr(app.state, "engine", object(), raising=False)
    response = client.post("/v1/projects/0199b167-0000-7000-8000-000000000011/runs",
                           json={"agent_name": "test", "adapter": "adk", "adapter_version": "1"})
    assert response.status_code == 401


def test_unscoped_run_list_is_rejected():
    response = client.get("/v1/runs")
    assert response.status_code == 400
    assert response.headers["content-type"] == "application/problem+json"


UNREACHABLE_DATABASE = "postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil"
PROJECT = "7b0c1a52-3f1e-4c55-9d1e-0a6f2f6f7a01"
RUN = "0b9d6a0e-2c1d-4d7e-8f3a-5e6b7c8d9e0f"
CSP = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'; sandbox"


def create_run(test_client):
    return test_client.post(f"/v1/projects/{PROJECT}/runs",
                            headers={"Authorization": "Bearer anv_doesnotexist",
                                     "Idempotency-Key": "key-00000001"},
                            json={"agent_name": "a", "adapter": "b", "adapter_version": "1"})


def assert_hardened_problem(response, status, code):
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["code"] == code
    assert body["status"] == status
    assert body["type"] == f"https://anvil.dev/problems/{code.replace('_', '-')}"
    assert response.headers["X-Request-ID"] == body["request_id"]
    assert response.headers["Content-Security-Policy"] == CSP
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"
    return body


def test_unreachable_database_on_capture_is_not_ready(monkeypatch):
    monkeypatch.setenv("ANVIL_DATABASE_URL", UNREACHABLE_DATABASE)
    with TestClient(app) as test_client:
        assert_hardened_problem(create_run(test_client), 503, "not_ready")


def test_unreachable_database_on_run_read_is_not_ready(monkeypatch):
    monkeypatch.setenv("ANVIL_DATABASE_URL", UNREACHABLE_DATABASE)
    with TestClient(app) as test_client:
        response = test_client.get(f"/v1/projects/{PROJECT}/runs/{RUN}",
                                   headers={"Authorization": "Bearer anv_doesnotexist"})
        assert_hardened_problem(response, 503, "not_ready")


def test_unhandled_fault_is_a_hardened_internal_problem_logged_once(monkeypatch, caplog):
    import logging

    import anvil_server.security

    class UndefinedTable(Exception):
        pass

    async def broken(*_args, **_kwargs):
        raise UndefinedTable('relation "api_keys" does not exist [SQL: SELECT scopes FROM api_keys]')

    class Engine:
        async def dispose(self):
            pass

    monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
    monkeypatch.setattr(anvil_server.security, "_api_key_scopes", broken)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        monkeypatch.setattr(app.state, "engine", Engine())
        caplog.set_level(logging.ERROR)
        response = create_run(test_client)
    body = assert_hardened_problem(response, 500, "internal")
    for leak in ("api_keys", "UndefinedTable", "SELECT"):
        assert leak not in body["detail"]
    records = [record for record in caplog.records
               if record.levelno >= logging.ERROR and body["request_id"] in record.getMessage()]
    assert len(records) == 1
    assert records[0].exc_info and records[0].exc_info[0] is UndefinedTable


def test_only_an_unreachable_database_is_not_ready():
    from sqlalchemy.exc import InterfaceError, ProgrammingError

    from anvil_server.app import database_unreachable

    refused = ConnectionRefusedError(111, "Connect call failed")
    assert database_unreachable(refused)
    assert database_unreachable(InterfaceError("SELECT 1", {}, refused))
    try:
        try:
            raise refused
        except OSError as cause:
            raise RuntimeError("wrapped") from cause
    except RuntimeError as wrapped:
        assert database_unreachable(wrapped)
    assert not database_unreachable(ProgrammingError("SELECT 1", {}, Exception("UndefinedTable")))
    assert not database_unreachable(FileNotFoundError("missing"))
    assert not database_unreachable(RuntimeError("bug"))


def test_successful_responses_are_unchanged_without_a_database(monkeypatch):
    monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
    with TestClient(app) as test_client:
        response = test_client.get("/v1/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers["X-Request-ID"]
    assert response.headers["Content-Security-Policy"] == CSP


def _limited(path, headers, declared=None, body=b""):
    """Run BodyLimitMiddleware alone; returns (status or None, bytes read, reached handler)."""
    import asyncio
    from anvil_server.app import BodyLimitMiddleware

    async def run():
        sent, read, reached = [], [0], [False]

        async def downstream(scope, receive, send):
            reached[0] = True
            while (message := await receive())["more_body"]:
                pass

        chunk = 1024 * 1024
        pieces = [body[index:index + chunk] for index in range(0, len(body), chunk)] or [b""]

        async def receive():
            piece = pieces.pop(0)
            read[0] += len(piece)
            return {"type": "http.request", "body": piece, "more_body": bool(pieces)}

        async def send(message):
            sent.append(message)

        raw = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
        if declared is not None:
            raw.append((b"content-length", str(declared).encode()))
        await BodyLimitMiddleware(downstream)({"type": "http", "path": path, "headers": raw},
                                              receive, send)
        status = sent[0]["status"] if sent else None
        return status, read[0], reached[0]

    return asyncio.run(run())


IMPORT = "/v1/projects/0199b167-0000-7000-8000-000000000011/imports:verified"
BEARER = {"Authorization": "Bearer some-key"}


def test_an_unauthenticated_import_gets_only_the_default_body_allowance():
    status, read, reached = _limited(IMPORT, {}, declared=80 * 1024 * 1024)
    assert (status, read, reached) == (413, 0, False)
    status, read, reached = _limited(IMPORT, {}, body=b"x" * (6 * 1024 * 1024))
    assert (status, reached) == (413, False)
    assert read <= 5 * 1024 * 1024


@pytest.mark.parametrize("authorization", ["", "Bearer", "Bearer ", "Basic abc", "bearer"])
def test_an_import_without_a_bearer_credential_is_held_to_the_default(authorization):
    status, _, reached = _limited(IMPORT, {"Authorization": authorization},
                                  declared=5 * 1024 * 1024)
    assert (status, reached) == (413, False)


@pytest.mark.parametrize("path", [
    "/v1/nonexistent/imports:verified",
    "/v1/projects/not-a-uuid/imports:verified",
    "/v1/projects/0199b167-0000-7000-8000-000000000011/runs/imports:verified",
    "/imports:verified",
    IMPORT + "/extra",
])
def test_only_the_real_import_route_gets_the_import_allowance(path):
    status, _, reached = _limited(path, BEARER, declared=5 * 1024 * 1024)
    assert (status, reached) == (413, False)


@pytest.mark.parametrize("authorization", ["Bearer some-key", "bearer some-key", "BEARER k"])
def test_an_authenticated_import_keeps_its_large_allowance(authorization):
    status, read, reached = _limited(IMPORT, {"Authorization": authorization},
                                     body=b"x" * (14 * 1024 * 1024))
    assert (status, read, reached) == (None, 14 * 1024 * 1024, True)


class TestUnroutedRequests:
    """Unknown paths and methods answer with the same problem document as every other error."""

    DELETIONS = "/v1/projects/0199b167-0000-7000-8000-000000000011/deletions"

    def test_an_unknown_path_is_a_not_found_problem(self):
        response = client.get("/v1/nope")
        assert response.status_code == 404
        assert response.headers["content-type"] == "application/problem+json"
        body = response.json()
        assert body == {"type": "https://anvil.dev/problems/not-found", "title": "Not found",
                        "status": 404, "detail": "No route matches this path",
                        "code": "not_found", "request_id": response.headers["X-Request-ID"]}

    def test_a_wrong_method_is_a_method_not_allowed_problem(self):
        response = client.get(self.DELETIONS)
        assert response.status_code == 405
        assert response.headers["content-type"] == "application/problem+json"
        assert response.headers["Allow"] == "POST"
        body = response.json()
        assert body == {"type": "https://anvil.dev/problems/method-not-allowed",
                        "title": "Method not allowed", "status": 405,
                        "detail": "This path does not accept GET",
                        "code": "method_not_allowed", "request_id": response.headers["X-Request-ID"]}

    def test_every_emitted_code_is_published(self):
        codes = yaml.safe_load((Path(__file__).parents[2] / "api/openapi.yaml").read_text())[
            "components"]["schemas"]["Problem"]["properties"]["code"]["enum"]
        emitted = {client.get("/v1/nope").json()["code"], client.get(self.DELETIONS).json()["code"]}
        assert emitted <= set(codes)

    @pytest.mark.parametrize(("status", "code"), [(400, "invalid_request"), (499, "invalid_request"),
                                                  (500, "internal"), (503, "internal")])
    def test_any_other_http_exception_is_a_problem(self, status, code):
        import asyncio
        from types import SimpleNamespace
        from starlette.exceptions import HTTPException
        from anvil_server.app import unrouted

        request = SimpleNamespace(method="GET", state=SimpleNamespace(request_id="req"))
        exc = HTTPException(status, detail="Something specific", headers={"Retry-After": "1"})
        response = asyncio.run(unrouted(request, exc))
        assert response.status_code == status
        assert response.headers["Retry-After"] == "1"
        assert json.loads(response.body) == {
            "type": f"https://anvil.dev/problems/{code.replace('_', '-')}",
            "title": code.replace("_", " ").capitalize(), "status": status,
            "detail": "Something specific", "code": code, "request_id": "req"}


class _Result:
    def __init__(self, versions):
        self.versions = versions

    def scalars(self):
        return iter(self.versions)


class _Connection:
    def __init__(self, engine):
        self.engine = engine

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, statement):
        self.engine.statements.append(str(statement))
        if isinstance(self.engine.versions, Exception):
            raise self.engine.versions
        return _Result(self.engine.versions)


class _Engine:
    def __init__(self, versions):
        self.versions = versions
        self.statements = []

    def connect(self):
        return _Connection(self)


def _ready_with(monkeypatch, versions, secret=b"0123456789abcdef0123456789abcdef"):
    engine = _Engine(versions)
    monkeypatch.setattr(app.state, "engine", engine, raising=False)
    monkeypatch.setattr(app.state, "cursor_secret", secret, raising=False)
    return client.get("/health/ready"), engine


def test_ready_when_every_migration_is_applied_and_the_secret_is_set(monkeypatch):
    from anvil_server.app import REQUIRED_MIGRATIONS

    response, engine = _ready_with(monkeypatch, ["unrelated", *REQUIRED_MIGRATIONS])

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert engine.statements == ["SELECT version FROM schema_migrations"]


def test_not_ready_when_a_migration_is_missing(monkeypatch, caplog):
    from anvil_server.app import REQUIRED_MIGRATIONS

    assert REQUIRED_MIGRATIONS[-1] == "0020_hot_capture_bytes"
    response, _ = _ready_with(monkeypatch, REQUIRED_MIGRATIONS[:-1])

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "not_ready"
    assert response.json()["detail"] == "Database schema is not fully migrated"
    assert "Readiness: migrations not applied: 0020_hot_capture_bytes" in caplog.text


def test_not_ready_names_every_missing_migration_in_order(monkeypatch, caplog):
    from anvil_server.app import REQUIRED_MIGRATIONS

    response, _ = _ready_with(monkeypatch, REQUIRED_MIGRATIONS[1:-1])

    assert response.status_code == 503
    assert f"migrations not applied: {REQUIRED_MIGRATIONS[0]}, {REQUIRED_MIGRATIONS[-1]}" in caplog.text


def test_not_ready_when_the_migration_table_cannot_be_read(monkeypatch, caplog):
    response, _ = _ready_with(monkeypatch, RuntimeError("relation schema_migrations does not exist"))

    assert response.status_code == 503
    assert response.json()["code"] == "not_ready"
    assert response.json()["detail"] == "Database unavailable"
    assert "Readiness: cannot read schema_migrations" in caplog.text


def test_not_ready_without_a_cursor_secret(monkeypatch, caplog):
    from anvil_server.app import REQUIRED_MIGRATIONS

    response, engine = _ready_with(monkeypatch, list(REQUIRED_MIGRATIONS), secret=None)

    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "not_ready"
    assert response.json()["detail"] == "Cursor secret is not configured"
    assert "ANVIL_CURSOR_SECRET is unset or shorter than 16 characters" in caplog.text
    assert engine.statements == []


def test_lifespan_rejects_a_cursor_secret_shorter_than_sixteen_characters(monkeypatch):
    import asyncio

    monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
    seen = {}

    async def check(secret):
        monkeypatch.setenv("ANVIL_CURSOR_SECRET", secret)
        async with __import__("anvil_server.app", fromlist=["lifespan"]).lifespan(app):
            seen[len(secret)] = app.state.cursor_secret

    asyncio.run(check("x" * 15))
    asyncio.run(check("y" * 16))
    assert seen == {15: None, 16: b"y" * 16}


class TestUnresponsiveDatabase:
    """A database that accepts connections and never answers must not stall probes."""

    @staticmethod
    def silent_listener():
        import socket
        import threading

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        held = []

        def accept():
            while True:
                try:
                    held.append(listener.accept()[0])
                except OSError:
                    return

        threading.Thread(target=accept, daemon=True).start()
        return listener, held

    def test_readiness_is_not_ready_within_five_seconds(self, monkeypatch):
        import time

        listener, held = self.silent_listener()
        port = listener.getsockname()[1]
        monkeypatch.setenv("ANVIL_DATABASE_URL", f"postgresql+asyncpg://anvil:anvil@127.0.0.1:{port}/anvil")
        monkeypatch.setenv("ANVIL_CURSOR_SECRET", "0123456789abcdef0123456789abcdef")
        try:
            with TestClient(app) as test_client:
                started = time.monotonic()
                response = test_client.get("/health/ready")
                elapsed = time.monotonic() - started
        finally:
            listener.close()
            for connection in held:
                connection.close()
        assert held, "the probe never reached the listener"
        assert_hardened_problem(response, 503, "not_ready")
        assert elapsed < 5

    def test_connections_are_opened_with_a_bounded_timeout(self):
        from anvil_server.database import CONNECT_TIMEOUT_SECONDS, engine_for

        engine = engine_for("postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil")
        captured = {}
        engine.sync_engine.dialect.connect = lambda *args, **kwargs: captured.update(kwargs)
        engine.sync_engine.pool._creator()
        assert captured["timeout"] == CONNECT_TIMEOUT_SECONDS
        assert 0 < CONNECT_TIMEOUT_SECONDS < 5
        assert engine.sync_engine.pool._pre_ping is True

    @pytest.mark.parametrize("url", ["postgresql://anvil@127.0.0.1/anvil", "sqlite+aiosqlite:///x.db", ""])
    def test_only_asyncpg_urls_are_accepted(self, url):
        from anvil_server.database import engine_for

        with pytest.raises(ValueError, match="^Anvil requires an asyncpg PostgreSQL URL$"):
            engine_for(url)

    def test_a_probe_on_an_open_connection_that_stops_answering_is_bounded(self, monkeypatch):
        import asyncio
        import time
        from contextlib import asynccontextmanager

        import anvil_server.app as app_module

        class Silent:
            async def execute(self, _statement):
                await asyncio.sleep(3600)

        class Engine:
            @asynccontextmanager
            async def connect(self):
                yield Silent()

            async def dispose(self):
                pass

        monkeypatch.setattr(app_module, "READY_TIMEOUT_SECONDS", 0.2)
        monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
        monkeypatch.setenv("ANVIL_CURSOR_SECRET", "0123456789abcdef0123456789abcdef")
        with TestClient(app) as test_client:
            monkeypatch.setattr(app.state, "engine", Engine())
            started = time.monotonic()
            response = test_client.get("/health/ready")
            elapsed = time.monotonic() - started
        assert_hardened_problem(response, 503, "not_ready")
        assert response.json()["detail"] == "Database unavailable"
        assert elapsed < 2

    def test_a_probe_answers_at_its_budget_while_its_connection_is_still_closing(self, monkeypatch):
        """SQLAlchemy gives a cancelled asyncpg connection up to two seconds to close (#502)."""
        import asyncio
        import time
        from contextlib import asynccontextmanager

        import anvil_server.app as app_module

        class Silent:
            async def execute(self, _statement):
                await asyncio.sleep(3600)

        class Engine:
            @asynccontextmanager
            async def connect(self):
                try:
                    yield Silent()
                finally:
                    await asyncio.shield(asyncio.sleep(2))

            async def dispose(self):
                pass

        monkeypatch.setattr(app_module, "READY_TIMEOUT_SECONDS", 0.2)
        monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
        monkeypatch.setenv("ANVIL_CURSOR_SECRET", "0123456789abcdef0123456789abcdef")
        with TestClient(app) as test_client:
            monkeypatch.setattr(app.state, "engine", Engine())
            started = time.monotonic()
            response = test_client.get("/health/ready")
            elapsed = time.monotonic() - started
        assert_hardened_problem(response, 503, "not_ready")
        assert elapsed < 1

    def test_the_probe_bound_is_under_five_seconds(self):
        from anvil_server.app import READY_TIMEOUT_SECONDS
        from anvil_server.database import CONNECT_TIMEOUT_SECONDS

        assert CONNECT_TIMEOUT_SECONDS <= READY_TIMEOUT_SECONDS < 5


def test_keyed_create_run_retry_for_a_deleted_run_is_conflict(monkeypatch):
    """A retry whose stored run no longer exists is 409, not 500 (issue #543)."""
    import uuid

    import anvil_server.routes as routes
    from anvil_server.repositories import RunRepository

    class Engine:
        async def dispose(self):
            pass

    async def allowed(*_args, **_kwargs):
        return None

    async def stored(*_args, **_kwargs):
        return uuid.UUID(RUN), uuid.UUID(RUN)

    async def deleted(*_args, **_kwargs):
        return None

    monkeypatch.delenv("ANVIL_DATABASE_URL", raising=False)
    monkeypatch.setattr(routes, "authorize", allowed)
    monkeypatch.setattr(routes, "create_run", stored)
    monkeypatch.setattr(RunRepository, "get", deleted)
    with TestClient(app, raise_server_exceptions=False) as test_client:
        monkeypatch.setattr(app.state, "engine", Engine())
        response = create_run(test_client)
    assert_hardened_problem(response, 409, "conflict")
