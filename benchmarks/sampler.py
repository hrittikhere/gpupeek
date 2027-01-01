"""Replay synthetic Kubernetes contexts through the production fleet sampler, offline."""

import contextlib
import json
import math
import platform
import random
import time
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks.fleet import FLEET_NODES, delay, payload
from gpupeek import cluster, health, scrape
from gpupeek.fleet import Fleet

SCALE = 20
INTERVAL = 60 / SCALE
BUDGET = 15 / SCALE
ATTEMPTS = 3
WORKERS = 4
GPUS = 4 * FLEET_NODES
METRICS = ("utilCount", "memoryCount", "powerCount", "temperatureCount", "nvlinkCount")


def fixture():
    nodes, pods, service = [], [], {}
    body = payload(4)
    for i in range(FLEET_NODES):
        host = f"node-{i}"
        pod = f"dcgm-exporter-{i}"
        nodes.append(
            {
                "metadata": {"name": host},
                "spec": {},
                "status": {
                    "conditions": [{"type": "Ready", "status": "True"}],
                    "allocatable": {cluster.GPU: 4},
                },
            }
        )
        pods.append(
            {
                "metadata": {"name": pod, "namespace": "lab", "uid": pod},
                "spec": {"nodeName": host, "containers": []},
                "status": {"phase": "Running"},
            }
        )
        service[pod] = delay(i, 5 * SCALE)

    def reply(gate, path, timeout):
        duration = service[path.split("/")[-3].split(":")[0]]
        time.sleep(min(timeout, duration))
        if duration > timeout:
            raise TimeoutError
        return 200, body

    return (nodes, pods), reply


def observe(sampler, count):
    """Keep the first three attempts per context, ignoring later background refreshes."""
    rounds = [[] for _ in range(count)]
    start = time.monotonic()
    while any(len(group) < ATTEMPTS for group in rounds):
        if time.monotonic() - start > 2 * ATTEMPTS * INTERVAL:
            raise TimeoutError("Sampler exceeded the observation window")
        for row, group in zip(sampler.rows(), rounds):
            if len(group) == ATTEMPTS or row["scheduledToCompleteMs"] is None:
                continue
            if group and all(
                row[key] == group[-1][key] for key in ("revision", "consecutiveFailures")
            ):
                continue
            if not row["failed"]:
                assert row["revision"] == 1 + sum(not old["failed"] for old in group)
            group.append(row)
        time.sleep(0.02)
    return rounds


def run(count, pools, fault=False):
    inventory, reply = fixture()
    names = [f"lab-{i}" for i in range(count)]
    attempts = dict.fromkeys(names, 0)
    sources = {}
    random.seed(0)  # Match the first retry jitter between fault trials.

    def fetch(name):
        attempts[name] += 1
        if fault and name == names[0] and attempts[name] == 2:
            time.sleep(BUDGET)
            raise TimeoutError
        for snapshot in cluster.collect(sources[name]):
            pass
        return snapshot

    def summarize(snapshot):
        return health.summarize(snapshot) | {"exporters": snapshot["collection"]["exporters"]}

    sampler = Fleet(names, fetch, summarize, pools=pools, workers=WORKERS, interval=INTERVAL)
    for name in names:
        sources[name] = SimpleNamespace(
            context=name,
            exporter_namespace="lab",
            exporter_port=9400,
            no_metrics=False,
            tolerate=[],
            audit_log=[],
            user_keys=[],
            inventory=lambda: inventory,
            scrape_budget=BUDGET,
            _scrape_pool=sampler.scrape_pool(name),
        )
    with (
        patch.object(cluster, "gateway", lambda *args: contextlib.nullcontext()),
        patch.object(cluster, "fetch", reply),
        sampler,
    ):
        rounds = observe(sampler, count)

    rows = [row for group in rounds for row in group]
    good = [row for row in rows if not row["failed"]]
    assert len(good) == count * ATTEMPTS - int(fault)
    assert all(row["free"] == row["gpuCount"] == GPUS for row in good)
    if fault:
        before, failed, after = rounds[0]
        assert failed["failed"] and failed["stale"] and failed["revision"] == before["revision"]
        assert after["state"] == "fresh" and after["revision"] == 2

    def p95(key):
        return sorted(row[key] for row in rows)[math.ceil(len(rows) * 0.95) - 1]

    def complete(row):
        return not row["failed"] and all(row[k] == GPUS for k in METRICS)

    return {
        "contexts": count,
        "pools": pools,
        "injected_timeout": fault,
        "attempts": len(rows),
        "failed": len(rows) - len(good),
        "complete": sum(map(complete, rows)),
        "incomplete_peer_rounds": sum(not complete(r) for group in rounds[1:] for r in group),
        "complete_on_retry": complete(rounds[0][-1]) if fault else None,
        "expected_gpu_observations": len(rows) * GPUS,
        "measurements": {key: sum(r[key] for r in good) for key in METRICS},
        "exporters": {
            key: sum(r["exporters"][key] for r in good)
            for key in ("withDevices", "expired", "failed", "skipped")
        },
        "p95_lag_ms": p95("lagMs"),
        "p95_scheduled_to_complete_ms": p95("scheduledToCompleteMs"),
        "p95_scheduled_to_complete_modeled_seconds": round(
            p95("scheduledToCompleteMs") * SCALE / 1000, 3
        ),
        "past_next_tick": sum(r["scheduledToCompleteMs"] >= 1000 * INTERVAL for r in rows),
    }


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "time_scale": SCALE,
                "context_workers_per_pool": WORKERS,
                "exporter_workers_per_pool": scrape.WORKERS,
                "exporters_per_context": FLEET_NODES,
                "gpus_per_context": GPUS,
                "attempts_per_context": ATTEMPTS,
                "modeled_interval_s": INTERVAL * SCALE,
                "modeled_scrape_budget_s": BUDGET * SCALE,
                "modeled_mean_delay_s": 2.1,
                "cases": [run(n, 2) for n in (44, 80, 90)]
                + [run(90, 1), run(90, 2, True), run(90, 1, True)],
            },
            indent=2,
        )
    )
