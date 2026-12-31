"""Fictional 512-GPU workload adapted from benchmarks/fixture.py."""

import datetime as dt
import hashlib
import json
import math
import statistics
import time
from pathlib import Path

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


def generate(step, end):
    if any(Path.cwd().iterdir()):
        raise SystemExit("Please run fixture.py inside a new, empty scratch directory.")
    # Keep test blocks well away from Prometheus's current head.
    shared = hashlib.sha256()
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
    costs, points = [], []
    with open("test.om", "w") as om:
        for t in range(start, end + 1, step):
            i = (t - start) // 30
            snap["time"] = iso(t)
            lines = []
            for k, d in enumerate(devices):
                pct = (i * 3 + k * 7) % 97 + 1 if d["pod"] else 0
                util, used, watts = (
                    pct / 100,
                    (100 + ((i + k * 13) % 50000)) * 2**20 if d["pod"] else 0,
                    65 + pct * 5,
                )
                d.update(util=util, used=used, watts=watts, sampleAt=t)
                values = (util, used, d["capacity"], watts)
                for label, v in zip(labels[k], values):
                    lines.append(f"{label}{v} {t}\n")
            begin = time.perf_counter()
            history.record(Path("history.sqlite"), snap)
            costs.append((time.perf_counter() - begin) * 1000)
            if t % 60 == 0:
                shared.update("".join(lines).encode())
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
    path = Path("history.sqlite")
    assert history.contexts(path) == [(CLUSTER, len(points), start, end)]
    return dict(
        step_seconds=step,
        start=start,
        end=end,
        nodes=NODES,
        gpus=len(devices),
        samples=len(points),
        shared_raw_sha256=shared.hexdigest(),
        record_median_ms=round(statistics.median(costs), 3),
        record_p95_ms=round(sorted(costs)[math.ceil(0.95 * len(costs)) - 1], 3),
        sqlite_bytes=path.stat().st_size,
    )
