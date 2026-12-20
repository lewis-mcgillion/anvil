"""Database-free tests of the statements `accept_batch` issues.

A fake engine records every statement and its bound parameters, so these tests
pin the exact SQL, the parameters and, the point of #312, that a batch is stored
with the same number of statements whatever its size.
"""

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from anvil_server.events import (MAX_BATCH_EVENTS, MAX_RUN_BYTES, Conflict, Event,
                                 PayloadTooLarge, RunNotFound, accept_batch, apply_policy,
                                 event_hash)
from anvil_server.quota import CaptureLimits

PROJECT = UUID("0199b167-0000-7000-8000-000000000011")
RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")
OCCURRED = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
PAYLOAD = {"a": 1, "b": 2}
# The run is charged the compact JSON of each payload: '{"a":1,"b":2}'.
PAYLOAD_BYTES = 13


def normalize(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


SET_PROJECT = "SELECT set_config('anvil.project_id', :project_id, true)"
CLAIM_SLOT = "SELECT pg_try_advisory_xact_lock(hashtextextended(:lock, 0))"
LOCK_RUN = ("SELECT capture_status, capture_bytes FROM runs "
            "WHERE id = :run AND project_id = :project FOR UPDATE")
LOCK_STREAM = ("SELECT next_sequence FROM run_streams "
               "WHERE project_id = :project AND run_id = :run AND id = :stream FOR UPDATE")
STORED = ("SELECT event_id, content_hash FROM events "
          "WHERE project_id = :project AND event_id = ANY(:events)")
INSERT = normalize("""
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
BYTES_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))"
OPEN_BYTES = ("SELECT COALESCE(sum(capture_bytes), 0) FROM runs "
              "WHERE project_id = :project AND capture_status IN ('open', 'sealing')")
CHARGE = ("UPDATE runs SET capture_bytes = capture_bytes + :size "
          "WHERE project_id = :project AND id = :run")
ADVANCE = ("UPDATE run_streams SET next_sequence = :sequence "
           "WHERE project_id = :project AND id = :stream")


class Result:
    def __init__(self, rows):
        self.rows = rows

    def first(self):
        return self.rows[0] if self.rows else None

    def all(self):
        return list(self.rows)

    def scalar_one(self):
        [row] = self.rows
        return row[0]


class FakeConnection:
    """Answers each statement from the run, stream and stored-event state it is given."""

    def __init__(self, run, stream, stored, open_bytes=0):
        self.run, self.stream, self.stored, self.open_bytes = run, stream, stored, open_bytes
        self.statements = []

    async def execute(self, statement, params=None):
        sql = normalize(str(statement))
        self.statements.append((sql, params))
        if sql == LOCK_RUN:
            return Result([] if self.run is None else [self.run])
        if sql == LOCK_STREAM:
            return Result([] if self.stream is None else [SimpleNamespace(next_sequence=self.stream)])
        if sql == STORED:
            return Result([(key, value) for key, value in self.stored.items() if key in params["events"]])
        if sql == CLAIM_SLOT:
            return Result([(True,)])
        if sql == OPEN_BYTES:
            return Result([(self.open_bytes,)])
        return Result([])


class FakeEngine:
    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection


def event(sequence, index=None, **changes):
    index = sequence if index is None else index
    fields = dict(schema_version="1", event_id=UUID(f"0199b167-0000-7000-8000-{0x1000 + index:012x}"),
                  run_id=RUN, stream_id=STREAM, sequence=sequence, type="message.created",
                  occurred_at=OCCURRED, payload=dict(PAYLOAD))
    fields.update(changes)
    return Event(**fields)


def ingest(events, run_bytes=0, next_sequence=0, stored=None, status="open", limits=None,
           run=True, stream=True, open_bytes=0, raises=None, match=None, **options):
    """Run `accept_batch` on a fake connection; return its outcome and the statements issued."""
    connection = FakeConnection(
        SimpleNamespace(capture_status=status, capture_bytes=run_bytes) if run else None,
        next_sequence if stream else None, stored or {}, open_bytes)
    call = accept_batch(FakeEngine(connection), PROJECT, RUN, STREAM, events, limits, **options)
    if raises is None:
        return asyncio.run(call), connection.statements
    with pytest.raises(raises, match=match) as error:
        asyncio.run(call)
    return error.value, connection.statements


def sqls(statements):
    return [sql for sql, _ in statements]


def lookup_params(events):
    return {"project": PROJECT, "events": [item.event_id for item in events]}


def insert_params(events):
    return {"project": PROJECT, "run": RUN, "stream": STREAM,
            "ids": [item.event_id for item in events],
            "sequences": [item.sequence for item in events],
            "types": [item.type for item in events],
            "occurred": [item.occurred_at for item in events],
            "traces": [item.trace_id for item in events],
            "spans": [item.span_id for item in events],
            "parents": [json.dumps([str(parent) for parent in item.parent_event_ids]) for item in events],
            "invocations": [item.invocation_id for item in events],
            "payloads": [json.dumps(item.payload) for item in events],
            "hashes": [event_hash(item) for item in events],
            "replay_safe": [item.replay_safe for item in events], "from_spool": False}


def test_new_batch_issues_each_statement_once_with_its_parameters():
    parent = UUID("0199b167-0000-7000-8000-000000000051")
    invocation = UUID("0199b167-0000-7000-8000-000000000061")
    events = [event(4, trace_id="0" * 31 + "a", span_id="1" * 16, parent_event_ids=[parent],
                    invocation_id=invocation, type="tool.requested"),
              event(5, payload={"content": "hi", "replay_safe": True})]
    outcome, statements = ingest(events, run_bytes=100, next_sequence=4)

    assert outcome == {"accepted": 2, "duplicates": 0}
    second_bytes = len(b'{"content":"hi","replay_safe":true}')
    assert statements == [
        (SET_PROJECT, {"project_id": str(PROJECT)}),
        (LOCK_RUN, {"run": RUN, "project": PROJECT}),
        (LOCK_STREAM, {"project": PROJECT, "run": RUN, "stream": STREAM}),
        (STORED, lookup_params(events)),
        (INSERT, insert_params(apply_policy(events))),
        (CHARGE, {"size": PAYLOAD_BYTES + second_bytes, "project": PROJECT, "run": RUN}),
        (ADVANCE, {"sequence": 6, "project": PROJECT, "stream": STREAM}),
    ]
    _, params = statements[4]
    assert params["parents"] == [json.dumps([str(parent)]), "[]"]
    assert params["payloads"] == ['{"a": 1, "b": 2}', '{"content": "hi", "replay_safe": true}']
    assert params["traces"] == ["0" * 31 + "a", None]
    assert params["replay_safe"] == [False, True]


def test_a_spool_drain_batch_is_stored_with_its_delivery_and_nothing_else_changes():
    # Issue #514: the flag is evidence of recovery, written once with the
    # events; the events, hashes and statements are exactly a live batch's.
    events = [event(0), event(1)]
    _, live = ingest(events)
    _, drained = ingest(events, from_spool=True)
    assert sqls(drained) == sqls(live)
    assert drained[4][1] == {**insert_params(apply_policy(events)), "from_spool": True}
    assert [params for _, params in drained if params is not None and "from_spool" not in params] \
        == [params for _, params in live if params is not None and "from_spool" not in params]


@pytest.mark.parametrize("size", [1, 2, 37, MAX_BATCH_EVENTS])
def test_statement_count_is_constant_whatever_the_batch_size(size):
    events = [event(sequence) for sequence in range(size)]
    outcome, statements = ingest(events)
    assert outcome == {"accepted": size, "duplicates": 0}
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED, INSERT, CHARGE, ADVANCE]
    assert statements[4][1]["sequences"] == list(range(size))
    assert statements[5][1]["size"] == PAYLOAD_BYTES * size
    assert statements[6][1]["sequence"] == size


def test_quota_limits_add_a_slot_claim_and_a_locked_open_bytes_check():
    limits = CaptureLimits(max_open_bytes=10_000, max_in_flight=2)
    outcome, statements = ingest([event(0), event(1)], limits=limits, open_bytes=500)
    assert outcome == {"accepted": 2, "duplicates": 0}
    assert statements[:2] == [(SET_PROJECT, {"project_id": str(PROJECT)}),
                              (CLAIM_SLOT, {"lock": f"{PROJECT}:capture-slot:0"})]
    assert sqls(statements[2:]) == [LOCK_RUN, LOCK_STREAM, STORED, INSERT, BYTES_LOCK,
                                    OPEN_BYTES, CHARGE, ADVANCE]
    assert statements[6] == (BYTES_LOCK, {"lock": f"{PROJECT}:capture-bytes"})
    assert statements[8][1] == {"size": 2 * PAYLOAD_BYTES, "project": PROJECT, "run": RUN}


def test_resent_events_are_counted_as_duplicates_and_not_stored_again():
    events = [event(sequence) for sequence in range(3)]
    stored = {item.event_id: event_hash(item) for item in apply_policy(events)}
    outcome, statements = ingest(events, next_sequence=3, stored=stored)
    assert outcome == {"accepted": 0, "duplicates": 3}
    # Nothing new: no insert, no charge, the stream does not move.
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED]
    assert statements[3][1] == lookup_params(events)


def test_mixed_batch_stores_only_the_new_events_in_sequence():
    old = [event(sequence) for sequence in range(3)]
    new = [event(sequence) for sequence in range(3, 6)]
    stored = {item.event_id: event_hash(item) for item in apply_policy(old)}
    outcome, statements = ingest(old + new, run_bytes=7, next_sequence=3, stored=stored)
    assert outcome == {"accepted": 3, "duplicates": 3}
    assert statements[3:] == [
        (STORED, lookup_params(old + new)),
        (INSERT, insert_params(apply_policy(new))),
        (CHARGE, {"size": 3 * PAYLOAD_BYTES, "project": PROJECT, "run": RUN}),
        (ADVANCE, {"sequence": 6, "project": PROJECT, "stream": STREAM}),
    ]


def test_duplicate_interleaved_with_new_events_does_not_advance_the_sequence():
    resent = event(0)
    stored = {resent.event_id: event_hash(apply_policy([resent])[0])}
    batch = [event(1), resent, event(2)]
    outcome, statements = ingest(batch, next_sequence=1, stored=stored)
    assert outcome == {"accepted": 2, "duplicates": 1}
    assert statements[4][1]["sequences"] == [1, 2]
    assert statements[-1] == (ADVANCE, {"sequence": 3, "project": PROJECT, "stream": STREAM})


def test_stored_event_resent_with_different_contents_is_a_conflict_before_any_write():
    original = event(0)
    changed = event(0, payload={"a": 1, "b": 3})
    stored = {original.event_id: event_hash(original)}
    _, statements = ingest([event(1, index=9), changed], next_sequence=1, stored=stored,
                           raises=Conflict, match="^Event identity reused with different contents$")
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED]


def test_identity_collision_is_a_conflict_even_when_only_the_hash_differs():
    item = event(0)
    _, statements = ingest([item], next_sequence=1, stored={item.event_id: b"\x00" * 32},
                           raises=Conflict, match="^Event identity reused with different contents$")
    assert sqls(statements)[-1] == STORED


@pytest.mark.parametrize("next_sequence,sequences", [(0, [1]), (2, [1]), (0, [0, 2]), (0, [0, 0])])
def test_sequence_gap_or_repeat_is_a_conflict(next_sequence, sequences):
    batch = [event(sequence, index=position) for position, sequence in enumerate(sequences)]
    _, statements = ingest(batch, next_sequence=next_sequence,
                           raises=Conflict, match="^Sequence mismatch$")
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED]


def test_event_that_exactly_fills_the_run_is_accepted():
    outcome, statements = ingest([event(0)], run_bytes=MAX_RUN_BYTES - PAYLOAD_BYTES)
    assert outcome == {"accepted": 1, "duplicates": 0}
    assert statements[5] == (CHARGE, {"size": PAYLOAD_BYTES, "project": PROJECT, "run": RUN})


@pytest.mark.parametrize("run_bytes,count", [
    (MAX_RUN_BYTES - PAYLOAD_BYTES + 1, 1),
    (MAX_RUN_BYTES, 1),
    # The second event crosses the cap only because the first was counted.
    (MAX_RUN_BYTES - 2 * PAYLOAD_BYTES + 1, 2),
])
def test_event_beyond_the_run_cap_is_too_large_and_nothing_is_written(run_bytes, count):
    _, statements = ingest([event(sequence) for sequence in range(count)], run_bytes=run_bytes,
                           raises=PayloadTooLarge, match="^Run storage limit exceeded$")
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED]


def test_resent_event_on_a_full_run_is_still_a_duplicate():
    item = event(0)
    stored = {item.event_id: event_hash(apply_policy([item])[0])}
    outcome, statements = ingest([item], run_bytes=MAX_RUN_BYTES, next_sequence=1, stored=stored)
    assert outcome == {"accepted": 0, "duplicates": 1}
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM, STORED]


def test_missing_run_is_not_found():
    _, statements = ingest([event(0)], run=False, raises=RunNotFound, match="^Run not found$")
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN]


@pytest.mark.parametrize("status", ["sealing", "sealed", "failed"])
def test_run_that_is_not_open_is_a_conflict(status):
    _, statements = ingest([event(0)], status=status,
                           raises=Conflict, match="^Run is sealed or unavailable$")
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN]


def test_unknown_stream_is_refused():
    raised, statements = ingest([event(0)], stream=False,
                                raises=ValueError, match="^Unknown or inaccessible stream$")
    assert type(raised) is ValueError
    assert sqls(statements) == [SET_PROJECT, LOCK_RUN, LOCK_STREAM]


def test_policy_runs_before_hashing_and_storing():
    item = event(0, payload={"api_key": "sk-test", "replay_safe": True}, replay_safe=True)
    outcome, statements = ingest([item])
    assert outcome == {"accepted": 1, "duplicates": 0}
    [redacted] = apply_policy([item])
    params = statements[4][1]
    assert json.loads(params["payloads"][0]) == redacted.payload
    assert "sk-test" not in params["payloads"][0]
    assert params["hashes"] == [event_hash(redacted)]
    assert params["replay_safe"] == [False]
    size = len(json.dumps(redacted.payload, separators=(",", ":")).encode())
    assert statements[5][1]["size"] == size
