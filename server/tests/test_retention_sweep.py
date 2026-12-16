import asyncio
import contextlib
from uuid import uuid4

from anvil_server import retention


class FakeResult:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


class FakeProject:
    """Stands in for a project's runs and deletion_requests, one transaction per connection."""

    def __init__(self, expired):
        self.expired = list(expired)
        self.queued = []
        self.transactions = 0

    @contextlib.asynccontextmanager
    async def connection(self, engine, project_id):
        self.transactions += 1
        yield self

    async def execute(self, clause, params=None):
        sql = str(clause)
        if sql == retention.EXPIRED_RUNS_SQL:
            pending = [run for run in self.expired if run not in self.queued]
            return FakeResult(pending[:params["limit"]])
        if "SELECT 1 FROM deletion_requests" in sql:
            return FakeResult([1] if params["run"] in self.queued else [])
        if "INSERT INTO deletion_requests" in sql:
            self.queued.append(params["run"])
        return FakeResult()


def _sweep(monkeypatch, expired, **kwargs):
    project = FakeProject(expired)
    monkeypatch.setattr(retention, "project_connection", project.connection)
    queued = asyncio.run(retention.sweep_retention(None, uuid4(), **kwargs))
    return project, queued


def test_one_sweep_queues_a_backlog_larger_than_its_batch(monkeypatch):
    # The worker sweeps once a minute, so a pass that stopped at one batch would
    # leave runs past the first 100 unqueued for minutes.
    runs = [uuid4() for _ in range(300)]

    project, queued = _sweep(monkeypatch, runs)

    assert queued == 300
    assert project.queued == runs


def test_each_batch_of_a_sweep_is_its_own_transaction(monkeypatch):
    project, queued = _sweep(monkeypatch, [uuid4() for _ in range(250)], limit=100)

    assert queued == 250
    assert project.transactions == 3


def test_a_sweep_stops_after_its_batch_bound(monkeypatch):
    project, queued = _sweep(monkeypatch, [uuid4() for _ in range(50)], limit=10, max_batches=3)

    assert queued == 30
    assert project.transactions == 3
