"""Deterministic, fictional workloads for screenshots and offline evaluation."""

import datetime as dt
import math

from . import links
from .cluster import GPU, inventory
from .identity import DEFAULT_KEYS

CLUSTER = "Demo · research-lab"


def ports(idx):
    """Four fictional adapters. worker-04 has lost a link, and worker-06 has a slow one."""
    lost, slow = (4, 2), (6, 0)
    return [
        dict(
            device=f"mlx5_{i}",
            port=1,
            state=1 if (idx, i) == lost else links.ACTIVE,
            physical=2 if (idx, i) == lost else links.LINK_UP,
            # A port without a link reports the lowest rate there is.
            rate=round({lost: 2.5, slow: 100}.get((idx, i), 400) * 1e9 / 8),
            downed=3 if (idx, i) == lost else 0,
            recoveries=0,
            symbolErrors=41 if (idx, i) == slow else 0,
            receiveErrors=0,
            adapter="MT4129",
            firmware="28.43.2026",
            up=(idx, i) != lost,
        )
        for i in range(4)
    ]


def example(wired=False):
    plan = [
        [],
        [],
        [("vision", "train-iris-0", "maya", "Workload audit", [231, 235, 229, 234])],
        [("vision", "train-iris-1", "maya", "Workload audit", [228, 232, 231, 236])],
        [
            ("speech", "asr-batch", "sam", "Pod label", [138, 142]),
            ("lab", "notebook", "", "", [19]),
        ],
        [("serving", "inference-blue", "", "", [119, 119.6])],
    ]
    nodes = []
    for idx, work in enumerate(plan, 1):
        node = {
            "metadata": {"name": f"worker-{idx:02d}", "labels": {GPU + ".product": "NVIDIA-GB300"}},
            "spec": {},
            "status": {
                "allocatable": {GPU: "4"},
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        jobs = []
        devices = []
        for namespace, name, user, source, memory in work:
            pod = namespace + "/" + name
            jobs.append(
                dict(
                    pod=pod,
                    uid="demo-" + name,
                    user=user,
                    source=source,
                    count=len(memory),
                    account="runner",
                    runtime={"worker": 0 if name == "inference-blue" else 1000},
                )
            )
            for used in memory:
                i = len(devices)
                util = 0 if name == "notebook" else (51 + (idx * 5 + i * 7) % 46) / 100
                devices.append(
                    dict(
                        id=i,
                        pod=pod,
                        container="worker",
                        capacity=round(277.5 * 2**30),
                        used=round(used * 2**30),
                        temperature=round(32 + util * 36),
                        util=util,
                        watts=round(145 + util * 820),
                        nvlink=round(175e9 * util),
                    )
                )
                if name == "train-iris-0":
                    devices[-1].update(
                        util=(0.91, 0.88, 0.24, 0.94)[i],
                        temperature=(65, 66, 43, 68)[i],
                        watts=(862, 840, 338, 887)[i],
                        nvlink=(156e9, 148e9, 29e9, 161e9)[i],
                    )
                # This pair reproduces the worked example in the README.
                if name == "inference-blue":
                    devices[-1].update(
                        util=(0.12, 0.08)[i],
                        temperature=(32, 36)[i],
                        watts=(300, 465)[i],
                        nvlink=(14_200_000_000, 19_600_000_000)[i],
                    )
        for i in range(len(devices), 4):
            devices.append(
                dict(
                    id=i,
                    pod="",
                    capacity=round(277.5 * 2**30),
                    used=0,
                    temperature=30 + i,
                    util=0,
                    watts=115,
                    nvlink=0,
                )
            )
        nodes.append(inventory(node, jobs, devices))
        if wired:
            nodes[-1]["links"] = links.field((ports(idx), ""))
    if wired:
        nodes = links.compared(nodes)
    return dict(
        cluster=CLUSTER,
        identity={"audit": "Fictional audit events", "keys": list(DEFAULT_KEYS)},
        demo=True,
        time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        waiting=0,
        nodes=sorted(nodes, key=lambda n: (-n["free"], n["name"])),
    )


def seed_diagnostics(tracker):
    """Two preceding samples for the offline comparison, never written to history."""
    now = dt.datetime.now(dt.timezone.utc)
    for seconds in (120, 60):
        sample = example()
        sample["time"] = (now - dt.timedelta(seconds=seconds)).isoformat(timespec="seconds")
        tracker.observe(sample)


def timeline(minutes, now):
    """Simulate a changing batch workload and a gap. Never write these rows to SQLite."""
    for age in range(minutes + 20, -1, -1):
        if 28 <= age <= 31:
            continue
        row = example()
        ts = now - age * 60
        row["time"] = dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
        for node in row["nodes"]:
            for job in node["jobs"]:
                hours = {"vision": 36, "lab": 28, "speech": 25, "serving": 48}
                age_hours = hours[job["pod"].split("/")[0]]
                job["started"] = dt.datetime.fromtimestamp(
                    now - age_hours * 3600, dt.timezone.utc
                ).isoformat()
            for device in node["devices"]:
                if not device["util"] or not age:
                    continue
                phase = age / 2 + device["id"] / 2
                load = 0.79 + 0.15 * math.cos(phase) + 0.06 * math.sin(age * 5)
                for field in ("used", "watts"):
                    device[field] = round(device[field] * load)
                device["util"] *= load
            if node["name"] != "worker-01" or not 4 <= age % 16 <= 12:
                continue
            batch = f"encode-{age // 16:02d}"
            pod = "speech/" + batch
            node.update(free=0, allocated=4)
            node["jobs"].append(
                dict(pod=pod, uid="demo-" + batch, user="sam", source="Pod label", count=4)
            )
            for device in node["devices"]:
                device.update(pod=pod, state="allocated", used=156 * 2**30, watts=655, util=0.76)
        yield ts, row
