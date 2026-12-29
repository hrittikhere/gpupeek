import datetime as dt
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek import history

START = 1_767_225_600


def iso(ts):
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()


def reading(ts, cluster="research", *, uid="instance-one", user="kim", util=0, **node_fields):
    job = dict(
        pod="team/train",
        uid=uid,
        user=user,
        source="Pod label" if user else "",
        count=2,
        started=iso(START),
    )
    devices = [
        dict(
            id=index,
            state="allocated",
            pod=job["pod"],
            util=util,
            used=32 * 2**30,
            capacity=128 * 2**30,
            watts=100,
        )
        for index in range(2)
    ]
    node = dict(
        name="worker", jobs=[job], devices=devices, free=2, allocated=2, total=4, verified=True
    )
    node.update(node_fields)
    return ts, dict(cluster=cluster, time=iso(ts), nodes=[node])


class History(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "samples.sqlite"

    def record(self, *rows, retention_days=None):
        for _, snapshot in rows:
            history.record(self.path, snapshot, retention_days)

    def test_retention_uses_sample_timestamp_and_current_context(self):
        cutoff = START + 2 * 86400
        self.record(
            reading(START, "archive"),
            reading(START),
            reading(cutoff),
            reading(cutoff + 30 * 86400),
            retention_days=30,
        )
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT cluster,ts FROM samples ORDER BY cluster,ts").fetchall()
        self.assertEqual(
            rows, [("archive", START), ("research", cutoff), ("research", cutoff + 30 * 86400)]
        )

    def test_retention_default_preserves_existing_rows(self):
        self.record(reading(START), reading(START + 60 * 86400))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM samples").fetchone()[0], 2)

    def test_replacement_uid_breaks_reports_and_dashboard_even_with_same_owner(self):
        rows = [reading(START, uid="old"), reading(START + 60, uid="new")]
        self.record(*rows)
        self.assertEqual(history.report(self.path)[0]["estimated_gpu_hours"], 0)
        result = history.dashboard(self.path, "research", 15, START + 60)
        self.assertEqual(result["users"][0]["gpuHours"], 0)
        self.assertEqual(result["idle"][0]["validSamples"], 1)

    def test_legacy_start_time_fallback_and_late_attribution(self):
        rows = [
            reading(START, user="", uid=None),
            reading(START + 60, uid=None),
            reading(START + 120),
            reading(START + 180, uid=None),
            reading(START + 240, uid="replacement"),
        ]
        self.record(*rows)
        report = next(row for row in history.report(self.path) if row["user"] == "kim")
        self.assertEqual(report["estimated_gpu_hours"], 0.1)
        result = history.summarize(rows, 15, START + 240)
        credited = next(row for row in result["users"] if row["user"] == "kim")
        self.assertEqual(credited["gpuHours"], 0.1)
        self.assertEqual(result["idle"][0]["validSamples"], 1)

    def test_legacy_same_name_different_start_does_not_count(self):
        rows = [reading(START, uid=None), reading(START + 60, uid=None)]
        rows[1][1]["nodes"][0]["jobs"][0]["started"] = iso(START + 60)
        self.record(*rows)
        self.assertEqual(history.report(self.path)[0]["estimated_gpu_hours"], 0)

    def test_first_zero_and_fourteen_minutes_do_not_trigger_idle(self):
        for count in (1, 15):
            with self.subTest(count=count):
                rows = [reading(START + i * 60) for i in range(count)]
                result = history.summarize(rows, 15, rows[-1][0])
                self.assertFalse(result["idle"][0]["sustained"])
                self.assertEqual(result["users"][0]["idleHours"], 0)

    def test_dashboard_uses_pre_window_reading_at_jittered_cadence(self):
        rows = [reading(START + i * 61) for i in range(16)]
        self.record(*rows, reading(rows[-1][0], "other", util=1), reading(rows[-1][0] + 60))
        result = history.dashboard(self.path, "research", 15, rows[-1][0])
        self.assertEqual(len(result["series"]), 15)
        self.assertEqual(result["series"][-1]["ts"], rows[-1][0])
        self.assertEqual(
            result["users"],
            [dict(user="kim", source="Pod label", gpuHours=0.5, skippedHours=0, idleHours=0.5)],
        )
        self.assertEqual(
            result["idle"],
            [
                dict(
                    node="worker",
                    pod="team/train",
                    user="kim",
                    source="Pod label",
                    count=2,
                    durationSec=915,
                    validSamples=15,
                    expectedSamples=15,
                    utilPct=0,
                    memoryGiB=32,
                    sustained=True,
                )
            ],
        )

    def test_missing_or_unproven_evidence_interrupts_sustained_idle(self):
        for event in (
            "gap",
            "exporter outage",
            "unverified",
            "provisional",
            "used",
            "replacement",
            "unknown util",
            "duplicate device",
        ):
            with self.subTest(event=event):
                rows = [reading(START + i * 60) for i in range(20)]
                node = rows[8][1]["nodes"][0]
                if event == "gap":
                    rows.pop(8)
                elif event == "exporter outage":
                    node.update(verified=False, devices=[])
                elif event == "unverified":
                    node["verified"] = False
                elif event == "provisional":
                    node["provisional"] = True
                elif event == "used":
                    node["devices"][0]["util"] = 0.2
                elif event == "replacement":
                    for _, data in rows[8:]:
                        data["nodes"][0]["jobs"][0]["uid"] = "instance-two"
                elif event == "unknown util":
                    node["devices"][0].pop("util")
                elif event == "duplicate device":
                    node["devices"][0]["id"] = node["devices"][1]["id"]
                result = history.summarize(rows, 60, rows[-1][0])
                self.assertFalse(result["idle"][0]["sustained"])
                self.assertEqual(result["users"][0]["idleHours"], 0)

    def test_only_eligible_whole_gpu_nodes_appear_in_fleet_and_reservations(self):
        ts, snapshot = reading(START, util=0.75)
        node = snapshot["nodes"][0]
        node["devices"][1].pop("watts")
        node["devices"][1].pop("capacity")
        node["devices"].extend(
            [dict(id=2, state="free", util=0, capacity=32 * 2**30, used=0, watts=80)]
        )
        for flag in ({"shared": True}, {"uncertain": True}, {"reason": "Shared / MIG"}):
            excluded = reading(START, **flag)[1]["nodes"][0]
            excluded.update(name=str(flag))
            snapshot["nodes"].append(excluded)
        result = history.summarize([(ts, snapshot)], 15, ts)
        self.assertEqual(len(result["idle"]), 1)
        self.assertEqual(
            result["series"],
            [
                dict(
                    ts=START,
                    free=2,
                    allocated=2,
                    gpuCount=4,
                    utilCount=3,
                    memoryCount=2,
                    powerCount=2,
                    utilPct=50,
                    memoryPct=20,
                    powerW=180,
                )
            ],
        )
        self.record((ts, snapshot))
        self.assertEqual(len(history.report(self.path)), 1)

    def test_missing_measurements_and_real_gaps_remain_unknown(self):
        rows = [reading(START), reading(START + 600, devices=[], verified=False)]
        result = history.summarize(rows, 15, START + 600)
        self.assertEqual(
            [point["ts"] for point in result["series"]], [START, START + 60, START + 600]
        )
        _, outage, latest = result["series"]
        self.assertIsNone(outage["free"])
        self.assertIsNone(latest["utilPct"])
        self.assertIsNone(latest["memoryPct"])
        self.assertIsNone(latest["powerW"])
        self.assertEqual(latest["allocated"], 2)
        self.assertEqual(result["users"][0]["skippedHours"], 0.3333)
        self.assertEqual(result["idle"][0]["validSamples"], 1)

    def test_stale_latest_snapshot_is_no_longer_sustained(self):
        rows = [reading(START + i * 60) for i in range(16)]
        result = history.summarize(rows, 15, rows[-1][0] + 120)
        self.assertFalse(result["idle"][0]["sustained"])
        self.assertIsNone(result["series"][-1]["allocated"])
        self.assertEqual(result["users"][0]["idleHours"], 0.4333)

    def test_empty_history_returns_empty_dashboard(self):
        self.assertEqual(
            history.dashboard(self.path, "research", 1440, START),
            dict(series=[], users=[], idle=[]),
        )
