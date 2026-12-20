"""Per-project capture quotas enforced inside the writing PostgreSQL transaction.

Both bounds use transaction-scoped advisory locks, so nothing is held after a
commit, rollback, cancelled request or dropped connection, and no counter can
drift: unsealed usage is recomputed from ``runs.capture_bytes`` under the lock.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

IN_FLIGHT_RETRY_SECONDS = 1
OPEN_BYTES_RETRY_SECONDS = 30


class Throttled(Exception):
    def __init__(self, retry_after: int):
        super().__init__("Capture quota exceeded")
        self.retry_after = retry_after


@dataclass(frozen=True)
class CaptureLimits:
    max_open_bytes: int = 1024 * 1024 * 1024
    max_in_flight: int = 8

    def __post_init__(self):
        for value in (self.max_open_bytes, self.max_in_flight):
            if type(value) is not int or value < 1:
                raise ValueError("Capture limits must be positive integers")


def capture_limits() -> CaptureLimits:
    defaults = CaptureLimits()
    try:
        return CaptureLimits(
            max_open_bytes=int(os.getenv("ANVIL_CAPTURE_MAX_OPEN_BYTES", defaults.max_open_bytes)),
            max_in_flight=int(os.getenv("ANVIL_CAPTURE_MAX_IN_FLIGHT", defaults.max_in_flight)),
        )
    except ValueError as error:
        raise ValueError("Capture limits must be positive integers") from error


async def claim_in_flight_slot(connection: AsyncConnection, project_id: UUID,
                               limits: CaptureLimits) -> None:
    for slot in range(limits.max_in_flight):
        if (await connection.execute(text("SELECT pg_try_advisory_xact_lock(hashtextextended(:lock, 0))"),
                                     {"lock": f"{project_id}:capture-slot:{slot}"})).scalar_one():
            return
    raise Throttled(IN_FLIGHT_RETRY_SECONDS)


# Served by the partial index runs_unsealed_capture_bytes (0017_open_capture_index),
# so the check under the project's lock does not grow with the sealed runs. The
# index must not cover capture_bytes (0020_hot_capture_bytes): the charge below
# is then a HOT update and does not bloat it (#529).
OPEN_BYTES_SQL = """
    SELECT COALESCE(sum(capture_bytes), 0) FROM runs
    WHERE project_id = :project AND capture_status IN ('open', 'sealing')
"""


async def charge_open_bytes(connection: AsyncConnection, project_id: UUID, run_id: UUID,
                            size: int, limits: CaptureLimits | None) -> None:
    if size == 0:
        return
    if limits is not None:
        await connection.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))"),
                                 {"lock": f"{project_id}:capture-bytes"})
        used = (await connection.execute(text(OPEN_BYTES_SQL), {"project": project_id})).scalar_one()
        if used + size > limits.max_open_bytes:
            raise Throttled(OPEN_BYTES_RETRY_SECONDS)
    await connection.execute(text("""
        UPDATE runs SET capture_bytes = capture_bytes + :size
        WHERE project_id = :project AND id = :run
    """), {"size": size, "project": project_id, "run": run_id})
