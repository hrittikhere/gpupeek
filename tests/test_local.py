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
    def serve(self, fetch):
        """Return a function that sends a request to a dashboard with these readings."""
        httpd = server.create_server(0, fetch)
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

    def test_assets_and_loopback(self):
        get = self.serve(lambda: [demo.example()])
        for path in ("/", "/app.js", "/style.css"):
            self.assertEqual(get(path)[0], 200)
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
            time.sleep(0.2)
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
