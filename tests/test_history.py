import datetime as dt
import json
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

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
                rows, db.execute("SELECT cluster,ts FROM rollups ORDER BY cluster,ts").fetchall()
            )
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
        self.assertEqual(history.charts(self.path, "research", 15, START), [])
        self.assertFalse(self.path.exists())

    def test_upsert_and_failed_write_do_not_desynchronize_rollups(self):
        self.record(reading(START), reading(START, util=0.25))
        _, replacement = reading(START, util=0.99)
        history.record(self.path, {**replacement, "partial": 4})
        with (
            patch.object(history, "_save_rollup", side_effect=sqlite3.OperationalError),
            self.assertRaises(sqlite3.OperationalError),
        ):
            history.record(self.path, replacement)
        got = history.charts(self.path, "research", 15, START)
        self.assertEqual([p["utilPct"] for p in got], [25])
        self.assertEqual(history.report(self.path)[0]["dcgm"]["utilization_pct"]["mean"], 25)

    def test_chart_projection_includes_unknown_intervals_and_validates_columns(self):
        t = START + 600
        self.record(reading(START, util=0.5), reading(t, verified=False, devices=[]))
        rows = history.chart_rows(self.path, "research", 15, t, columns=history.DCGM_KEYS)
        self.assertEqual(
            rows, [(START, 50, 25, 200), (START + 60, None, None, None), (t, None, None, None)]
        )
        for bad in [(), ("free", "ts"), ("ts", "payload"), ("ts", "1 FROM samples")]:
            with self.subTest(columns=bad), self.assertRaises(ValueError):
                history.chart_rows(self.path, "research", 15, t, columns=bad)
        with self.assertRaises(ValueError):
            history.charts(self.path, "research", 120, t)

    def test_standalone_charts_exclude_scheduler_and_untrusted_readings(self):
        t, snap = reading(START, util=0.3)
        snap["standalone"] = True
        node = snap["nodes"][0]
        node.update(free=None, allocated=None, total=2, verified=False)
        node["devices"][0]["stale"] = True
        self.record((t, snap))
        result = history.dashboard(self.path, "research", 60, t)
        self.assertEqual(result["idle"], [])
        self.assertEqual(result["users"], [])
        self.assertEqual(history.report(self.path), [])
        self.assertEqual(result["series"], history.charts(self.path, "research", 60, t))
        point = result["series"][0]
        self.assertIsNone(point["free"])
        self.assertIsNone(point["allocated"])
        self.assertEqual(point["gpuCount"], 2)
        self.assertEqual(point["utilCount"], 1)
        self.assertEqual(point["utilPct"], 30)

    def legacy(self, *rows):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS samples (
                cluster TEXT, ts INTEGER, payload TEXT NOT NULL, PRIMARY KEY(cluster,ts))""")
            for t, snap in rows:
                db.execute(
                    "INSERT OR REPLACE INTO samples VALUES(?,?,?)",
                    (snap["cluster"], t, json.dumps(snap)),
                )

    def test_legacy_backfill_scopes_the_window_and_handles_an_older_writer(self):
        rows = [reading(START + i * 60) for i in range(35)]
        t = rows[-1][0]
        self.legacy(*rows, reading(t, "other"))
        history.charts(self.path, "research", 15, t)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM rollups").fetchone()[0], 16)
        self.legacy(reading(t, util=1))
        self.assertEqual(history.charts(self.path, "research", 15, t)[-1]["utilPct"], 100)
        self.record(reading(t + 60))
        self.assertEqual(len(history.dashboard(self.path, "research", 60, t + 60)["series"]), 36)
        self.assertEqual(len(history.report(self.path)), 2)

    def test_readonly_legacy_history_needs_no_migration(self):
        ts, snap = reading(START)
        self.legacy((ts, snap))
        expected = history.summarize([(ts, snap)], 15, ts)
        connect = sqlite3.connect
        with patch.object(
            sqlite3, "connect", lambda path: connect(path.as_uri() + "?mode=ro", uri=True)
        ):
            self.assertEqual(history.dashboard(self.path, "research", 15, ts), expected)
            self.assertEqual(
                history.chart_rows(self.path, "research", 15, ts, columns=history.DCGM_KEYS),
                [(ts, 0, 25, 200)],
            )

    def test_full_window_uses_indexed_history_and_preserves_accounting_boundaries(self):
        rows = []
        t = START
        for i in range(100):
            t += 435 if i == 31 else (92 if i == 28 else 61)
            rows.append(
                reading(
                    t,
                    uid="a" if i < 50 else "b",
                    user="kim" if i < 23 else "sam",
                    util=0.75 if 60 < i < 65 else 0,
                    verified=i != 76,
                )
            )
        self.record(*reversed(rows))
        # A summary query must never need the original JSON once the index is populated.
        with closing(sqlite3.connect(self.path)) as db:
            raw = {row[0] for row in db.execute("SELECT payload FROM samples")}
        decode = history.decode_payload

        def verify(payload):
            self.assertNotIn(payload, raw)
            return decode(payload)

        for minutes in (15, 60, 1440):
            ref = history.summarize(rows, minutes, t)
            with self.subTest(minutes=minutes), patch.object(history, "decode_payload", verify):
                self.assertEqual(history.dashboard(self.path, "research", minutes, t), ref)
                self.assertEqual(history.charts(self.path, "research", minutes, t), ref["series"])

    def test_explicit_repeats_and_reused_gpu_indices_cannot_prove_idle(self):
        for case in ("uuid", "timestamp"):
            rows = [reading(START + i * 60, case) for i in range(16)]
            for i, (t, snap) in enumerate(rows):
                d = snap["nodes"][0]["devices"][0]
                d["uuid"] = "old" if case == "uuid" and i < 7 else "new"
                d["sampleAt"] = t - 60 if case == "timestamp" and i == 7 else t
            self.record(*rows)
            result = history.dashboard(self.path, case, 15, rows[-1][0])
            self.assertFalse(result["idle"][0]["sustained"])
            self.assertEqual(result["users"][0]["idleHours"], 0)

    def test_idle_credits_follow_each_submitter_during_repeated_samples(self):
        rows = [reading(START + i * 60) for i in range(16)]
        rows.insert(-1, reading(START + 870, user="sam"))
        for ts, snap in rows:
            a, b = snap["nodes"][0]["devices"]
            a["sampleAt"] = ts - 40  # Older than GPU 1, but always advances.
            b["sampleAt"] = START + 840 if ts == START + 870 else ts
        self.record(*rows)
        result = history.dashboard(self.path, "research", 15, START + 900)
        self.assertTrue(result["idle"][0]["sustained"])
        self.assertEqual([u["idleHours"] for u in result["users"]], [0.4833, 0.0167])
        for user in result["users"]:
            self.assertEqual(user["gpuHours"], user["idleHours"])

    def test_dense_recordings_keep_reservation_estimates_and_chart_gaps_time_based(self):
        for cadence in (20, 30):
            with self.subTest(cadence=cadence):
                name = str(cadence)
                offsets = (0, cadence, 2 * cadence, 2 * cadence + 90, 2 * cadence + 181)
                before_gap = START + offsets[-1] + 360
                now = before_gap + 361
                rows = [reading(START + offset, name) for offset in offsets]
                rows[1][1]["nodes"][0].update(devices=[], verified=False)
                self.record(*rows, reading(before_gap, name), reading(now, name))
                result = history.dashboard(self.path, name, 60, now)
                self.assertEqual(result["series"], history.charts(self.path, name, 60, now))
                points = result["series"]
                self.assertIsNone(points[1]["utilPct"])
                self.assertEqual(points[1]["allocated"], 2)
                self.assertEqual([p["ts"] for p in points if p["gpuCount"] is None], [
                    START + offsets[2] + 90 + 60,
                    START + offsets[-1] + 60,
                    before_gap + 60,
                ])
                hours = round(2 * (before_gap - START) / 3600, 4)
                skipped = round(2 * (now - before_gap) / 3600, 4)
                self.assertEqual(result["users"][0]["gpuHours"], hours)
                self.assertEqual(result["users"][0]["skippedHours"], skipped)
                report = next(row for row in history.report(self.path) if row["cluster"] == name)
                self.assertEqual(report["estimated_gpu_hours"], hours)
                self.assertEqual(report["skipped_gpu_hours"], skipped)

    def test_dense_idle_requires_fifteen_minutes_on_each_explicit_sample_clock(self):
        for cadence in (20, 30):
            with self.subTest(cadence=cadence):
                name = str(cadence)
                cutoff = START + 900
                rows = [reading(ts, name) for ts in range(START, cutoff + 1, cadence)]
                for ts, snap in rows:
                    first, second = snap["nodes"][0]["devices"]
                    first["sampleAt"] = ts
                    second["sampleAt"] = ts - (ts - START) // 15
                self.record(*rows)
                result = history.dashboard(self.path, name, 15, cutoff)
                self.assertEqual(result["users"][0]["gpuHours"], 0.5)
                self.assertEqual(result["users"][0]["idleHours"], 0)
                self.assertFalse(result["idle"][0]["sustained"])

                ts, snap = reading(cutoff + cadence, name)
                first, second = snap["nodes"][0]["devices"]
                first["sampleAt"], second["sampleAt"] = ts, cutoff
                self.record((ts, snap))
                result = history.dashboard(self.path, name, 15, ts)
                self.assertEqual(result["users"][0]["idleHours"], 0.5)
                self.assertTrue(result["idle"][0]["sustained"])

    def test_dense_idle_window_replays_slow_exporter_clocks_before_start(self):
        for cadence, source_gap in ((20, 80), (30, 90)):
            with self.subTest(cadence=cadence):
                name = str(cadence)
                end = START + 18 * source_gap
                rows = [reading(ts, name) for ts in range(START, end + 1, cadence)]
                for ts, snap in rows:
                    for device in snap["nodes"][0]["devices"]:
                        device["sampleAt"] = ts - (ts - START) % source_gap
                now = end - source_gap + 900
                self.record(*rows)
                result = history.dashboard(self.path, name, 15, now)
                self.assertEqual(result, history.summarize(rows, 15, now))
                self.assertEqual(result["users"][0]["idleHours"], round(2 * source_gap / 3600, 4))

    def test_expired_explicit_evidence_ends_current_idle_without_removing_past_hours(self):
        rows = [reading(ts) for ts in range(START, START + 901, 20)]
        for ts, snap in rows:
            for device in snap["nodes"][0]["devices"]:
                device["sampleAt"] = ts - 75
        self.record(*rows)
        now = rows[-1][0]
        result = history.dashboard(self.path, "research", 15, now)
        self.assertTrue(result["idle"][0]["sustained"])
        result = history.dashboard(self.path, "research", 15, now + 20)
        self.assertFalse(result["idle"][0]["sustained"])
        self.assertEqual(result["users"][0]["idleHours"], round(2 * 880 / 3600, 4))
