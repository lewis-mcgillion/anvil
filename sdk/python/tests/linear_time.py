"""A guard that a text function takes linear time, which a busy machine does not fail (#551).

The guard runs the function on an input of `LENGTH` characters and on one
`FACTOR` times as long, in turns, and compares the least CPU time each took.
Waiting for a CPU adds to elapsed time but not to CPU time, and the least of
several turns drops a turn that another process slowed down. Sixteen times the
input takes about 16 times as long when the work is linear and about 256 times
as long when it is quadratic. The guard fails above `LIMIT`, 48 times, which
is three times the linear ratio. So it can catch quadratic work once that work
costs about 15% of the linear work at `LENGTH` characters. A busy machine can
slow a run by half for tens of milliseconds, so the guard catches quadratic
work every time once it costs about half the linear work, a ratio of 96, twice
the limit. A larger `FACTOR`
catches a smaller quadratic term for the same work than a larger `LENGTH`
does.

Each turn repeats the run on an input until it has taken `LEAST_CPU_TIME` and
counts the time of one run as the mean. A busy machine adds stalls of about a
millisecond to CPU time now and then. On a run that takes under a millisecond,
two stalled turns can make quadratic work read as linear, but repeated runs
spread the stall over 20 milliseconds of work.

Work that grows a hash table does not read 16 even when it is linear. Each
key lands at a random place in the table, and a table of 100,000 keys does not
fit in a cache that holds one of 6,400, so each key costs two to three times as
much. A dict built from 6,400 and then 102,400 keys reads 38 to 50 on a 2 MiB
per-core cache. For such work pass a `reference`, a run known to be linear that
grows the same tables from the same inputs. The guard then scales the run's
ratio by 16 over the reference's ratio, so the cache's share cancels out.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

LENGTH = 64_000
FACTOR = 16
LIMIT = 3 * FACTOR
TURNS = 5
LEAST_CPU_TIME = 0.02


def repeated(prefix: str, unit: str, suffix: str = "") -> Callable[[int], str]:
    """Inputs of about a given length: `unit` repeated between `prefix` and `suffix`."""
    return lambda length: prefix + unit * (length // len(unit)) + suffix


def assert_linear_time(run: Callable[[str], object], text: Callable[[int], str],
                       reference: Callable[[str], object] | None = None) -> None:
    """Fail when `run` takes more than `LIMIT` times as long on `text(FACTOR * LENGTH)`
    as on `text(LENGTH)`, or, with a `reference`, more than `LIMIT / FACTOR` times
    the reference's ratio.

    Every turn runs both inputs. The guard passes once two turns or more show
    a ratio within the limit, so it runs more turns only when the first ones
    were slow.
    """
    inputs = (text(LENGTH), text(FACTOR * LENGTH))
    timed = [run] if reference is None else [run, reference]
    least = [[float("inf"), float("inf")] for _ in timed]
    collecting = gc.isenabled()
    gc.disable()
    try:
        for turn in range(1, TURNS + 1):
            for function, times in zip(timed, least):
                for index, value in enumerate(inputs):
                    times[index] = min(times[index], _cpu_time_per_run(function, value))
            if turn >= 2 and _scaled_ratio(least) <= LIMIT:
                return
    finally:
        if collecting:
            gc.enable()
    (small, large), *compared = least
    scaled = "".join(f"; the reference took {after / before:.1f} times, so it scales to {_scaled_ratio(least):.1f}"
                     for before, after in compared)
    raise AssertionError(f"{FACTOR} times the input took {large / small:.1f} times the CPU time "
                         f"({small:.4f}s, then {large:.4f}s){scaled}; the limit is {LIMIT}")


def _scaled_ratio(least: list[list[float]]) -> float:
    """The run's ratio, scaled by `FACTOR` over the reference's ratio when there is one."""
    (small, large), *compared = least
    if not compared:
        return large / small
    [(before, after)] = compared
    return large / small * FACTOR * before / after


def _cpu_time_per_run(run: Callable[[str], object], value: str) -> float:
    runs = 0
    started = time.process_time()
    while (spent := time.process_time() - started) < LEAST_CPU_TIME:
        run(value)
        runs += 1
    return spent / runs
