"""Optional compact Kubernetes inventory. A disconnected stream never authorizes reuse."""

import concurrent.futures as cf
import json
import os
import subprocess
import threading
import time
from urllib.parse import urlencode

from . import cluster

LIVE = {"fieldSelector": "status.phase!=Succeeded,status.phase!=Failed"}


def fields(obj, *keys):
    return {key: obj[key] for key in keys if key in obj}


def compact(pod, options):
    """Keep only schedule, attribution and exporter discovery data between refreshes."""
    spec, status, meta = pod["spec"], pod.get("status", {}), pod["metadata"]
    if status.get("phase") in ("Succeeded", "Failed"):
        return None
    if not (
        cluster.demand(spec)
        or cluster.exporter(pod, options.exporter_namespace)
        or cluster.link_exporter(pod, options)
    ):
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
    def __init__(self, options, kind):
        self.options = options
        self.kind = kind
        self.path = f"/api/v1/{kind}?"
        self.selector = LIVE if kind == "pods" else {}
        self.lock = threading.Lock()
        self.process = None
        self.closed = False
        self.retry_after = 0

    def apply(self, rows, item, deleted=False):
        meta = item["metadata"]
        key = meta.get("namespace"), meta["name"]
        if deleted:
            if key in rows and rows[key]["metadata"].get("uid") == meta.get("uid"):
                del rows[key]
            return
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

    def read(self):
        with self.lock:
            if self.closed:
                raise RuntimeError("Inventory closed")
            if self.process is not None:
                if self.process.poll() is None and 0 <= time.time() - self.last_event <= 125:
                    return list(self.rows.values())
                self.stop()
        # Every disconnect, expiration or error (including HTTP 410) requires a fresh list.
        rows = {}
        query = dict(self.selector, limit=2000)
        while True:
            page = json.loads(cluster.read(self.options.context, self.path + urlencode(query)))
            for item in page["items"]:
                self.apply(rows, item)
            meta = page.get("metadata", {})
            query["continue"] = meta.get("continue")
            if not query["continue"]:
                break
        version = meta.get("resourceVersion")
        with self.lock:
            if version and not self.closed and time.monotonic() >= self.retry_after:
                params = dict(
                    self.selector,
                    watch="true",
                    resourceVersion=version,
                    allowWatchBookmarks="true",
                    timeoutSeconds=300,
                )
                try:
                    self.process = subprocess.Popen(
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
                except OSError:
                    self.retry_after = time.monotonic() + 300
                else:
                    self.rows, self.last_event = rows, time.time()
                    threading.Thread(target=self.consume, args=(self.process,), daemon=True).start()
            return list(rows.values())

    def consume(self, proc):
        start = time.monotonic()
        try:
            with proc.stdout as stream:
                for line in stream:
                    event = json.loads(line)
                    action = event["type"]
                    if action not in ("ADDED", "MODIFIED", "DELETED", "BOOKMARK"):
                        break
                    with self.lock:
                        if proc is not self.process:
                            return
                        if action != "BOOKMARK":
                            self.apply(self.rows, event["object"], deleted=action == "DELETED")
                        self.last_event = time.time()
        except (ValueError, KeyError, TypeError, OSError):
            pass
        finally:
            with self.lock:
                if proc is self.process:
                    if time.monotonic() - start < 5:
                        # Includes missing watch permission. Keep listing normally.
                        self.retry_after = time.monotonic() + 300
                    self.stop()

    def stop(self):
        proc, self.process = self.process, None
        self.rows = {}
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
            self.stop()


class Inventory:
    def __init__(self, options):
        self.sources = [Resource(options, kind) for kind in ("nodes", "pods")]

    def __call__(self):
        with cf.ThreadPoolExecutor(max_workers=2) as pool:
            return tuple(pool.map(lambda source: source.read(), self.sources))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        for source in self.sources:
            source.close()
