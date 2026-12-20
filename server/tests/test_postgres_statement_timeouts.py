"""Bounded statement time against real PostgreSQL (#502).

A database that accepts connections but stops answering a statement, because
of a lock wait, a stuck query or a storage stall, must not hang an API request
or keep its pooled connection. Limits come from settings, which these tests
keep short so the suite stays fast.
"""

import asyncio
import os
import time
from contextlib import asynccontextmanager

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError

import anvil_server.app as app_module
import anvil_server.database as database
from anvil_server.app import app
from anvil_server.capture import create_run
from anvil_server.database import engine_for, project_connection

from test_postgres_integration import PROJECT, _key

CURSOR_SECRET = b"0123456789abcdef0123456789abcdef"
API_LIMIT = 0.5
#: The longest a bounded request may take here: the limit plus generous slack
#: for a loaded CI host, still far below the 30-second hang it replaces.
BOUNDED = 3.0
#: How long a test waits before calling a request unbounded.
HANG = 6.0


@pytest.fixture
def url():
    url = os.environ.get("ANVIL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("ANVIL_TEST_DATABASE_URL not configured")
    return url


@pytest.fixture
def api_limits(monkeypatch):
    monkeypatch.setenv("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", str(API_LIMIT))
    monkeypatch.setenv("ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", "1")


def _plain(url: str) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


@asynccontextmanager
async def _row_lock_held(url, run_id):
    """Hold the run's row lock from a second, unlimited connection."""
    holder = await asyncpg.connect(_plain(url))
    transaction = holder.transaction()
    await transaction.start()
    try:
        await holder.execute("SELECT set_config('anvil.project_id', $1, true)", str(PROJECT))
        await holder.execute("SELECT 1 FROM runs WHERE project_id = $1 AND id = $2 FOR UPDATE",
                             PROJECT, run_id)
        yield
    finally:
        await transaction.rollback()
        await holder.close()


def _client():
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def _backend_pid(engine):
    async with project_connection(engine, PROJECT) as connection:
        return (await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one()


@pytest.mark.asyncio
async def test_a_request_blocked_on_a_row_lock_fails_with_503_within_the_limit(url, api_limits):
    engine = engine_for(url)
    try:
        run_id, _ = await create_run(engine, PROJECT)
        token = await _key(engine, ["capture:write"])
        app.state.engine = engine
        app.state.cursor_secret = CURSOR_SECRET
        seal = f"/v1/projects/{PROJECT}/runs/{run_id}:seal"
        headers = {"Authorization": f"Bearer {token}"}
        async with _client() as client:
            async with _row_lock_held(url, run_id):
                started = time.monotonic()
                try:
                    response = await asyncio.wait_for(client.post(seal, headers=headers), HANG)
                except TimeoutError:
                    pytest.fail(f"a request blocked on a row lock was still waiting after {HANG}s")
                elapsed = time.monotonic() - started
            assert response.status_code == 503, response.text
            assert response.headers["content-type"] == "application/problem+json"
            assert response.json()["code"] == "not_ready"
            assert response.json()["detail"] == "Database did not answer in time"
            assert API_LIMIT <= elapsed < BOUNDED
            # The rolled-back request left nothing behind: once the lock is
            # gone the same request succeeds.
            retried = await asyncio.wait_for(client.post(seal, headers=headers), HANG)
            assert retried.status_code == 202, retried.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_statement_past_the_limit_is_cancelled_and_its_connection_reused(url, api_limits):
    engine = engine_for(url)
    try:
        before = await _backend_pid(engine)
        started = time.monotonic()
        with pytest.raises(DBAPIError) as raised:
            async with project_connection(engine, PROJECT) as connection:
                await asyncio.wait_for(connection.execute(text("SELECT pg_sleep(30)")), HANG)
        elapsed = time.monotonic() - started
        assert API_LIMIT <= elapsed < BOUNDED
        assert app_module.database_timed_out(raised.value)
        pool = engine.sync_engine.pool
        assert pool.checkedout() == 0
        # The same pooled connection comes back, outside any transaction, with
        # its limit still set, and answers at once.
        async with project_connection(engine, PROJECT) as connection:
            state = (await connection.execute(text("""
                SELECT pg_backend_pid(), current_setting('statement_timeout'),
                       current_setting('idle_in_transaction_session_timeout'),
                       current_setting('anvil.project_id')
            """))).one()
        assert tuple(state) == (before, "500ms", "1s", str(PROJECT))
        assert pool.checkedout() == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_transaction_left_idle_is_ended_and_the_pool_recovers(url, api_limits):
    engine = engine_for(url)
    try:
        with pytest.raises(DBAPIError):
            async with project_connection(engine, PROJECT) as connection:
                await connection.execute(text("SELECT 1"))
                await asyncio.sleep(1.5)
                await connection.execute(text("SELECT 1"))
        assert engine.sync_engine.pool.checkedout() == 0
        async with project_connection(engine, PROJECT) as connection:
            assert (await connection.execute(text("SELECT 1"))).scalar_one() == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_worker_engines_keep_their_own_longer_limit(url, api_limits, monkeypatch):
    monkeypatch.setenv("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", "0.2")
    monkeypatch.setenv("ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS", "5")
    api = engine_for(url)
    worker = engine_for(url, database.worker_database_limits())
    try:
        with pytest.raises(DBAPIError):
            async with project_connection(api, PROJECT) as connection:
                await connection.execute(text("SELECT pg_sleep(0.6)"))
        async with project_connection(worker, PROJECT) as connection:
            await connection.execute(text("SELECT pg_sleep(0.6)"))
            assert (await connection.execute(text("SHOW statement_timeout"))).scalar_one() == "5s"
    finally:
        await api.dispose()
        await worker.dispose()


class _StallingProxy:
    """A TCP relay to PostgreSQL that can stop relaying, like a stalled host."""

    def __init__(self, host, port):
        self.upstream = (host, port)
        self.flowing = asyncio.Event()
        self.flowing.set()
        self.tasks, self.writers = [], []

    async def start(self):
        self.server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self.server.sockets[0].getsockname()[1]

    async def _accept(self, reader, writer):
        upstream_reader, upstream_writer = await asyncio.open_connection(*self.upstream)
        self.writers += [writer, upstream_writer]
        self.tasks += [asyncio.create_task(self._pipe(reader, upstream_writer)),
                       asyncio.create_task(self._pipe(upstream_reader, writer))]

    async def _pipe(self, reader, writer):
        try:
            while data := await reader.read(65536):
                await self.flowing.wait()
                writer.write(data)
                await writer.drain()
        except (OSError, asyncio.CancelledError):
            pass
        finally:
            writer.close()

    def stall(self):
        self.flowing.clear()

    async def close(self):
        self.server.close()
        for task in self.tasks:
            task.cancel()
        for writer in self.writers:
            writer.close()
        await asyncio.gather(*self.tasks, return_exceptions=True)


@asynccontextmanager
async def _stalling_engine(url):
    target = make_url(url)
    proxy = _StallingProxy(target.host or "127.0.0.1", target.port or 5432)
    port = await proxy.start()
    engine = engine_for(target.set(host="127.0.0.1", port=port).render_as_string(hide_password=False))
    try:
        # Warm the pool so the stall hits an open connection, not a connect.
        assert await _backend_pid(engine)
        yield engine, proxy
    finally:
        await proxy.close()
        await asyncio.wait_for(engine.dispose(), HANG)


@pytest.mark.asyncio
async def test_a_request_to_a_database_that_stops_answering_fails_within_the_limit(
        url, api_limits, monkeypatch):
    monkeypatch.setattr(database, "COMMAND_TIMEOUT_GRACE_SECONDS", 0.5)
    async with _stalling_engine(url) as (engine, proxy):
        run_id, _ = await create_run(engine, PROJECT)
        token = await _key(engine, ["runs:read"])
        app.state.engine = engine
        app.state.cursor_secret = CURSOR_SECRET
        proxy.stall()
        async with _client() as client:
            started = time.monotonic()
            try:
                response = await asyncio.wait_for(client.get(
                    f"/v1/projects/{PROJECT}/runs/{run_id}",
                    headers={"Authorization": f"Bearer {token}"}), HANG)
            except TimeoutError:
                pytest.fail(f"a request to a stalled database was still waiting after {HANG}s")
            elapsed = time.monotonic() - started
        assert response.status_code == 503, response.text
        assert response.json()["code"] == "not_ready"
        assert elapsed < BOUNDED + 1


@pytest.mark.asyncio
async def test_readiness_fails_when_the_database_cannot_answer_within_the_probe_budget(
        url, monkeypatch):
    monkeypatch.setattr(app_module, "READY_TIMEOUT_SECONDS", 1.0)
    async with _stalling_engine(url) as (engine, proxy):
        app.state.engine = engine
        app.state.cursor_secret = CURSOR_SECRET
        async with _client() as client:
            assert (await client.get("/health/ready")).status_code == 200
            proxy.stall()
            started = time.monotonic()
            response = await asyncio.wait_for(client.get("/health/ready"), HANG)
            elapsed = time.monotonic() - started
        assert response.status_code == 503
        assert response.json()["code"] == "not_ready"
        assert elapsed < 2.0
