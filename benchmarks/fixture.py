"""Generate fictional GPUpeek history and equivalent OpenMetrics samples.
Run in fresh scratch folder. See benchmarks/README.md for the two local GPUpeek versions.
"""

import datetime as dt
import json
import statistics
import time
from pathlib import Path

from legacy.gpupeek import history as baseline

from gpupeek import history

NODES, GPUS, MINUTES = 64, 8, 1460
CLUSTER = "benchmark"
RAW = [
    "DCGM_FI_DEV_GPU_UTIL_RATIO",
    "DCGM_FI_DEV_FB_USED_BYTES",
    "DCGM_FI_DEV_FB_CAPACITY_BYTES",
    "DCGM_FI_DEV_BOARD_POWER_WATTS",
]
PRE = ["bench:util:percent", "bench:vram:percent", "bench:power:watts"]


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).isoformat()


def generate():
    if any(Path.cwd().iterdir()):
        raise SystemExit("Please run fixture.py inside a new, empty scratch directory.")
    # Keep test blocks well away from Prometheus's current head.
    end = (int(time.time()) // 3600 - 6) * 3600
    start = end - 60 * MINUTES
    Path("anchor").write_text(str(end))
    snap = dict(cluster=CLUSTER, nodes=[], waiting=0)
    devices, labels = [], []
    for n in range(NODES):
        node = f"node-{n:03}"
        jobs, cards = [], []
        for j in range(2):
            name = f"train-{n}-{j}"
            jobs.append(
                dict(
                    pod="demo/" + name,
                    uid=name,
                    source="Pod label",
                    user=f"user-{n % 8}",
                    account="runner",
                    runtime={"worker": 1000},
                    count=2,
                    started=iso(start - 600),
                )
            )
        for g in range(GPUS):
            pod = jobs[g // 2]["pod"] if g < 4 else ""
            card = dict(
                id=g,
                pod=pod,
                state="allocated" if pod else "free",
                capacity=80 * 2**30,
                idle=False,
                temperature=44,
                nvlink=0,
            )
            if pod:
                card["container"] = "worker"
            label = f'{{Hostname="{node}",gpu="{g}"}}'
            labels.append([key + label + " " for key in RAW])
            cards.append(card)
            devices.append(card)
        snap["nodes"].append(
            dict(
                name=node,
                model="NVIDIA H100",
                ready=True,
                reason="",
                shared=False,
                uncertain=False,
                provisional=False,
                taints=[],
                total=GPUS,
                capacity=GPUS,
                allocatable=GPUS,
                allocated=4,
                free=4,
                verified=True,
                telemetry="",
                jobs=jobs,
                devices=cards,
            )
        )
    legacy_costs, costs, points = [], [], []
    with open("test.om", "w") as om:
        for i in range(MINUTES + 1):
            t = start + 60 * i
            snap["time"] = iso(t)
            lines = []
            for k, d in enumerate(devices):
                pct = (i * 3 + k * 7) % 97 + 1 if d["pod"] else 0
                util, used, watts = (
                    pct / 100,
                    (100 + ((i + k * 13) % 50000)) * 2**20 if d["pod"] else 0,
                    65 + pct * 5,
                )
                d.update(util=util, used=used, watts=watts)
                values = (util, used, d["capacity"], watts)
                for label, v in zip(labels[k], values):
                    lines.append(f"{label}{v} {t}\n")
            for version, path, times in (
                (baseline, "raw.sqlite", legacy_costs),
                (history, "v3.sqlite", costs),
            ):
                begin = time.perf_counter()
                version.record(Path(path), snap)
                times.append((time.perf_counter() - begin) * 1000)
            args = (
                100 * sum(d["util"] for d in devices) / len(devices),
                100 * sum(d["used"] for d in devices) / sum(d["capacity"] for d in devices),
                sum(d["watts"] for d in devices),
            )
            points.append([t, *args])
            for label, v in zip(PRE, args):
                lines.append(f"{label} {v} {t}\n")
            om.writelines(lines)
        om.write("# EOF\n")
    Path("points.json").write_text(json.dumps(points))
    Path("build.json").write_text(
        json.dumps(
            dict(
                gpus=len(devices),
                nodes=NODES,
                samples=MINUTES + 1,
                v020_write_ms=statistics.median(legacy_costs),
                v030_write_ms=statistics.median(costs),
                raw_bytes=Path("raw.sqlite").stat().st_size,
                v030_bytes=Path("v3.sqlite").stat().st_size,
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    generate()
