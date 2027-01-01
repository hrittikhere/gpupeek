"""Staggered collection with independent exporter pools and cache-only reads."""

import concurrent.futures as cf
import json
import math
import random
import subprocess
import threading
import time
from dataclasses import dataclass

from . import scrape


@dataclass
class _Context:
    index: int
    name: str
    pool: int
    phase: float = 0
    due: float = 0
    running: bool = False
    attempts: int = 0
    accounted: int = 0
    missed_slots: int = 0
    overruns: int = 0
    failures: int = 0
    error: str | None = None
    lag: float | None = None
    duration: float | None = None
    revision: int = 0
    observed: float | None = None
    completed: float | None = None
    telemetry: float | None = None
    missing: int = 0
    # Keep one immutable pair. Client and collector mutations cannot affect other readers.
    snapshot: str | None = None
    summary: str = "{}"


def _failure(exc):
    # kubectl arguments, server replies and login helper output can contain credentials.
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        return "Collection timed out"
    if isinstance(exc, PermissionError):
        return "Permission denied"
    return "Collection failed"


class Fleet:
    """Run at most workers collections per pool. Bind each collector to scrape_pool(name).

    fetch(name) returns a complete snapshot. summarize(snapshot) returns only fields
    suitable for the context list. Both run outside the cache lock.
    """

    def __init__(
        self,
        names,
        fetch,
        summarize,
        *,
        interval=60,
        workers=4,
        pools=2,
        spread=None,
        stale_after=None,
        backoff_cap=None,
        once=False,
    ):
        self.names = tuple(names)
        if not self.names or len(set(self.names)) != len(self.names) or not all(self.names):
            raise ValueError("Provide unique, nonempty context names")
        if any(type(n) is not int or n < 1 for n in (workers, pools)):
            raise ValueError("Pool and worker counts must be positive integers")
        self.interval = interval
        self.once = once
        self.spread = interval if spread is None else spread
        self.stale_after = 2 * interval if stale_after is None else stale_after
        self.backoff_cap = 8 * interval if backoff_cap is None else backoff_cap
        for seconds in (interval, self.stale_after, self.backoff_cap):
            if not math.isfinite(seconds) or seconds <= 0:
                raise ValueError("Intervals must be finite and positive")
        if not 0 <= self.spread <= interval:
            raise ValueError("Spread must be between zero and the collection interval")

        self.fetch = fetch
        self.summarize = summarize
        pools = min(pools, len(self.names))
        self._contexts = [_Context(i, name, i % pools) for i, name in enumerate(self.names)]
        self._exporters = [
            cf.ThreadPoolExecutor(scrape.WORKERS, thread_name_prefix=f"gpupeek-dcgm-{i}")
            for i in range(pools)
        ]
        self._changed = threading.Condition()
        self._stopping = False
        self._threads = []
        # A worker admits its own next context. There is no executor backlog of
        # already-due jobs, even when every context misses several intervals.
        for i in range(pools):
            group = self._contexts[i::pools]
            for j in range(min(workers, len(group))):
                self._threads.append(
                    threading.Thread(
                        target=self._worker, args=(group,), name=f"gpupeek-fleet-{i}-{j}"
                    )
                )

    def scrape_pool(self, name):
        return self._exporters[self._contexts[self.names.index(name)].pool]

    def __enter__(self):
        start = time.monotonic()
        for ctx in self._contexts:
            ctx.due = ctx.phase = start + self.spread * ctx.index / len(self.names)
        try:
            for thread in self._threads:
                thread.start()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, *exc):
        self.close()

    def wait_initial(self, timeout=None):
        """Wait for one completed attempt in every context, including failures."""
        with self._changed:

            def ready():
                return all(c.duration is not None for c in self._contexts)

            self._changed.wait_for(lambda: self._stopping or ready(), timeout)
            return ready()

    def close(self):
        with self._changed:
            self._stopping = True
            self._changed.notify_all()
        for thread in self._threads:
            if thread.ident is not None:
                thread.join()
        for executor in self._exporters:
            executor.shutdown(cancel_futures=True)

    def _worker(self, group):
        while True:
            with self._changed:
                if self._stopping:
                    return
                available = (
                    c for c in group if not c.running and (not self.once or c.duration is None)
                )
                ctx = min(available, key=lambda c: c.due, default=None)
                if ctx is None:  # Every one-shot attempt has started.
                    return
                started = time.monotonic()
                if ctx.due > started:
                    self._changed.wait(ctx.due - started)
                    continue
                ctx.running = True
            self._collect(ctx, started)

    def _collect(self, ctx, started):
        observed = time.time()
        error = None
        try:
            reading = self.fetch(ctx.name)
            if (
                reading.get("partial")
                or reading.get("error")
                or reading.get("cluster", ctx.name) != ctx.name
            ):
                raise ValueError("Expected a complete reading for the requested context")
            summary = self.summarize(reading)
            measured = any(summary.get(k) for k in ("utilCount", "memoryCount", "powerCount"))
            missing = summary.get("gpuCount", 0) > 0 and not (
                measured or summary.get("metricsDisabled")
            )
            snapshot = json.dumps(reading, allow_nan=False, separators=(",", ":"))
            encoded = json.dumps(summary, allow_nan=False, separators=(",", ":"))
        except Exception as exc:  # noqa: BLE001 - a broken collector must not stop pool peers
            error = _failure(exc)

        with self._changed:
            end = time.monotonic()
            ctx.running = False
            ctx.lag = started - ctx.due
            ctx.duration = end - started
            ctx.error = error
            ctx.attempts += 1
            cycle = math.floor((end - ctx.phase) / self.interval) + 1
            if not self.once:
                # Count the original cadence slots through this completion. A
                # delayed start belongs to its due slot. A jittered retry can
                # fill its own slot but cannot erase a miss or count twice.
                offset = (ctx.due - ctx.phase) / self.interval
                due_slot = math.floor(offset) if ctx.failures else round(offset)
                filled = int(due_slot >= ctx.accounted)
                ctx.missed_slots += max(0, cycle - ctx.accounted - filled)
                ctx.accounted = cycle
                ctx.overruns += int(end - ctx.due >= self.interval)
            if error:
                ctx.failures += 1
                delay = min(self.backoff_cap, self.interval * 2 ** min(ctx.failures - 1, 30))
                ctx.due = end + random.uniform(0.75 * delay, delay)
            else:
                ctx.failures = 0
                ctx.snapshot, ctx.summary = snapshot, encoded
                ctx.revision += 1
                ctx.observed, ctx.completed = observed, time.time()
                ctx.missing = ctx.missing + 1 if missing else 0
                if measured:
                    ctx.telemetry = observed
                # Skip missed ticks and return to the original phase after a retry.
                ctx.due = ctx.phase + cycle * self.interval
            self._changed.notify_all()

    def _status(self, ctx, now):
        age = None if ctx.observed is None else max(0, now - ctx.observed)
        if ctx.error:
            state = "failed"
        elif age is None:
            state = "pending"
        elif now < ctx.observed or age >= self.stale_after:
            state = "stale"
        else:
            state = "fresh"
        return {
            "index": ctx.index,
            "name": ctx.name,
            "pool": ctx.pool,
            "interval": self.interval,
            "revision": ctx.revision,
            "state": state,
            "failed": bool(ctx.error),
            "stale": state in ("failed", "stale"),
            "inFlight": ctx.running,
            "attempts": ctx.attempts,
            "missedSlots": ctx.missed_slots,
            "overruns": ctx.overruns,
            "error": ctx.error,
            "consecutiveFailures": ctx.failures,
            "ageSeconds": None if age is None else round(age, 3),
            "lastSuccessAt": ctx.completed,
            "lastTelemetryAt": ctx.telemetry,
            "missingRounds": ctx.missing,
            "telemetryGap": ctx.missing >= 2,
            "lagMs": None if ctx.lag is None else round(1000 * ctx.lag, 2),
            "durationMs": None if ctx.duration is None else round(1000 * ctx.duration, 2),
            "scheduledToCompleteMs": (
                None if ctx.lag is None else round(1000 * (ctx.lag + ctx.duration), 2)
            ),
        }

    def rows(self):
        """Return the last summaries in configured order, including failed and pending rows."""
        with self._changed:
            now = time.time()
            rows = [(c.summary, self._status(c, now)) for c in self._contexts]
        return [json.loads(summary) | status for summary, status in rows]

    def detail(self, index):
        """Return one last good reading and its current status, or None before first success."""
        if type(index) is not int or not 0 <= index < len(self._contexts):
            raise IndexError("Unknown context")
        with self._changed:
            ctx = self._contexts[index]
            snapshot, summary = ctx.snapshot, ctx.summary
            status = self._status(ctx, time.time())
        if snapshot is None:
            return None
        return dict(json.loads(snapshot), fleet=json.loads(summary) | status)
