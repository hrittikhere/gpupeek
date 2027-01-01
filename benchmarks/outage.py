"""Offline correlated exporter outage in the first nine contexts of one fleet pool."""

import contextlib
import json
import math
import platform
import time
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks import sampler
from gpupeek import cluster, health, scrape
from gpupeek.fleet import Fleet

NAMES = [f"lab-{i}" for i in range(90)]
OUTAGE = NAMES[0:18:2]  # Adjacent admissions to pool zero, 10% of the fleet.


def p95(rows, key):
    return sorted(r[key] for r in rows)[math.ceil(len(rows) * 0.95) - 1]


def complete(row):
    return all(row[k] == sampler.GPUS for k in sampler.METRICS)


def phase(rows):
    affected = [r for r in rows if r["name"] in OUTAGE]
    same = [r for r in rows if r["pool"] == 0 and r["name"] not in OUTAGE]
    other = [r for r in rows if r["pool"] == 1]

    def group(part):
        return {
            "attempts": len(part),
            "complete": sum(map(complete, part)),
            "p95_lag_ms": p95(part, "lagMs"),
            "p95_scheduled_to_complete_ms": p95(part, "scheduledToCompleteMs"),
        }

    return {
        "p95_scheduled_to_complete_ms": p95(rows, "scheduledToCompleteMs"),
        "measurements": {k: sum(r[k] for r in rows) for k in sampler.METRICS},
        "exporters": {
            k: sum(r["exporters"][k] for r in rows)
            for k in ("withDevices", "failed", "expired", "skipped")
        },
        "affected": group(affected),
        "same_pool_peers": group(same),
        "other_pool": group(other),
    }


def run():
    inventory, reply = sampler.fixture()
    attempts = dict.fromkeys(NAMES, 0)
    sources = {}

    def collect(name):
        attempts[name] += 1
        for reading in cluster.collect(sources[name]):
            pass
        return reading

    def gateway(name, port, owner):
        # Capture the fault per attempt so a late worker cannot see a later round.
        return contextlib.nullcontext(name in OUTAGE and attempts[name] == 2)

    def exporter(silent, path, timeout):
        if silent:
            time.sleep(timeout)
            raise TimeoutError
        return reply(None, path, timeout)

    def summarize(snapshot):
        return health.summarize(snapshot) | {"exporters": snapshot["collection"]["exporters"]}

    fleet = Fleet(
        NAMES, collect, summarize, pools=2, workers=sampler.WORKERS, interval=sampler.INTERVAL
    )
    for name in NAMES:
        sources[name] = SimpleNamespace(
            context=name,
            exporter_namespace="lab",
            exporter_port=9400,
            no_metrics=False,
            tolerate=[],
            audit_log=[],
            user_keys=[],
            inventory=lambda: inventory,
            scrape_budget=sampler.BUDGET,
            _scrape_pool=fleet.scrape_pool(name),
        )
    with patch.object(cluster, "gateway", gateway), patch.object(cluster, "fetch", exporter), fleet:
        groups = sampler.observe(fleet, len(NAMES))

    before, during, after = zip(*groups)
    rows = before + during + after
    assert all(not r["failed"] and r["free"] == r["gpuCount"] == sampler.GPUS for r in rows)
    assert all(
        r["missingRounds"] == 1 and not any(r[k] for k in sampler.METRICS)
        for r in during
        if r["name"] in OUTAGE
    )
    return {
        "python": platform.python_version(),
        "time_scale": sampler.SCALE,
        "contexts": len(NAMES),
        "pools": 2,
        "context_workers_per_pool": sampler.WORKERS,
        "exporter_workers_per_pool": scrape.WORKERS,
        "modeled_interval_s": sampler.INTERVAL * sampler.SCALE,
        "modeled_exporter_budget_s": sampler.BUDGET * sampler.SCALE,
        "expected_gpu_observations_per_phase": len(NAMES) * sampler.GPUS,
        "completed_attempts": len(rows),
        "additional_background_attempts": sum(attempts.values()) - len(rows),
        "p95_scheduled_to_complete_ms": p95(rows, "scheduledToCompleteMs"),
        "past_next_tick": sum(r["scheduledToCompleteMs"] >= 1000 * sampler.INTERVAL for r in rows),
        "before": phase(before),
        "outage": phase(during),
        "recovery": phase(after),
    }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))
