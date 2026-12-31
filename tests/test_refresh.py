"""Refresh coordination across tabs, history and script clients."""

import concurrent.futures as cf
import gzip
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from gpupeek import server


class Coordination(unittest.TestCase):
    def test_readers_do_not_accelerate_a_high_frequency_sampler(self):
        fetch = Mock(return_value=[{"nodes": []}])
        cache = server.Cache(fetch)
        cache.sampling = 30
        with patch.object(server.time, "time", return_value=1000) as clock:
            for offset in range(0, 120, 5):
                clock.return_value = 1000 + offset
                cache.read(0, 15)
                cache.read(0, 60)
                cache.read(interval=30)
            self.assertEqual(fetch.call_count, 4)

    def test_once_per_minute_with_five_staggered_tabs(self):
        fetch = Mock(return_value=[{"nodes": []}])
        cache = server.Cache(fetch)
        cache.sampling = 60
        with patch.object(server.time, "time", return_value=1000) as clock:
            for minute in range(10):
                for offset in range(0, 60, 10):
                    clock.return_value = 1000 + minute * 60 + offset
                    if not offset:
                        cache.read(interval=60)
                    else:
                        cache.read(0, 60)
            self.assertEqual(fetch.call_count, 10)
            cache.read(0, "manual")
            self.assertEqual(fetch.call_count, 11)
            clock.return_value -= 100
            cache.read(0, 60)
            self.assertEqual(fetch.call_count, 12)

    def test_fast_partial_response_before_final(self):
        gate = threading.Event()
        self.addCleanup(gate.set)

        def fetch():
            yield {"partial": 1, "nodes": []}
            gate.wait(5)
            yield {"nodes": []}

        cache = server.Cache(fetch)
        start = time.monotonic()
        self.assertIn(b"partial", cache.read(0)[1])
        self.assertLess(time.monotonic() - start, 0.8)
        gate.set()
        self.assertEqual(cache.read()[1], b'{"nodes": []}')

    def test_compact_progress_requires_exact_revision(self):
        rows = [{"name": "a"}, {"name": "b"}]
        first = server.Frame({"nodes": rows, "partial": 1}, 1000)
        changed = {"name": "b", "verified": True}
        second = server.Frame({"nodes": [changed, rows[0]], "partial": 2}, 1000, first)
        delta = json.loads(second.body(first.revision)[0])
        self.assertEqual(delta["nodes"], [changed])
        self.assertEqual(delta["order"], ["b", "a"])
        self.assertTrue(delta["delta"])
        self.assertNotIn("delta", json.loads(second.body("other")[0]))
        final = server.Frame({"nodes": [changed, rows[0]]}, 1000, second)
        self.assertNotIn("delta", json.loads(final.body(second.revision)[0]))

    def test_status_encoding_is_bounded_to_negotiated_responses(self):
        self.assertTrue(server.accepts_gzip("br, gzip; q=0.8"))
        self.assertFalse(server.accepts_gzip("gzip;q=0, br"))
        self.assertFalse(server.accepts_gzip("xgzip"))
        frame = server.Frame({"nodes": [{"label": "x" * 10000}]}, 1000)
        encoded, zipped = frame.body(compress=True)
        self.assertTrue(zipped)
        self.assertEqual(gzip.decompress(encoded), frame.body()[0])
        self.assertIs(encoded, frame.body(compress=True)[0])

    def test_concurrent_history_reads_share_only_work_in_progress(self):
        requests = server.ConcurrentReads()
        event = threading.Event()
        ready = threading.Barrier(6)
        action = Mock(side_effect=lambda: event.wait(5))

        def task():
            ready.wait(5)
            return requests.read("same-window", action)

        with cf.ThreadPoolExecutor(max_workers=5) as pool:
            jobs = [pool.submit(task) for _ in range(5)]
            ready.wait(5)
            time.sleep(0.08)
            event.set()
            self.assertTrue(all(job.result() for job in jobs))
        action.assert_called_once()
        with self.assertRaises(ValueError):
            requests.read("same-window", Mock(side_effect=ValueError))
        self.assertEqual(requests.read("same-window", lambda: 3), 3)
