"""Write a Markdown analysis from an aggregate-only watch trial, without cluster access."""

import argparse
import datetime as dt
import json
import math
import time
from pathlib import Path

FIELDS = ("utilCount", "memoryCount", "powerCount")


def pct(n, total):
    return f"{100 * n / total:.2f}%" if total else "—"


def latency(values, q):
    times = sorted(x for x in values if x is not None)
    if not times:
        return "—"
    return f"{times[math.ceil(q * len(times)) - 1] / 1000:.3f}"


def breakdown(label, rows):
    valid = [r for r in rows if r.get("gpuCount")]
    total = sum(r["gpuCount"] for r in valid)
    coverage = [pct(sum(r[k] for r in valid), total) for k in (*FIELDS, "verifiedGpus")]
    full = sum(all(r[k] == r["gpuCount"] for k in FIELDS) for r in valid)
    elapsed = [r["elapsedMs"] for r in valid]
    fields = [
        label,
        str(len(rows)),
        str(full),
        *coverage,
        latency(elapsed, 0.5),
        latency(elapsed, 0.95),
        latency([r["inventoryMs"] for r in valid], 0.95),
    ]
    return "| " + " | ".join(fields) + " |"


def recommendations(rows, interval=60):
    # Exclude incomplete transport rounds from sizing. A timeout is censored at
    # the deadline and a skipped read has no measured service time at all.
    clean = []
    for row in rows:
        stage = row.get("exporters") or {}
        if (
            stage.get("targets")
            and stage["targets"] == stage.get("withDevices")
            and stage.get("meanReadMs") is not None
        ):
            clean.append(stage)
    if not clean:
        return ["No fully answered exporter rounds are available for sizing."]
    requests = sum(s["targets"] for s in clean)
    seconds = sum(s["meanReadMs"] * s["targets"] for s in clean) / (1000 * requests)
    avg_targets = requests / len(clean)
    lines = [
        f"Mean worker time was **{seconds:.3f} s** across {requests:,} exporter reads in "
        f"{len(clean)} fully answered rounds, averaging {avg_targets:.1f} targets per context.",
        "",
        "| Similar independent contexts | Reads/min | Mean busy workers | 32-worker pools at 80% target |",
        "| ---: | ---: | ---: | ---: |",
    ]
    for count in (44, 80, 90):
        demand = count * avg_targets * 60 / interval
        busy = seconds * demand / 60
        lines.append(f"| {count} | {demand:,.0f} | {busy:.1f} | {max(1, math.ceil(busy / 25.6))} |")
    lines += [
        "",
        f"This is a lower bound for exporter capacity at one refresh every {interval} seconds. "
        "It excludes failed and incomplete rounds, inventory work, shared network limits, "
        "concurrent dashboard reads and the cost of each proxy and watch. "
        "Measure those costs in a small live pilot before increasing concurrency.",
    ]
    return lines


def device_report(valid):
    observed = [r for r in valid if r.get("deviceMetrics")]
    if not observed:
        return []
    total = sum(r["gpuCount"] for r in observed)
    comparisons = [r["comparison"] for r in observed]
    changed = sum(c["changed"] for c in comparisons)
    compared = sum(c["compared"] for c in comparisons)
    stamped = sum(c["timestamped"] for c in comparisons)
    lines = [
        "## Device measurements",
        "",
        f"Core values changed on {changed:,} of {compared:,} pairs of adjacent GPU readings "
        f"matched in memory by UUID. {stamped:,} complete matched or matchable readings "
        "included a source timestamp. Equal values are possible across fresh measurements. "
        "Receipt counts alone do not establish how often the exporter updated its data.",
        "",
        "| Field | GPU readings | Coverage |",
        "| --- | ---: | ---: |",
    ]
    for key, label in (
        ("temperatureCount", "Temperature"),
        ("nvlinkCount", "NVLink"),
        ("xidCount", "Xid code"),
        ("eccSbeCount", "ECC single-bit"),
        ("eccDbeCount", "ECC double-bit"),
        ("thermalThrottleCount", "Thermal throttling"),
        ("powerThrottleCount", "Power throttling"),
    ):
        n = sum(r["deviceMetrics"][key] for r in observed)
        lines.append(f"| {label} | {n:,} | {pct(n, total)} |")
    lines += [
        "",
        "Coverage counts field availability. A reported Xid code can be zero. "
        "Per-round aggregates include utilization, memory, watts, peak temperature, "
        "NVLink, free and allocated GPUs. No pod or device identifiers are stored.",
        "",
    ]
    if any(r.get("performance") for r in observed):
        labels = {
            "tensorUtil": ("Tensor activity (%)", 100),
            "dramUtil": ("DRAM activity (%)", 100),
            "engineUtil": ("Graphics engine activity (%)", 100),
            "memoryUtil": ("Memory utilization (%)", 100),
            "encoderUtil": ("Encoder activity (%)", 100),
            "decoderUtil": ("Decoder activity (%)", 100),
            "smClockHz": ("SM clock (MHz)", 1e-6),
            "memoryClockHz": ("Memory clock (MHz)", 1e-6),
            "memoryTempC": ("Peak memory temperature (°C)", 1),
            "pcieRx": ("PCIe receive (MB/s)", 1e-6),
            "pcieTx": ("PCIe transmit (MB/s)", 1e-6),
            "pcieReplays": ("PCIe replays (counter)", 1),
            "correctableRows": ("Correctable remapped rows (counter)", 1),
            "uncorrectableRows": ("Uncorrectable remapped rows (counter)", 1),
            "remapFailed": ("GPUs reporting remap failure", 1),
            "energyJoules": ("Reported energy (cumulative MJ)", 1e-6),
        }
        lines += [
            "## Additional DCGM fields",
            "",
            "| Per-round measurement | Coverage | Median | p95 |",
            "| --- | ---: | ---: | ---: |",
        ]
        for key, (title, scale) in labels.items():
            points = [p for r in observed if (p := r.get("performance", {}).get(key))]
            if not points:
                continue
            n = sum(p["count"] for p in points)
            values = sorted(p["value"] * scale for p in points)
            mid = values[(len(values) - 1) // 2]
            high = values[math.ceil(0.95 * len(values)) - 1]
            lines.append(f"| {title} | {pct(n, total)} | {mid:,.3f} | {high:,.3f} |")
        lines.extend(
            [
                "",
                "Activity and clocks are means across reporting GPUs. PCIe traffic "
                "and counters are sums. Counter snapshots cannot establish incident rates.",
                "",
            ]
        )
        energy = [r["energy"] for r in observed if "energy" in r]
        pairs = sum(e["pairs"] for e in energy)
        if pairs:
            kwh = sum(e["joules"] or 0 for e in energy) / 3_600_000
            resets = sum(e["resets"] for e in energy)
            lines += [
                f"Observed energy across {pairs:,} adjacent, matched GPU pairs was "
                f"**{kwh:,.3f} kWh**. Excluded {resets} decreases in cumulative counters, "
                "unmatched devices and gaps. This is a partial measurement.",
                "",
            ]
    return lines


def render(progress, rows):
    start = dt.datetime.fromisoformat(progress["started"])
    end = dt.datetime.fromisoformat(progress["stopBy"])
    interval = progress.get("interval", 60)
    expected = math.ceil((end - start).total_seconds() / interval)
    valid = [r for r in rows if r.get("gpuCount")]
    total = sum(r["gpuCount"] for r in valid)
    missing = sum(any(r[k] < r["gpuCount"] for k in FIELDS) for r in valid)
    replied = [
        r
        for r in valid
        if (x := r.get("exporters"))
        and x.get("targets")
        and x.get("targets") == x.get("withDevices")
    ]
    partial = [r for r in replied if any(r[k] < r["gpuCount"] for k in FIELDS)]
    settling = sum(bool(r.get("notes", {}).get("provisional")) for r in partial)
    slow = sum(r["elapsedMs"] >= 30000 for r in valid)
    state = progress["status"]
    is_final = state == "complete"
    through = expected if is_final else (rows[-1]["slot"] + 1 if rows else 0)
    missed = max(0, through - len(rows))
    table = [
        "| Window | Attempts | Full | Util | VRAM | Watts | Verified | Median s | p95 s | Inventory p95 s |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    lines = [
        "# GPUpeek watch trial",
        "",
        f"**{state.capitalize()}** · {len(rows)} of {expected} scheduled {interval}-second slots observed. "
        f"Updated {progress['updated']}.",
        "",
        f"Window from {progress['started']} to {progress['stopBy']}. "
        "Only aggregate measurements are retained. The test reads inventory and exporters "
        "without submitting compute work.",
        "",
        "## Data quality",
        "",
        f"- {progress['errors']} collection errors, {missed} missed slots, "
        f"{len(rows) - len(valid) - progress['errors']} inventories with no whole GPUs.",
        f"- {total:,} whole-GPU observations across {len(valid)} nonempty inventories. "
        f"{missing} rounds lacked at least one core reading. "
        f"{len(partial)} of those occurred despite replies with devices from every target. "
        f"{settling} of those coincided with provisional workload placement.",
        f"- {progress['totalLossRounds']} rounds lost utilization, VRAM and power entirely. "
        f"Longest consecutive run was {progress['longestLossRounds']} rounds.",
        f"- {slow} completed nonempty collections took at least 30 seconds. "
        f"Inventory list passes including startup totaled {progress['listCalls']}.",
        "",
        *table,
        breakdown("All", rows),
        breakdown("Startup", [r for r in valid if r["slot"] == 0]),
        breakdown(
            "Later list started during sample", [r for r in valid if r["slot"] and r["relists"]]
        ),
        breakdown(
            "No new list during sample", [r for r in valid if r["slot"] and not r["relists"]]
        ),
        "",
        "Full requires all three core metrics for every whole GPU. Coverage uses the GPUs "
        "in completed inventories, so errors and missed slots are listed separately. "
        "Verified counts GPUs on nodes with confirmed workload placement. "
        "Times use nearest-rank percentiles from nonempty collections and exclude the SQLite write.",
        "",
        "## Where time went",
        "",
        "| Stage | Samples | Median ms | p95 ms | Max ms |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    for key, title in (
        ("inventoryMs", "Inventory"),
        ("gatewayMs", "Proxy acquisition"),
        ("firstDeviceMs", "First device after proxy"),
        ("maxStartDelayMs", "Last worker start"),
        ("meanReadMs", "Mean worker service per round"),
        ("elapsedMs", "Collection"),
        ("memoryCommitMs", "In-memory SQLite commit"),
    ):
        if s := progress["timings"].get(key):
            lines.append(f"| {title} | {s['n']} | {s['p50']} | {s['p95']} | {s['max']} |")
    if bg := progress.get("backgroundWatch"):
        lines.extend(
            [
                "",
                f"Background refresh completed {bg['renewals']} stream replacements. "
                f"{bg['failures']} renewal attempts failed. Node and pod streams count separately.",
            ]
        )
        reasons = bg.get("failureReasons", {})
        for key in ("nodes", "pods"):
            for cause in (
                "slotBusy",
                "listError",
                "watchError",
                "sourceInvalid",
                "earlyExit",
                "conflict",
                "timerError",
            ):
                n = reasons.get(key, {}).get(cause)
                if type(n) is int and n > 0:
                    lines.append(f"- {key} · `{cause}` · {n:,}")
        if bg.get("failures") and not reasons:
            lines.append("This trial did not record renewal failure reasons.")
    outcome = progress["exporterOutcomes"]
    lines.extend(
        [
            "",
            f"Exporter targets returned devices {outcome.get('withDevices', 0):,} times, "
            f"failed {outcome.get('failed', 0):,} times, expired {outcome.get('expired', 0):,} times "
            f"and were skipped {outcome.get('skipped', 0):,} times. "
            "SQLite timing covers packing and rollup in memory. Disk durability costs are excluded.",
            "",
            *device_report(valid),
            "## Scaling estimate",
            "",
            *recommendations(valid, interval),
            "",
            "## Decision",
            "",
        ]
    )
    decision = []
    if not is_final:
        decision.append("The window is incomplete. Treat the results as provisional.")
    if not total or any(sum(r[k] for r in valid) < 0.99 * total for k in FIELDS):
        decision.append(
            "Core coverage is below 99% or unavailable. Investigate missing data before expanding."
        )
    if (
        progress["errors"]
        or missed
        or progress["longestLossRounds"] >= 2
        or len(valid) != len(rows)
    ):
        decision.append(
            "Investigate interruptions before relying on the series for placement or idle decisions."
        )
    if slow > 0.05 * len(valid):
        decision.append(
            "The collection p95 reached the 30-second threshold. Compare inventory and exporter times before changing worker counts."
        )
    if not decision:
        decision.append(
            "Measured coverage and collection latency meet the single-context pilot targets. Validate queue delay on several real contexts next."
        )
    if partial:
        decision.append(
            "Exporter success alone missed gaps. Check provisional placement first. GPUpeek "
            "withholds readings on newly assigned GPUs to avoid attributing a previous pod’s "
            "activity to a new one. The aggregate trace cannot prove which device was affected."
        )
    lines.extend("- " + item for item in decision)
    lines.extend(["", "## Hourly trend", "", *table])
    for h in range(math.ceil(through * interval / 3600)):
        group = [r for r in rows if r["slot"] * interval // 3600 == h]
        label = (start + dt.timedelta(hours=h)).strftime("%H:%M UTC")
        lines.append(breakdown(label, group))
    return "\n".join(lines) + "\n"


def load_trial(folder, progress=None):
    # report.json is replaced only after the corresponding sample is flushed.
    if progress is None:
        progress = json.loads((folder / "report.json").read_text())
    rows = []
    if progress["rounds"]:
        with (folder / "samples.jsonl").open() as source:
            rows = [json.loads(next(source)) for _ in range(progress["rounds"])]
    return progress, rows


def analyze(folder, progress=None):
    return render(*load_trial(folder, progress))


def compare(control, candidate):
    """Compare whole cycles from the shared window, including missed slots."""
    trials = [load_trial(path) for path in (control, candidate)]
    intervals = [meta.get("interval", 60) for meta, _ in trials]
    starts = [int(dt.datetime.fromisoformat(meta["started"]).timestamp()) for meta, _ in trials]
    through = min(
        int(dt.datetime.fromisoformat(meta[field]).timestamp())
        for meta, _ in trials
        for field in ("stopBy", "updated")
    )
    # Anchor the left edge to the control grid. A window whose length is a multiple
    # of both periods contains an integral number of slots even for offset starts.
    start = starts[0] + math.ceil((max(starts) - starts[0]) / intervals[0]) * intervals[0]
    cycle = math.lcm(*intervals)
    end = start + (through - start) // cycle * cycle
    if end <= start:
        raise ValueError("The trials have no complete shared sampling cycle yet")

    def utc(t):
        return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()

    lines = [
        "# Collector comparison",
        "",
        f"Scheduled starts from {utc(start)} inclusive to {utc(end)} exclusive "
        f"({(end - start) / 60:g} minutes). The two trials may start at different offsets.",
        "",
        "| Trial | Expected | Missed | Errors | GPU observations | With util | With VRAM | With watts | Verified |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    times = [
        "| Trial | Attempts | Full | Util | VRAM | Watts | Verified | Median s | p95 s | Inventory p95 s |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for label, (meta, rows), origin, step in zip(
        ("Control", "Candidate"), trials, starts, intervals
    ):
        selected = [r for r in rows if start <= origin + r["slot"] * step < end]
        if len(set(r["slot"] for r in selected)) != len(selected):
            raise ValueError(f"{label} has duplicate scheduled slots")
        scheduled = (end - start) // step
        errors = sum("error" in r for r in selected)
        name = f"{label} ({step} s, {meta['status']})"
        counts = [
            sum(r.get(key, 0) for r in selected) for key in ("gpuCount", *FIELDS, "verifiedGpus")
        ]
        lines.append(
            f"| {name} | {scheduled} | {scheduled - len(selected)} | {errors} | "
            + " | ".join(f"{n:,}" for n in counts)
            + " |"
        )
        times.append(breakdown(name, selected))
    lines.extend(
        [
            "",
            *times,
            "",
            "Full counts attempts with all three core readings on every whole GPU. Coverage and "
            "nearest-rank latencies use nonempty inventories. Each GPU can contribute once per "
            "collection, even if its sensor value has not changed. The runs share infrastructure. "
            "Changes to cadence and inventory renewal can both affect timing.",
        ]
    )
    return "\n".join(lines) + "\n"


def follow(folder):
    """Keep the adjacent analysis current until completion or the cutoff plus two minutes."""
    report = folder / "report.json"
    previous = None
    while True:
        progress = json.loads(report.read_text())
        end = dt.datetime.fromisoformat(progress["stopBy"]).timestamp()
        if progress != previous:
            tmp = folder / "analysis.tmp"
            tmp.write_text(analyze(folder, progress), encoding="utf-8")
            tmp.replace(folder / "analysis.md")
            previous = progress
        if progress["status"] != "running" or time.time() >= end + 120:
            return
        time.sleep(10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--follow", action="store_true", help="Update analysis.md until the trial ends"
    )
    mode.add_argument("--compare", type=Path, help="Compare with an overlapping trial directory")
    args = parser.parse_args()
    if args.follow:
        follow(args.folder)
    elif args.compare:
        try:
            print(compare(args.folder, args.compare), end="")
        except ValueError as exc:
            parser.error(str(exc))
    else:
        print(analyze(args.folder), end="")
