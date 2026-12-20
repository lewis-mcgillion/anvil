from uuid import UUID

import pytest

from anvil_server.database import engine_for, project_connection


def test_only_postgres_urls_accepted():
    with pytest.raises(ValueError):
        engine_for("sqlite+aiosqlite:///anvil.db")


@pytest.mark.asyncio
async def test_project_scope_rejects_non_uuid():
    with pytest.raises(ValueError):
        async with project_connection(None, "wrong"):
            pass


def test_project_id_type():
    assert isinstance(UUID("0199b167-0000-7000-8000-000000000011"), UUID)


def _connect_args(engine):
    captured = {}
    engine.sync_engine.dialect.connect = lambda *args, **kwargs: captured.update(kwargs)
    engine.sync_engine.pool._creator()
    return captured


def test_api_engines_bound_statements_and_idle_transactions_by_default(monkeypatch):
    from anvil_server.database import COMMAND_TIMEOUT_GRACE_SECONDS, CONNECT_TIMEOUT_SECONDS

    for name in ("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", "ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)
    captured = _connect_args(engine_for("postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil"))
    assert captured["server_settings"] == {"statement_timeout": "10000",
                                           "idle_in_transaction_session_timeout": "30000"}
    assert captured["command_timeout"] == 10 + COMMAND_TIMEOUT_GRACE_SECONDS
    assert captured["timeout"] == CONNECT_TIMEOUT_SECONDS


def test_api_limits_come_from_settings(monkeypatch):
    monkeypatch.setenv("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS", "0")
    captured = _connect_args(engine_for("postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil"))
    # Zero sends nothing, so the server's or role's own setting stays in force.
    assert captured["server_settings"] == {"statement_timeout": "2500"}


def test_an_explicit_limit_overrides_the_api_settings(monkeypatch):
    from anvil_server.database import DatabaseLimits

    monkeypatch.setenv("ANVIL_DB_STATEMENT_TIMEOUT_SECONDS", "1")
    captured = _connect_args(engine_for("postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil",
                                        DatabaseLimits(0, 0)))
    assert captured["server_settings"] == {}
    assert captured["command_timeout"] is None


def test_worker_limits_are_longer_than_the_api_limits_and_configurable():
    from anvil_server.database import api_database_limits, worker_database_limits

    api, worker = api_database_limits({}), worker_database_limits({})
    assert (worker.statement_timeout_seconds, worker.idle_in_transaction_timeout_seconds) == (300, 300)
    assert worker.statement_timeout_seconds > api.statement_timeout_seconds
    assert worker.idle_in_transaction_timeout_seconds > api.idle_in_transaction_timeout_seconds
    configured = worker_database_limits({"ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS": "900",
                                         "ANVIL_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": "60",
                                         "ANVIL_DB_STATEMENT_TIMEOUT_SECONDS": "1"})
    assert configured.server_settings() == {"statement_timeout": "900000",
                                            "idle_in_transaction_session_timeout": "60000"}


def test_api_statement_limit_fits_inside_client_and_proxy_timeouts():
    from anvil_server.database import COMMAND_TIMEOUT_GRACE_SECONDS, api_database_limits

    # The CLI waits 30 s and the dashboard's nginx 60 s; a request that times
    # out also spends up to 2 s closing its connection.
    assert api_database_limits({}).statement_timeout_seconds + COMMAND_TIMEOUT_GRACE_SECONDS + 2 < 30


@pytest.mark.parametrize("value", ["soon", "-1", "nan", "inf", "", "2147484", "1e7"])
def test_invalid_limits_are_refused(value):
    from anvil_server.database import api_database_limits, worker_database_limits

    with pytest.raises(ValueError):
        api_database_limits({"ANVIL_DB_STATEMENT_TIMEOUT_SECONDS": value})
    with pytest.raises(ValueError):
        worker_database_limits({"ANVIL_WORKER_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS": value})


def test_the_worker_process_uses_the_worker_limits(monkeypatch):
    import anvil_server.worker as worker
    from anvil_server.database import worker_database_limits

    seen = {}

    class Engine:
        async def dispose(self):
            seen["disposed"] = True

    async def serve(engine, project_id):
        seen["served"] = project_id

    monkeypatch.setenv("ANVIL_DATABASE_URL", "postgresql+asyncpg://anvil:anvil@127.0.0.1:1/anvil")
    monkeypatch.setenv("ANVIL_WORKER_PROJECT_ID", "0199b167-0000-7000-8000-000000000011")
    monkeypatch.setenv("ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS", "600")
    monkeypatch.setattr(worker, "engine_for", lambda url, limits=None: seen.update(limits=limits) or Engine())
    monkeypatch.setattr(worker, "serve", serve)
    worker.main()
    assert seen["limits"] == worker_database_limits()
    assert seen["limits"].statement_timeout_seconds == 600
    assert seen["disposed"]


def test_a_cancelled_statement_is_recognised_as_a_timeout():
    from sqlalchemy.exc import OperationalError, ProgrammingError

    from anvil_server.app import database_timed_out, database_unreachable

    class Canceled(Exception):
        sqlstate = "57014"

    class Other(Exception):
        sqlstate = "42P01"

    wrapped = OperationalError("SELECT pg_sleep(30)", {}, Canceled("canceling statement due to statement timeout"))
    assert database_timed_out(wrapped)
    assert not database_unreachable(wrapped)
    assert not database_timed_out(ProgrammingError("SELECT 1", {}, Other("UndefinedTable")))
    assert not database_timed_out(RuntimeError("bug"))


def test_limits_above_the_postgresql_maximum_are_refused():
    from anvil_server.database import DatabaseLimits

    # PostgreSQL takes both settings as a 32-bit count of milliseconds.
    highest = DatabaseLimits(2147483.647, 2147483)
    assert highest.server_settings() == {"statement_timeout": "2147483647",
                                         "idle_in_transaction_session_timeout": "2147483000"}
    for limits in ((2147484, 0), (0, 2147484), (1e7, 1e7)):
        with pytest.raises(ValueError):
            DatabaseLimits(*limits)
