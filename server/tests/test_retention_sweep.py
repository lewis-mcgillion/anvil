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


def _normalized(sql):
    return " ".join(str(sql).split())


class RecordingProject:
    """Records every statement of one batch; `requested` runs already have a deletion request."""

    def __init__(self, expired, requested=()):
        self.expired, self.requested = list(expired), set(requested)
        self.statements = []
        self.transactions = 0

    @contextlib.asynccontextmanager
    async def connection(self, engine, project_id):
        self.transactions += 1
        yield self

    async def execute(self, clause, params=None):
        self.statements.append((_normalized(clause), params))
        if str(clause) == retention.EXPIRED_RUNS_SQL:
            return FakeResult(self.expired[:params["limit"]])
        if "SELECT 1 FROM deletion_requests" in str(clause):
            return FakeResult([1] if params["run"] in self.requested else [])
        return FakeResult()


LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended(:lock, 0))"


def test_a_batch_locks_and_queues_each_expired_run_it_has_not_already_requested(monkeypatch):
    project_id, fresh, requested = uuid4(), uuid4(), uuid4()
    job_id, request_id = uuid4(), uuid4()
    issued = iter([job_id, request_id])
    project = RecordingProject([requested, fresh], requested=[requested])
    monkeypatch.setattr(retention, "project_connection", project.connection)
    monkeypatch.setattr(retention, "new_uuid7", lambda: next(issued))

    assert asyncio.run(retention._sweep_batch(None, project_id, 5)) == (2, 1)

    check = ("SELECT 1 FROM deletion_requests "
             "WHERE project_id = :project AND target_kind = 'run' AND target_id = :run")
    assert project.statements == [
        (LOCK_SQL, {"lock": f"retention:{project_id}"}),
        (_normalized(retention.EXPIRED_RUNS_SQL), {"project": project_id, "limit": 5}),
        (LOCK_SQL, {"lock": f"deletion:{project_id}:run:{requested}"}),
        (check, {"project": project_id, "run": requested}),
        (LOCK_SQL, {"lock": f"deletion:{project_id}:run:{fresh}"}),
        (check, {"project": project_id, "run": fresh}),
        ("INSERT INTO jobs(id, project_id, kind) VALUES (:job, :project, 'deletion')",
         {"job": job_id, "project": project_id}),
        ("INSERT INTO deletion_requests(id, project_id, target_kind, target_id, job_id, reason) "
         "VALUES (:id, :project, 'run', :run, :job, 'retention')",
         {"id": request_id, "project": project_id, "run": fresh, "job": job_id}),
    ]
    assert project.transactions == 1


def test_an_empty_batch_only_takes_the_sweep_lock(monkeypatch):
    project_id = uuid4()
    project = RecordingProject([])
    monkeypatch.setattr(retention, "project_connection", project.connection)

    assert asyncio.run(retention._sweep_batch(None, project_id, 100)) == (0, 0)
    assert [sql for sql, _ in project.statements] == [LOCK_SQL, _normalized(retention.EXPIRED_RUNS_SQL)]


def test_a_sweep_counts_only_the_runs_it_queued(monkeypatch):
    batches = iter([(10, 7), (10, 10), (4, 2)])
    limits = []

    async def batch(engine, project_id, limit):
        limits.append(limit)
        return next(batches)

    monkeypatch.setattr(retention, "_sweep_batch", batch)

    assert asyncio.run(retention.sweep_retention(None, uuid4(), limit=10)) == 19
    assert limits == [10, 10, 10]


def test_a_sweep_stops_at_the_first_short_batch(monkeypatch):
    batches = iter([(10, 10), (9, 9), (10, 10)])
    monkeypatch.setattr(retention, "_sweep_batch", lambda engine, project_id, limit: _done(next(batches)))

    assert asyncio.run(retention.sweep_retention(None, uuid4(), limit=10)) == 19


async def _done(value):
    return value


def test_a_default_sweep_takes_batches_of_one_hundred_and_at_most_one_hundred_of_them(monkeypatch):
    limits = []

    async def full_batch(engine, project_id, limit):
        limits.append(limit)
        return limit, limit

    monkeypatch.setattr(retention, "_sweep_batch", full_batch)

    assert asyncio.run(retention.sweep_retention(None, uuid4())) == 10_000
    assert limits == [100] * 100
