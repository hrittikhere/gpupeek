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


def report(path):
    """Estimate reserved GPU-hours between close readings with unchanged assignments."""
    if not path.is_file():
        raise FileNotFoundError(path)
    totals = {}
    metrics = {}
    previous = {}
    with closing(sqlite3.connect(path)) as db:
        for cluster, ts, payload in db.execute(
            "SELECT cluster,ts,payload FROM samples ORDER BY cluster,ts"
        ):
            previous_ts, old = previous.get(cluster, (ts, {}))
            current = {}
            for n in json.loads(payload)["nodes"]:
                keys = {}
                for j in n["jobs"]:
                    key = (cluster, j["user"] or "Unknown", j["source"], j["pod"])
                    current[(n["name"], key)] = j["count"]
                    totals.setdefault(key, 0)
                    keys[j["pod"]] = key
                if n.get("verified"):
                    for d in n.get("devices", []):
                        key = keys.get(d.get("pod"))
                        if key and d.get("state") == "allocated":
                            add_device(metrics.setdefault(key, {}), d)
            elapsed = ts - previous_ts
            if 0 < elapsed <= 360:
                for assignment, count in current.items():
                    totals[assignment[1]] += min(count, old.get(assignment, 0)) * elapsed
            previous[cluster] = (ts, current)
    return [
        dict(
            cluster=k[0],
            user=k[1],
            source=k[2],
            pod=k[3],
            estimated_gpu_hours=round(v / 3600, 4),
            dcgm={name: stats.summary() for name, stats in metrics.get(k, {}).items()},
        )
        for k, v in sorted(totals.items())
    ]
