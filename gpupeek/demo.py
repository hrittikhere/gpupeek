"""Deterministic, fictional workloads for screenshots and offline evaluation."""

import datetime as dt

from .cluster import GPU, inventory


def example():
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
    return dict(
        cluster="Demo · research-lab",
        demo=True,
        time=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        waiting=0,
        nodes=sorted(nodes, key=lambda n: (-n["free"], n["name"])),
    )
