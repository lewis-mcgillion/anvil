"""accept_batch against a scripted connection, so its statements and decisions are
checked without PostgreSQL. The Postgres suite covers the same paths end to end."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy.exc import IntegrityError

from anvil_server.events import (Conflict, Event, MAX_RUN_BYTES, PayloadTooLarge, RunNotFound,
                                 accept_batch, apply_policy, event_hash)
from anvil_server.quota import CaptureLimits

PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")
PARENT = UUID("0199b167-0000-7000-8000-000000000051")
INVOCATION = UUID("0199b167-0000-7000-8000-000000000061")
OCCURRED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
# '{"text":"hi"}', the stored size of every sample payload.
SIZE = 13


def flat(sql):
    return " ".join(sql.split())


SET_PROJECT = flat("SELECT set_config('anvil.project_id', :project_id, true)")
TRY_SLOT = flat("SELECT pg_try_advisory_xact_lock(hashtextextended(:lock, 0))")
LOCK = flat("SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))")
RUN_STATUS = flat("""
    SELECT capture_status, capture_bytes FROM runs
    WHERE id = :run AND project_id = :project FOR UPDATE
""")
NEXT_SEQUENCE = flat("""
    SELECT next_sequence FROM run_streams
    WHERE project_id = :project AND run_id = :run AND id = :stream FOR UPDATE
""")
EXISTING = flat("""
    SELECT event_id, content_hash FROM events
    WHERE project_id = :project AND event_id = ANY(:events)
""")
INSERT_EVENT = flat("""
    INSERT INTO events (event_id, project_id, run_id, stream_id, sequence,
      schema_version, event_type, occurred_at, trace_id, span_id,
      parent_event_ids, invocation_id, payload, content_hash, replay_safe,
      delivered_from_spool)
    SELECT event_id, :project, :run, :stream, sequence, '1', event_type,
      occurred_at, trace_id, span_id, parent_event_ids, invocation_id,
      payload, content_hash, replay_safe, :from_spool
    FROM unnest(CAST(:ids AS uuid[]), CAST(:sequences AS bigint[]),
      CAST(:types AS text[]), CAST(:occurred AS timestamptz[]),
      CAST(:traces AS text[]), CAST(:spans AS text[]), CAST(:parents AS jsonb[]),
      CAST(:invocations AS uuid[]), CAST(:payloads AS jsonb[]),
      CAST(:hashes AS bytea[]), CAST(:replay_safe AS boolean[]))
      AS batch(event_id, sequence, event_type, occurred_at, trace_id, span_id,
        parent_event_ids, invocation_id, payload, content_hash, replay_safe)
""")
OPEN_BYTES = flat("""
    SELECT COALESCE(sum(capture_bytes), 0) FROM runs
    WHERE project_id = :project AND capture_status IN ('open', 'sealing')
""")
CHARGE = flat("""
    UPDATE runs SET capture_bytes = capture_bytes + :size
    WHERE project_id = :project AND id = :run
""")
ADVANCE = flat("""
    UPDATE run_streams SET next_sequence = :sequence
    WHERE project_id = :project AND id = :stream
""")


class Result:
    def __init__(self, value=None, row=None, rows=()):
        self.value, self.row, self.rows = value, row, list(rows)

    def all(self):
        return self.rows

    def scalar_one_or_none(self):
        return self.value

    def scalar_one(self):
        assert self.value is not None
        return self.value

    def first(self):
        return self.row


class Connection:
    def __init__(self, status="open", next_sequence=0, run_bytes=0, stored=None,
                 insert_error=None, open_bytes=0):
        self.status, self.next_sequence, self.run_bytes = status, next_sequence, run_bytes
        self.stored, self.insert_error, self.open_bytes = stored or {}, insert_error, open_bytes
        self.calls = []

    async def execute(self, statement, params=None):
        sql = flat(str(statement))
        self.calls.append((sql, params))
        if sql == RUN_STATUS:
            return Result(row=None if self.status is None
                          else SimpleNamespace(capture_status=self.status,
                                               capture_bytes=self.run_bytes))
        if sql == NEXT_SEQUENCE:
            return Result(row=None if self.next_sequence is None
                          else SimpleNamespace(next_sequence=self.next_sequence))
        if sql == EXISTING:
            return Result(rows=[(key, value) for key, value in self.stored.items()
                                if key in params["events"]])
        if sql == INSERT_EVENT and self.insert_error is not None:
            raise self.insert_error
        if sql == TRY_SLOT:
            return Result(True)
        if sql == OPEN_BYTES:
            return Result(self.open_bytes)
        if sql in (SET_PROJECT, LOCK, INSERT_EVENT, CHARGE, ADVANCE):
            return Result()
        raise AssertionError(f"unexpected statement: {sql}")


class Engine:
    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection


def event(n, sequence, **fields):
    return Event(schema_version="1", event_id=UUID(f"0199b167-0000-7000-8000-0000000001{n:02d}"),
                 run_id=RUN, stream_id=STREAM, sequence=sequence, type="message.created",
                 occurred_at=OCCURRED, payload={"text": "hi"}, **fields)


def accept(connection, events, limits=None):
    return asyncio.run(accept_batch(Engine(connection), PROJECT, RUN, STREAM, events, limits))


def preamble():
    return [(SET_PROJECT, {"project_id": str(PROJECT)}),
            (RUN_STATUS, {"run": RUN, "project": PROJECT}),
            (NEXT_SEQUENCE, {"project": PROJECT, "run": RUN, "stream": STREAM})]


def lookup(*items):
    return (EXISTING, {"project": PROJECT, "events": [item.event_id for item in items]})


def insert(*items):
    stored = apply_policy(list(items))
    return (INSERT_EVENT, {
        "project": PROJECT, "run": RUN, "stream": STREAM,
        "ids": [item.event_id for item in items],
        "sequences": [item.sequence for item in items],
        "types": ["message.created" for _ in items],
        "occurred": [OCCURRED for _ in items],
        "traces": [item.trace_id for item in items],
        "spans": [item.span_id for item in items],
        "parents": ['["' + str(PARENT) + '"]' if item.parent_event_ids else "[]"
                    for item in items],
        "invocations": [item.invocation_id for item in items],
        "payloads": ['{"text": "hi"}' for _ in items],
        "hashes": [event_hash(item) for item in stored],
        "replay_safe": [item.replay_safe for item in stored], "from_spool": False})


def test_a_fresh_batch_is_stored_in_order_and_advances_the_stream():
    first = event(1, 5, trace_id="a" * 32, span_id="b" * 16, parent_event_ids=[PARENT],
                  invocation_id=INVOCATION, replay_safe=True)
    second = event(2, 6)
    connection = Connection(next_sequence=5, run_bytes=100)

    assert accept(connection, [first, second]) == {"accepted": 2, "duplicates": 0}
    assert insert(first, second)[1]["replay_safe"] == [True, False]
    assert connection.calls == preamble() + [
        lookup(first, second), insert(first, second),
        (CHARGE, {"size": 2 * SIZE, "project": PROJECT, "run": RUN}),
        (ADVANCE, {"sequence": 7, "project": PROJECT, "stream": STREAM}),
    ]


def test_limits_claim_a_slot_and_charge_open_bytes_under_the_lock():
    item = event(1, 0)
    connection = Connection(open_bytes=10)

    assert accept(connection, [item], CaptureLimits(max_open_bytes=1000, max_in_flight=1)) == {
        "accepted": 1, "duplicates": 0}
    assert connection.calls == [
        (SET_PROJECT, {"project_id": str(PROJECT)}),
        (TRY_SLOT, {"lock": f"{PROJECT}:capture-slot:0"}),
        *preamble()[1:], lookup(item), insert(item),
        (LOCK, {"lock": f"{PROJECT}:capture-bytes"}),
        (OPEN_BYTES, {"project": PROJECT}),
        (CHARGE, {"size": SIZE, "project": PROJECT, "run": RUN}),
        (ADVANCE, {"sequence": 1, "project": PROJECT, "stream": STREAM}),
    ]


def test_a_missing_run_is_not_found():
    connection = Connection(status=None)
    with pytest.raises(RunNotFound, match="^Run not found$"):
        accept(connection, [event(1, 0)])
    assert connection.calls == preamble()[:2]


@pytest.mark.parametrize("status", ["sealing", "sealed", "Open"])
def test_a_run_that_is_not_open_refuses_events(status):
    connection = Connection(status=status)
    with pytest.raises(Conflict, match="^Run is sealed or unavailable$"):
        accept(connection, [event(1, 0)])
    assert connection.calls == preamble()[:2]


def test_an_unknown_stream_is_refused():
    connection = Connection(next_sequence=None)
    with pytest.raises(ValueError, match="^Unknown or inaccessible stream$") as raised:
        accept(connection, [event(1, 0)])
    assert type(raised.value) is ValueError
    assert connection.calls == preamble()[:3]


def test_an_identical_retry_counts_as_a_duplicate_and_writes_nothing():
    item = event(1, 0)
    connection = Connection(next_sequence=1, stored={item.event_id: event_hash(apply_policy([item])[0])})

    assert accept(connection, [item]) == {"accepted": 0, "duplicates": 1}
    assert connection.calls == preamble() + [lookup(item)]


def test_a_duplicate_does_not_stop_the_rest_of_the_batch():
    old, new = event(1, 3), event(2, 4)
    connection = Connection(next_sequence=4, stored={old.event_id: event_hash(apply_policy([old])[0])})

    assert accept(connection, [old, new]) == {"accepted": 1, "duplicates": 1}
    assert connection.calls == preamble() + [
        lookup(old, new), insert(new),
        (CHARGE, {"size": SIZE, "project": PROJECT, "run": RUN}),
        (ADVANCE, {"sequence": 5, "project": PROJECT, "stream": STREAM}),
    ]


def test_a_reused_identity_with_other_contents_conflicts():
    item = event(1, 0)
    connection = Connection(stored={item.event_id: b"other"})
    with pytest.raises(Conflict, match="^Event identity reused with different contents$"):
        accept(connection, [item])
    assert connection.calls == preamble() + [lookup(item)]


@pytest.mark.parametrize("sequence", [3, 5])
def test_an_out_of_sequence_event_conflicts(sequence):
    connection = Connection(next_sequence=4)
    with pytest.raises(Conflict, match="^Sequence mismatch$"):
        accept(connection, [event(1, sequence)])


def test_a_batch_may_fill_the_run_exactly():
    connection = Connection(run_bytes=MAX_RUN_BYTES - 2 * SIZE)
    assert accept(connection, [event(1, 0), event(2, 1)]) == {"accepted": 2, "duplicates": 0}


def test_the_run_limit_counts_events_earlier_in_the_batch():
    first, second = event(1, 0), event(2, 1)
    connection = Connection(run_bytes=MAX_RUN_BYTES - 2 * SIZE + 1)
    with pytest.raises(PayloadTooLarge, match="^Run storage limit exceeded$"):
        accept(connection, [first, second])
    assert connection.calls == preamble() + [lookup(first, second)]


def test_a_single_event_over_the_run_limit_is_refused():
    connection = Connection(run_bytes=MAX_RUN_BYTES - SIZE + 1)
    with pytest.raises(PayloadTooLarge, match="^Run storage limit exceeded$"):
        accept(connection, [event(1, 0)])


def test_a_collision_hidden_by_row_level_security_is_a_conflict():
    error = IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23505"))
    connection = Connection(insert_error=error)
    with pytest.raises(Conflict, match="^Event identity already exists$") as raised:
        accept(connection, [event(1, 0)])
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__ is True


def test_other_integrity_errors_propagate_unchanged():
    error = IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23503"))
    connection = Connection(insert_error=error)
    with pytest.raises(IntegrityError) as raised:
        accept(connection, [event(1, 0)])
    assert raised.value is error
