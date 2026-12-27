import http.client
import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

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
        self.assertEqual(get("/status", {"Host": "external.example"})[0], 403)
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
