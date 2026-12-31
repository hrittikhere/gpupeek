"""Offline collection and multi-context queue experiments. No kubectl or actual exporters."""

import argparse
import concurrent.futures as cf
import contextlib
import json
import math
import platform
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cluster, dcgm, scrape

# A sensitivity test, not a network model. Scale 8–13 s and 15 s down by 50x or 100x.
FLEET_NODES = 11
METRICS = {
    "GPU_UTIL": 50,
    "FB_USED": 1024,
    "FB_TOTAL": 8192,
    "POWER_USAGE": 200,
    "GPU_TEMP": 40,
    "NVLINK_THROUGHPUT_TOTAL": 0,
}


def payload(size):
    return "".join(
        f'DCGM_FI_DEV_{key}{{gpu="{i}",UUID="GPU-{i}"}} {value}\n'
        for i in range(size)
        for key, value in METRICS.items()
    )


def delay(node, scale):
    return (8 + (node % FLEET_NODES) / 2) / scale


def elapsed(start):
    return round(1000 * (time.monotonic() - start), 2)


def single(gpus):
    """Run the actual collector against fictional inventory with one round of total loss."""
    nodes, pods, responses = [], [], {}
    for i, offset in enumerate(range(0, gpus, 4)):
        size = min(4, gpus - offset)
        name = f"node-{i}"
        nodes.append({
            "metadata": {"name": name},
            "spec": {},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {cluster.GPU: size},
            },
        })
        pod = "dcgm-exporter-" + name
        pods.append({
            "metadata": {"name": pod, "namespace": "lab", "uid": pod},
            "spec": {"nodeName": name, "containers": []},
            "status": {"phase": "Running"},
        })
        responses[pod] = delay(i, 50), payload(size)

    options = SimpleNamespace(
        context="lab", exporter_namespace="lab", exporter_port=9400, no_metrics=False,
        tolerate=[], audit_log=[], user_keys=[], inventory=lambda: (nodes, pods),
    )

    def fetch(gate, path, timeout):
        pod = path.split("/")[-3].split(":")[0]
        seconds, body = responses[pod]
        if mode == "outage" or (mode == "straggler" and pod == "dcgm-exporter-node-0"):
            time.sleep(timeout)
            raise TimeoutError
        time.sleep(min(timeout, seconds))
        if seconds > timeout:
            raise TimeoutError
        return 200, body

    runs = {}
    with (
        patch.object(cluster, "gateway", lambda *args: contextlib.nullcontext()),
        patch.object(cluster, "patience", lambda _: 15 / 50),
        patch.object(cluster, "fetch", fetch),
    ):
        for mode, expected in (
            ("normal", gpus), ("straggler", gpus - 4), ("outage", 0), ("recovery", gpus)
        ):
            start = time.monotonic()
            for frame in cluster.collect(options):
                assert sum(n["free"] for n in frame["nodes"]) == gpus
            rows = frame["nodes"]
            assert not frame.get("partial") and not any(n.get("pending") for n in rows)
            verified = sum(n["total"] for n in rows if n["verified"])
            assert verified == expected, (mode, verified, expected)
            assert all(d["util"] == 0.5 for n in rows for d in n["devices"])
            runs[mode] = dict(ms=elapsed(start), verified_gpus=verified)
    return dict(gpus=gpus, nodes=len(nodes), rounds=runs)


def fleet(contexts, limit, speedup=None):
    """Measure from scheduled start, including admission delays. Only paced runs repeat."""
    scale = 20 if speedup else 100
    cycles = 3 if speedup else 1
    interval = 60 / scale / contexts if speedup else 0
    options = [SimpleNamespace() for _ in range(contexts)]
    text = payload(4)
    start_gate = threading.Event()

    def collect(slot):
        index = slot % contexts
        keys = {i: (index, i) for i in range(FLEET_NODES)}
        attempts = set()

        def fetch(node, timeout, hint):
            attempts.add(node)
            duration = delay(node, scale * (speedup or 1))
            time.sleep(min(timeout, duration))
            if duration > timeout:
                return [], "timeout"
            return dcgm.parse(text), ""

        start_gate.wait()
        scheduled = start + slot * interval
        if interval:
            time.sleep(max(0, scheduled - time.monotonic()))
        results = scrape.Results(options[index])
        scrape.parallel(keys, results, fetch, 15 / scale)
        devices = sum(len(row[0]) for row in results.values())
        skipped = keys.keys() - attempts
        penalized = sum(
            results.current[keys[n]] != results.prior.get(keys[n], scrape.Health())
            for n in skipped
        )
        if stats := getattr(results, "stats", None):
            assert stats["skipped"] == len(skipped) and not penalized
            assert stats["withDevices"] * 4 == devices
            outcomes = ("withDevices", "failed", "expired", "skipped")
            assert sum(stats[k] for k in outcomes) == len(keys)
        return elapsed(scheduled), devices, len(skipped), penalized

    with cf.ThreadPoolExecutor(max_workers=limit) as pool:
        tasks = [pool.submit(collect, i) for i in range(contexts * cycles)]
        start = time.monotonic()
        start_gate.set()
        times, counts, skipped, penalized = zip(*(task.result() for task in tasks))
    target = FLEET_NODES * 4
    if speedup:
        return dict(
            contexts=contexts, cycles=cycles, time_scale=scale,
            modeled_mean_service_s=10.5 / speedup,
            complete_rounds=counts.count(target), empty_rounds=counts.count(0),
            devices=sum(counts), expected=len(counts) * target, never_started=sum(skipped),
            p95_from_due_ms=sorted(times)[math.ceil(len(times) * 0.95) - 1],
        )
    return dict(
        contexts=contexts, max_active=limit, wall_ms=max(times),
        p95_finish_ms=sorted(times)[math.ceil(contexts * 0.95) - 1],
        devices=sum(counts), expected=contexts * target, complete=counts.count(target),
        empty=counts.count(0), never_started=sum(skipped), skipped_marked_failed=sum(penalized),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paced", action="store_true", help="Spread starts across each minute")
    output = dict(python=platform.python_version(), workers=scrape.WORKERS)
    if parser.parse_args().paced:
        # Also test one busiest shard of a 2-way or 7-way split, independently.
        cases = [(90, 1), (90, 5), (90, 10), (45, 5), (13, 1)]
        output["paced"] = [fleet(n, 32, factor) for n, factor in cases]
    else:
        output["single"] = [single(n) for n in (40, 44, 80, 90)]
        output["fleet"] = [fleet(n, limit) for n in (44, 80, 90) for limit in (n, 2)]
    print(json.dumps(output, indent=2))
