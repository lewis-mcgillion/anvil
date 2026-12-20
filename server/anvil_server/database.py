"""Project-scoped PostgreSQL connections with transaction-local RLS context."""

from __future__ import annotations

import math
import os
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncConnection, create_async_engine


# asyncpg waits 60 seconds by default for a server that accepted the TCP
# connection to answer. Readiness probes must fail well inside 5 seconds.
CONNECT_TIMEOUT_SECONDS = 3.0

#: How much longer than its statement limit the client waits for the server to
#: answer at all. PostgreSQL enforces the statement limit itself; this only
#: catches a server that stopped answering, such as a stalled host or disk.
COMMAND_TIMEOUT_GRACE_SECONDS = 2.0

#: PostgreSQL takes ``statement_timeout`` and ``idle_in_transaction_session_timeout``
#: as a 32-bit count of milliseconds, so it refuses anything above about 24.8 days.
MAX_LIMIT_MILLISECONDS = 2_147_483_647


@dataclass(frozen=True)
class DatabaseLimits:
    """How long one connection may spend on a statement or idle in a transaction.

    Both are in seconds and sent to PostgreSQL as ``statement_timeout`` and
    ``idle_in_transaction_session_timeout`` when the connection opens. Zero
    sends nothing, leaving the server's or role's own setting in force. A value
    above PostgreSQL's maximum, 2147483.647 s, is refused here, at startup,
    rather than by PostgreSQL on every connection.
    """

    statement_timeout_seconds: float
    idle_in_transaction_timeout_seconds: float

    def __post_init__(self):
        for value in (self.statement_timeout_seconds, self.idle_in_transaction_timeout_seconds):
            if (type(value) not in (int, float) or not math.isfinite(value) or value < 0
                    or round(value * 1000) > MAX_LIMIT_MILLISECONDS):
                raise ValueError("Database limits must be finite, non-negative seconds "
                                 "no greater than 2147483.647")

    def server_settings(self) -> dict[str, str]:
        settings = {}
        for name, seconds in (("statement_timeout", self.statement_timeout_seconds),
                              ("idle_in_transaction_session_timeout",
                               self.idle_in_transaction_timeout_seconds)):
            if seconds > 0:
                settings[name] = str(max(1, round(seconds * 1000)))
        return settings

    def command_timeout(self) -> float | None:
        if self.statement_timeout_seconds <= 0:
            return None
        return self.statement_timeout_seconds + COMMAND_TIMEOUT_GRACE_SECONDS


#: API requests. A request's statements fail well inside the 30-second CLI and
#: 60-second proxy timeouts, so a slow database answers 503, not a hang.
API_DATABASE_LIMITS = DatabaseLimits(statement_timeout_seconds=10.0,
                                     idle_in_transaction_timeout_seconds=30.0)
#: Background jobs: sealing, archive export, deletion, comparison,
#: re-execution, suite runs and the retention sweep read and write whole
#: recordings, and hold a transaction while they build an archive or manifest.
WORKER_DATABASE_LIMITS = DatabaseLimits(statement_timeout_seconds=300.0,
                                        idle_in_transaction_timeout_seconds=300.0)


def database_limits(prefix: str, defaults: DatabaseLimits,
                    environ: Mapping[str, str] | None = None) -> DatabaseLimits:
    source = os.environ if environ is None else environ
    try:
        return DatabaseLimits(
            statement_timeout_seconds=float(source.get(
                f"{prefix}STATEMENT_TIMEOUT_SECONDS", defaults.statement_timeout_seconds)),
            idle_in_transaction_timeout_seconds=float(source.get(
                f"{prefix}IDLE_IN_TRANSACTION_TIMEOUT_SECONDS",
                defaults.idle_in_transaction_timeout_seconds)),
        )
    except ValueError as error:
        raise ValueError(f"{prefix}* database limits must be finite, non-negative seconds "
                         "no greater than 2147483.647") from error


def api_database_limits(environ: Mapping[str, str] | None = None) -> DatabaseLimits:
    """``ANVIL_DB_STATEMENT_TIMEOUT_SECONDS`` and ``ANVIL_DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS``."""
    return database_limits("ANVIL_DB_", API_DATABASE_LIMITS, environ)


def worker_database_limits(environ: Mapping[str, str] | None = None) -> DatabaseLimits:
    """``ANVIL_WORKER_DB_STATEMENT_TIMEOUT_SECONDS`` and ``..._IDLE_IN_TRANSACTION_TIMEOUT_SECONDS``."""
    return database_limits("ANVIL_WORKER_DB_", WORKER_DATABASE_LIMITS, environ)


def engine_for(database_url: str, limits: DatabaseLimits | None = None) -> AsyncEngine:
    """An engine whose every connection carries ``limits``; the API's by default."""
    if not database_url.startswith("postgresql+asyncpg://"):
        raise ValueError("Anvil requires an asyncpg PostgreSQL URL")
    limits = api_database_limits() if limits is None else limits
    return create_async_engine(database_url, pool_pre_ping=True,
                               connect_args={"timeout": CONNECT_TIMEOUT_SECONDS,
                                             "command_timeout": limits.command_timeout(),
                                             "server_settings": limits.server_settings()})


@asynccontextmanager
async def project_connection(engine: AsyncEngine, project_id: UUID) -> AsyncIterator[AsyncConnection]:
    if not isinstance(project_id, UUID):
        raise ValueError("A valid project UUID is required")
    async with engine.begin() as connection:
        await connection.execute(text("SELECT set_config('anvil.project_id', :project_id, true)"),
                                 {"project_id": str(project_id)})
        yield connection
