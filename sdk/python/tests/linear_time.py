"""A guard that a text function takes linear time, which a busy machine does not fail (#551).

The guard runs the function on an input of `LENGTH` characters and on one
`FACTOR` times as long, in turns, and compares the least CPU time each took.
Waiting for a CPU adds to elapsed time but not to CPU time, and the least of
several turns drops a turn that another process slowed down. Sixteen times the
input takes about 16 times as long when the work is linear and about 256 times
as long when it is quadratic. The guard fails above `LIMIT`, 48 times, which
is three times the linear ratio. So it catches quadratic work once that work
costs about 15% of the linear work at `LENGTH` characters. A larger `FACTOR`
catches a smaller quadratic term for the same work than a larger `LENGTH`
does.
"""

from __future__ import annotations

import gc
import time
from collections.abc import Callable

LENGTH = 64_000
FACTOR = 16
LIMIT = 3 * FACTOR
TURNS = 5


def repeated(prefix: str, unit: str, suffix: str = "") -> Callable[[int], str]:
    """Inputs of about a given length: `unit` repeated between `prefix` and `suffix`."""
    return lambda length: prefix + unit * (length // len(unit)) + suffix


def assert_linear_time(run: Callable[[str], object], text: Callable[[int], str]) -> None:
    """Fail when `run` takes more than `LIMIT` times as long on `text(FACTOR * LENGTH)`
    as on `text(LENGTH)`.

    Every turn runs both inputs. The guard passes once two turns or more show
    a ratio within the limit, so it runs more turns only when the first ones
    were slow.
    """
    inputs = (text(LENGTH), text(FACTOR * LENGTH))
    least = [float("inf"), float("inf")]
    collecting = gc.isenabled()
    gc.disable()
    try:
        for turn in range(1, TURNS + 1):
            for index, value in enumerate(inputs):
                started = time.process_time()
                run(value)
                least[index] = min(least[index], time.process_time() - started)
            if turn >= 2 and least[1] <= LIMIT * least[0]:
                return
    finally:
        if collecting:
            gc.enable()
    small, large = least
    raise AssertionError(f"{FACTOR} times the input took {large / small:.1f} times the CPU time "
                         f"({small:.4f}s, then {large:.4f}s); the limit is {LIMIT}")
