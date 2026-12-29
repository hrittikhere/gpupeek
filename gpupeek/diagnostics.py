"""Compare GPUs assigned to one pod on one node. No cross-job or fleet baselines."""

import datetime as dt
import math
from collections import defaultdict
from statistics import median

MIN_SPACING = 30  # A manual reload must not turn one observation into a persistent gap.
MAX_GAP = 330  # Allow a five-minute refresh plus collection time.
MIN_READINGS = 3


def groups(node, standalone):
    by_pod = defaultdict(list)
    for dev in node.get("devices", ()):
        if dev.get("pod"):
            by_pod[dev["pod"]].append(dev)
    if standalone:
        for pod, devices in by_pod.items():
            if len(devices) >= 2:
                uids = {d.get("podUid") for d in devices}
                if len(uids) == 1 and pod.partition("/")[0] and "/" in pod:
                    yield pod, uids.pop(), devices
                else:
                    yield pod, None, []
    else:
        for job in node.get("jobs", ()):
            if job["count"] < 2:
                continue
            devices = by_pod[job["pod"]]
            if (
                len(devices) != job["count"]
                or job.get("recent")
                or any(d.get("state") != "allocated" for d in devices)
            ):
                devices = []
            yield job["pod"], job.get("uid") or job.get("started"), devices


def comparable(node, devices, standalone):
    if not devices or (not standalone and not node.get("verified")):
        return False
    if not node.get("ready", True) or any(
        node.get(k) for k in ("shared", "uncertain", "provisional", "pending", "stale", "cachedAt")
    ):
        return False
    if len({d.get("model", node.get("model")) for d in devices}) > 1:
        return False
    if len({d["id"] for d in devices}) != len(devices):
        return False
    for d in devices:
        if any(d.get(key) for key in ("stale", "conflict", "mig")) or d.get("state") == "unknown":
            return False
        if not isinstance(d.get("util"), (int, float)) or not 0 <= d["util"] <= 1:
            return False
    return True


class Diagnostics:
    def __init__(self):
        # Keep only streaks from the preceding complete collection, in process memory.
        self.previous = {}

    def observe(self, snapshot):
        if snapshot.get("partial"):
            return
        standalone = bool(snapshot.get("standalone"))
        when = dt.datetime.fromisoformat(snapshot["time"]).timestamp()
        current, rows, skipped = {}, [], 0
        for node in snapshot["nodes"]:
            for pod, uid, devices in groups(node, standalone):
                if not comparable(node, devices, standalone):
                    skipped += 1
                    continue
                slow = min(devices, key=lambda d: (d["util"], d["id"]))
                peer = median(d["util"] for d in devices if d is not slow)
                gap = peer - slow["util"]
                ordered = sorted(devices, key=lambda d: d["id"])
                signature = tuple((d["id"], d.get("uuid")) for d in ordered)
                key = (snapshot["cluster"], node["name"], pod, uid, signature, slow["id"])
                # If only a pod label is available, show the current comparison. Never
                # carry a warning into a different pod that happens to have the same name.
                count = 0
                candidate = peer >= 0.5 and gap >= 0.30 - 1e-10
                read = node.get("readAt", when)
                stamps = tuple(d.get("sampleAt", read) for d in ordered)
                if candidate and uid and all(math.isfinite(s) for s in stamps):
                    old = self.previous.get(key)
                    count = 1
                    if old:
                        last, prior = old
                        elapsed = [a - b for a, b in zip(stamps, last)]
                        if min(elapsed) >= 0 and max(elapsed) <= MAX_GAP:
                            if min(elapsed) >= MIN_SPACING:
                                count = prior + 1
                            else:
                                stamps, count = last, prior
                    current[key] = (stamps, count)
                rows.append(
                    dict(
                        node=node["name"],
                        pod=pod,
                        low=slow["id"],
                        peerPct=round(100 * peer, 1),
                        gapPct=round(100 * gap, 1),
                        candidate=candidate,
                        readings=count,
                        persistent=count >= MIN_READINGS,
                        identified=bool(uid),
                    )
                )
        self.previous = current
        rows.sort(
            key=lambda r: (
                not r["persistent"],
                not r["candidate"],
                -r["gapPct"],
                r["node"],
                r["pod"],
            )
        )
        snapshot["diagnostics"] = {"groups": rows, "skipped": skipped}
