"""Optional per-context sampling. No raw pod manifests or audit logs are stored."""

import datetime as dt
import json
import math
import os
import sqlite3
import stat
import time
import zlib
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field

HOUR = 3600
MINUTE = 60
RESERVATION_GAP = 6 * MINUTE
SAMPLE_GAP = 90
IDLE_MINUTES = 15
IDLE_SECONDS = IDLE_MINUTES * MINUTE
CHART_KEYS = (
    "ts",
    "free",
    "allocated",
    "utilPct",
    "memoryPct",
    "powerW",
    "gpuCount",
    "utilCount",
    "memoryCount",
    "powerCount",
)
DCGM_KEYS = ("ts", "utilPct", "memoryPct", "powerW")


def connect(path, readonly=False):
    """Open a history file. A read-only connection cannot create, migrate or prune it."""
    if readonly:
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    return sqlite3.connect(path)


def exposed(path):
    """Whether other accounts have any access. Windows uses ACLs, which this cannot judge."""
    try:
        return os.name != "nt" and bool(stat.S_IMODE(path.stat().st_mode) & 0o077)
    except OSError:
        return False


def _pack(value):
    return zlib.compress(json.dumps(value, separators=(",", ":"), allow_nan=False).encode(), 1)


def decode_payload(payload):
    """SQLite stores compressed JSON as BLOB, and v0.1/v0.2 snapshots as TEXT."""
    if isinstance(payload, bytes):
        try:
            payload = zlib.decompress(payload)
        except zlib.error as exc:
            raise ValueError("Invalid compressed history record") from exc
    return json.loads(payload)


def _schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS samples (
      cluster TEXT, ts INTEGER, payload TEXT NOT NULL, PRIMARY KEY (cluster,ts))""")
    db.execute("""CREATE TABLE IF NOT EXISTS rollups (
      cluster TEXT, ts INTEGER, free INTEGER, allocated INTEGER,
      utilPct REAL, memoryPct REAL, powerW REAL, gpuCount INTEGER,
      utilCount INTEGER, memoryCount INTEGER, powerCount INTEGER,
      utilSum REAL, memoryUsed REAL, memoryCapacity REAL, powerSum REAL,
      assignments BLOB, observations BLOB, PRIMARY KEY (cluster,ts))""")
    # A covering index keeps the chart path off the much larger workload pages.
    db.execute(
        f"CREATE INDEX IF NOT EXISTS chart_series ON rollups(cluster,{','.join(CHART_KEYS)})"
    )
    # Old clients can prune or replace a reading too. Invalidate the summary even if
    # that writer doesn't know about this table. REPLACE always fires AFTER INSERT.
    for action, row in (("insert", "new"), ("delete", "old"), ("update", "old")):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS invalidate_rollup_{action}
            AFTER {action} ON samples BEGIN
                DELETE FROM rollups WHERE cluster={row}.cluster AND ts={row}.ts;
            END""")


def _save_rollup(db, values):
    marks = ",".join("?" for _ in values)
    db.execute(f"INSERT INTO rollups VALUES({marks})", values)


def record(path, snapshot, retention_days=None):
    """Save a reading and optionally prune older readings for its context."""
    if retention_days is not None and (type(retention_days) is not int or retention_days < 1):
        raise ValueError("History retention must be a positive number of days")
    if snapshot.get("partial"):
        return
    ts = int(dt.datetime.fromisoformat(snapshot["time"].replace("Z", "+00:00")).timestamp())
    cluster = snapshot["cluster"]
    # Finish CPU work before acquiring the writer lock.
    payload = _pack(snapshot)
    rollup = _rollup(cluster, ts, snapshot)
    path.touch(mode=0o600, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        _schema(db)
        db.execute(
            "INSERT OR REPLACE INTO samples VALUES(?,?,?)",
            (cluster, ts, payload),
        )
        _save_rollup(db, rollup)
        if retention_days is not None:
            db.execute(
                "DELETE FROM samples WHERE cluster=? AND ts<?",
                (cluster, max(-(2**63), ts - retention_days * 24 * HOUR)),
            )


def record_live(path, snapshot, retention_days=None):
    """Keep write failures and timing on the live response, outside the stored row."""
    started = time.monotonic()
    try:
        record(path, snapshot, retention_days)
    except (OSError, sqlite3.Error) as exc:
        snapshot["unsaved"] = True
        return exc
    snapshot.setdefault("collection", {})["commitMs"] = round(
        1000 * (time.monotonic() - started), 2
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


def contexts(path):
    """List saved contexts, most recent first, as (name, readings, first, last)."""
    if not path.is_file():
        raise FileNotFoundError(f"No such file: {path}")
    with closing(connect(path, readonly=True)) as db:
        return db.execute(
            """SELECT cluster,count(*),min(ts),max(ts) FROM samples
               GROUP BY cluster ORDER BY max(ts) DESC,cluster"""
        ).fetchall()


def latest(path, cluster):
    """Return the last complete reading of a context without changing the file."""
    query = "SELECT payload FROM samples WHERE cluster=? ORDER BY ts DESC"
    with closing(connect(path, readonly=True)) as db:
        for (payload,) in db.execute(query, (cluster,)):
            snapshot = decode_payload(payload)
            if not snapshot.get("partial"):
                return snapshot
    raise ValueError(f"No complete readings for {cluster}")


def window_end(path, cluster, now):
    """End at the last reading of a finished recording, and at now while one is growing."""
    with closing(connect(path, readonly=True)) as db:
        last = db.execute("SELECT max(ts) FROM samples WHERE cluster=?", (cluster,)).fetchone()[0]
    return now if last is None or now - last <= SAMPLE_GAP else last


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
            snapshot = decode_payload(payload)
            if snapshot.get("partial"):
                continue
            if snapshot.get("standalone"):
                previous = {}
                continue
            for n in snapshot["nodes"]:
                if not whole(n):
                    continue
                previous_ts, old = previous.get(n["name"], (ts, {}))
                jobs = {}
                current[n["name"]] = (ts, jobs)
                elapsed = ts - previous_ts
                keys = {}
                for j in n.get("jobs", ()):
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
                for d in fresh_devices(n):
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
    if node.get("pending") or node.get("stale") or node.get("cachedAt") is not None:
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
        self.free += node.get("free") or 0
        self.allocated += node.get("allocated") or 0
        self.gpu_count += node.get("total", len(node.get("devices", ())))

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
    devices: list
    last: float
    stamps: dict
    samples: int = 1
    sustained: bool = False
    pending: dict = field(default_factory=dict)
    first_stamps: dict = field(init=False)

    def __post_init__(self):
        self.first_stamps = self.stamps

    def continues(self, ts, devices, stamps, samples):
        if self.devices != devices or self.stamps.keys() != stamps.keys():
            return False
        if not stamps and samples > 1:
            return True  # The entire folded span is gap-free.
        return 0 < ts - self.last <= SAMPLE_GAP and all(
            0 <= at - self.stamps[gpu] <= SAMPLE_GAP for gpu, at in stamps.items()
        )

    def extend(self, ts, key, seconds, users, samples, stamps):
        if seconds:
            self.pending[key] = self.pending.get(key, 0) + seconds
        if any(at == self.stamps[gpu] for gpu, at in stamps.items()):
            # Keep each submitter's time pending until *all* assigned GPUs update.
            return False
        self.samples += samples
        self.last = ts
        self.stamps = stamps
        if (
            self.samples >= IDLE_MINUTES + 1
            and ts - self.start >= IDLE_SECONDS
            and all(at - self.first_stamps[gpu] >= IDLE_SECONDS for gpu, at in stamps.items())
        ):
            self.sustained = True
            for identity, idle in self.pending.items():
                users[identity].idle += idle
            self.pending.clear()
        return True

    def current(self, now):
        return (
            self.sustained
            and now - self.last <= SAMPLE_GAP
            and all(now - at <= SAMPLE_GAP for at in self.stamps.values())
        )


@dataclass
class PodHistory:
    job: dict
    first_seen: float
    ts: float
    run: IdleRun | None = None
    valid_minutes: set = field(default_factory=set)
    util: ReadingStats = field(default_factory=ReadingStats)
    memory: ReadingStats = field(default_factory=ReadingStats)

    def observe(self, ts, now, start, job, zero_ids, stamps, evidence, users, samples):
        key = submitter(job)
        elapsed = ts - self.ts
        seconds = max(0, ts - max(self.ts, start))
        if ts >= start:
            hours = users[key]
            reserved = min(self.job["count"], job["count"]) * seconds
            # Multiple identical readings are folded only across short, gap-free intervals.
            if samples > 1 or elapsed <= RESERVATION_GAP:
                hours.reserved += reserved
            else:
                hours.skipped += reserved

        fresh = True
        if not zero_ids:
            self.run = None
        elif self.run and self.run.continues(ts, zero_ids, stamps, samples):
            fresh = self.run.extend(ts, key, job["count"] * seconds, users, samples, stamps)
        else:
            self.run = IdleRun(ts, zero_ids, ts, stamps)

        if fresh and evidence is not None:
            valid, utilization, memory = evidence
            if valid:
                self.valid_minutes.add(int((now - ts) // MINUTE))
            for value in utilization:
                if value is not None:
                    self.util.add(value)
            for used in memory:
                if used is not None:
                    self.memory.add(used)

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
            sustained=bool(self.run and self.run.current(now)),
        )


def mapped_devices(node, devices):
    """Use only fresh, unambiguous device mappings for pod telemetry."""
    mapped = defaultdict(list)
    if node.get("verified") and not node.get("provisional"):
        for device in devices:
            if device.get("state") == "allocated" and device.get("id") is not None:
                mapped[device["pod"]].append(device)
    return mapped


def _project(snapshot):
    """Separate steady assignments and zero-activity evidence from varying telemetry."""
    fleet = FleetReading()
    assignments, observations = [], []
    standalone = snapshot.get("standalone")
    for node in snapshot["nodes"]:
        if not whole(node):
            continue
        fleet.add_node(node)
        devices = list(fresh_devices(node))
        for device in devices:
            fleet.add_device(device)
        if standalone:
            continue
        mapped = mapped_devices(node, devices)
        for job in node.get("jobs", ()):
            if job["count"] <= 0:
                continue
            held = mapped[job["pod"]]
            utilization = [measured(d, "util", 1) for d in held]
            memory = [measured(d, "used") for d in held]
            valid = (
                len(held) == job["count"]
                and len({d["id"] for d in held}) == len(held)
                and None not in utilization
            )
            zero_ids = stamps = None
            if valid and not any(utilization):
                zero_ids = sorted((d["id"], d.get("uuid")) for d in held)
                stamps = {
                    str(d["id"]): d["sampleAt"] for d in held if d.get("sampleAt") is not None
                }
            identity = {k: job.get(k) for k in ("pod", "uid", "started", "count", "user", "source")}
            assignments.append((node["name"], identity, zero_ids, stamps))
            observations.append((valid, utilization, memory))
    return fleet, assignments, observations


def _point(ts, fleet, snapshot):
    point = fleet.summary(ts)
    if snapshot.get("standalone"):
        point.update(free=None, allocated=None)
    return tuple(point[key] for key in CHART_KEYS)


def _rollup(cluster, ts, snapshot):
    # A legacy partial is neither an observation nor an interruption in a sequence.
    if snapshot.get("partial"):
        return (cluster, ts, *([None] * (len(CHART_KEYS) - 1 + 6)))
    fleet, assignments, observations = _project(snapshot)
    return (
        cluster,
        *_point(ts, fleet, snapshot),
        fleet.util.total,
        fleet.used.total,
        fleet.memory_capacity,
        fleet.power.total,
        _pack(assignments),
        _pack(observations),
    )


def _account(events, start, now):
    users = defaultdict(UserHours)
    previous = {}
    last_seen = None
    for ts, assignments, observations, samples in events:
        current = {}
        for i, (node, job, zero_ids, stamps) in enumerate(assignments):
            place = node, job["pod"]
            pod = previous.get(place)
            if pod is None or not same_pod(pod.job, job):
                pod = PodHistory(job, ts, ts)
            evidence = observations[i] if observations is not None else None
            pod.observe(ts, now, start, job, zero_ids, stamps, evidence, users, samples)
            current[place] = pod
        previous = current
        last_seen = ts
    idle = []
    if last_seen is not None and last_seen >= start:
        idle = [pod.summary(node, now) for (node, _), pod in previous.items()]
    return dict(
        users=[hours.summary(*key) for key, hours in sorted(users.items())],
        idle=sorted(idle, key=lambda row: (not row["sustained"], row["node"], row["pod"])),
    )


def _with_gaps(rows, now, columns=CHART_KEYS):
    result = []
    blank = (None,) * (len(columns) - 1)
    for row in rows:
        if result and row[0] - result[-1][0] > SAMPLE_GAP:
            result.append((result[-1][0] + MINUTE, *blank))
        result.append(row)
    if result and now - result[-1][0] > SAMPLE_GAP:
        result.append((result[-1][0] + MINUTE, *blank))
    return result


def _start(minutes, now):
    if minutes not in (15, 60, 1440):
        raise ValueError("History window must be 15, 60, or 1440 minutes")
    return now - minutes * MINUTE


def summarize(rows, minutes, now):
    """Summarize chronologically ordered (epoch seconds, snapshot) rows for one context."""
    start = _start(minutes, now)
    points = []

    def events():
        for ts, snapshot in rows:
            if ts > now or snapshot.get("partial"):
                continue
            fleet, assignments, observations = _project(snapshot)
            if ts >= start:
                points.append(_point(ts, fleet, snapshot))
            yield ts, assignments, observations if now - ts < IDLE_SECONDS else None, 1

    accounted = _account(events(), start, now)
    series = [dict(zip(CHART_KEYS, row)) for row in _with_gaps(points, now)]
    return dict(series=series, **accounted)


def _prior(db, cluster, lower):
    extra = db.execute(
        "SELECT max(ts) FROM samples WHERE cluster=? AND ts<?", (cluster, lower)
    ).fetchone()[0]
    return extra if extra is not None else lower


def window_readings(db, cluster, lower, upper):
    """Read only one context and release SQLite's read lock between samples."""
    after = _prior(db, cluster, lower) - 1
    query = """SELECT ts,payload FROM samples WHERE cluster=? AND ts>? AND ts<=?
               ORDER BY ts LIMIT 1"""
    while row := db.execute(query, (cluster, after, upper)).fetchone():
        after, payload = row
        yield after, decode_payload(payload)


def _backfill(db, cluster, lower, upper):
    """Index only the requested window of an old database in short batches."""
    missing = """SELECT s.ts,s.payload FROM samples AS s
                 LEFT JOIN rollups AS r USING(cluster,ts)
                 WHERE s.cluster=? AND s.ts BETWEEN ? AND ? AND r.ts IS NULL
                 ORDER BY s.ts LIMIT 16"""
    while rows := db.execute(missing, (cluster, lower, upper)).fetchall():
        # Decode without holding a lock. A new writer may have replaced a sample while
        # we worked, so only save if the original payload is still present.
        batch = [(_rollup(cluster, ts, decode_payload(raw)), raw) for ts, raw in rows]
        with db:
            for values, raw in batch:
                marks = ",".join("?" for _ in values)
                db.execute(
                    f"""INSERT OR IGNORE INTO rollups SELECT {marks}
                        WHERE EXISTS (SELECT 1 FROM samples
                                      WHERE cluster=? AND ts=? AND payload=?)""",
                    (*values, cluster, values[1], raw),
                )
        lower = rows[-1][0] + 1


def _events(rows):
    """Fold identical, gap-free assignments older than the 15-minute evidence window.

    Preserve both ends of each span and its exact sample count. Any mapping, activity,
    identity or submitter change starts another span, as does a gap over 90 seconds.
    """
    previous = assignments = None
    last = repeats = 0
    for ts, state, details in rows:
        if details is None and state == previous and ts - last <= SAMPLE_GAP:
            last = ts
            repeats += 1
            continue
        if repeats:
            yield last, assignments, None, repeats
        assignments = decode_payload(state)
        evidence = decode_payload(details) if details is not None else None
        yield ts, assignments, evidence, 1
        previous, last, repeats = state, ts, 0
    if repeats:
        yield last, assignments, None, repeats


def _window(path, cluster, minutes, now, *, full, columns=CHART_KEYS, readonly=False):
    """Fetch chart rows and optional accounting inputs in a consistent short read."""
    start = _start(minutes, now)
    if not path.is_file():
        return [], []
    with closing(connect(path, readonly)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "samples" not in tables:
            return [], []
        # Replay enough time for 16 confirmed readings even if they arrive 90 seconds apart.
        lower = math.ceil(start - IDLE_MINUTES * SAMPLE_GAP) if full else start
        after = _prior(db, cluster, lower) if full else lower
        try:
            if "rollups" not in tables:
                _schema(db)
            # Invalidations and writes happen in one transaction. Every rollup has a
            # sample, so comparing counts needs only two narrow index scans.
            counts = """SELECT
                (SELECT count(*) FROM samples WHERE cluster=?1 AND ts BETWEEN ?2 AND ?3),
                (SELECT count(*) FROM rollups WHERE cluster=?1 AND ts BETWEEN ?2 AND ?3)"""
            db.execute("BEGIN")
            raw, indexed = db.execute(counts, (cluster, after, now)).fetchone()
            if raw != indexed:
                db.rollback()
                _backfill(db, cluster, after, now)
                db.execute("BEGIN")
        except sqlite3.OperationalError as exc:
            if "readonly" not in str(exc).lower():
                raise
            # A read-only legacy database can still be viewed without mutating it.
            records = window_readings(db, cluster, lower, now)
            cached = [_rollup(cluster, ts, snap) for ts, snap in records if not snap.get("partial")]
            fields = [1 + CHART_KEYS.index(name) for name in columns]
            points = [tuple(row[i] for i in fields) for row in cached if row[1] >= start]
            events = [(r[1], r[-2], r[-1] if r[1] > now - IDLE_SECONDS else None) for r in cached]
            return points, events
        points = db.execute(
            f"""SELECT {",".join(columns)} FROM rollups
                WHERE cluster=? AND ts BETWEEN ? AND ? AND gpuCount IS NOT NULL ORDER BY ts""",
            (cluster, start, now),
        ).fetchall()
        events = []
        if full and points:
            events = db.execute(
                """SELECT ts, assignments, CASE WHEN ts>? THEN observations END
                   FROM rollups WHERE cluster=? AND ts BETWEEN ? AND ?
                   AND gpuCount IS NOT NULL ORDER BY ts""",
                (now - IDLE_SECONDS, cluster, after, now),
            ).fetchall()
        return points, events


def chart_rows(path, cluster, minutes, now=None, *, columns=CHART_KEYS, readonly=False):
    """Return compact points, optionally projected, without loading pod accounting data."""
    columns = tuple(columns)
    if not columns or columns[0] != "ts" or any(name not in CHART_KEYS for name in columns):
        raise ValueError("Chart columns must start with ts and use known metrics")
    now = int(time.time()) if now is None else now
    points, _ = _window(
        path, cluster, minutes, now, full=False, columns=columns, readonly=readonly
    )
    return _with_gaps(points, now, columns)


def charts(path, cluster, minutes, now=None):
    """Return exactly the series of dashboard(), including gaps and coverage."""
    return [dict(zip(CHART_KEYS, row)) for row in chart_rows(path, cluster, minutes, now)]


def dashboard(path, cluster, minutes, now=None, *, readonly=False):
    """Read a dashboard window for one context from an existing history file."""
    now = int(time.time()) if now is None else now
    points, rows = _window(path, cluster, minutes, now, full=True, readonly=readonly)
    series = [dict(zip(CHART_KEYS, row)) for row in _with_gaps(points, now)]
    return dict(series=series, **_account(_events(rows), _start(minutes, now), now))
