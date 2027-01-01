"""Shared exporter transport, collection budgets and incremental results."""

import concurrent.futures as cf
import http.client
import io
import math
import threading
import time
import zlib
from collections import deque
from dataclasses import dataclass, replace

MAX_REPLY = 8 * 2**20
HEADERS = {"Accept-Encoding": "gzip", "Accept": "text/plain; version=0.0.4"}
PROGRESS = 0.15
WORKERS = 32
# Even a stuck DNS resolver on a direct endpoint cannot accumulate new threads each round.
_POOL = cf.ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="gpupeek-dcgm")


def text(reply, limit=MAX_REPLY):
    """Bound both wire bytes and expanded data. Reject partial and concatenated streams."""
    body = reply.read(limit + 1)
    if len(body) > limit or reply.length:
        raise ValueError("Reply is too long or was cut off")
    encoding = reply.getheader("Content-Encoding", "identity").lower().strip()
    if encoding == "gzip":
        stream = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            body = stream.decompress(body, limit + 1)
        except zlib.error as exc:
            raise ValueError("Invalid gzip data") from exc
        if len(body) > limit or not stream.eof or stream.unused_data or stream.unconsumed_tail:
            raise ValueError("Invalid or oversized gzip data")
    elif encoding != "identity":
        raise ValueError("Unsupported exporter encoding")
    return body.decode()


class _Reader(io.RawIOBase):
    """Bound each read by the time remaining, even on TLS sockets with slow replies."""

    def __init__(self, sock, deadline):
        self.sock = sock
        self.deadline = deadline
        self.raw = sock.makefile("rb", buffering=0)

    def readable(self):
        return True

    def readinto(self, buf):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)
        return self.raw.readinto(buf)

    def close(self):
        self.raw.close()
        super().close()


def deadline_response(timeout):
    """Adapt HTTPResponse's socket.makefile reader without changing TLS verification."""
    deadline = time.monotonic() + timeout

    def response(sock, *args, **kwargs):
        class Source:
            def makefile(self, mode):
                return io.BufferedReader(_Reader(sock, deadline))

        return http.client.HTTPResponse(Source(), *args, **kwargs)

    return response


@dataclass
class Health:
    ok: bool | None = None
    last_try: float = 0
    tls: bool = False


class Results(dict):
    """Store only protocol and health hints across refreshes, never sample values."""

    def __init__(self, options):
        super().__init__()
        self.prior = getattr(options, "_exporter_health", {})
        options._exporter_health = self.current = {}
        self.read_at = {}
        self.stats = None
        self.pool = getattr(options, "_scrape_pool", None)


def parallel(keys, found, fetch, budget, check=None):
    """Collect into found until a single round deadline, regardless of the exporter count."""
    start = time.monotonic()
    deadline = start + budget
    starts = {}
    lock = threading.Lock()
    prior = getattr(found, "prior", {})
    current = getattr(found, "current", {})
    read_at = getattr(found, "read_at", {})
    pool = getattr(found, "pool", None) or _POOL
    health = {}
    for name, key in keys.items():
        health[name] = current[key] = prior.get(key, Health())
    healthy = [name for name, h in health.items() if h.ok]
    new = [name for name, h in health.items() if h.ok is None]
    retries = deque(
        sorted(
            (name for name, h in health.items() if h.ok is False),
            key=lambda n: health[n].last_try,
        )
    )
    # Spread the first wave across the list. Adjacent hosts often fail together.
    waves = max(1, math.ceil(len(new) / WORKERS))
    normal = deque(healthy)
    for offset in range(waves):
        normal.extend(new[offset::waves])

    def invoke(name, hint):
        # A submitted job may wait in the shared pool until its entire budget is gone.
        with lock:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                return None
            starts[name] = now
        # Probe new targets on large fleets without giving an entire round to the first wave.
        limit = max(3, budget / waves) if hint.ok is None else budget
        result = fetch(name, min(limit, remaining + 0.01, budget), hint)
        return time.time(), result, hint, time.monotonic() - now

    active = {}
    durations = []
    first_device = None
    probing = 0
    try:
        while normal or retries or active:
            if time.monotonic() >= deadline:
                break
            while len(active) < WORKERS and (normal or retries):
                # Reserve a few slots for recovery probes while healthy work remains.
                probe = bool(retries and (not normal or probing < WORKERS // 8))
                name = (retries if probe else normal).popleft()
                probing += probe
                hint = health[name]
                future = pool.submit(invoke, name, replace(hint))
                active[future] = name, probe
            done, _ = cf.wait(
                active,
                min(0.2, max(0, deadline - time.monotonic())),
                return_when=cf.FIRST_COMPLETED,
            )
            if check and not done:
                check()
            for future in done:
                name, probe = active.pop(future)
                probing -= probe
                answer = future.result()
                if answer is not None:
                    at, result, hint, duration = answer
                    durations.append(duration)
                    current[keys[name]] = replace(hint, ok=bool(result[0]), last_try=starts[name])
                    if result[0]:
                        read_at[name] = at
                        finished = starts[name] + duration
                        if first_device is None or finished < first_device:
                            first_device = finished
                    found[name] = result
    finally:
        for future in active:
            future.cancel()
    # Workers never publish results themselves, so a late answer cannot mutate a snapshot.
    with lock:
        attempted = starts.copy()
    answered = len(durations)
    for name, key in keys.items():
        if name in found:
            continue
        if name in attempted:
            current[key] = replace(health[name], ok=False, last_try=attempted[name])
            found[name] = ([], "Collection deadline reached before a complete reply.")
        else:
            # Keep the last known health and retry order when local capacity ran out.
            found[name] = ([], "Collection deadline reached before the exporter read started.")
    if not isinstance(found, Results):
        return
    durations.sort()
    found.stats = dict(
        targets=len(keys),
        withDevices=len(read_at),
        failed=answered - len(read_at),
        expired=len(attempted) - answered,
        skipped=len(keys) - len(attempted),
        budgetMs=round(1000 * budget, 2),
        elapsedMs=round(1000 * (time.monotonic() - start), 2),
        firstDeviceMs=round(1000 * (first_device - start), 2) if first_device is not None else None,
        maxStartDelayMs=round(1000 * (max(attempted.values()) - start), 2) if attempted else None,
        meanReadMs=round(1000 * sum(durations) / answered, 2) if answered else None,
        p95ReadMs=round(1000 * durations[math.ceil(0.95 * answered) - 1], 2) if answered else None,
    )


def updates(task, targets, found):
    """A first inventory, batches of changed rows, then a complete snapshot."""
    shown = set()
    number = 1
    yield number, ()
    while cf.wait([task], PROGRESS).not_done:
        changed = found.keys() - shown
        if changed:
            shown.update(changed)
            number += 1
            yield number, changed
    task.result()
    for name in targets:
        found.setdefault(name, ([], "GPUpeek could not read the exporter's answer."))
    yield None, targets.keys() - shown
