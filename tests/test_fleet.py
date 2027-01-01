"""Fleet admission, isolation, freshness and recovery with a simulated clock."""

import concurrent.futures as cf
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gpupeek import fleet, scrape


class Sampling(unittest.TestCase):
    def setUp(self):
        clock = patch.object(fleet, "time")
        self.addCleanup(clock.stop)
        self.clock = clock.start()
        self.clock.monotonic.side_effect = lambda: self.now
        self.clock.time.side_effect = lambda: 1000 + self.now
        self.now = 0

    def advance(self, now):
        with self.sampler._changed:
            self.now = now
            self.sampler._changed.notify_all()

    def start(self, fetch, names=("a",), summarize=lambda reading: {}, **options):
        self.sampler = fleet.Fleet(names, fetch, summarize, **options)
        self.addCleanup(self.sampler.close)
        return self.sampler.__enter__()

    def until(self, condition):
        with self.sampler._changed:
            self.assertTrue(
                self.sampler._changed.wait_for(lambda: condition(self.sampler.rows()), 3),
                self.sampler.rows(),
            )
        return self.sampler.rows()

    def revision(self, number):
        return self.until(lambda rows: rows[0]["revision"] == number)[0]

    def test_staggered_starts_keep_phase_skip_missed_ticks_and_age_from_start(self):
        calls = []
        release = threading.Event()
        entered = threading.Event()

        def fetch(name):
            calls.append((name, self.now))
            if name == "b":
                entered.set()
                release.wait(5)
            return {"cluster": name}

        sampler = self.start(fetch, ["a", "b"], pools=1, workers=2)
        self.addCleanup(release.set)
        self.revision(1)
        self.assertEqual(calls, [("a", 0)])
        self.assertEqual(sampler.rows()[1]["state"], "pending")
        self.assertFalse(sampler.wait_initial(0))
        self.assertIsNone(sampler.detail(1))
        self.advance(30)
        self.assertTrue(entered.wait(3))
        self.advance(167)
        self.revision(2)
        self.assertEqual(calls, [("a", 0), ("b", 30), ("a", 167)])
        release.set()
        self.assertTrue(sampler.wait_initial(3))
        row = self.until(lambda rows: rows[1]["revision"] == 1)[1]
        self.assertEqual(row["ageSeconds"], 137)
        self.assertEqual(row["state"], "stale")
        self.assertEqual(row["durationMs"], 137000)
        self.assertEqual(row["lastSuccessAt"], 1167)
        # b is occupied across two ticks. a is admitted one tick late.
        self.assertEqual((row["attempts"], row["missedSlots"], row["overruns"]), (1, 2, 1))
        a = sampler.rows()[0]
        self.assertEqual((a["attempts"], a["missedSlots"], a["overruns"]), (2, 1, 1))
        self.advance(180)
        a = self.revision(3)
        self.assertEqual((a["attempts"], a["missedSlots"], a["overruns"]), (3, 1, 1))
        self.assertEqual(calls[3:], [("a", 180)])

    def test_one_shot_does_not_count_another_slot(self):
        def fetch(name):
            self.now = 90
            return {"cluster": name}

        self.start(fetch, once=True)
        row = self.revision(1)
        self.assertEqual((row["attempts"], row["missedSlots"], row["overruns"]), (1, 0, 0))

    def test_blocked_pool_does_not_block_another_pool_or_cached_reads(self):
        release = threading.Event()
        entered = threading.Event()
        calls = []

        def fetch(name):
            calls.append(name)
            if name == "a":
                entered.set()
                release.wait(5)
            return {"cluster": name}

        sampler = self.start(fetch, ["a", "b", "c", "d"], workers=1, pools=2, spread=0)
        self.addCleanup(release.set)
        self.assertTrue(entered.wait(3))
        self.assertIs(sampler.scrape_pool("a"), sampler.scrape_pool("c"))
        self.assertIsNot(sampler.scrape_pool("a"), sampler.scrape_pool("b"))
        self.until(lambda rows: rows[3]["revision"] == 1 and rows[0]["inFlight"])
        self.advance(10)
        self.assertFalse(sampler.rows()[2]["inFlight"])
        self.assertNotIn("c", calls)
        with cf.ThreadPoolExecutor(16) as readers:
            results = list(readers.map(lambda i: sampler.detail(1)["cluster"], range(16)))
        self.assertEqual(results, ["b"] * 16)
        self.assertCountEqual(calls, ["a", "b", "d"])
        release.set()
        row = self.until(lambda rows: rows[2]["revision"] == 1)[2]
        self.assertEqual(row["lagMs"], 10000)
        self.assertEqual(row["scheduledToCompleteMs"], 10000)
        executor = sampler.scrape_pool("a")
        self.assertEqual(executor.submit(int, "2").result(), 2)
        sampler.close()
        self.assertFalse(any(t.is_alive() for t in sampler._threads))
        with self.assertRaises(RuntimeError):
            executor.submit(int, "3")

    def test_real_scrape_work_runs_in_independent_executors(self):
        release = threading.Event()
        entered = threading.Event()

        def fetch(name):
            def exporter(node, timeout, hint):
                if name == "a":
                    entered.set()
                    release.wait(5)
                return [{"util": 0.5}], ""

            if name == "b":
                entered.wait(3)
            options = SimpleNamespace(_scrape_pool=self.sampler.scrape_pool(name))
            found = scrape.Results(options)
            scrape.parallel({"node": name}, found, exporter, 5)
            return {"cluster": name, "devices": found["node"][0]}

        with patch.object(scrape, "WORKERS", 1), patch.object(scrape._POOL, "submit") as submit:
            sampler = self.start(fetch, ["a", "b"], spread=0)
            try:
                self.until(lambda rows: rows[1]["revision"] == 1)
                self.assertIsNone(sampler.detail(0))
                self.assertEqual(sampler.detail(1)["devices"], [{"util": 0.5}])
                submit.assert_not_called()
            finally:
                release.set()
            self.revision(1)

    def test_failed_attempts_retain_last_good_pair_and_back_off_until_recovery(self):
        original = {"cluster": "a", "nodes": [{"pod": "private"}]}
        fetch = Mock(
            side_effect=[
                original,
                TimeoutError("secret"),
                PermissionError("secret"),
                OSError("secret"),
                {"cluster": "a", "nodes": []},
            ]
        )
        summary = {"gpuCount": 1, "nested": [1]}
        sampler = self.start(fetch, summarize=lambda _: summary, backoff_cap=100)
        row = self.revision(1)
        row["nested"].clear()
        summary["nested"].clear()
        original["nodes"].clear()
        sampler.detail(0)["nodes"].clear()
        with patch.object(fleet.random, "uniform", side_effect=lambda low, high: low) as jitter:
            for attempt, now in enumerate((60, 105, 180), 1):
                self.advance(now)
                rows = self.until(lambda rows, n=attempt: rows[0]["consecutiveFailures"] == n)
                self.assertEqual(rows[0]["state"], "failed")
                self.assertTrue(rows[0]["stale"])
                self.assertEqual(rows[0]["ageSeconds"], now)
                self.assertEqual(rows[0]["revision"], 1)
                self.assertEqual(rows[0]["nested"], [1])
                self.assertNotIn("secret", json.dumps(rows))
                self.assertNotIn("private", json.dumps(rows))
                detail = sampler.detail(0)
                self.assertEqual(detail["nodes"], [{"pod": "private"}])
                self.assertEqual(detail["fleet"], rows[0])
            self.assertEqual(
                [call.args for call in jitter.call_args_list], [(45, 60), (75, 100), (75, 100)]
            )
            self.advance(255)
            row = self.revision(2)
        self.assertEqual(row["state"], "fresh")
        self.assertIsNone(row["error"])
        self.assertEqual(row["consecutiveFailures"], 0)
        # Both 60 and 105 fall in one slot. Backoff left the 120 slot empty.
        self.assertEqual((row["attempts"], row["missedSlots"], row["overruns"]), (5, 1, 0))
        self.assertEqual(sampler.detail(0)["nodes"], [])

    def test_missing_telemetry_remains_schedulable_and_recovers_on_next_cycle(self):
        summaries = [
            {"gpuCount": 2, "utilCount": 1},
            {"gpuCount": 2},
            {"gpuCount": 2},
            {"gpuCount": 2, "powerCount": 2},
            {"gpuCount": 2, "metricsDisabled": True},
            {"gpuCount": 0},
        ]
        self.start(lambda _: {}, summarize=Mock(side_effect=summaries))
        for i, count in enumerate([0, 1, 2, 0, 0, 0]):
            self.advance(60 * i)
            row = self.revision(i + 1)
            self.assertEqual(row["missingRounds"], count)
            self.assertEqual(row["telemetryGap"], count >= 2)
            self.assertEqual(row["lastTelemetryAt"], 1000 if i < 3 else 1180)
            self.assertEqual(row["state"], "fresh")

    def test_invalid_snapshots_never_publish_and_index_is_strict(self):
        readings = {
            "a": {"partial": 1},
            "b": {"cluster": "a"},
            "c": {"error": "private"},
            "d": {"value": float("nan")},
        }
        sampler = self.start(readings.get, names=list(readings), spread=0)
        self.assertTrue(sampler.wait_initial(3))
        rows = self.until(lambda rows: all(row["failed"] for row in rows))
        self.assertNotIn("private", json.dumps(rows))
        for row in rows:
            self.assertIsNone(row["ageSeconds"])
            self.assertIsNone(sampler.detail(row["index"]))
        for index in (-1, 4, "0", False):
            with self.assertRaises(IndexError):
                sampler.detail(index)

    def test_invalid_configuration(self):
        for options in (
            {"interval": 0},
            {"interval": float("nan")},
            {"workers": 0},
            {"pools": -1},
            {"spread": 61},
            {"stale_after": 0},
            {"backoff_cap": -1},
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                fleet.Fleet(["a"], None, None, **options)
        for names in ([], [""], ["a", "a"]):
            with self.assertRaises(ValueError):
                fleet.Fleet(names, None, None)

    def test_once_never_resamples_or_retries_while_other_contexts_wait(self):
        calls = []

        def fetch(name):
            calls.append(name)
            self.advance(self.now + 180)
            if name == "b":
                raise TimeoutError
            return {"cluster": name}

        sampler = self.start(fetch, ["a", "b", "c"], workers=1, pools=1, spread=0, once=True)
        self.assertTrue(sampler.wait_initial(3))
        self.advance(1500)
        sampler.close()
        self.assertEqual(calls, ["a", "b", "c"])
        self.assertEqual([r["revision"] for r in sampler.rows()], [1, 0, 1])
