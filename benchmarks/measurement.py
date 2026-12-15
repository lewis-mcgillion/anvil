"""Shared report fields for benchmarks: percentile summaries and host details."""

import os
import platform
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


def summary(samples: list[float]) -> dict:
    """Raw samples plus p50, p95, p99 and max, all in the samples' unit."""
    quantiles = statistics.quantiles(samples, n=100, method="inclusive")
    return {"count": len(samples), "samples": [round(value, 4) for value in samples],
            "p50": round(statistics.median(samples), 4), "p95": round(quantiles[94], 4),
            "p99": round(quantiles[98], 4), "max": round(max(samples), 4)}


def host() -> dict:
    def first(path: str, prefix: str) -> str | None:
        try:
            lines = Path(path).read_text().splitlines()
        except OSError:
            return None
        return next((line.split(":", 1)[1].strip() for line in lines if line.startswith(prefix)), None)

    revision = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True,
                              cwd=Path(__file__).resolve().parent).stdout.strip()
    return {"uname": " ".join(platform.uname()),
            "cpu": first("/proc/cpuinfo", "model name") or platform.processor(),
            "cpu_count": os.cpu_count(), "memory": first("/proc/meminfo", "MemTotal"),
            "python": sys.version.split()[0], "revision": revision or None,
            "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
