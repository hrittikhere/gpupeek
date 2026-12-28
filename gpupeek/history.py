"""Optional per-context sampling. No raw pod manifests or audit logs are stored."""

import datetime as dt
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass


def record(path, snapshot):
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS samples (
          cluster TEXT, ts INTEGER, payload TEXT NOT NULL, PRIMARY KEY (cluster,ts))""")
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES(?,?,?)",
            (
                snapshot["cluster"],
                int(dt.datetime.fromisoformat(snapshot["time"]).timestamp()),
                json.dumps(snapshot),
            ),
        )


@dataclass
class ReadingStats:
    count: int = 0
    total: float = 0
    peak: float = 0

    def add(self, value):
        self.count += 1
        self.total += value
        self.peak = max(value, self.peak)

    def summary(self):
        return {
            "samples": self.count,
            "mean": round(self.total / self.count, 4),
            "peak": round(self.peak, 4),
        }


# Convert stored units only at report time. Old SQLite snapshots work unchanged.
METRICS = {
    "used": ("memory_used_gib", 2**30),
    "capacity": ("memory_capacity_gib", 2**30),
    "freeBytes": ("memory_free_gib", 2**30),
    "reserved": ("memory_reserved_gib", 2**30),
    "util": ("utilization_pct", 0.01),
    "temperature": ("temperature_c", 1),
    "watts": ("power_w", 1),
    "nvlink": ("nvlink_gb_s", 1e9),
}


def add_device(stats, device):
    for field, (name, divisor) in METRICS.items():
        value = device.get(field)
        if value is not None:
            stats.setdefault(name, ReadingStats()).add(value / divisor)
    capacity = device.get("capacity")
    used = device.get("used")
    if capacity and used is not None and 0 <= used <= capacity:
        stats.setdefault("memory_used_pct", ReadingStats()).add(100 * used / capacity)


def readings(db):
    """Use one short query per row, so that a long report never keeps record() waiting."""
    row = ("", -1)
    query = """SELECT cluster,ts,payload FROM samples WHERE (cluster,ts)>(?,?)
               ORDER BY cluster,ts LIMIT 1"""
    while row := db.execute(query, row[:2]).fetchone():
        yield row


def report(path):
    """Estimate reserved GPU-hours between close readings with unchanged assignments."""
    if not path.is_file():
        raise FileNotFoundError(f"No such file: {path}")
    totals = {}
    skipped = {}
    metrics = {}
    previous = {}
    with closing(sqlite3.connect(path)) as db:
        for cluster, ts, payload in readings(db):
            for n in json.loads(payload)["nodes"]:
                # Compare a node with its own last reading.
                place = (cluster, n["name"])
                if n.get("shared") or n["reason"] == "Shared / MIG":
                    previous.pop(place, None)
                    continue  # A slice is not a GPU.
                previous_ts, old = previous.get(place, (ts, {}))
                previous[place] = (ts, {j["pod"]: j for j in n["jobs"]})
                elapsed = ts - previous_ts
                keys = {}
                for j in n["jobs"]:
                    key = (cluster, j["user"] or "Unknown", j["source"], j["pod"])
                    totals.setdefault(key, 0)
                    skipped.setdefault(key, 0)
                    # A submitter can become known late, or from another source. Two of them from
                    # the same source mean two pods with one name.
                    was = old.get(j["pod"])
                    if was and (was["user"] in ("", j["user"]) or was["source"] != j["source"]):
                        hours = totals if elapsed <= 360 else skipped
                        hours[key] += min(j["count"], was["count"]) * elapsed
                    keys[j["pod"]] = key
                for d in n.get("devices", []):
                    key = keys.get(d.get("pod"))
                    if key and d.get("state") == "allocated":
                        add_device(metrics.setdefault(key, {}), d)
    return [
        dict(
            cluster=k[0],
            user=k[1],
            source=k[2],
            pod=k[3],
            estimated_gpu_hours=round(v / 3600, 4),
            skipped_gpu_hours=round(skipped[k] / 3600, 4),
            dcgm={name: stats.summary() for name, stats in metrics.get(k, {}).items()},
        )
        for k, v in sorted(totals.items())
    ]
