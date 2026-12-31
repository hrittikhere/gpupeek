"""Summarize complete saved readings in context/time order without exposing identities."""

import argparse
import json
import math
from collections import Counter
from contextlib import closing
from itertools import islice
from pathlib import Path

from gpupeek import history

FIELDS = ("util", "used", "watts", "temperature", "nvlink", "sampleAt", "podUid")
NOTES = {
    "No answer in ": "timeout",
    "Collection deadline reached before the exporter read started": "skipped",
    "Collection deadline": "deadline",
    "Device assignments are provisional": "recent_pod",
    "DCGM and Kubernetes name different": "mapping_mismatch",
    "The exporter names no pods": "mapping_missing",
    "No running DCGM": "exporter_missing",
    "Device telemetry is off": "disabled",
}


def summarize(rows):
    samples, fields, notes, lost_notes = Counter(), Counter(), Counter(), Counter()
    gaps, lags, sizes = [], [], []
    counts = dict(util=0, memory=0, power=0)
    previous, last = None, None
    contexts = runs = 0
    longest = run = (0, 0, 0)  # Span in seconds, number of readings, GPU observations.
    for cluster, ts, payload in rows:
        reading = history.decode_payload(payload)
        if reading.get("partial"):
            continue
        if last is None or cluster != previous:
            contexts += 1
            gap = None
        else:
            gap = ts - last
            gaps.append(gap)
        previous, last = cluster, ts
        fleet = history.FleetReading()
        reasons = Counter()
        latest = None
        for node in reading["nodes"]:
            if not history.whole(node):
                continue
            fleet.add_node(node)
            if note := node.get("telemetry"):
                kinds = (key for text, key in NOTES.items() if note.startswith(text))
                reasons[next(kinds, "other")] += 1
            if node.get("readAt") is not None and node.get("total", node.get("devices")):
                latest = max(latest or 0, node["readAt"])
            for device in history.fresh_devices(node):
                fleet.add_device(device)
                fields.update(k for k in FIELDS if device.get(k) not in (None, ""))
        notes.update(reasons)
        sizes.append(fleet.gpu_count)
        measured = (fleet.util.count, fleet.used.count, fleet.power.count)
        for name, value in zip(counts, measured):
            counts[name] += value
        if not fleet.gpu_count:
            samples["no_gpus"] += 1
        elif not any(measured):
            samples["total_loss"] += 1
            lost_notes.update(reasons)
            if not run[1] or gap is None or gap > history.SAMPLE_GAP:
                runs += 1
                run = (0, 1, fleet.gpu_count)
            else:
                run = (run[0] + gap, run[1] + 1, run[2] + fleet.gpu_count)
            longest = max(longest, run)
            continue
        elif all(value == fleet.gpu_count for value in measured):
            samples["full"] += 1
            if latest is not None:
                lags.append(latest - ts)
        else:
            samples["partial_coverage"] += 1
        run = (0, 0, 0)

    def coverage(total):
        return {k: round(100 * n / total, 4) if total else None for k, n in counts.items()}

    lags.sort()
    total = sum(sizes)
    return dict(
        contexts=contexts,
        readings=len(sizes),
        samples=samples,
        min_gpus=min(sizes, default=None),
        max_gpus=max(sizes, default=None),
        combined_span_s=sum(gaps),
        max_gap_s=max(gaps, default=None),
        gaps_over_90s=sum(g > history.SAMPLE_GAP for g in gaps),
        gpu_observations=total,
        measured=counts,
        coverage_pct=coverage(total),
        total_loss_runs=runs,
        longest_loss=dict(span_s=longest[0], readings=longest[1], gpu_observations=longest[2]),
        coverage_excluding_longest_loss_pct=coverage(total - longest[2]),
        full_last_read_lag_s=dict(
            n=len(lags),
            p50=round(lags[math.ceil(0.50 * len(lags)) - 1], 3) if lags else None,
            p95=round(lags[math.ceil(0.95 * len(lags)) - 1], 3) if lags else None,
        ),
        fresh_device_fields={k: fields[k] for k in FIELDS},
        node_notes=notes,
        total_loss_node_notes=lost_notes,
    )


def measure(path, limit=None):
    with closing(history.connect(path, readonly=True)) as db:
        return summarize(islice(history.readings(db), limit))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--limit", type=int, help="First N stored rows in context/time order")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    print(json.dumps(measure(args.database, args.limit), indent=2))
