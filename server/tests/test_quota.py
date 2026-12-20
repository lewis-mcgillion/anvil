import asyncio
import re
from pathlib import Path
from uuid import UUID

import pytest

from anvil_server.quota import (
    OPEN_BYTES_RETRY_SECONDS, CaptureLimits, Throttled, capture_limits, charge_open_bytes,
)


def test_defaults_are_conservative_and_documented():
    assert capture_limits() == CaptureLimits(max_open_bytes=1024 ** 3, max_in_flight=8)


def test_operator_overrides_are_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("ANVIL_CAPTURE_MAX_OPEN_BYTES", "1048576")
    monkeypatch.setenv("ANVIL_CAPTURE_MAX_IN_FLIGHT", "2")
    assert capture_limits() == CaptureLimits(max_open_bytes=1048576, max_in_flight=2)


@pytest.mark.parametrize("name,value", [
    ("ANVIL_CAPTURE_MAX_OPEN_BYTES", "0"), ("ANVIL_CAPTURE_MAX_OPEN_BYTES", "lots"),
    ("ANVIL_CAPTURE_MAX_IN_FLIGHT", "-1"), ("ANVIL_CAPTURE_MAX_IN_FLIGHT", "1.5"),
])
def test_invalid_limits_fail_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="positive integers"):
        capture_limits()


PROJECT = UUID("00000000-0000-0000-0000-0000000000a1")
RUN = UUID("00000000-0000-0000-0000-0000000000b2")
INDEX_MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "0020_hot_capture_bytes.sql"


def squash(sql):
    return " ".join(sql.split())


class FakeResult:
    def __init__(self, value):
        self.value = value

    def scalar_one(self):
        return self.value


class FakeConnection:
    """Records each statement and answers the open-bytes sum with `used`."""

    def __init__(self, used=0):
        self.used = used
        self.calls = []

    async def execute(self, statement, params=None):
        self.calls.append((squash(statement.text), params))
        return FakeResult(self.used if "sum(capture_bytes)" in statement.text else None)


LOCK = ("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))",
        {"lock": f"{PROJECT}:capture-bytes"})
SUM = ("SELECT COALESCE(sum(capture_bytes), 0) FROM runs "
       "WHERE project_id = :project AND capture_status IN ('open', 'sealing')",
       {"project": PROJECT})


def update(size):
    return ("UPDATE runs SET capture_bytes = capture_bytes + :size "
            "WHERE project_id = :project AND id = :run",
            {"size": size, "project": PROJECT, "run": RUN})


def charge(connection, size, limits):
    asyncio.run(charge_open_bytes(connection, PROJECT, RUN, size, limits))


def test_charge_locks_sums_unsealed_bytes_and_adds_the_size():
    connection = FakeConnection(used=40)
    charge(connection, 60, CaptureLimits(max_open_bytes=1000))
    assert connection.calls == [LOCK, SUM, update(60)]


def test_charge_up_to_exactly_the_quota_is_allowed():
    connection = FakeConnection(used=999)
    charge(connection, 1, CaptureLimits(max_open_bytes=1000))
    assert connection.calls == [LOCK, SUM, update(1)]


def test_charge_one_byte_over_the_quota_is_throttled_without_writing():
    connection = FakeConnection(used=999)
    with pytest.raises(Throttled) as raised:
        charge(connection, 2, CaptureLimits(max_open_bytes=1000))
    assert raised.value.retry_after == OPEN_BYTES_RETRY_SECONDS == 30
    assert connection.calls == [LOCK, SUM]


def test_usage_already_over_the_quota_throttles_even_a_small_charge():
    connection = FakeConnection(used=1001)
    with pytest.raises(Throttled):
        charge(connection, 1, CaptureLimits(max_open_bytes=1000))
    assert connection.calls == [LOCK, SUM]


def test_size_alone_over_the_quota_is_throttled_with_no_usage():
    connection = FakeConnection(used=0)
    with pytest.raises(Throttled):
        charge(connection, 1001, CaptureLimits(max_open_bytes=1000))
    assert connection.calls == [LOCK, SUM]


def test_an_empty_charge_issues_no_statements():
    connection = FakeConnection(used=10 ** 12)
    charge(connection, 0, CaptureLimits(max_open_bytes=1))
    assert connection.calls == []


def test_without_limits_the_charge_is_written_unchecked():
    connection = FakeConnection(used=10 ** 12)
    charge(connection, 7, None)
    assert connection.calls == [update(7)]


def test_the_open_bytes_query_matches_the_partial_index_predicate():
    migration = squash(INDEX_MIGRATION.read_text())
    # 0020 builds the index under a temporary name, then renames it over the old one.
    index = re.search(r"CREATE INDEX runs_unsealed_capture_bytes_new ON runs \(project_id\) "
                      r"WHERE (.+?);", migration)
    assert index, "0020 must create the partial index the quota query relies on"
    assert "ALTER INDEX runs_unsealed_capture_bytes_new RENAME TO runs_unsealed_capture_bytes;" in migration
    predicate = index.group(1)
    assert predicate == "capture_status IN ('open', 'sealing')"
    query = SUM[0]
    assert query.endswith(f"WHERE project_id = :project AND {predicate}")
