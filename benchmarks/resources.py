"""Loopback-only fleet resource check. Requires kubectl, pgrep and ps on macOS or Linux."""

import argparse
import contextlib
import json
import os
import platform
import statistics
import subprocess
import tempfile
import threading
import time
from collections import Counter
from functools import partial
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from benchmarks import sampler
from benchmarks.fleet import payload
from gpupeek import cluster, server
from gpupeek.multicluster import Dashboard

NAMES = [f"lab-{i}" for i in range(4)]
PERIOD = 3


def children(pid):
    # Only query children of this benchmark or its own subprocesses.
    result = subprocess.run(
        ["pgrep", "-P", str(pid)], check=False, stdout=subprocess.PIPE, timeout=2, text=True
    )
    if result.returncode == 1:
        return []
    result.check_returncode()
    return [int(n) for n in result.stdout.split()]


def resident():
    pending = children(os.getpid())
    if not pending:
        return {"children": 0, "summed_rss_mib": 0}
    pids = []
    while pending:
        pid = pending.pop()
        pids.append(pid)
        pending.extend(children(pid))
    # RSS includes shared pages in every process. This sum is not unique memory.
    rss = subprocess.check_output(
        ["ps", "-p", ",".join(map(str, pids)), "-o", "rss="], timeout=2, text=True
    ).split()
    assert len(rss) == len(pids)
    return {"children": len(pids), "summed_rss_mib": round(sum(map(int, rss)) / 1024, 2)}


@contextlib.contextmanager
def api(name, counts):
    (nodes, pods), _ = sampler.fixture()
    metrics = {}
    for i, (node, pod) in enumerate(zip(nodes, pods)):
        host, exporter = f"{name}-node-{i}", f"dcgm-exporter-{name}-{i}"
        node["metadata"].update(name=host, uid=host)
        pod["metadata"].update(name=exporter, uid=exporter)
        pod["spec"]["nodeName"] = host
        path = f"/api/v1/namespaces/lab/pods/{exporter}:9400/proxy/metrics"
        metrics[path] = payload(4).replace("GPU-", f"GPU-{name}-{i}-").encode()
    lists = {"/api/v1/nodes": nodes, "/api/v1/pods": pods}
    done = threading.Event()
    lock = threading.Lock()

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            watch = parse_qs(url.query).get("watch") == ["true"]
            if url.path in metrics:
                body = metrics[url.path]
                kind = "metrics"
            elif url.path in lists:
                items = lists[url.path]
                if watch:
                    obj = items[0]
                    meta = dict(obj["metadata"], resourceVersion="2")
                    if items is nodes:
                        meta["labels"] = {cluster.GPU + ".product": "watch-applied"}
                    event = {"type": "MODIFIED", "object": dict(obj, metadata=meta)}
                    body = (json.dumps(event) + "\n").encode()
                    kind = "watches"
                else:
                    body = json.dumps(
                        {"items": items, "metadata": {"resourceVersion": "1"}}
                    ).encode()
                    kind = "lists"
            else:
                self.send_error(404)
                return
            with lock:
                counts[kind] += 1
            self.send_response(200)
            self.send_header(
                "Content-Type", "text/plain" if kind == "metrics" else "application/json"
            )
            if not watch:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            if watch:
                done.wait(20)

        def log_message(self, *args):
            pass

    with server.Server(("127.0.0.1", 0), Api) as srv:
        thread = threading.Thread(target=srv.serve_forever, args=(0.02,))
        thread.start()
        try:
            yield f"http://127.0.0.1:{srv.server_port}"
        finally:
            done.set()
            srv.shutdown()
            thread.join()


def observe(view, revision, watch):
    deadline = time.monotonic() + 12
    while True:
        rows = view.overview()["rows"]
        if any(r["failed"] for r in rows):
            raise RuntimeError("Synthetic inventory unavailable")
        if all(r["revision"] >= revision for r in rows):
            break
        if time.monotonic() >= deadline:
            raise TimeoutError("Missing synthetic fleet reading")
        time.sleep(0.01)
    for i, row in enumerate(rows):
        name = NAMES[i]
        code, data = view.detail(i)
        assert code == 200 and data["cluster"] == row["name"] == name
        assert row["revision"] == revision and row["verifiedGpus"] == sampler.GPUS
        assert all(row[k] == sampler.GPUS for k in sampler.METRICS)
        for node in data["nodes"]:
            assert node["name"].startswith(name + "-")
            assert all(d["uuid"].startswith(f"GPU-{name}-") for d in node["devices"])
        marked = sum(n["model"] == "watch-applied" for n in data["nodes"])
        assert marked == int(watch and revision == 2)
    return {
        "completed_contexts": len(rows),
        "verified_gpus": sum(r["verifiedGpus"] for r in rows),
        "median_inventory_ms": round(
            statistics.median(r["collection"]["inventoryMs"] for r in rows), 2
        ),
        "median_gateway_ms": round(
            statistics.median(r["collection"]["exporters"]["gatewayMs"] for r in rows), 2
        ),
        "median_duration_ms": round(statistics.median(r["durationMs"] for r in rows), 2),
    }


def run(watch, ephemeral=False):
    counts = [Counter() for _ in NAMES]
    with contextlib.ExitStack() as stack:
        home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        config = {"apiVersion": "v1", "kind": "Config", "clusters": [], "contexts": []}
        for name, calls in zip(NAMES, counts):
            address = stack.enter_context(api(name, calls))
            config["clusters"].append({"name": name, "cluster": {"server": address}})
            config["contexts"].append({"name": name, "context": {"cluster": name, "user": ""}})
        path = home / "config"
        path.write_text(json.dumps(config))
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "KUBECONFIG": str(path),
            "KUBERC": "off",
            "NO_PROXY": "127.0.0.1",
        }
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(cluster, "read", partial(cluster.read, timeout=5)))
        stack.enter_context(patch.object(cluster, "WAIT", 5))
        options = SimpleNamespace(
            fleet=NAMES,
            demo_fleet=False,
            disjoint=True,
            fleet_pools=2,
            fleet_workers=2,
            history=None,
            once=False,
            no_metrics=False,
            watch=watch,
            ephemeral_proxies=ephemeral,
            audit_log=None,
            exporter_namespace="lab",
            exporter_port=9400,
            user_keys=[],
            tolerate=[],
            scrape_budget=5,
        )
        view = Dashboard(options)
        view.sampler.interval, view.sampler.spread = PERIOD, 0
        with view:
            cold = observe(view, 1, watch)
            if ephemeral:
                assert not children(os.getpid())
            warm = observe(view, 2, watch)
            resources = resident()
            if ephemeral:
                assert resources["children"] == 0
            closing = time.monotonic()
        shutdown = round(1000 * (time.monotonic() - closing), 2)
        assert not children(os.getpid())
        expected = Counter(lists=2 if watch else 4, watches=2 if watch else 0, metrics=22)
        assert all(c == expected for c in counts)
        return {
            "watch": watch,
            "ephemeral_proxies": ephemeral,
            "cold": cold,
            "repeat": warm,
            "requests": sum(counts, Counter()),
            "idle_after_repeat": resources,
            "shutdown_ms": shutdown,
        }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ephemeral-proxies", action="store_true", help="Run only list mode with fresh proxies"
    )
    args = parser.parse_args()
    runs = [run(False, ephemeral=True)] if args.ephemeral_proxies else [run(False), run(True)]
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "platform": platform.system(),
                "contexts": len(NAMES),
                "period_s": PERIOD,
                "gpus_per_context": sampler.GPUS,
                "rss_note": "Child RSS only. Shared pages count once per process. Not peak or unique memory.",
                "runs": runs,
            },
            indent=2,
        )
    )
