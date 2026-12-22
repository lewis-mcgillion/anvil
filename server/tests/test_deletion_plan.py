"""Planning a deletion stays linear in the size of the graph it destroys."""

import asyncio
from uuid import UUID, uuid4

from linear_time import assert_linear_time

from anvil_server import deletion

PROJECT = UUID("0199b167-0000-7000-8000-000000000011")


class _Result:
    def __init__(self, rows, scalar=0):
        self.rows = rows
        self.scalar = scalar

    def __iter__(self):
        return iter(self.rows)

    def scalar_one(self):
        return self.scalar


class _Connection:
    """Answers `plan`'s queries for a run whose recording is the baseline of the
    `baseline` comparisons and which is the candidate of the `candidate` ones."""

    def __init__(self, baseline, candidate):
        self.recording = uuid4()
        self.baseline = [(comparison,) for comparison in baseline]
        self.candidate = [(comparison,) for comparison in candidate]

    async def execute(self, statement, parameters):
        sql = str(statement)
        if "FROM recordings WHERE project_id = :project AND run_id" in sql:
            return _Result([(self.recording,)])
        if "baseline_recording_id" in sql:
            return _Result(self.baseline)
        if "candidate_run_id" in sql:
            return _Result(self.candidate)
        if "FROM archive_exports" in sql and "SELECT job_id" in sql:
            return _Result([])
        return _Result([], scalar=0)


def _plan(connection):
    return asyncio.run(deletion.plan(connection, PROJECT, "run", uuid4()))


def test_a_run_compared_from_both_sides_is_planned_once_per_comparison():
    shared = uuid4()
    baseline = [uuid4(), shared]
    candidate = [shared, uuid4()]
    graph = _plan(_Connection(baseline, candidate))
    assert graph["comparisons"] == [baseline[0], shared, candidate[1]]


def test_a_run_compared_from_both_sides_is_planned_in_linear_time():
    # Both sides scale together: a membership test against a list makes the
    # plan cost the product of the two sides.
    def run(text):
        size = len(text) // 256
        return _plan(_Connection([uuid4() for _ in range(size)],
                                 [uuid4() for _ in range(size)]))

    assert_linear_time(run, lambda length: "x" * length)
