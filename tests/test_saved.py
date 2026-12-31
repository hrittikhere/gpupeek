"""Browsing a saved history without a cluster, and keeping data from other local users."""

import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import sqlite3
import sys
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from gpupeek import cli, cluster, demo, history, server
from test_history import START, reading


class Saved(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage of #1.sqlite"  # Special characters in a URI

    def record(self, name, *minutes):
        for minute in minutes:
            history.record(self.path, reading(START + minute * 60, name)[1])

    def digest(self):
        return hashlib.sha256(self.path.read_bytes()).hexdigest()

    def run_cli(self, *args):
        out, err, code = io.StringIO(), io.StringIO(), 0
        with (
            patch.object(sys, "argv", ["gpupeek", *map(str, args)]),
            patch.object(cluster, "kubectl", side_effect=AssertionError("No cluster access")),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def dashboard(self, *args):
        """Return the arguments the server gets, and what the user sees in the terminal."""
        with (
            patch.object(cli, "create_server", return_value=MagicMock(server_port=1)) as create,
            patch.object(cli.webbrowser, "open") as browser,
        ):
            code, out, err = self.run_cli(*args)
        self.assertEqual(code, 0, err)
        return create.call_args, out, browser

    def test_open_prints_the_last_reading_of_the_most_recent_context(self):
        self.record("old-lab", 0)
        self.record("new-lab", 5, 6)
        code, out, err = self.run_cli("--open", self.path, "--once")
        data = json.loads(out)
        self.assertEqual((code, data["cluster"], data["recorded"]), (0, "new-lab", True))
        self.assertEqual(data["time"], reading(START + 360)[1]["time"])
        self.assertIn("2 readings", err)
        self.assertIn("old-lab", err)
        code, out, _ = self.run_cli("--open", self.path, "--context", "old-lab", "--once")
        self.assertEqual((code, json.loads(out)["cluster"]), (0, "old-lab"))
        code, _, err = self.run_cli("--open", self.path, "--context", "typo", "--once")
        self.assertEqual(code, 2)
        self.assertIn("new-lab, old-lab", err)

    def test_open_never_changes_the_file(self):
        self.record("lab", *range(20))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM rollups")  # An older GPUpeek saved no summaries.
        before = self.digest()
        call, _, _ = self.dashboard("--open", self.path)
        _, readings, timeline, charts = call.args
        self.assertEqual(len(list(readings())), 1)
        saved = timeline(15)
        self.assertEqual(saved["now"], START + 19 * 60)  # The window ends with the recording.
        self.assertEqual(len(saved["series"]), 16)
        self.assertTrue(saved["recorded"])
        self.assertEqual(len(charts(15, True)["rows"]), 16)
        self.assertEqual(self.digest(), before)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], [self.path.name])

    def test_open_follows_a_recorder_that_is_running(self):
        self.record("lab", 0)
        call, _, _ = self.dashboard("--open", self.path)
        _, readings, _, _ = call.args
        self.record("lab", 1)
        (current,) = readings()
        self.assertEqual(current["time"], reading(START + 60)[1]["time"])
        self.assertEqual(history.window_end(self.path, "lab", START + 100), START + 100)

    def test_saved_reading_keeps_its_age(self):
        self.record("lab", 0)
        saved = dict(history.latest(self.path, "lab"), recorded=True)
        cache = server.Cache(lambda: [saved])
        self.assertEqual(cache.observation().started, START)
        self.assertLess(time.time() - cache.started, 60)
        cache = server.Cache(lambda: [reading(START)[1]])
        self.assertEqual(cache.observation().started, cache.started)

    def test_unusable_files_and_options_are_explained(self):
        code, _, err = self.run_cli("--open", self.path)
        self.assertEqual(code, 2)
        self.assertIn("No such file", err)
        self.assertFalse(self.path.exists())
        self.path.write_text("This is not a database. " * 100)
        self.assertEqual(self.run_cli("--open", self.path)[0], 2)
        for extra in (["--history", "x"], ["--no-metrics"], ["--watch"], ["--demo"]):
            self.assertEqual(self.run_cli("--open", self.path, *extra)[0], 2, extra)
        self.assertEqual(self.run_cli("--demo", "--context", "lab", "--once")[0], 2)
        self.assertEqual(self.run_cli("--demo", "--private", "--once")[0], 2)

    @unittest.skipIf(os.name == "nt", "Windows uses access control lists")
    def test_warns_about_a_file_that_others_can_read(self):
        args = "--demo", "--once", "--history", self.path
        self.assertNotIn("chmod", self.run_cli(*args)[2])  # GPUpeek creates it private.
        self.path.chmod(0o644)
        self.assertIn("chmod 600 '", self.run_cli(*args)[2])
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o644)

    def test_private_prints_the_key_and_starts_no_browser(self):
        call, out, browser = self.dashboard("--demo", "--private")
        key = call.kwargs["access_key"]
        self.assertGreater(len(key), 40)
        self.assertRegex(out, r"http://127\.0\.0\.1:1/#key=" + re.escape(key) + r"\s")
        browser.assert_not_called()
        call, _, _ = self.dashboard("--demo", "--no-browser")
        self.assertIsNone(call.kwargs["access_key"])

    def test_private_data_needs_the_key(self):
        calls = []

        def fetch():
            calls.append(1)
            return [demo.example()]

        httpd = server.create_server(
            0, fetch, lambda m: {}, lambda m, d: {}, access_key="right-key"
        )
        self.addCleanup(httpd.server_close)
        threading.Thread(target=httpd.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(httpd.shutdown)

        def get(path, **headers):
            with closing(http.client.HTTPConnection(*httpd.server_address, timeout=10)) as client:
                named = {k.replace("_", "-"): v for k, v in headers.items()}
                client.request("GET", path, headers=named)
                reply = client.getresponse()
                return reply.status, reply.read()

        paths = "/status", "/status?seen=0", "/history?minutes=15", "/charts?minutes=15"
        for path in paths:
            for headers in ({}, {"X_GPUpeek_Key": "wrong"}, {"X_GPUpeek_Key": "\xe9"}):
                code, body = get(path, **headers)
                self.assertEqual(code, 401, path)
                self.assertNotIn(b"worker", body)
        self.assertEqual(calls, [])  # Not even a refresh
        for path in paths:
            self.assertEqual(get(path, X_GPUpeek_Key="right-key")[0], 200, path)
        self.assertEqual(get("/")[0], 200)  # The page has no data in it.
        # Pages on other ports of this computer count as the same site.
        sites = {"same-site": 403, "cross-site": 403, "same-origin": 200, "none": 200}
        for site, code in sites.items():
            answer = get("/status", X_GPUpeek_Key="right-key", Sec_Fetch_Site=site)
            self.assertEqual(answer[0], code, site)


if __name__ == "__main__":
    unittest.main()
