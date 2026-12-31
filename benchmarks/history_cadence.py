"""Compare 24 hours of disk-backed SQLite history at two sampling cadences."""

import datetime as dt
import json
import math
import platform
import sqlite3
import statistics
import tempfile
import time
from pathlib import Path

from gpupeek import history

from .read_load import CONTEXT, END, fixture

GPUS = 44
MINUTES = 1440
CADENCES = (60, 30)
QUERY_RUNS = 21
START = END - MINUTES * 60
GIB = 2**30


def stamp(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def timings(values):
    return dict(
        count=len(values),
        median_ms=round(statistics.median(values), 3),
        p95_ms=round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 3),
        max_ms=round(max(values), 3),
        total_ms=round(sum(values), 3),
    )


def measure_queries(query, reference):
    """Time the backend query and check the result outside its timed interval."""
    elapsed = []
    for _ in range(QUERY_RUNS):
        started = time.perf_counter_ns()
        result = query()
        elapsed.append((time.perf_counter_ns() - started) / 1e6)
        assert result == reference
    result = timings(elapsed)
    result["json_bytes"] = len(json.dumps(reference, separators=(",", ":")).encode())
    return result


def run(path, snapshot, cadence):
    """Write full snapshots and independently validate each chart point and idle estimate."""
    cards = [device for node in snapshot["nodes"] for device in node["devices"]]
    jobs = [job for node in snapshot["nodes"] for job in node["jobs"]]
    allocated = sum(job["count"] for job in jobs)
    idle_job = jobs[0]
    for job in jobs:
        job["started"] = stamp(START)
    expected, writes = [], []
    for ts in range(START, END + 1, cadence):
        # Compare identical device readings wherever the two timelines intersect.
        step = (ts - START) // min(CADENCES)
        snapshot["time"] = stamp(ts)
        util = memory = watts = 0
        for i, card in enumerate(cards):
            pod = card["pod"]
            pct = 10 + (step * 3 + i * 7) % 90 if pod and pod != idle_job["pod"] else 0
            gib = 12 + (step + i) % 54 if pod else 0
            draw = 65 + pct * 5
            card.update(util=pct / 100, used=gib * GIB, watts=draw, sampleAt=ts)
            util += pct
            memory += gib
            watts += draw
        expected.append((ts, round(util / GPUS, 4), round(100 * memory / (80 * GPUS), 4), watts))
        started = time.perf_counter_ns()
        history.record(path, snapshot)
        writes.append((time.perf_counter_ns() - started) / 1e6)

    def charts():
        return history.chart_rows(
            path, CONTEXT, MINUTES, END, columns=history.DCGM_KEYS, readonly=True
        )

    def dashboard():
        return history.dashboard(path, CONTEXT, MINUTES, END, readonly=True)

    assert history.contexts(path) == [(CONTEXT, len(expected), START, END)]
    assert len(expected) == (END - START) // cadence + 1
    chart = charts()
    full = dashboard()
    assert chart == expected
    assert [tuple(p[k] for k in history.DCGM_KEYS) for p in full["series"]] == expected
    for point in full["series"]:
        assert (point["allocated"], point["free"]) == (allocated, GPUS - allocated)
        for key in ("gpuCount", "utilCount", "memoryCount", "powerCount"):
            assert point[key] == GPUS
    hours = allocated * MINUTES / 60
    idle_hours = idle_job["count"] * MINUTES / 60
    assert full["users"] == [dict(
        user=idle_job["user"], source=idle_job["source"],
        gpuHours=hours, idleHours=idle_hours, skippedHours=0,
    )]
    assert sum(row["count"] for row in full["idle"]) == allocated
    assert [row["pod"] for row in full["idle"] if row["sustained"]] == [idle_job["pod"]]
    report = history.report(path)
    assert len(report) == len(jobs)
    assert sum(row["estimated_gpu_hours"] for row in report) == hours
    assert all(row["skipped_gpu_hours"] == 0 for row in report)
    return dict(
        cadence_seconds=cadence,
        points=len(expected),
        disk_bytes=path.stat().st_size,
        gpu_hours=hours,
        idle_gpu_hours=idle_hours,
        record=timings(writes),
        charts=measure_queries(charts, chart),
        full_history=measure_queries(dashboard, full),
    )


def main():
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="gpupeek-history-") as temp:
        folder = Path(temp)
        snapshot, _ = fixture(folder / "seed.sqlite", GPUS, 0)
        snapshot.pop("diagnostics", None)
        cases = [run(folder / f"{cadence}.sqlite", snapshot, cadence) for cadence in CADENCES]
    result = dict(
        python=platform.python_version(),
        platform=platform.system(),
        architecture=platform.machine(),
        sqlite=sqlite3.sqlite_version,
        gpus=GPUS,
        nodes=len(snapshot["nodes"]),
        duration_hours=MINUTES // 60,
        warm_queries_per_case=QUERY_RUNS,
        elapsed_seconds=round(time.perf_counter() - started, 3),
        cases=cases,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
