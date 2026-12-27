import http.client
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from gpupeek import demo, history, server


class Local(unittest.TestCase):
    def test_assets_and_loopback(self):
        httpd = server.create_server(0, demo.example)
        self.addCleanup(httpd.server_close)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(httpd.shutdown)
        self.assertEqual(httpd.server_address[0], "127.0.0.1")

        def get(path, headers=None):
            client = http.client.HTTPConnection(*httpd.server_address, timeout=4)
            try:
                client.request("GET", path, headers=headers or {})
                response = client.getresponse()
                return response.status, response.read()
            finally:
                client.close()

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
