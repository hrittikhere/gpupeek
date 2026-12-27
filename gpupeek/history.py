"""Optional per-context sampling. No raw pod manifests or audit logs are stored."""

import datetime as dt
import json
import sqlite3
from contextlib import closing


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


def report(path):
    """Estimate reserved GPU-hours between close readings with unchanged assignments."""
    if not path.is_file():
        raise FileNotFoundError(path)
    totals = {}
    previous = {}
    with closing(sqlite3.connect(path)) as db:
        for cluster, ts, payload in db.execute(
            "SELECT cluster,ts,payload FROM samples ORDER BY cluster,ts"
        ):
            previous_ts, old = previous.get(cluster, (ts, {}))
            current = {}
            for n in json.loads(payload)["nodes"]:
                for j in n["jobs"]:
                    key = (cluster, j["user"] or "Unknown", j["source"], j["pod"])
                    current[(n["name"], key)] = j["count"]
                    totals.setdefault(key, 0)
            elapsed = ts - previous_ts
            if 0 < elapsed <= 360:
                for assignment, count in current.items():
                    totals[assignment[1]] += min(count, old.get(assignment, 0)) * elapsed
            previous[cluster] = (ts, current)
    return [
        dict(cluster=k[0], user=k[1], source=k[2], pod=k[3], estimated_gpu_hours=round(v / 3600, 4))
        for k, v in sorted(totals.items())
    ]
