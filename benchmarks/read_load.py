"""Warm loopback reads over fictional SQLite history. Run python3 -m benchmarks.read_load."""

import argparse
import concurrent.futures as cf
import datetime as dt
import gzip
import http.client
import json
import math
import platform
import statistics
import tempfile
import threading
import time
from collections import Counter
from contextlib import closing
from pathlib import Path

from gpupeek import cli, cluster, history, server
from gpupeek.diagnostics import Diagnostics

CONTEXT = "fictional"
END = 1_800_000_000  # Freeze the query window across every request.
HEADERS = {"Accept-Encoding": "gzip", "X-GPUpeek-Interval": "300"}


def fixture(path, gpus, minutes):
    """One two-GPU training pod per node, with up to two free GPUs alongside it."""
    nodes, cards, expected = [], [], []
    for offset in range(0, gpus, 4):
        size = min(4, gpus - offset)
        node = {
            "metadata": {"name": f"worker-{offset // 4:02d}"},
            "spec": {},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {cluster.GPU: size},
                "capacity": {cluster.GPU: size},
            },
        }
        pod = f"lab/train-{offset}"
        job = dict(pod=pod, uid=f"job-{offset}", user="lab", source="Pod label", count=2)
        devices = [
            dict(
                id=i, uuid=f"GPU-{offset + i}", pod=pod if i < 2 else "",
                capacity=80 * 2**30, model="NVIDIA H100",
            )
            for i in range(size)
        ]
        nodes.append(cluster.inventory(node, [job], devices))
        cards.extend(devices)
    sample = dict(cluster=CONTEXT, nodes=nodes, historyEnabled=True, waiting=0)
    for minute in range(minutes + 1):
        ts = END - 60 * (minutes - minute)
        sample["time"] = dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
        util = memory = watts = 0
        for i, card in enumerate(cards):
            pct = 10 + (minute * 3 + i * 7) % 90 if card["pod"] else 0
            gib = 12 + (minute + i) % 54 if card["pod"] else 0
            card.update(util=pct / 100, used=gib * 2**30, watts=65 + pct * 5, sampleAt=ts)
            util += pct
            memory += gib
            watts += 65 + pct * 5
        expected.append([ts, round(util / gpus, 4), round(100 * memory / (80 * gpus), 4), watts])
        history.record(path, sample)
    Diagnostics().observe(sample)
    return sample, expected


def request(address, route, barrier=None):
    if barrier:
        barrier.wait(timeout=10)
    started = time.perf_counter()
    try:
        with closing(http.client.HTTPConnection(*address, timeout=10)) as client:
            client.request("GET", route, headers=HEADERS)
            response = client.getresponse()
            body = response.read()
            elapsed = (time.perf_counter() - started) * 1000
            if response.status != 200:
                return f"HTTP {response.status}"
            assert len(body) == int(response.getheader("Content-Length"))
            return elapsed, body, response.getheader("Content-Encoding", "identity")
    except (OSError, http.client.HTTPException) as exc:
        return type(exc).__name__


def unpack(body, encoding):
    assert encoding in ("gzip", "identity")
    return gzip.decompress(body) if encoding == "gzip" else body


def measure(address, route, clients, rounds, warm, calls):
    """Release a burst together. Check responses only once the entire burst has finished."""
    _, reference, encoding = warm
    decoded = unpack(reference, encoding)
    times, failures = [], Counter()
    before = calls()
    with cf.ThreadPoolExecutor(max_workers=clients) as pool:
        for _ in range(rounds):
            barrier = threading.Barrier(clients)
            tasks = [pool.submit(request, address, route, barrier) for _ in range(clients)]
            cf.wait(tasks)
            for task in tasks:
                result = task.result()
                if isinstance(result, str):
                    failures[result] += 1
                    continue
                ms, body, actual = result
                assert actual == encoding and len(body) == len(reference)
                assert unpack(body, actual) == decoded
                times.append(ms)
    queries = calls() - before
    result = dict(
        route=route, clients=clients, rounds=rounds, verified=len(times), errors=failures,
        encoding=encoding, body_bytes=len(reference), decoded_bytes=len(decoded),
        backend_calls=queries,
    )
    if route.startswith("/status"):
        assert queries == 0, "An extra collection ran during cached reads"
    elif not failures:
        result["coalesced_requests"] = len(times) - queries
    if times:
        result.update(
            median_ms=round(statistics.median(times), 3),
            p95_ms=round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 3),
            max_ms=round(max(times), 3),
        )
    return result


def run(path, gpus, minutes, smoke):
    sample, expected = fixture(path, gpus, minutes)
    allocated = 2 * len(sample["nodes"])
    calls = Counter()
    lock = threading.Lock()

    def counted(key, callback):
        def wrapped(*args):
            with lock:
                calls[key] += 1
            return callback(*args)

        return wrapped

    def timeline(window):
        data = history.dashboard(path, CONTEXT, window, END)
        return dict(data, enabled=True, simulated=False, now=END)

    def charts(window, dcgm):
        return cli.chart_data(path, CONTEXT, window, END, dcgm)

    results = []
    with server.create_server(
        0,
        counted("status", lambda: [sample]),
        counted("history", timeline),
        counted("charts", charts),
    ) as srv:
        threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
        try:
            for key, route in (
                ("status", "/status?seen=0"),
                ("charts", f"/charts?minutes={minutes}&metrics=dcgm"),
                ("history", f"/history?minutes={minutes}"),
            ):
                warm = request(srv.server_address, route)
                assert not isinstance(warm, str), warm
                data = json.loads(unpack(*warm[1:]))
                if key == "status":
                    assert data == sample and sum(len(n["devices"]) for n in data["nodes"]) == gpus
                elif key == "charts":
                    assert data["columns"] == list(history.DCGM_KEYS) and data["rows"] == expected
                else:
                    assert [[p[k] for k in history.DCGM_KEYS] for p in data["series"]] == expected
                    for point in data["series"]:
                        assert point["allocated"] == allocated and point["free"] == gpus - allocated
                        for k in ("gpuCount", "utilCount", "memoryCount", "powerCount"):
                            assert point[k] == gpus
                    assert data["users"][0]["gpuHours"] == allocated * minutes / 60
                    assert sum(row["count"] for row in data["idle"]) == allocated
                for clients, rounds in ((1, 21), (16, 5)):
                    stats = measure(
                        srv.server_address, route, clients, 1 if smoke else rounds, warm,
                        lambda key=key: calls[key],
                    )
                    results.append(stats)
        finally:
            srv.shutdown()
    assert calls["status"] == 1
    return dict(
        gpus=gpus, nodes=len(sample["nodes"]), samples=len(expected),
        db_bytes=path.stat().st_size, snapshot_loads=calls["status"], reads=results,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--smoke", action="store_true", help="15-minute fixture, one burst per case"
    )
    args = parser.parse_args()
    minutes = 15 if args.smoke else 1440
    with tempfile.TemporaryDirectory() as folder:
        runs = [run(Path(folder) / f"{n}.sqlite", n, minutes, args.smoke) for n in (44, 90)]
    result = dict(
        python=platform.python_version(), platform=platform.system(),
        backlog=server.Server.request_queue_size, minutes=minutes, runs=runs,
    )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
