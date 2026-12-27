import contextlib
import http.client
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

from gpupeek import cli, cluster, history


class CommandLine(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def run_cli(self, *args):
        """Return the exit code, output and errors of a run in this process."""
        out, err, code = io.StringIO(), io.StringIO(), 0
        with (
            patch.object(sys, "argv", ["gpupeek", *map(str, args)]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    @unittest.skipIf(os.name == "nt", "The stand-in for kubectl is a shell script")
    def test_user_sees_what_kubectl_says(self):
        kubectl = self.folder / "kubectl"
        kubectl.write_text("#!/bin/sh\necho 'To sign in, open https://login.example' >&2\nexit 1\n")
        kubectl.chmod(0o755)
        run = subprocess.run(
            [sys.executable, "-m", "gpupeek", "--context", "typo", "--once"],
            cwd=Path(cluster.__file__).parents[1],
            env={**os.environ, "PATH": f"{self.folder}{os.pathsep}{os.environ['PATH']}"},
            capture_output=True,
            encoding="utf-8",
        )
        self.assertEqual((run.returncode, run.stdout), (1, ""))
        self.assertTrue(run.stderr.startswith("To sign in, open https://login.example\n"))
        self.assertNotIn("usage:", run.stderr)

    def test_saved_kubectl_defaults_are_overridden(self):
        with patch.object(cluster, "kubectl") as kubectl:
            cluster.read("lab", "/api/v1/nodes")
        args = kubectl.call_args.args
        self.assertLessEqual({"--output=", "--selector="}, set(args))
        self.assertEqual(args[-2:], ("--raw", "/api/v1/nodes"))

    def test_kubectl_is_not_installed(self):
        with patch.object(cluster, "kubectl", side_effect=FileNotFoundError):
            code, _, _ = self.run_cli("--once")
        self.assertIn("not on your PATH", code)

    def test_failed_history_write_keeps_the_reading(self):
        args = "--demo", "--history", self.folder / "db"
        full = patch.object(history, "record", side_effect=sqlite3.OperationalError("disk is full"))
        with full:
            code, out, err = self.run_cli(*args, "--once")
        self.assertEqual((code, json.loads(out)["unsaved"]), (1, True))
        self.assertIn("disk is full", err)
        with patch.object(cli, "create_server", return_value=MagicMock(server_port=1)) as server:
            self.run_cli(*args, "--no-browser")
        fetch = server.call_args.args[1]
        self.assertNotIn("unsaved", fetch())
        with full, contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(fetch()["unsaved"])

    def test_missing_folder_or_file_is_named(self):
        for option in ("--history", "--audit-log"):
            path = self.folder / "typo" / "file"
            code, out, err = self.run_cli("--demo", "--once", option, path)
            self.assertEqual((code, out), (2, ""))
            self.assertIn(str(path.parent), err)

    def test_browser_in_the_foreground(self):
        """w3m and lynx run in the terminal until the user quits, and need the page meanwhile."""
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        opened, quit_browser = threading.Event(), threading.Event()
        self.addCleanup(quit_browser.set)

        def browse(url):
            opened.set()
            quit_browser.wait(20)

        with patch.object(cli.webbrowser, "open", side_effect=browse):
            threading.Thread(
                target=self.run_cli, args=("--demo", "--port", port), daemon=True
            ).start()
            self.assertTrue(opened.wait(10))
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            self.addCleanup(client.close)
            client.request("GET", "/")
            self.assertEqual(client.getresponse().status, 200)
