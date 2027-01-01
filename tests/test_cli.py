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
from unittest.mock import MagicMock, Mock, patch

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

    def test_background_readers_cannot_prompt_for_credentials(self):
        with patch.object(subprocess, "run") as run:
            cli.log_in("lab", 45)
            self.assertIsNone(run.call_args.kwargs["stdin"])
            worker = threading.Thread(target=cluster.read, args=("lab", "/api/v1/nodes"))
            worker.start()
            worker.join()
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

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

    def test_time_for_a_login(self):
        """A scheduled run must not wait minutes for a person."""
        for args, terminal, seconds in (
            (["--once"], True, 300),
            (["--once"], False, 45),
            ([], False, 300),  # Started from an IDE, for example. The login can open a browser.
        ):
            with (
                patch.object(sys, "stdin", Mock(isatty=lambda: terminal)),
                patch.object(cluster, "read", side_effect=KeyboardInterrupt) as read,
            ):
                code, out, err = self.run_cli("--context", "lab", *args)
            self.assertEqual((code, out, err), (130, "", ""))
            self.assertEqual(read.call_args.kwargs, {"timeout": seconds})

    def test_login_check_is_cheap(self):
        denied = subprocess.CalledProcessError(1, "kubectl")
        version, nodes = "/version", "/api/v1/nodes?limit=1"
        for answers, paths in ((["{}"], [version]), ([denied, "{}"], [version, nodes])):
            with patch.object(cluster, "read", side_effect=answers) as read:
                cli.log_in("lab", 45)
            self.assertEqual([call.args[1] for call in read.call_args_list], paths)
        with patch.object(cluster, "read", side_effect=[denied, denied]):
            code, _, _ = self.run_cli("--context", "lab", "--once")
        self.assertIn("cannot read this cluster", code)

    def port(self):
        with socket.create_server(("127.0.0.1", 0)) as free:
            return free.getsockname()[1]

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
        (reading,) = fetch()
        self.assertNotIn("unsaved", reading)
        with full, contextlib.redirect_stderr(io.StringIO()):
            (reading,) = fetch()
            self.assertTrue(reading["unsaved"])

    def test_listens_on_loopback_unless_told_otherwise(self):
        for args, address in (((), "127.0.0.1"), (("--listen", "0.0.0.0"), "0.0.0.0")):
            servers, create = [], cli.create_server

            def bind_only(*args, **options):
                servers.append(create(*args, **options))
                raise OSError  # The address is known. Nothing has to be served.

            with patch.object(cli, "create_server", side_effect=bind_only):
                code, _, err = self.run_cli("--demo", "--no-browser", "--port", self.port(), *args)
            self.addCleanup(servers[0].server_close)
            self.assertEqual(servers[0].server_address[0], address)
            self.assertEqual(code, 2)
            self.assertIn(f"Cannot bind {address}:", err)

    def test_missing_folder_or_file_is_named(self):
        path = self.folder / "typo" / "file"
        code, out, err = self.run_cli("--demo", "--once", "--history", path)
        self.assertEqual((code, out), (2, ""))
        self.assertIn(str(path.parent), err)
        code, out, err = self.run_cli("--demo", "--once", "--audit-log", path)
        self.assertEqual(code, 0)
        self.assertIn(str(path), err)
        self.assertTrue(json.loads(out)["demo"])

    def test_retention_requires_a_history_file_and_positive_days(self):
        for args in ([], ["--history", self.folder / "db", "--retention-days", 0]):
            code, _, err = self.run_cli("--demo", "--once", "--retention-days", 7, *args)
            self.assertEqual(code, 2)
            self.assertIn("--retention-days", err)

    def test_browser_in_the_foreground(self):
        """w3m and lynx run in the terminal until the user quits, and need the page meanwhile."""
        port = self.port()
        opened, quit_browser = threading.Event(), threading.Event()
        self.addCleanup(quit_browser.set)

        def browse(url):
            opened.set()
            quit_browser.wait(20)

        servers, create = [], cli.create_server

        def keep(*args, **options):
            servers.append(create(*args, **options))
            return servers[0]

        with (
            patch.object(cli.webbrowser, "open", side_effect=browse),
            patch.object(cli, "create_server", side_effect=keep),
        ):
            args = ("--demo", "--port", port)
            run = threading.Thread(target=self.run_cli, args=args, daemon=True)
            run.start()
            self.addCleanup(run.join, 10)  # It gives back sys.stdout and sys.stderr.
            self.addCleanup(lambda: [httpd.shutdown() for httpd in servers])
            self.assertTrue(opened.wait(10))
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            self.addCleanup(client.close)
            client.request("GET", "/")
            self.assertEqual(client.getresponse().status, 200)
