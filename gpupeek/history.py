"""Optional per-context sampling. No raw pod manifests or audit logs are stored."""

import datetime as dt
import json
import math
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field

HOUR = 3600
MINUTE = 60
RESERVATION_GAP = 6 * MINUTE
SAMPLE_GAP = 90
IDLE_MINUTES = 15
IDLE_SECONDS = IDLE_MINUTES * MINUTE


def record(path, snapshot, retention_days=None):
    """Save a reading and optionally prune older readings for its context."""
    if retention_days is not None and (type(retention_days) is not int or retention_days < 1):
        raise ValueError("History retention must be a positive number of days")
    ts = int(dt.datetime.fromisoformat(snapshot["time"].replace("Z", "+00:00")).timestamp())
    cluster = snapshot["cluster"]
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS samples (
          cluster TEXT, ts INTEGER, payload TEXT NOT NULL, PRIMARY KEY (cluster,ts))""")
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES(?,?,?)",
            (cluster, ts, json.dumps(snapshot)),
        )
        if retention_days is not None:
            db.execute(
                "DELETE FROM samples WHERE cluster=? AND ts<?",
                (cluster, max(-(2**63), ts - retention_days * 24 * HOUR)),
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
    for key, (name, divisor) in METRICS.items():
        value = device.get(key)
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


def whole(node):
    return not (node.get("shared") or node.get("uncertain") or node.get("reason") == "Shared / MIG")


def started_at(job):
    if not job.get("started"):
        return None
    try:
        stamp = dt.datetime.fromisoformat(job["started"].replace("Z", "+00:00"))
        return stamp.timestamp() if stamp.tzinfo is not None else None
    except (AttributeError, ValueError, OverflowError):
        return None


def same_pod(old, job, *, infer_legacy=False):
    if old is None:
        return False
    if old.get("uid") and job.get("uid"):
        return old["uid"] == job["uid"]
    started = started_at(job)
    if started is not None:
        return started == started_at(old)
    if infer_legacy and not any(p.get("uid") or p.get("started") for p in (old, job)):
        # Older snapshots can lack instance identity entirely. Preserve their historical
        # report estimate using the older attribution heuristic.
        return old["user"] in ("", job["user"]) or old["source"] != job["source"]
    return False


def remember_uid(old, job):
    """Keep the known UID when a recorder using an older GPUpeek takes the next sample."""
    if old.get("uid") and not job.get("uid"):
        return {**job, "uid": old["uid"]}
    return job


def submitter(job):
    return job.get("user") or "Unknown", job.get("source") or ""


def report(path):
    """Estimate reserved GPU-hours between close readings with unchanged assignments."""
    if not path.is_file():
        raise FileNotFoundError(f"No such file: {path}")
    totals = {}
    skipped = {}
    metrics = {}
    previous = {}
    previous_cluster = None
    with closing(sqlite3.connect(path)) as db:
        for cluster, ts, payload in readings(db):
            if cluster != previous_cluster:
                previous = {}
                previous_cluster = cluster
            current = {}
            for n in json.loads(payload)["nodes"]:
                if not whole(n):
                    continue
                previous_ts, old = previous.get(n["name"], (ts, {}))
                jobs = {}
                current[n["name"]] = (ts, jobs)
                elapsed = ts - previous_ts
                keys = {}
                for j in n["jobs"]:
                    key = (cluster, *submitter(j), j["pod"])
                    totals.setdefault(key, 0)
                    skipped.setdefault(key, 0)
                    was = old.get(j["pod"])
                    if same_pod(was, j, infer_legacy=True):
                        hours = totals if elapsed <= RESERVATION_GAP else skipped
                        hours[key] += min(j["count"], was["count"]) * elapsed
                        j = remember_uid(was, j)
                    jobs[j["pod"]] = j
                    keys[j["pod"]] = key
                for d in n.get("devices", []):
                    key = keys.get(d.get("pod"))
                    if key and d.get("state") == "allocated":
                        add_device(metrics.setdefault(key, {}), d)
            previous = current
    return [
        dict(
            cluster=k[0],
            user=k[1],
            source=k[2],
            pod=k[3],
            estimated_gpu_hours=round(v / HOUR, 4),
            skipped_gpu_hours=round(skipped[k] / HOUR, 4),
            dcgm={name: stats.summary() for name, stats in metrics.get(k, {}).items()},
        )
        for k, v in sorted(totals.items())
    ]


@dataclass
class UserHours:
    reserved: float = 0
    skipped: float = 0
    idle: float = 0

    def summary(self, user, source):
        return dict(
            user=user,
            source=source,
            gpuHours=round(self.reserved / HOUR, 4),
            skippedHours=round(self.skipped / HOUR, 4),
            idleHours=round(self.idle / HOUR, 4),
        )


def mean(stats, scale=1):
    return round(scale * stats.total / stats.count, 4) if stats.count else None


def measured(device, field, limit=math.inf):
    value = device.get(field)
    if isinstance(value, (int, float)) and 0 <= value <= limit and value < math.inf:
        return value
    return None


def fresh_devices(node):
    if node.get("pending") or node.get("stale"):
        return
    for device in node.get("devices", ()):
        if not (device.get("mig") or device.get("conflict") or device.get("stale")):
            yield device


@dataclass
class FleetReading:
    free: int = 0
    allocated: int = 0
    gpu_count: int = 0
    util: ReadingStats = field(default_factory=ReadingStats)
    used: ReadingStats = field(default_factory=ReadingStats)
    memory_capacity: float = 0
    power: ReadingStats = field(default_factory=ReadingStats)

    def add_node(self, node):
        self.free += node.get("free", 0)
        self.allocated += node.get("allocated", 0)
        self.gpu_count += node.get("total", 0)

    def add_device(self, device):
        util = measured(device, "util", 1)
        if util is not None:
            self.util.add(util)
        capacity = measured(device, "capacity")
        used = measured(device, "used")
        if capacity and used is not None and used <= capacity:
            self.used.add(used)
            self.memory_capacity += capacity
        watts = measured(device, "watts")
        if watts is not None:
            self.power.add(watts)

    def summary(self, ts):
        return dict(
            ts=ts,
            free=self.free,
            allocated=self.allocated,
            utilPct=mean(self.util, 100),
            memoryPct=(
                round(100 * self.used.total / self.memory_capacity, 4)
                if self.memory_capacity
                else None
            ),
            powerW=round(self.power.total, 4) if self.power.count else None,
            gpuCount=self.gpu_count,
            utilCount=self.util.count,
            memoryCount=self.used.count,
            powerCount=self.power.count,
        )


@dataclass
class IdleRun:
    """Buffer intervals until a continuous zero-utilization run is long enough to count."""

    start: float
    devices: frozenset
    samples: int = 1
    sustained: bool = False
    pending: dict = field(default_factory=dict)

    def extend(self, ts, key, seconds, users):
        self.samples += 1
        if self.sustained:
            if seconds:
                users[key].idle += seconds
            return
        if seconds:
            self.pending[key] = self.pending.get(key, 0) + seconds
        if self.samples >= IDLE_MINUTES + 1 and ts - self.start >= IDLE_SECONDS:
            self.sustained = True
            for identity, idle in self.pending.items():
                users[identity].idle += idle
            self.pending.clear()


@dataclass
class PodHistory:
    job: dict
    first_seen: float
    ts: float
    run: IdleRun | None = None
    valid_minutes: set = field(default_factory=set)
    util: ReadingStats = field(default_factory=ReadingStats)
    memory: ReadingStats = field(default_factory=ReadingStats)

    def observe(self, ts, now, start, job, devices, users):
        key = submitter(job)
        elapsed = ts - self.ts
        seconds = max(0, ts - max(self.ts, start))
        if ts >= start:
            hours = users[key]
            reserved = min(self.job["count"], job["count"]) * seconds
            if elapsed <= RESERVATION_GAP:
                hours.reserved += reserved
            else:
                hours.skipped += reserved

        utilization = [measured(d, "util", 1) for d in devices]
        ids = frozenset(d["id"] for d in devices)
        valid = len(ids) == len(devices) == job["count"] and all(u is not None for u in utilization)
        age = now - ts
        if age < IDLE_SECONDS:
            if valid:
                self.valid_minutes.add(int(age // MINUTE))
            for value in utilization:
                if value is not None:
                    self.util.add(value)
            for device in devices:
                if (used := measured(device, "used")) is not None:
                    self.memory.add(used)

        if valid and not any(utilization):
            if self.run and self.run.devices == ids and 0 < elapsed <= SAMPLE_GAP:
                self.run.extend(ts, key, job["count"] * seconds, users)
            else:
                self.run = IdleRun(ts, ids)
        else:
            self.run = None
        self.job = remember_uid(self.job, job)
        self.ts = ts

    def summary(self, node, now):
        started = started_at(self.job)
        if started is None or started > self.ts:
            started = self.first_seen
        expected = min(IDLE_MINUTES, int((now - started) // MINUTE) + 1)
        user, source = submitter(self.job)
        return dict(
            node=node,
            pod=self.job["pod"],
            user=user,
            source=source,
            count=self.job["count"],
            durationSec=max(0, int(self.ts - started)),
            validSamples=min(len(self.valid_minutes), expected),
            expectedSamples=expected,
            utilPct=mean(self.util, 100),
            memoryGiB=mean(self.memory, 1 / 2**30),
            sustained=bool(self.run and self.run.sustained and now - self.ts <= SAMPLE_GAP),
        )


def mapped_devices(node, devices):
    """Use only fresh, unambiguous device mappings for pod telemetry."""
    mapped = defaultdict(list)
    if node.get("verified") and not node.get("provisional"):
        for device in devices:
            if device.get("state") == "allocated" and device.get("id") is not None:
                mapped[device["pod"]].append(device)
    return mapped


def summarize(rows, minutes, now):
    """Summarize chronologically ordered (epoch seconds, snapshot) rows for one context."""
    if minutes not in (15, 60, 1440):
        raise ValueError("History window must be 15, 60, or 1440 minutes")
    start = now - minutes * MINUTE
    series = []
    users = defaultdict(UserHours)
    previous = {}
    last_seen = None

    for ts, snapshot in rows:
        if ts > now or snapshot.get("partial"):
            continue
        fleet = FleetReading() if ts >= start else None
        current = {}
        for node in snapshot["nodes"]:
            if not whole(node):
                continue
            devices = list(fresh_devices(node))
            if fleet is not None:
                fleet.add_node(node)
                for device in devices:
                    fleet.add_device(device)
            mapped = mapped_devices(node, devices)
            for job in node.get("jobs", ()):
                if job["count"] <= 0:
                    continue
                place = node["name"], job["pod"]
                pod = previous.get(place)
                if pod is None or not same_pod(pod.job, job):
                    pod = PodHistory(job, ts, ts)
                pod.observe(ts, now, start, job, mapped[job["pod"]], users)
                current[place] = pod

        if fleet is not None:
            point = fleet.summary(ts)
            if series and ts - series[-1]["ts"] > SAMPLE_GAP:
                series.append(gap_point(series[-1]["ts"] + MINUTE, point))
            series.append(point)
        previous = current
        last_seen = ts

    if series and now - last_seen > SAMPLE_GAP:
        series.append(gap_point(last_seen + MINUTE, series[-1]))
    idle = [pod.summary(node, now) for (node, _), pod in previous.items()] if series else []
    return dict(
        series=series,
        users=[hours.summary(*key) for key, hours in sorted(users.items())],
        idle=sorted(idle, key=lambda row: (not row["sustained"], row["node"], row["pod"])),
    )


def gap_point(ts, reading):
    return {**dict.fromkeys(reading), "ts": ts}


def window_readings(db, cluster, lower, upper):
    """Read only one context and release SQLite's read lock between samples."""
    extra = db.execute(
        "SELECT max(ts) FROM samples WHERE cluster=? AND ts<?", (cluster, lower)
    ).fetchone()[0]
    after = extra - 1 if extra is not None else lower - 1
    query = """SELECT ts,payload FROM samples WHERE cluster=? AND ts>? AND ts<=?
               ORDER BY ts LIMIT 1"""
    while row := db.execute(query, (cluster, after, upper)).fetchone():
        after, payload = row
        yield after, json.loads(payload)


def dashboard(path, cluster, minutes, now=None):
    """Read a dashboard window for one context from an existing history file."""
    now = int(time.time()) if now is None else now
    if not path.is_file():
        return summarize((), minutes, now)
    lower = math.ceil(now - (minutes + IDLE_MINUTES + 1) * MINUTE)
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='samples'").fetchone():
            return summarize((), minutes, now)
        return summarize(window_readings(db, cluster, lower, now), minutes, now)
