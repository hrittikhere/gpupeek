import concurrent.futures as cf
import http.client
import io
import json
import sqlite3
import threading
import time
import unittest
from contextlib import closing, redirect_stderr
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from gpupeek import demo, history, server


class Local(unittest.TestCase):
    def serve(self, fetch, timeline=None):
        """Return a function that sends a request to a dashboard with these readings."""
        httpd = server.create_server(0, fetch, timeline)
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

        def get(path, headers=None):
            client = http.client.HTTPConnection(*httpd.server_address, timeout=10)
            try:
                client.request("GET", path, headers=headers or {})
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()

        return get

    def test_start_does_not_look_up_names(self):
        with patch("socket.getfqdn", side_effect=AssertionError("This is slow on macOS")):
            httpd = server.create_server(0, list)
        self.addCleanup(httpd.server_close)
        self.assertEqual(httpd.server_port, httpd.server_address[1])

    def test_create_server_accepts_a_positional_listen_address(self):
        with patch.object(server, "Server") as httpd:
            server.create_server(8794, list, None, None, "0.0.0.0")
        self.assertEqual(httpd.call_args.args[0], ("0.0.0.0", 8794))

    def test_burst_of_readers_shares_one_collection(self):
        fetch = Mock(return_value=[{"nodes": []}])
        get = self.serve(fetch)
        ready = threading.Barrier(16)

        def read(_):
            ready.wait(timeout=10)
            return get("/status?seen=0", {"X-GPUpeek-Interval": "60"})

        with cf.ThreadPoolExecutor(max_workers=16) as pool:
            replies = list(pool.map(read, range(16)))
        self.assertEqual(replies, [(200, b'{"nodes": []}')] * 16)
        fetch.assert_called_once()

    def test_assets_and_loopback(self):
        get = self.serve(lambda: [demo.example()])
        for path in ("/", "/app.js", "/style.css", "/history.js", "/history.css"):
            self.assertEqual(get(path)[0], 200)
        self.assertIn(b'href="/favicon.svg"', get("/")[1])
        self.assertIn(b"<svg", get("/favicon.svg")[1])
        for host, code in (
            ("external.example", 403),
            ("localhost.external.example:8794", 403),
            ("localhost:9000", 200),  # Forwarded from another port
        ):
            self.assertEqual(get("/status", {"Host": host})[0], code, host)
        self.assertEqual(get("/status", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(get("/../cli.py")[0], 404)
        data = json.loads(get("/status")[1])
        self.assertTrue(data["demo"])
        self.assertEqual(sum(r["free"] for r in data["nodes"]), 11)

    def test_readings_arrive_while_exporters_are_read(self):
        steps = [threading.Event() for _ in range(2)]
        for step in steps:
            self.addCleanup(step.set)
        refreshes = []

        def fetch():
            refreshes.append(1)
            time.sleep(1.2)  # Slow lists. There is nothing to show without them.
            for number, step in enumerate(tuple(steps), 1):
                yield {"partial": number}
                step.wait(8)
            yield {"nodes": []}

        get = self.serve(fetch)

        def later(path):
            """Send a request that has to wait for the next step. Return its answer after that."""
            answers = []
            waiting = threading.Thread(target=lambda: answers.append(get(path)))
            waiting.start()
            waiting.join(0.2)
            self.assertEqual(answers, [])
            steps.pop(0).set()
            waiting.join(10)
            return answers[0]

        self.assertEqual(get("/status?seen=0"), (200, b'{"partial": 1}'))
        self.assertEqual(later("/status?seen=1"), (200, b'{"partial": 2}'))
        self.assertEqual(get("/status?seen=1"), (200, b'{"partial": 2}'))
        self.assertEqual(later("/status"), (200, b'{"nodes": []}'))  # Scripts get no partial one
        self.assertEqual(get("/status?seen=2"), (200, b'{"nodes": []}'))
        self.assertEqual(len(refreshes), 1)
        self.assertEqual(get("/status?seen=x")[0], 404)

    def test_first_answer_is_complete_if_exporters_are_fast(self):
        def fetch():
            yield {"partial": 1}
            time.sleep(0.01)
            yield {"nodes": []}

        self.assertEqual(self.serve(fetch)("/status?seen=0"), (200, b'{"nodes": []}'))

    def test_failed_refresh(self):
        readings = [ZeroDivisionError(), ZeroDivisionError(), [{"nodes": []}], [{"nodes": [1]}]]
        get = self.serve(Mock(side_effect=readings))
        with patch.object(server.time, "time", return_value=1000) as now:
            with redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(get("/status")[0], 503)
            self.assertIn("ZeroDivisionError", errors.getvalue())
            # The terminal is gone. This must not keep later requests waiting.
            now.return_value += 9
            with (
                patch.object(threading, "excepthook"),
                patch("builtins.print", side_effect=OSError),
            ):
                self.assertEqual(get("/status")[0], 503)
            now.return_value += 9
            self.assertEqual(get("/status"), (200, b'{"nodes": []}'))
            now.return_value += 7
            self.assertEqual(get("/status"), (200, b'{"nodes": []}'))
            now.return_value += 3600  # The computer was asleep.
            self.assertEqual(get("/status"), (200, b'{"nodes": [1]}'))

    def test_no_thread_left_for_a_refresh(self):
        cache = server.Cache(lambda: [{"nodes": []}])
        with patch.object(threading.Thread, "start", side_effect=RuntimeError):
            self.assertRaises(RuntimeError, cache.read)
        self.assertEqual(cache.read(), (200, b'{"nodes": []}'))

    def test_skip_gaps(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            data = demo.example()
            for minute in ("00", "03", "30"):
                data["time"] = "2026-01-01T10:" + minute + ":00+00:00"
                history.record(path, data)
            report = history.report(path)
            self.assertAlmostEqual(sum(row["estimated_gpu_hours"] for row in report), 13 * 3 / 60)
            # The user can see that time is missing, not only that the hours are low.
            self.assertAlmostEqual(sum(row["skipped_gpu_hours"] for row in report), 13 * 27 / 60)

    def test_submitter_that_becomes_known_late(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            data = demo.example()
            job = next(j for n in data["nodes"] for j in n["jobs"] if j["pod"] == "lab/notebook")
            for minute, user in (("00", ""), ("03", "kim")):
                data["time"] = "2026-01-01T10:" + minute + ":00+00:00"
                job["user"] = user
                history.record(path, data)
            hours = {(r["pod"], r["user"]): r["estimated_gpu_hours"] for r in history.report(path)}
            self.assertEqual(hours["lab/notebook", "kim"], 0.05)

    def test_two_submitters_mean_two_pods(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            data = demo.example()
            job = next(j for n in data["nodes"] for j in n["jobs"] if j["pod"] == "lab/notebook")
            job.pop("uid", None)  # Legacy snapshots predate pod UID tracking.
            for minute, user in (("00", "maya"), ("05", "sam"), ("30", "kim")):
                data["time"] = "2026-01-01T10:" + minute + ":00+00:00"
                job["user"] = user
                history.record(path, data)
            rows = [r for r in history.report(path) if r["pod"] == "lab/notebook"]
            self.assertEqual({r["user"] for r in rows}, {"maya", "sam", "kim"})
            self.assertEqual(
                sum(r["estimated_gpu_hours"] + r["skipped_gpu_hours"] for r in rows), 0
            )
            # Two recorders can share a file, and only one of them reads the audit log.
            data["time"] = "2026-01-01T10:33:00+00:00"
            job.update(user="kim@example.test", source="Pod audit")
            history.record(path, data)
            rows = [r for r in history.report(path) if r["pod"] == "lab/notebook"]
            self.assertEqual(sum(r["estimated_gpu_hours"] for r in rows), 0.05)

    def test_slices_are_not_gpu_hours(self):
        for mark in ({"shared": True}, {"reason": "Shared / MIG"}):  # The second is from 0.1.0
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "db"
                data = demo.example()
                next(n for n in data["nodes"] if n["name"] == "worker-05").update(mark)
                history.record(path, data)
                pods = {r["pod"] for r in history.report(path)}
                self.assertNotIn("lab/notebook", pods)
                self.assertIn("serving/inference-blue", pods)

    def test_report_does_not_block_the_recorder(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "db"
            data = demo.example()
            for minute in ("00", "01"):
                data["time"] = "2026-01-01T10:" + minute + ":00+00:00"
                history.record(path, data)
            with closing(sqlite3.connect(path)) as db:
                rows = history.readings(db)
                next(rows)
                data["time"] = "2026-01-01T10:02:00+00:00"
                with patch.object(sqlite3, "connect", partial(sqlite3.connect, timeout=0)):
                    history.record(path, data)
                self.assertEqual(len(list(rows)), 2)

    def test_history_is_local_and_scoped_by_server(self):
        path = "/history?minutes=15"
        self.assertEqual(json.loads(self.serve(list)(path)[1]), {"enabled": False})
        timeline = Mock(return_value={"series": []})
        get = self.serve(list, timeline)
        for suffix in ("&cluster=other", "0", "&path=private"):
            self.assertEqual(get(path + suffix)[0], 404)
        self.assertEqual(get(path, {"Sec-Fetch-Site": "cross-site"})[0], 403)
        self.assertEqual(get(path, {"Host": "outside.test"})[0], 403)
        timeline.assert_not_called()
        for minutes in (15, 60, 1440):
            self.assertEqual(get("/history?minutes=" + str(minutes))[0], 200)
            timeline.assert_called_with(minutes)
        timeline.side_effect = ValueError("private path")
        with redirect_stderr(io.StringIO()):
            code, response = get(path)
        self.assertEqual(code, 503)
        self.assertNotIn(b"private", response)

    def test_sampler_populates_cache_without_a_browser(self):
        collected = threading.Event()

        def fetch():
            collected.set()
            yield {"nodes": []}

        read = Mock(side_effect=fetch)
        with server.create_server(0, read) as httpd:
            httpd.start_sampler()
            self.assertTrue(collected.wait(5))
            self.assertEqual(httpd.cache.read(), (200, b'{"nodes": []}'))
            read.assert_called_once()
        self.assertTrue(httpd.stop_sampling.is_set())

    def test_simulated_dashboard(self):
        now = 1760000000
        data = history.summarize(demo.timeline(60, now), 60, now)
        self.assertEqual(data["series"][-1]["free"], 11)
        self.assertEqual({row["pod"] for row in data["idle"] if row["sustained"]}, {"lab/notebook"})
        self.assertGreater(sum(u["idleHours"] for u in data["users"]), 0)
