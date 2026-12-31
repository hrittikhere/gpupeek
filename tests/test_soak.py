"""Coverage and privacy of the bounded collector trial."""

import json
import runpy
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cluster, demo, history

soak = runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "soak.py"))
analysis = runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "soak_report.py"))
replay = runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "capacity.py"))["replay"]


class Soak(unittest.TestCase):
    def test_comparison_aligns_offset_schedules_and_keeps_missed_and_failed_slots(self):
        def write(path, start, stop, interval, slots):
            path.mkdir()
            rows = [
                dict(slot=s, error="TimeoutError")
                if s == 3 and interval == 30
                else dict(
                    slot=s,
                    gpuCount=4,
                    verifiedGpus=4,
                    utilCount=4,
                    memoryCount=4,
                    powerCount=4,
                    elapsedMs=1500,
                    inventoryMs=1,
                    relists=0,
                )
                for s in slots
            ]
            progress = soak["report"](rows, start, stop, "complete", interval)
            if interval == 60:
                del progress["interval"]  # Original one-minute trial format.
            (path / "report.json").write_text(json.dumps(progress))
            (path / "samples.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))

        with TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            write(a, 0, 300, 60, range(5))
            write(b, 45, 245, 30, [0, 1, 2, 3, 5, 6])
            result = analysis["compare"](a, b)
            self.assertIn("(3 minutes)", result)
            self.assertIn("| Control (60 s, complete) | 3 | 0 | 0 | 12 | 12 |", result)
            self.assertIn("| Candidate (30 s, complete) | 6 | 1 | 1 | 16 | 16 |", result)
            self.assertIn("| Candidate (30 s, complete) | 5 | 4 | 100.00% |", result)
            c = Path(tmp) / "c"
            write(c, 280, 400, 30, range(4))
            with self.assertRaisesRegex(ValueError, "no complete shared"):
                analysis["compare"](a, c)

    def test_capacity_replay_accounts_for_queue_delay_and_skipped_ticks(self):
        slow = replay([70000, 50, 500], contexts=1, pools=1, workers=1, aligned=True)
        self.assertEqual((slow["skipped"], slow["scheduled"]), (1, 3))
        shared = replay([40000], contexts=2, pools=1, workers=1, aligned=True)
        self.assertEqual(shared["p95Delay"], 10)
        self.assertEqual(shared["p95Finish"], 50)
        separate = replay([40000], contexts=2, pools=2, workers=1, aligned=True)
        self.assertEqual(separate["p95Delay"], 0)
        self.assertEqual(separate["p95Finish"], 40)
        sequence = [25000, 1000, 1000, 1000] * 6
        self.assertEqual(replay(sequence, 4, 1, 1, False)["p95Delay"], 10)
        self.assertEqual(replay(sequence, 4, 1, 1, True)["p95Delay"], 40)

    def test_analysis_uses_published_samples_and_counts_trailing_missed_slots(self):
        row = dict(
            slot=0,
            gpuCount=4,
            verifiedGpus=0,
            utilCount=3,
            memoryCount=3,
            powerCount=3,
            relists=2,
            elapsedMs=1000,
            inventoryMs=10,
            notes={"provisional": 1},
            exporters=dict(targets=11, withDevices=11, meanReadMs=2100),
        )
        progress = soak["report"]([row], 0, 120, "complete")
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "report.json").write_text(json.dumps(progress))
            (path / "samples.jsonl").write_text(json.dumps(row) + "\n{")
            analysis["follow"](path)
            result = (path / "analysis.md").read_text(encoding="utf-8")
        self.assertIn("1 missed slots", result)
        self.assertIn("1 of those coincided with provisional workload placement", result)
        self.assertIn("75.00%", result)
        self.assertIn("| 90 | 990 | 34.6 | 2 |", result)
        self.assertNotIn("meet the single-context pilot targets", result)
        empty = analysis["render"](soak["report"]([], 0, 120, "running"), [])
        self.assertIn("No fully answered", empty)
        self.assertIn("incomplete", empty)

    def test_only_aggregate_data_is_exported(self):
        source = SimpleNamespace(lists=1)
        options = SimpleNamespace(inventory=SimpleNamespace(sources=[source]))
        data = demo.example()
        data["nodes"][0]["devices"][0]["uuid"] = "GPU-secret"
        data["nodes"][0]["devices"][0]["energyJoules"] = 100
        data["collection"] = {"inventoryMs": 5, "exporters": {"withDevices": 6}}
        data["nodes"][0]["telemetry"] = "No answer in 5s from confidential.example"

        def fake(_):
            source.lists += 1
            yield dict(data, partial=1)
            yield data

        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        history._schema(db)
        previous = {}
        with patch.object(cluster, "collect", fake):
            row = soak["observe"](options, db, previous)
            data["nodes"][0]["devices"][0]["watts"] = 400
            data["nodes"][0]["devices"][0]["energyJoules"] = 5000
            second = soak["observe"](options, db, previous)
            data["nodes"][0]["devices"][0]["energyJoules"] = 20
            reset = soak["observe"](options, db, previous)
        self.assertEqual(second["energy"], dict(pairs=1, resets=0, joules=4900))
        self.assertEqual(reset["energy"], dict(pairs=0, resets=1, joules=None))
        self.assertEqual(second["comparison"], dict(compared=1, changed=1, timestamped=0))
        self.assertEqual(row["deviceMetrics"]["temperatureCount"], 24)
        self.assertEqual(row["deviceMetrics"]["xidCount"], 0)
        self.assertNotIn("GPU-secret", json.dumps(second))
        self.assertEqual(row["gpuCount"], 24)
        self.assertEqual(row["utilCount"], 24)  # includes the zero-utilization devices
        self.assertEqual(row["relists"], 1)
        self.assertGreaterEqual(row["memoryCommitMs"], 0)
        self.assertEqual(row["notes"], {"timeout": 1})
        for secret in ("worker-", "train-iris", "maya", "research-lab", "confidential"):
            self.assertNotIn(secret, json.dumps(row))
        rows = [
            dict(row, slot=0),
            dict(second, slot=1, backgroundWatch=dict(lists=4, renewals=2, failures=0)),
        ]
        report = soak["report"](rows, 0, 60, "complete", interval=30)
        self.assertEqual(report["listCalls"], 4)
        text = analysis["render"](report, rows)
        self.assertIn("2 of 2 scheduled 30-second slots", text)
        self.assertIn("2 stream replacements", text)
        self.assertIn("1 of 1 pairs", text)
        report["backgroundWatch"].update(failures=1)
        self.assertIn("did not record renewal failure reasons", analysis["render"](report, rows))
        report["backgroundWatch"]["failureReasons"] = {
            "pods": {"earlyExit": 1, "privateError": 1},
            "privateResource": {"listError": 1},
        }
        diagnosis = analysis["render"](report, rows)
        self.assertIn("pods · `earlyExit` · 1", diagnosis)
        self.assertNotIn("private", diagnosis)

    def test_missing_slots_and_failed_collections_break_loss_runs(self):
        def row(slot, count):
            return dict(
                slot=slot,
                gpuCount=4,
                verifiedGpus=count,
                utilCount=count,
                memoryCount=count,
                powerCount=count,
                relists=0,
                elapsedMs=slot,
                exporters={"firstDeviceMs": 0 if count else None},
            )

        rows = [
            row(0, 4),
            row(1, 0),
            row(2, 0),
            row(4, 0),
            dict(slot=5, error="TimeoutError"),
            row(6, 0),
        ]
        result = soak["report"](rows, 0, 420, "complete")
        self.assertEqual(result["missedSlots"], 1)
        self.assertEqual(result["coveragePct"]["utilCount"], 20)
        self.assertEqual(result["totalLossRounds"], 4)
        self.assertEqual(result["longestLossRounds"], 2)
        self.assertEqual(result["timings"]["firstDeviceMs"]["p95"], 0)
        self.assertEqual(result["errors"], 1)
        self.assertIsNone(soak["report"]([], 0, 420, "running")["coveragePct"]["utilCount"])
