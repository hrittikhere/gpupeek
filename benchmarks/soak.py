"""Bounded read-only Kubernetes watch trial. Save only aggregate observations."""

import argparse
import datetime as dt
import json
import math
import os
import sqlite3
import subprocess
import time
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

from gpupeek import cluster, health, history, watch
from gpupeek.identity import DEFAULT_KEYS

PERIOD = 60


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat(timespec="seconds")


def observe(options, store, previous=None):
    """Time one collection. Keep the underlying reading in memory only."""
    start = time.monotonic()
    lists = [source.lists for source in options.inventory.sources]
    for reading in cluster.collect(options):
        pass
    elapsed = time.monotonic() - start
    counts = history.FleetReading()
    notes = Counter()
    verified = 0
    current = {}
    changed = compared = stamped = 0
    energy_pairs = resets = 0
    energy_delta = 0.0
    for node in reading["nodes"]:
        if not history.whole(node):
            continue
        counts.add_node(node)
        if node["verified"]:
            verified += node["total"]
        for device in history.fresh_devices(node):
            counts.add_device(device)
            if previous is not None and device.get("uuid") and not device.get("provisional"):
                values = tuple(history.measured(device, k) for k in ("util", "used", "watts"))
                if None not in values:
                    key = (node["name"], device["uuid"])
                    energy = history.measured(device, "energyJoules")
                    current[key] = values, energy
                    stamped += device.get("sampleAt") is not None
                    if key in previous:
                        compared += 1
                        old, before = previous[key]
                        changed += old != values
                        if before is not None and energy is not None:
                            if energy >= before:
                                energy_delta += energy - before
                                energy_pairs += 1
                            else:
                                resets += 1
        note = node.get("telemetry", "")
        for prefix, category in (
            ("No answer in ", "timeout"),
            ("Collection deadline", "deadline"),
            ("This account cannot get", "denied"),
            ("No running DCGM", "missing"),
            ("kubectl proxy", "gateway"),
            ("Device assignments are provisional", "provisional"),
            ("The control plane", "unreachable"),
            ("Reading the exporter", "http"),
        ):
            if note.startswith(prefix):
                notes[category] += 1
                break
    item = dict(
        elapsedMs=round(1000 * elapsed, 2),
        relists=sum(s.lists - n for s, n in zip(options.inventory.sources, lists)),
        gpuCount=counts.gpu_count,
        verifiedGpus=verified,
        utilCount=counts.util.count,
        memoryCount=counts.used.count,
        powerCount=counts.power.count,
        notes=notes,
        **reading["collection"],
    )
    if previous is not None:
        # Compare core values in process only. Equal values are possible even for a
        # new sample. An exporter timestamp is the stronger evidence of source age.
        previous.clear()
        previous.update(current)
        item["comparison"] = dict(compared=compared, changed=changed, timestamped=stamped)
        item["energy"] = dict(
            pairs=energy_pairs,
            resets=resets,
            joules=round(energy_delta, 4) if energy_pairs else None,
        )
        metrics = health.summarize(reading)
        item["performance"] = metrics.get("performance", {})
        item["deviceMetrics"] = {
            k: metrics[k]
            for k in (
                "utilPct",
                "memoryPct",
                "powerW",
                "activeGpus",
                "wattsPerActiveGpu",
                "temperatureCount",
                "maxTempC",
                "nvlinkCount",
                "nvlinkBytesPerSecond",
                "xidCount",
                "xidGpus",
                "eccSbeCount",
                "eccDbeCount",
                "thermalThrottleCount",
                "powerThrottleCount",
                "provisionalGpus",
                "free",
                "allocated",
            )
        }
    # Measure real SQLite packing, rollup and commit cost without retaining any raw
    # workload data on disk. The in-memory DB is never used by the dashboard.
    if store is not None:
        started = time.monotonic()
        ts = int(dt.datetime.fromisoformat(reading["time"]).timestamp())
        with store:
            store.execute("DELETE FROM samples")
            store.execute(
                "INSERT INTO samples VALUES(?,?,?)", ("trial", ts, history._pack(reading))
            )
            history._save_rollup(store, history._rollup("trial", ts, reading))
        item["memoryCommitMs"] = round(1000 * (time.monotonic() - started), 2)
    return item


def report(rows, start, end, status, interval=PERIOD):
    good = [row for row in rows if "gpuCount" in row]
    total = sum(row["gpuCount"] for row in good)
    metrics = {}
    for key in ("utilCount", "memoryCount", "powerCount", "verifiedGpus"):
        measured = sum(row[key] for row in good)
        metrics[key] = round(100 * measured / total, 3) if total else None
    stages = {}
    for key in (
        "elapsedMs",
        "inventoryMs",
        "gatewayMs",
        "firstDeviceMs",
        "maxStartDelayMs",
        "meanReadMs",
        "memoryCommitMs",
    ):
        values = sorted(
            v for r in good if (v := r.get(key, (r.get("exporters") or {}).get(key))) is not None
        )
        if values:
            stages[key] = dict(
                n=len(values),
                p50=values[(len(values) - 1) // 2],
                p95=values[math.ceil(0.95 * len(values)) - 1],
                max=values[-1],
            )
    notes, outcomes = Counter(), Counter()
    run = longest = losses = 0
    prior = None
    for r in rows:
        notes.update(r.get("notes", {}))
        for key in ("withDevices", "failed", "skipped", "expired"):
            outcomes[key] += (r.get("exporters") or {}).get(key, 0)
        if r.get("gpuCount") and not any(r[k] for k in ("utilCount", "memoryCount", "powerCount")):
            losses += 1
            run = run + 1 if prior is not None and r["slot"] == prior + 1 else 1
            longest = max(longest, run)
        else:
            run = 0
        prior = r["slot"]
    stats = dict(
        status=status,
        interval=interval,
        started=iso(start),
        stopBy=iso(end),
        updated=iso(time.time()),
        rounds=len(rows),
        errors=len(rows) - len(good),
        coveragePct=metrics,
        missedSlots=rows[-1]["slot"] + 1 - len(rows) if rows else 0,
        totalLossRounds=losses,
        longestLossRounds=longest,
        listCalls=sum(r["relists"] for r in good),
        exporterOutcomes=outcomes,
        nodeNotes=notes,
        timings=stages,
    )
    if good and "backgroundWatch" in good[-1]:
        stats["backgroundWatch"] = good[-1]["backgroundWatch"]
        stats["listCalls"] = stats["backgroundWatch"]["lists"]
    return stats


def run(context, folder, end=None, *, hours=None, interval=PERIOD, background=False):
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    options = SimpleNamespace(
        context=context,
        exporter_namespace=None,
        exporter_port=9400,
        no_metrics=False,
        tolerate=[],
        audit_log=[],
        user_keys=DEFAULT_KEYS,
        background_watch=background,
    )
    rows = []
    previous = {}
    start = time.time()
    if hours:
        end = start + hours * 3600

    def save(state):
        tmp = folder / "progress.tmp"
        tmp.write_text(json.dumps(report(rows, start, end, state, interval), indent=2) + "\n")
        tmp.replace(folder / "report.json")

    save("running")
    with (
        watch.Inventory(options, background=background) as options.inventory,
        cluster.Gateways() as options.gateways,
    ):
        store = sqlite3.connect(":memory:")
        history._schema(store)
        try:
            while time.time() < end and not (folder / "STOP").exists():
                now = time.time()
                slot = int((now - start) // interval)
                if rows and slot <= rows[-1]["slot"]:
                    time.sleep(min(5, max(0, start + interval * (rows[-1]["slot"] + 1) - now)))
                    continue
                try:
                    if rows and rows[-1]["slot"] + 1 != slot:
                        previous.clear()
                    row = observe(options, store, previous)
                except (
                    OSError,
                    ValueError,
                    RuntimeError,
                    sqlite3.Error,
                    subprocess.SubprocessError,
                ) as exc:
                    row = dict(error=type(exc).__name__)
                    previous.clear()
                row.update(slot=slot, started=iso(now))
                with (folder / "samples.jsonl").open("a") as out:
                    print(json.dumps(row, separators=(",", ":")), file=out)
                rows.append(row)
                save("running")
        finally:
            store.close()
    save("stopped" if (folder / "STOP").exists() else "complete")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="New directory for aggregates")
    duration = parser.add_mutually_exclusive_group(required=True)
    duration.add_argument(
        "--until", type=dt.datetime.fromisoformat, help="UTC cutoff, e.g. 2027-01-01T00:00:00+00:00"
    )
    duration.add_argument("--hours", type=int, choices=range(1, 25), metavar="N")
    parser.add_argument("--context", help="Defaults to current context, resolved once")
    parser.add_argument("--background-watch", action="store_true")
    parser.add_argument(
        "--sample-seconds", type=int, choices=range(15, 61), metavar="N", default=60
    )
    args = parser.parse_args()
    if args.until and (
        not args.until.tzinfo or not 60 < args.until.timestamp() - time.time() <= 86400
    ):
        parser.error("Use a timezone-aware cutoff more than a minute and at most 24 hours ahead.")
    os.umask(0o077)
    run(
        args.context or cluster.kubectl("config", "current-context").strip(),
        args.output,
        args.until and args.until.timestamp(),
        hours=args.hours,
        interval=args.sample_seconds,
        background=args.background_watch,
    )
