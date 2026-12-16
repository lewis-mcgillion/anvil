import asyncio

import pytest

from anvil_server import worker


class Stop(Exception):
    pass


def _run_idle_loop(monkeypatch, ticks, interval=1.0, busy=()):
    """Run serve() for `ticks` work_once calls on a fake clock; return which calls swept."""
    now = [0.0]
    sweeps = []

    async def work_once(engine, project_id, sweep=True):
        sweeps.append(sweep)
        if len(sweeps) == ticks:
            raise Stop
        return len(sweeps) in busy

    async def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(worker, "work_once", work_once)
    monkeypatch.setattr(worker.asyncio, "sleep", sleep)
    with pytest.raises(Stop):
        asyncio.run(worker.serve(None, None, interval=interval, clock=lambda: now[0]))
    return sweeps


def test_an_idle_worker_sweeps_retention_once_over_ten_ticks(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=10)

    assert sweeps == [True] + [False] * 9


def test_the_sweep_repeats_once_a_minute(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=125)

    assert [index for index, swept in enumerate(sweeps) if swept] == [0, 60, 120]
    assert worker.RETENTION_SWEEP_SECONDS == 60


def test_a_busy_worker_does_not_sweep_before_every_job(monkeypatch):
    sweeps = _run_idle_loop(monkeypatch, ticks=50, busy=range(1, 50))

    assert sweeps.count(True) == 1
