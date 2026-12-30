"""Shared exporter transport, collection budgets and incremental results."""

import concurrent.futures as cf
import http.client
import io
import math
import time
import zlib
from collections import deque
from dataclasses import dataclass, replace

MAX_REPLY = 8 * 2**20
HEADERS = {"Accept-Encoding": "gzip", "Accept": "text/plain; version=0.0.4"}
PROGRESS = 0.15
WORKERS = 32
SIDE = 8  # Requests at a time for a second kind of exporter, which must not delay the first
# Even a stuck DNS resolver on a direct endpoint cannot accumulate new threads each round.
_POOL = cf.ThreadPoolExecutor(max_workers=WORKERS + SIDE, thread_name_prefix="gpupeek-dcgm")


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


def parallel(keys, found, fetch, budget, check=None, workers=WORKERS):
    """Collect into found until a single round deadline, regardless of the exporter count."""
    deadline = time.monotonic() + budget
    prior = getattr(found, "prior", {})
    current = getattr(found, "current", {})
    read_at = getattr(found, "read_at", {})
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
    waves = max(1, math.ceil(len(new) / workers))
    normal = deque(healthy)
    for offset in range(waves):
        normal.extend(new[offset::waves])

    def invoke(name, hint):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        # Probe new targets on large fleets without giving an entire round to the first wave.
        limit = max(3, budget / waves) if hint.ok is None else budget
        result = fetch(name, min(limit, remaining + 0.01, budget), hint)
        return time.time(), result, hint

    active = {}
    probing = 0
    try:
        while normal or retries or active:
            if time.monotonic() >= deadline:
                break
            while len(active) < workers and (normal or retries):
                # Reserve a few slots for recovery probes while healthy work remains.
                probe = bool(retries and (not normal or probing < max(1, workers // 8)))
                name = (retries if probe else normal).popleft()
                probing += probe
                hint = health[name]
                current[keys[name]] = replace(hint, ok=False, last_try=time.monotonic())
                future = _POOL.submit(invoke, name, replace(hint))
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
                    at, result, hint = answer
                    previous = current[keys[name]]
                    current[keys[name]] = replace(previous, ok=bool(result[0]), tls=hint.tls)
                    if result[0]:
                        read_at[name] = at
                    found[name] = result
    finally:
        for future in active:
            future.cancel()
    # Workers never publish results themselves, so a late answer cannot mutate a snapshot.
    for name in keys:
        found.setdefault(name, ([], "Collection deadline reached before a complete reply."))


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
