"""Two scheduled readings per cadence, adapted from benchmarks/resources.py."""

import contextlib
import json
import os
import statistics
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

NAMES = ["lab-0"]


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
                done.wait(90)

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
    deadline = time.monotonic() + 75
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


def run(step):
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
            watch=True,
            background_watch=True,
            sample_seconds=step,
            ephemeral_proxies=False,
            audit_log=None,
            exporter_namespace="lab",
            exporter_port=9400,
            user_keys=[],
            tolerate=[],
            scrape_budget=5,
        )
        view = Dashboard(options)
        view.sampler.spread = 0
        with view:
            cold = observe(view, 1, True)
            first = view.detail(0)[1]
            repeat = observe(view, 2, True)
            second = view.detail(0)[1]
            from datetime import datetime

            gap = (
                datetime.fromisoformat(second["time"]) - datetime.fromisoformat(first["time"])
            ).total_seconds()
            assert abs(gap - step) <= 1
            background = second["collection"]["backgroundWatch"]
            assert background["failures"] == 0
        assert counts[0] == Counter(lists=2, watches=2, metrics=22), counts
        return dict(
            step_seconds=step,
            timestamp_gap_seconds=gap,
            first=cold,
            repeat=repeat,
            requests=counts[0],
            background=background,
        )


if __name__ == "__main__":
    for step in (60, 30):
        result = run(step)
        print(result, flush=True)
        Path(str(step), "watch.json").write_text(json.dumps(result, indent=2))
