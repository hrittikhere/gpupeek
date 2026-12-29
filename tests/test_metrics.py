import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek import dcgm, demo, history


class Metrics(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "history.sqlite"
        self.data = demo.example()
        self.node = next(n for n in self.data["nodes"] if n["name"] == "worker-06")

    def summarize(self):
        history.record(self.path, self.data)
        return next(r for r in history.report(self.path) if r["pod"] == "serving/inference-blue")

    def test_readme_example(self):
        result = self.summarize()
        self.assertEqual(result["estimated_gpu_hours"], 0)
        expected = {
            "memory_used_gib": (119.3, 119.6),
            "memory_capacity_gib": (277.5, 277.5),
            "memory_used_pct": (42.991, 43.0991),
            "utilization_pct": (10, 12),
            "temperature_c": (34, 36),
            "power_w": (382.5, 465),
            "nvlink_gb_s": (16.9, 19.6),
        }
        for field, (mean, peak) in expected.items():
            self.assertEqual(result["dcgm"][field], dict(samples=2, mean=mean, peak=peak))
        with closing(sqlite3.connect(self.path)) as db:
            raw = db.execute("SELECT payload FROM samples").fetchone()[0]
            self.assertIsInstance(raw, bytes)
            stored = history.decode_payload(raw)
            self.assertEqual(stored, self.data)
            self.assertNotIn("estimated_gpu_hours", stored)

    def test_per_metric_counts_exclude_missing_but_keep_zero(self):
        first, second, free, _ = self.node["devices"]
        first["util"] = 0
        second.pop("util")
        first.pop("nvlink")
        second.pop("nvlink")
        free["watts"] = 800
        stats = self.summarize()["dcgm"]
        self.assertEqual(stats["utilization_pct"], dict(samples=1, mean=0, peak=0))
        self.assertNotIn("nvlink_gb_s", stats)
        self.assertEqual(stats["power_w"]["peak"], 465)

    def test_unverified_sample_still_counts_reservations(self):
        self.data["time"] = "2026-01-01T10:00:00+00:00"
        held = [dict(d) for d in self.node["devices"]]
        self.node["verified"] = False
        for d in self.node["devices"]:
            d.update(state="unknown", pod="")
        self.assertEqual(self.summarize()["dcgm"], {})
        self.data["time"] = "2026-01-01T10:03:00+00:00"
        self.node["devices"] = held  # This pod is certain although another one on the node is not.
        row = self.summarize()
        self.assertEqual(row["estimated_gpu_hours"], 0.1)
        self.assertEqual(row["dcgm"]["power_w"]["samples"], 2)

    def test_exporter_units(self):
        values = {
            "GPU_UTIL_RATIO": 0.12,
            "FB_USED_BYTES": 119 * 2**30,
            "FB_FREE_BYTES": 157.5 * 2**30,
            "FB_RESERVED_BYTES": 2**30,
            "GPU_TEMP_CELSIUS": 32,
            "BOARD_POWER_WATTS": 300,
            "NVLINK_THROUGHPUT_BYTES_PER_SECOND": 14200000000,
        }
        raw = "\n".join(
            f'DCGM_FI_DEV_{key}{{gpu="0",hostname="node"}} {v}' for key, v in values.items()
        )
        device = dcgm.parse(raw, "node")[0]
        stats = {}
        history.add_device(stats, device)
        self.assertAlmostEqual(stats["memory_capacity_gib"].peak, 277.5)
        self.assertAlmostEqual(stats["memory_free_gib"].peak, 157.5)
        self.assertAlmostEqual(stats["memory_reserved_gib"].peak, 1)
        self.assertAlmostEqual(stats["nvlink_gb_s"].peak, 14.2)
        self.assertAlmostEqual(stats["utilization_pct"].peak, 12)
        self.assertAlmostEqual(stats["temperature_c"].peak, 32)
        self.assertAlmostEqual(stats["power_w"].peak, 300)

    def test_mean_and_peak_across_snapshots(self):
        self.data["time"] = "2026-01-01T10:00:00+00:00"
        self.summarize()
        self.data["time"] = "2026-01-01T10:01:00+00:00"
        self.node["devices"][0]["watts"] = 600
        self.node["devices"][1].pop("watts")
        stats = self.summarize()["dcgm"]
        self.assertEqual(stats["power_w"], dict(samples=3, mean=455, peak=600))
        self.assertEqual(stats["memory_used_gib"]["samples"], 4)
