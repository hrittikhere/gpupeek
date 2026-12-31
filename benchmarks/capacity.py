"""Model fleet admission delays from one context's measured watch trial."""

import argparse
import heapq
import json
import math
from pathlib import Path

PERIOD_MS = 60_000


def replay(durations, contexts, pools, workers, aligned, period_ms=PERIOD_MS):
    """Use measured service durations as fixed costs in a FIFO queue per pool.

    Each context skips any tick that arrives before its previous collection ends.
    Order and offsets follow Fleet._worker. No new network traffic is generated.
    """
    if not durations or min(contexts, pools, workers) < 1:
        raise ValueError("Supply timings and positive context, pool and worker counts")
    ready = [[0] * workers for _ in range(pools)]
    last_end = [-1] * contexts
    lag, duration = [], []
    for tick in range(len(durations)):
        for i in range(contexts):
            due = tick * period_ms + period_ms * i / contexts
            if last_end[i] >= due:
                continue
            capacity = ready[i % pools]
            start = max(capacity[0], due)
            # In the dispersed case each context sees a circular shift of the
            # same input. Spread neighboring contexts over different phases.
            phase = 0 if aligned else i // pools
            end = start + durations[(tick + phase) % len(durations)]
            heapq.heapreplace(capacity, end)
            last_end[i] = end
            lag.append(start - due)
            duration.append(end - due)

    def p95(values):
        return sorted(values)[math.ceil(0.95 * len(values)) - 1] / 1000

    return dict(
        scheduled=len(durations) * contexts,
        skipped=len(durations) * contexts - len(duration),
        over30=sum(t >= 30000 for t in duration),
        p95Delay=p95(lag),
        p95Finish=p95(duration),
    )


def capacity(folder):
    report = json.loads((folder / "report.json").read_text())
    period_ms = report.get("interval", 60) * 1000
    with (folder / "samples.jsonl").open() as source:
        rows = [json.loads(next(source)) for _ in range(report["rounds"])]
    timings = [r["elapsedMs"] for r in rows if r.get("elapsedMs") is not None]
    if not timings:
        raise ValueError("The trial has no timed collections")
    lines = [
        "# Collection capacity with inventory time included",
        "",
        f"Input through {report['updated']} from a {report['status']} trial. "
        f"{len(timings)} timed collections, including startup, and "
        f"{len(rows) - len(timings)} untimed attempts excluded.",
        "",
        "These are modeled results from one live context. A context occupies a worker "
        "through inventory, proxy acquisition and exporter completion. The model omits "
        "disk writes, extra network contention, retries and contention in the separate "
        "exporter pool. It replays measured service times in order and compresses gaps. "
        "Compare with [exporter sizing](analysis.md) and check failed attempts separately.",
        "",
        "| Contexts | Mean busy context workers | Minimum slots at 80% target |",
        "| ---: | ---: | ---: |",
    ]
    for count in (44, 80, 90):
        demand = count * sum(timings) / (period_ms * len(timings))
        lines.append(f"| {count} | {demand:.2f} | {math.ceil(demand / 0.8)} |")
    lines += [
        "",
        "## Sensitivity to synchronized relists",
        "",
        f"Each pool has four context workers. Starts are spaced over {period_ms // 1000} seconds. "
        "Aligned contexts all see the same slow rounds. Dispersed contexts start at "
        "different positions in the same trace. Neither case captures independent live clusters.",
        "",
        "| Contexts | Pools | Timing | Scheduled | Ticks skipped | Completed in ≥30 s | p95 queue (s) | p95 scheduled to complete (s) |",
        "| ---: | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for count, pools in ((44, 2), (80, 2), (90, 1), (90, 2), (90, 3), (90, 4)):
        for aligned in (False, True):
            r = replay(timings, count, pools, 4, aligned, period_ms)
            case = "Aligned" if aligned else "Dispersed"
            lines.append(
                f"| {count} | {pools} | {case} | {r['scheduled']:,} | {r['skipped']:,} | "
                f"{r['over30']:,} | {r['p95Delay']:.2f} | {r['p95Finish']:.2f} |"
            )
    lines += [
        "",
        "Latency percentiles cover completed attempts only. Skipped ticks are a separate failure "
        "signal. A collection finishing at or after its next tick skips that tick. "
        "An average worker budget can look sufficient while simultaneous relists still breach "
        "the proposed 30-second p95 target. Pilot a few contexts and measure the actual lag "
        "distribution before adding more workers.",
    ]
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    print(capacity(parser.parse_args().folder), end="")
