"""Loopback HTTP bursts against a populated Dashboard with two active SQLite writers."""

import concurrent.futures as cf
import copy
import datetime as dt
import json
import math
import platform
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks.read_load import fixture, request, unpack
from gpupeek import cluster, history, server
from gpupeek.multicluster import Dashboard

NAMES = [f"lab-{i}" for i in range(90)]
GPU_COUNT = 44
CLIENTS, BURSTS = 16, 5


def stamp(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def validate(route, index, body):
    data = json.loads(body)
    if route == "fleet":
        rows = data["rows"]
        assert [r["name"] for r in rows] == NAMES
        assert data["totals"]["fresh"] == 89 and data["totals"]["gpuCount"] == 89 * GPU_COUNT
        assert rows[-1]["failed"] and rows[-1]["stale"] and rows[-1]["revision"] == 0
        assert all(not r["unsaved"] and r["revision"] == 1 for r in rows[:-1])
        assert all(k not in body for k in (b"actor-", b"lab/train-", b"_ids", b"private"))
        return
    expected = (100 + index) * GPU_COUNT
    if route == "status":
        assert data["cluster"] == NAMES[index] and data["fleet"]["powerW"] == expected
        assert sum(len(n["devices"]) for n in data["nodes"]) == GPU_COUNT
    elif route == "charts":
        assert data["columns"] == list(history.DCGM_KEYS)
        assert len(data["rows"]) >= 2 and all(r[-1] == expected for r in data["rows"])
    else:
        assert {u["user"] for u in data["users"]} == {f"actor-{index}"}
        assert len(data["series"]) >= 2 and all(r["powerW"] == expected for r in data["series"])


def bursts(address, clients, route):
    times = []
    for _ in range(BURSTS):
        gate = threading.Barrier(CLIENTS)
        tasks = []
        for i in range(CLIENTS):
            path = "/fleet" if route == "fleet" else f"/cluster/{i % 2}/{route}"
            if route in ("history", "charts"):
                path += "?minutes=15"
            if route == "charts":
                path += "&metrics=dcgm"
            tasks.append(clients.submit(request, address, path, gate))
        cf.wait(tasks)
        for i, task in enumerate(tasks):
            result = task.result()
            assert not isinstance(result, str), (route, result)
            validate(route, i % 2, unpack(*result[1:]))
            times.append(result[0])
    p95 = sorted(times)[math.ceil(len(times) * 0.95) - 1]
    return {"verified": len(times), "p95_ms": round(p95, 3)}


def exercise(dashboard, address, end):
    stop = threading.Event()
    commits = [[], []]

    def writer(index):
        sample = dashboard.sampler.detail(index)
        sample.pop("fleet")
        while not stop.is_set():
            # Fill the preceding minute, then replace those points while readers query it.
            sample["time"] = stamp(end - 60 + len(commits[index]) % 60)
            history.record(dashboard.paths[NAMES[index]], sample)
            commits[index].append(time.monotonic())

    with cf.ThreadPoolExecutor(2) as writers, cf.ThreadPoolExecutor(CLIENTS) as clients:
        jobs = [writers.submit(writer, i) for i in range(2)]
        try:
            limit = time.monotonic() + 10
            while not all(commits):
                if time.monotonic() > limit:
                    raise TimeoutError("History writers did not start")
                time.sleep(0.01)
            start = time.monotonic()
            reads = {
                r: bursts(address, clients, r) for r in ("fleet", "status", "charts", "history")
            }
            finish = time.monotonic()
        finally:
            stop.set()
        for job in jobs:
            job.result()
    writes = [sum(start <= t <= finish for t in group) for group in commits]
    assert all(writes)
    return reads, writes


def run(folder):
    end = int(time.time())
    base, _ = fixture(folder / "seed.sqlite", GPU_COUNT, 0)
    calls = []

    def collect(options):
        name = options.context
        calls.append(name)
        if name == NAMES[-1]:
            raise TimeoutError("private")
        sample = copy.deepcopy(base)
        sample.update(cluster=name, time=stamp(end))
        i = NAMES.index(name)
        for node in sample["nodes"]:
            node["jobs"][0]["user"] = f"actor-{i}"
            for d in node["devices"]:
                d.update(uuid=f"{name}-{d['uuid']}", watts=100 + i, sampleAt=end)
        yield sample

    options = SimpleNamespace(
        fleet=NAMES,
        demo_fleet=False,
        disjoint=True,
        history=folder,
        retention_days=None,
        fleet_pools=2,
        fleet_workers=4,
        watch=False,
        once=True,
        no_metrics=False,
    )
    with patch.object(cluster, "collect", collect), Dashboard(options) as dashboard:
        assert dashboard.sampler.wait_initial(30)
        assert sorted(calls) == sorted(NAMES)
        with server.create_server(0, None, fleet=dashboard) as srv:
            thread = threading.Thread(target=srv.serve_forever, args=(0.05,))
            thread.start()
            try:
                reads, commits = exercise(dashboard, srv.server_address, end)
            finally:
                srv.shutdown()
                thread.join()
        assert len(calls) == len(NAMES)
    return {
        "python": platform.python_version(),
        "contexts": len(NAMES),
        "failed_contexts": 1,
        "gpus_per_healthy_context": GPU_COUNT,
        "clients": CLIENTS,
        "bursts_per_route": BURSTS,
        "writer_commits_during_reads": commits,
        "extra_collections": len(calls) - len(NAMES),
        "reads": reads,
    }


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        print(json.dumps(run(Path(root)), indent=2))
