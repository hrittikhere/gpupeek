"""Optional compact Kubernetes inventory. A disconnected stream never authorizes reuse."""

import concurrent.futures as cf
import json
import os
import subprocess
import threading
import time
from collections import Counter
from urllib.parse import urlencode

from . import cluster

LIVE = {"fieldSelector": "status.phase!=Succeeded,status.phase!=Failed"}
# Limit speculative kubectl lists even when many streams expire together.
_RENEWALS = threading.BoundedSemaphore(8)
RENEW_AHEAD = 30
START_GRACE = 0.25


def fields(obj, *keys):
    return {key: obj[key] for key in keys if key in obj}


def compact(pod, options):
    """Keep only schedule, attribution and exporter discovery data between refreshes."""
    spec, status, meta = pod["spec"], pod.get("status", {}), pod["metadata"]
    if status.get("phase") in ("Succeeded", "Failed"):
        return None
    if not (cluster.demand(spec) or cluster.exporter(pod, options.exporter_namespace)):
        return None
    m = fields(meta, "namespace", "name", "uid", "deletionTimestamp", "ownerReferences")
    keys = options.user_keys
    m["labels"] = fields(meta.get("labels", {}), "app", "app.kubernetes.io/name", *keys)
    m["annotations"] = fields(meta.get("annotations", {}), *keys)
    s = fields(spec, "nodeName", "serviceAccountName", "overhead")
    for key in ("containers", "initContainers"):
        s[key] = [fields(c, "name", "resources", "restartPolicy") for c in spec.get(key, ())]
    state = fields(status, "phase", "startTime")
    state["containerStatuses"] = [
        fields(c, "name", "user") for c in status.get("containerStatuses", ())
    ]
    return dict(metadata=m, spec=s, status=state)


class Resource:
    def __init__(self, options, kind, initial_timeout=300, *, background=False):
        self.options = options
        self.kind = kind
        self.path = f"/api/v1/{kind}?"
        self.selector = LIVE if kind == "pods" else {}
        self.lock = threading.Lock()
        self.listing = threading.Lock()
        self.process = None
        self.pending = None
        self.closed = False
        self.retry_after = 0
        self.lists = 0
        self.next_timeout = initial_timeout
        self.background = background
        self.timer = None
        self.changed = None
        self.renewals = self.renewal_failures = 0
        self._failure_reasons = Counter()

    @property
    def renewal_failure_reasons(self):
        """Return a detached snapshot of fixed labels, never kubectl or event text."""
        with self.lock:
            return dict(self._failure_reasons)

    def _failed_renewal(self, reason):
        # All updates run under self.lock, including timer and admission failures.
        self.renewal_failures += 1
        self._failure_reasons[reason] += 1

    def apply(self, rows, item, deleted=False):
        meta = item["metadata"]
        key = meta.get("namespace"), meta["name"]
        if deleted:
            if key in rows and rows[key]["metadata"].get("uid") == meta.get("uid"):
                del rows[key]
            return key
        if self.kind == "pods":
            row = compact(item, self.options)
        else:
            row = dict(
                metadata=fields(meta, "name", "uid", "labels", "deletionTimestamp"),
                spec=fields(item["spec"], "taints", "unschedulable"),
                status=fields(item["status"], "conditions", "addresses", "capacity", "allocatable"),
            )
        if row is None:
            rows.pop(key, None)
        else:
            rows[key] = row
        return key

    def valid(self):
        return (
            self.process is not None
            and self.process.poll() is None
            and time.monotonic() < self.expires
            and 0 <= time.time() - self.last_event <= 125
        )

    def _list(self, previous=None):
        self.lists += 1
        rows = {}
        query = dict(self.selector, limit=2000)
        while True:
            with self.lock:
                if self.closed or self.process is not previous:
                    raise RuntimeError("Inventory changed")
                limit = {}
                if previous is not None:
                    # Leave time for the new stream to start. Never begin a second
                    # page after the old stream has expired or disconnected.
                    if not self.valid():
                        raise TimeoutError
                    remaining = int(self.expires - time.monotonic()) - 5
                    limit["timeout"] = min(20, max(1, remaining))
            page = json.loads(
                cluster.read(self.options.context, self.path + urlencode(query), **limit)
            )
            for item in page["items"]:
                self.apply(rows, item)
            meta = page.get("metadata", {})
            query["continue"] = meta.get("continue")
            if not query["continue"]:
                return rows, meta.get("resourceVersion")

    def _open(self, version, rows):
        params = dict(
            self.selector,
            watch="true",
            resourceVersion=version,
            allowWatchBookmarks="true",
            timeoutSeconds=self.next_timeout,
        )
        proc = subprocess.Popen(
            [
                "kubectl",
                "--context",
                self.options.context,
                "get",
                "--output=",
                "--selector=",
                "--request-timeout=310s",
                "--raw",
                self.path + urlencode(params),
            ],
            stdout=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "KUBERC": "off"},
        )

        # Caller holds lock. No event can be applied until the stream is registered.
        try:
            threading.Thread(target=self.consume, args=(proc, rows), daemon=True).start()
        except (OSError, RuntimeError):
            proc.stdout.close()
            self._terminate(proc)
            raise
        return proc

    def _install(self, proc, rows, started):
        self.process, self.rows = proc, rows
        self.last_event = time.time()
        timeout, self.next_timeout = self.next_timeout, 300
        self.expires = started + timeout
        if self.background:
            delay = max(timeout / 2, timeout - RENEW_AHEAD)
            timer = threading.Timer(delay, self._renew, (proc,))
            timer.daemon = True
            try:
                timer.start()
                self.timer = timer
            except (OSError, RuntimeError):
                # The stream itself remains valid. Relist normally at expiry.
                self._failed_renewal("timerError")

    def read(self):
        # A healthy watch is readable even when its replacement list is slow.
        with self.lock:
            if self.valid():
                return list(self.rows.values())
        with self.listing:
            with self.lock:
                if self.closed:
                    raise RuntimeError("Inventory closed")
                if self.valid():
                    return list(self.rows.values())
                self.stop()
            rows, version = self._list()
            with self.lock:
                if version and not self.closed and time.monotonic() >= self.retry_after:
                    try:
                        started = time.monotonic()
                        proc = self._open(version, rows)
                        self._install(proc, rows, started)
                    except (OSError, RuntimeError):
                        self.retry_after = time.monotonic() + 300
                return list(rows.values())

    def _renew(self, previous):
        # One speculative attempt per stream. No retry loop on API or local pressure.
        with self.listing:
            with self.lock:
                if previous is not self.process or not self.valid():
                    return
                if not _RENEWALS.acquire(blocking=False):
                    self._failed_renewal("slotBusy")
                    return
                self.changed = set()
            promoted = False
            reason = "listError"
            try:
                rows, version = self._list(previous)
                with self.lock:
                    if not version or previous is not self.process or not self.valid():
                        return
                    started = time.monotonic()
                    reason = "watchError"
                    self._pending_error = False
                    self.pending = self._open(version, rows)
                # The candidate consumes events into its private list. Reject early
                # EOFs and API errors while the original stream still serves reads.
                time.sleep(START_GRACE)
                with self.lock:
                    if previous is not self.process or not self.valid():
                        return
                    if self.pending is None or self.pending.poll() is not None:
                        reason = "watchError" if self._pending_error else "earlyExit"
                        return
                    # resourceVersion is opaque. If the old stream saw changes
                    # that the new list misses, never roll the inventory back.
                    if any(self.rows.get(k) != rows.get(k) for k in self.changed):
                        reason = "conflict"
                        return
                    self._install(self.pending, rows, started)
                    self.pending = None
                    promoted = True
                    self.renewals += 1
                self._terminate(previous)
            except (
                OSError,
                RuntimeError,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                ValueError,
            ):
                pass  # Leave a still-valid stream in service until expiry.
            finally:
                with self.lock:
                    self.changed = None
                    discarded, self.pending = self.pending, None
                    if not promoted and not self.closed:
                        if previous is not self.process or not self.valid():
                            reason = "sourceInvalid"
                        self._failed_renewal(reason)
                _RENEWALS.release()
                self._terminate(discarded)

    def consume(self, proc, rows):
        start = time.monotonic()
        stream_error = False
        try:
            with proc.stdout as stream:
                for line in stream:
                    event = json.loads(line)
                    action = event["type"]
                    if action not in ("ADDED", "MODIFIED", "DELETED", "BOOKMARK"):
                        stream_error = True
                        break
                    with self.lock:
                        if proc is not self.process and proc is not self.pending:
                            return
                        if action != "BOOKMARK":
                            key = self.apply(rows, event["object"], deleted=action == "DELETED")
                            if proc is self.process and self.changed is not None:
                                self.changed.add(key)
                        if proc is self.process:
                            self.last_event = time.time()
        except (ValueError, KeyError, TypeError, OSError):
            stream_error = True
        finally:
            with self.lock:
                if proc is self.pending:
                    self._pending_error = stream_error
                    self.pending = None
                    self._terminate(proc)
                elif proc is self.process:
                    if time.monotonic() - start < 5:
                        # Includes missing watch permission. Keep listing normally.
                        self.retry_after = time.monotonic() + 300
                    self.stop()

    def stop(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        proc, self.process = self.process, None
        pending, self.pending = self.pending, None
        self.rows = {}
        self._terminate(proc)
        self._terminate(pending)

    @staticmethod
    def _terminate(proc):
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    def close(self):
        with self.lock:
            self.closed = True
            timer = self.timer
            self.stop()
        if timer is not None:
            # A running kubectl list has its own timeout. Closing cancels all
            # subsequent pages and no replacement watch can be installed.
            timer.join(timeout=START_GRACE + 0.1)


class Inventory:
    """Keep nodes and pods independently current, optionally refreshing before expiry."""

    def __init__(self, options, initial_timeout=300, *, background=False):
        self.sources = [
            Resource(options, kind, initial_timeout, background=background)
            for kind in ("nodes", "pods")
        ]

    def __call__(self):
        with cf.ThreadPoolExecutor(max_workers=2) as pool:
            return tuple(pool.map(lambda source: source.read(), self.sources))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for source in self.sources:
            source.close()
