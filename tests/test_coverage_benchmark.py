"""The offline quality report must keep missing telemetry separate from zero utilization."""

import json
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from gpupeek import history

coverage = runpy.run_path(str(Path(__file__).parents[1] / "benchmarks" / "coverage.py"))


def sample(cluster, ts, total=1, devices=(), **extra):
    node = dict(name="private-node", total=total, devices=devices, **extra)
    return cluster, ts, json.dumps(dict(nodes=[node]))


class Coverage(unittest.TestCase):
    def test_loss_runs_stop_at_gaps_and_context_boundaries(self):
        zero = dict(util=0, used=0, capacity=10, watts=0, podUid="private-job")
        report = coverage["summarize"]([
            sample("private-a", 1, total=2, devices=[zero]),
            sample("private-a", 61, telemetry="private message"),
            sample("private-a", 121, devices=[dict(zero, stale=True)]),
            sample("private-a", 300),
            sample("private-b", 360),
            sample("private-b", 420, devices=[zero], readAt=422),
        ])
        self.assertEqual(report["contexts"], 2)
        self.assertEqual(report["samples"], dict(full=1, partial_coverage=1, total_loss=4))
        self.assertEqual(report["total_loss_runs"], 3)
        self.assertEqual(report["longest_loss"], dict(span_s=60, readings=2, gpu_observations=2))
        self.assertEqual(report["coverage_excluding_longest_loss_pct"]["util"], 40)
        self.assertEqual(report["measured"], dict(util=2, memory=2, power=2))
        self.assertEqual(report["full_last_read_lag_s"]["p95"], 2)
        self.assertNotIn("private", json.dumps(report))

    def test_read_only_window_and_no_denominator(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "usage.sqlite"
            for t in (1, 2):
                history.record(path, dict(
                    cluster="a", time=f"2026-01-01T00:0{t}:00Z", nodes=[dict(name="n", total=2)]
                ))
            original = path.read_bytes()
            report = coverage["measure"](path, limit=1)
            self.assertEqual(report["readings"], 1)
            self.assertEqual(report["coverage_pct"]["util"], 0)
            self.assertIsNone(report["coverage_excluding_longest_loss_pct"]["util"])
            self.assertEqual(path.read_bytes(), original)
