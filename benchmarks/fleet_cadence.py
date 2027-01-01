"""Six planned 30-second ticks per context using the real scheduler and offline fixtures."""

import contextlib
import json
import platform
import time
from types import SimpleNamespace
from unittest.mock import patch

from benchmarks import outage, sampler
from gpupeek import cluster, health, scrape
from gpupeek.fleet import Fleet

PERIOD = 30 / sampler.SCALE
TICKS = 6


def observe(fleet):
    """Wait for each last slot to complete or be skipped. Reject missed observations."""
    revisions = dict.fromkeys(fleet.names, 0)
    next_slot = dict.fromkeys(fleet.names, 0)
    samples = {}
    done = set()
    deadline = time.monotonic() + 2 * TICKS * PERIOD
    while len(done) < len(revisions):
        if time.monotonic() >= deadline:
            raise TimeoutError("Fleet failed to finish the observation window")
        for row in fleet.rows():
            name = row["name"]
            if name in done:
                continue
            assert not row["failed"]
            if row["revision"] == revisions[name]:
                continue
            revisions[name] += 1
            assert row["revision"] == revisions[name], "Observer missed a publication"
            tick = row["tick"]
            # There are no inventory retries in this fixture. Check the
            # published counters against the next independently observed start.
            assert row["attempts"] == revisions[name] and tick == next_slot[name]
            assert 0 <= row["overruns"] <= row["missedSlots"]
            next_slot[name] = row["attempts"] + row["missedSlots"]
            if tick < TICKS:
                assert (name, tick) not in samples
                assert row["free"] == row["gpuCount"] == sampler.GPUS
                samples[name, tick] = row
            if tick >= TICKS - 1:
                done.add(name)
        time.sleep(0.02)
    return samples


def stats(rows, planned):
    def seconds(key):
        return round(outage.p95(rows, key) * sampler.SCALE / 1000, 3)

    return {
        "planned": planned,
        "attempts": len(rows),
        "complete": sum(map(outage.complete, rows)),
        "missed_ticks": planned - len(rows),
        "started_past_next_tick": sum(r["lagMs"] >= 1000 * PERIOD for r in rows),
        "finished_past_next_tick": sum(r["scheduledToCompleteMs"] >= 1000 * PERIOD for r in rows),
        "p95_admission_lag_modeled_s": seconds("lagMs"),
        "p95_scheduled_to_complete_modeled_s": seconds("scheduledToCompleteMs"),
    }


def run(count, pools, fault=None):
    inventory, reply = sampler.fixture()
    names = [f"lab-{i}" for i in range(count)]
    affected = {
        None: [],
        "one_pool": names[::pools][:9],
        "round_robin": names[:9],
        # 0, 10, ..., 80 rotate through three pools. Within each one those
        # starts are 30 slots (ten modeled seconds) apart at 90 contexts.
        "interleaved": names[::10][:9],
    }[fault]
    sources, slots = {}, {}

    def collect(name):
        # The sampler owns this context until fetch returns. Read the actual due
        # slot, since inferring it from a rounded duration can hide skipped ticks.
        ctx = contexts[name]
        slots[name] = round((ctx.due - ctx.phase) / PERIOD)
        for reading in cluster.collect(sources[name]):
            pass
        return reading

    def gateway(name, port, owner):
        return contextlib.nullcontext(name in affected and slots[name] == 1)

    def exporter(silent, path, timeout):
        if silent:
            time.sleep(timeout)
            raise TimeoutError
        return reply(None, path, timeout)

    def summarize(snapshot):
        return health.summarize(snapshot) | {"tick": slots[snapshot["cluster"]]}

    fleet = Fleet(names, collect, summarize, pools=pools, workers=sampler.WORKERS, interval=PERIOD)
    contexts = {ctx.name: ctx for ctx in fleet._contexts}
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
            scrape_budget=sampler.BUDGET,
            _scrape_pool=fleet.scrape_pool(name),
        )
    with patch.object(cluster, "gateway", gateway), patch.object(cluster, "fetch", exporter), fleet:
        samples = observe(fleet)

    rows = list(samples.values())
    planned = count * TICKS
    report = {
        "contexts": count,
        "pools": pools,
        "silent_contexts_at_tick_2": len(affected),
        **stats(rows, planned),
        "coverage_pct_of_planned": {
            key: round(100 * sum(r[key] for r in rows) / (planned * sampler.GPUS), 3)
            for key in sampler.METRICS
        },
    }
    if fault:
        report["fault_routing"] = fault
        impacted = {contexts[n].pool for n in affected}
        peers = [n for n in names if n not in affected]
        for name in affected:
            assert not any(samples[name, 1][k] for k in sampler.METRICS)
        first = [next(r for r in rows if r["name"] == n and r["tick"] > 1) for n in affected]
        report["complete_next_attempt"] = sum(map(outage.complete, first))
        report["complete_next_tick"] = sum(r["tick"] == 2 and outage.complete(r) for r in first)
        for key, group in (
            ("affected", affected),
            ("same_pool_peers", [n for n in peers if contexts[n].pool in impacted]),
            ("other_pools", [n for n in peers if contexts[n].pool not in impacted]),
        ):
            if not group:
                continue
            part = [r for r in rows if r["name"] in group]
            report[key] = stats(part, len(group) * TICKS)
            report[key]["outage_tick"] = stats([r for r in part if r["tick"] == 1], len(group))
    return report


def interleaved():
    return [run(90, 3, "interleaved") | {"repeat": i} for i in range(1, 4)]


if __name__ == "__main__":
    print(
        json.dumps(
            {
                "python": platform.python_version(),
                "time_scale": sampler.SCALE,
                "ticks_per_context": TICKS,
                "modeled_interval_s": PERIOD * sampler.SCALE,
                "modeled_mean_delay_s": 2.1,
                "modeled_exporter_budget_s": sampler.BUDGET * sampler.SCALE,
                "context_workers_per_pool": sampler.WORKERS,
                "exporter_workers_per_pool": scrape.WORKERS,
                "exporters_per_context": sampler.FLEET_NODES,
                "gpus_per_context": sampler.GPUS,
                "cases": [run(n, pools) for n in (80, 90) for pools in (2, 3)]
                + [run(90, 3, route) for route in ("one_pool", "round_robin")]
                + interleaved(),
            },
            indent=2,
        )
    )
