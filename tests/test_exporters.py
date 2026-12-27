"""Anyone who can create a pod can pose as an exporter. These tests need no kubectl."""

import contextlib
import io
import itertools
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cluster

SAMPLE = b'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 5\n'
PORT = 9401  # Not the default
PATH = f"/api/v1/namespaces/ml/pods/dcgm-exporter-a:{PORT}/proxy/metrics"
OK = b"HTTP/1.1 200 OK\r\n"


def sized(length):
    return b"Content-Length: %d\r\n\r\n" % length


def drip(first, part):
    """Up to 30 seconds of a reply that never pauses for long."""
    yield first
    for _ in range(600):
        time.sleep(0.05)
        yield part


class Replies(unittest.TestCase):
    def read(self, reply, timeout=20):
        """Read an exporter on loopback that sends these parts. Return devices and requests."""
        paths = []

        class Exporter(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                with contextlib.suppress(OSError):
                    for part in reply:
                        self.wfile.write(part)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Exporter)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        gate = (server.server_address, "")
        meta = {"namespace": "ml", "name": "dcgm-exporter-a"}
        return cluster.metrics(gate, ["worker"], meta, PORT, timeout), paths

    def test_redirects_are_not_followed(self):
        for code in (301, 302, 303, 307, 308):
            reply = b"HTTP/1.1 %d Moved\r\nLocation: /elsewhere\r\n" % code + sized(0)
            self.assertEqual(self.read([reply]), ([], [PATH]), code)

    def test_only_a_complete_reply_counts(self):
        chunk = b"Transfer-Encoding: chunked\r\n\r\n%x\r\n" % len(SAMPLE) + SAMPLE + b"\r\n"
        for name, reply, count in (
            ("largest", OK + sized(len(SAMPLE)) + SAMPLE, 1),
            ("in chunks", OK + chunk + b"0\r\n\r\n", 1),
            ("too long", OK + sized(len(SAMPLE) + 1) + SAMPLE + b"\n", 0),
            ("cut off", OK + sized(len(SAMPLE) + 1) + SAMPLE, 0),
            ("cut off in chunks", OK + chunk, 0),
            ("other status", b"HTTP/1.1 206 Partial Content\r\n" + sized(len(SAMPLE)) + SAMPLE, 0),
        ):
            with self.subTest(name), patch.object(cluster, "MAX_REPLY", len(SAMPLE)):
                self.assertEqual(len(self.read([reply])[0]), count)

    def test_slow_replies_end_at_the_deadline(self):
        for name, reply in (
            ("nothing", drip(b"", b"")),
            ("body", drip(OK + b"\r\n", b"#")),
            # http.client reads past any number of these.
            ("headers", drip(b"", b"HTTP/1.1 100 Continue\r\n\r\n")),
        ):
            with self.subTest(name):
                started = time.monotonic()
                self.assertEqual(self.read(reply, timeout=0.5)[0], [])
                self.assertLess(time.monotonic() - started, 15)

    def test_long_replies_end_at_the_limit(self):
        started = time.monotonic()
        with patch.object(cluster, "MAX_REPLY", 100):
            self.assertEqual(self.read(drip(OK + b"\r\n", b"#" * 50))[0], [])
        self.assertLess(time.monotonic() - started, 15)  # The deadline is after 20 seconds

    def test_no_time_left(self):
        """Clocks can move in steps, so that the deadline is exactly now."""
        clock = itertools.chain([0, 0], itertools.repeat(20))
        with patch.object(cluster, "time", SimpleNamespace(monotonic=clock.__next__)):
            self.assertEqual(self.read(drip(OK + b"\r\n" + SAMPLE, b""))[0], [])


@unittest.skipIf(os.name == "nt", "The stand-in for kubectl is a shell script")
class Gateway(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.temp = self.folder / "tmp"
        self.temp.mkdir()
        self.install("exec")
        path = str(self.folder) + os.pathsep + os.environ["PATH"]
        for change in (
            patch.dict(os.environ, PATH=path, TMPDIR=str(self.temp)),
            patch.object(tempfile, "tempdir", None),
        ):
            change.start()
            self.addCleanup(change.stop)

    def install(self, how):
        fake = Path(__file__).resolve().with_name("fake_kubectl.py")
        script = self.folder / "kubectl"
        script.write_text(
            f'#!/bin/sh\ncd "{self.folder}"\n{how} "{sys.executable}" "{fake}" "$@"\nexit $?\n'
        )
        script.chmod(0o755)

    def starts(self):
        """Return the options of every kubectl proxy so far."""
        log = self.folder / "started"
        lines = log.read_text().splitlines() if log.exists() else []
        return [dict(arg.partition("=")[::2] for arg in json.loads(line)) for line in lines]

    def assert_nothing_left(self):
        import fcntl

        sockets = [Path(o["--unix-socket"]) for o in self.starts() if "--unix-socket" in o]
        with (self.folder / "running").open("a") as lock:
            for _ in range(100):
                folders = [s.parent for s in sockets if s.parent.exists()]
                folders.extend(self.temp.glob("gpupeek-*"))
                with contextlib.suppress(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if not folders:
                        return
                time.sleep(0.1)
        self.fail(f"kubectl proxy is still running, or left {folders}")

    def collect(self, behaviour, **changes):
        """Return the number of devices with telemetry."""
        options = {
            "context": behaviour,
            "audit_log": None,
            "no_metrics": False,
            "exporter_namespace": None,
            "exporter_port": PORT,
            "tolerate": [],
            "user_keys": [],
            **changes,
        }
        row = cluster.collect(SimpleNamespace(**options))["nodes"][0]
        self.assertEqual(row["free"], 2)  # With or without telemetry
        self.assert_nothing_left()
        with self.assertRaises(ChildProcessError):  # No process was left without a wait
            os.waitpid(-1, os.WNOHANG)
        return len(row["devices"])

    def test_one_proxy_with_strict_rules(self):
        self.assertEqual(self.collect("fine"), 2)
        (options,) = self.starts()
        self.assertIn("--unix-socket", options)
        self.assertIn("--append-server-path", options)
        self.assertGreater(len(options["--api-prefix"]), 32)
        self.assertNotRegex("localhost", options["--accept-hosts"])
        for path in (
            "/api/v1/secrets",
            PATH + "/x",
            PATH.replace("metrics", ""),
            PATH.replace(str(PORT), "22"),
            PATH.replace("ml", "ml/x"),
        ):
            self.assertIsNone(re.search(options["--accept-paths"], path), path)
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            self.assertRegex(method, options["--reject-methods"])
        self.assertNotRegex("GET", options["--reject-methods"])

    def test_no_proxy_without_an_exporter(self):
        self.assertEqual(self.collect("fine", no_metrics=True), 0)
        self.assertEqual(self.collect("fine", exporter_namespace="elsewhere"), 0)
        self.assertEqual(self.starts(), [])

    def test_kubectl_without_append_server_path(self):
        self.assertEqual(self.collect("old"), 2)

    def test_loopback_port_without_unix_sockets(self):
        with patch.object(socket, "AF_UNIX"):
            del socket.AF_UNIX
            self.assertEqual(self.collect("fine"), 2)
        self.assertEqual(self.starts()[0]["--port"], "0")

    def test_long_temporary_folder(self):
        folder = self.temp / ("x" * 100)
        folder.mkdir()
        with patch.object(tempfile, "tempdir", str(folder)):
            self.assertEqual(self.collect("fine"), 2)

    def test_proxy_that_does_not_start(self):
        for behaviour, wait, reason in (
            ("broken", 15, "kubectl proxy did not start. error: not allowed here"),
            ("silent", 1, "kubectl proxy did not start."),
        ):
            errors = io.StringIO()
            with patch.object(cluster, "WAIT", wait), contextlib.redirect_stderr(errors):
                self.assertEqual(self.collect(behaviour), 0, behaviour)
            self.assertIn(reason, errors.getvalue())
            # Only a kubectl that rejects --append-server-path may run without it.
            self.assertEqual([o for o in self.starts() if "--append-server-path" not in o], [])

    def test_nothing_is_imported_from_the_current_folder(self):
        (self.folder / "shutil.py").write_text("open('imported', 'w')")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.folder)
        self.assertEqual(self.collect("fine"), 2)
        self.assertFalse(Path("imported").exists())

    def test_wrapper_script(self):
        self.install("")
        self.assertEqual(self.collect("fine"), 2)

    def test_quitting_ends_the_proxy(self):
        """GPUpeek and its process group get the signal, as from a terminal."""
        # A test runner in the background can ignore SIGINT, and GPUpeek would inherit that.
        before = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        with socket.create_server(("127.0.0.1", 0)) as free:
            port = free.getsockname()[1]
        for number, code, behaviour, args in (
            (signal.SIGKILL, -signal.SIGKILL, "hang", ["--once"]),
            (signal.SIGTERM, -signal.SIGTERM, "hang", ["--once"]),
            (signal.SIGINT, -signal.SIGINT, "silent", ["--once"]),
            (signal.SIGINT, 0, "hang", ["--no-browser", "--port", str(port)]),
        ):
            run = subprocess.Popen(
                [sys.executable, "-m", "gpupeek", "--context", behaviour, *args],
                cwd=Path(cluster.__file__).parents[1],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.addCleanup(run.communicate)
            self.addCleanup(run.kill)
            if "--port" in args:
                run.stdout.readline()
                client = socket.create_connection(("127.0.0.1", port))
                self.addCleanup(client.close)
                client.sendall(b"GET /status HTTP/1.0\r\nHost: localhost:%d\r\n\r\n" % port)
            hanging = self.folder / "hanging"
            for _ in range(600):
                if hanging.exists():
                    break
                time.sleep(0.1)
            hanging.unlink()
            os.killpg(run.pid, number)
            self.assertEqual(run.wait(10), code)
            self.assert_nothing_left()
