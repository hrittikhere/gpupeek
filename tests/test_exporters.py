"""Anyone who can create a pod can pose as an exporter. These tests need no kubectl."""

import concurrent.futures as cf
import contextlib
import gzip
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
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gpupeek import cluster, scrape
from gpupeek.server import Server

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

        server = Server(("127.0.0.1", 0), Exporter)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        gate = (server.server_address, "")
        meta = {"namespace": "ml", "name": "dcgm-exporter-a"}
        devices, reason = cluster.metrics(gate, ["worker"], meta, PORT, timeout, [])
        self.assertEqual(bool(reason), not devices)
        return devices, paths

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

    def test_gzip_requires_complete_data_with_two_size_limits(self):
        body = SAMPLE + b"#" * 100
        valid = gzip.compress(body)
        for payload, encoding, limit, count in (
            (valid, b"gzip", len(body), 1),
            (valid, b"gzip", len(valid) - 1, 0),
            (valid, b"gzip", len(body) - 1, 0),
            (valid[:-1], b"gzip", len(body), 0),
            (valid + b"bad", b"gzip", len(body), 0),
            (valid + valid, b"gzip", 1024, 0),
            (b"bad", b"gzip", len(body), 0),
            (SAMPLE, b"br", len(body), 0),
        ):
            with (
                self.subTest(payload=payload, limit=limit),
                patch.object(cluster, "MAX_REPLY", limit),
            ):
                reply = (
                    OK + b"Content-Encoding: " + encoding + b"\r\n" + sized(len(payload)) + payload
                )
                self.assertEqual(len(self.read([reply])[0]), count)

    def test_reason_for_a_node_without_readings(self):
        meta = {"namespace": "ml", "name": "dcgm-exporter-a"}
        for reply, reason in (
            ((200, "# no samples"), "no GPU readings"),
            ((200, SAMPLE.decode().replace("{", '{hostname="other",')), "no GPU readings"),
            ((403, 'User "kim" cannot get resource "pods/proxy"'), "cannot get pods/proxy in name"),
            ((403, "<b>Log in</b>"), "failed with HTTP 403."),
            ((302, ""), "failed with HTTP 302."),
            ((503, "error trying to reach service: dial tcp"), f"no valid answer from port {PORT}"),
            (TimeoutError(), "No answer in 15 seconds"),
            (ConnectionResetError(), "no complete answer"),
        ):
            with patch.object(cluster, "fetch", side_effect=[reply]):
                devices, text = cluster.metrics("gate", ["worker"], meta, PORT, 15, [])
            self.assertEqual(devices, [])
            self.assertIn(reason, text)
            self.assertNotIn("<b>", text)

    def test_exporter_with_tls(self):
        """Go answers plain HTTP on a TLS port with status 400."""
        meta = {"namespace": "ml", "name": "dcgm-exporter-a"}
        answers = [(400, "Client sent an HTTP request to an HTTPS server."), (200, SAMPLE.decode())]
        with patch.object(cluster, "fetch", side_effect=answers) as fetch:
            devices, _ = cluster.metrics("gate", ["worker"], meta, PORT, 15, [])
        self.assertEqual(len(devices), 1)
        paths = [call.args[1] for call in fetch.call_args_list]
        self.assertEqual(paths, [PATH, PATH.replace("pods/", "pods/https:")])

    def test_many_silent_exporters_get_less_time(self):
        meta = {"namespace": "ml", "name": "dcgm-exporter-a"}
        for limit, seconds in ((15, 4), (30, 7), (3, 3)):
            with patch.object(cluster, "fetch", side_effect=TimeoutError) as fetch:
                cluster.metrics("gate", ["worker"], meta, PORT, limit, ["pod"] * 13)
            self.assertEqual(fetch.call_args.args[2], seconds)
        stalled = []
        with patch.object(cluster, "fetch", side_effect=TimeoutError) as fetch:
            for _ in range(20):
                cluster.metrics("gate", ["worker"], meta, PORT, 15, stalled)
            limits = [call.args[2] for call in fetch.call_args_list]
            # Nodes that are not ready get 3 seconds, and say nothing about the others.
            dead = []
            for _ in range(20):
                cluster.metrics("gate", ["worker"], meta, PORT, 3, dead)
            self.assertEqual(dead, [])
        self.assertEqual((limits[0], limits[-1]), (15, 4))
        self.assertGreater(limits.count(15), 10)  # A few dead nodes must not hurt a slow one.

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
        *_, reading = cluster.collect(SimpleNamespace(**options))
        row = reading["nodes"][0]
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

    def test_a_dashboard_keeps_its_proxy_between_refreshes(self):
        def devices(behaviour="fine"):
            options.context = behaviour
            *_, reading = cluster.collect(options)
            return len(reading["nodes"][0]["devices"])

        with cluster.Gateways() as gateways:
            options = SimpleNamespace(
                context="fine",
                audit_log=None,
                no_metrics=False,
                exporter_namespace=None,
                exporter_port=PORT,
                tolerate=[],
                user_keys=[],
                gateways=gateways,
            )
            self.assertEqual([devices(), devices(), len(self.starts())], [2, 2, 1])
            with patch.object(cluster, "fetch", return_value=(401, "Unauthorized")):
                self.assertEqual(devices(), 0)  # An expired login needs a new proxy.
            self.assert_nothing_left()
            self.assertEqual([devices(), len(self.starts())], [2, 2])
            with patch.object(gateways, "answers", return_value=False):  # It has ended.
                self.assertEqual([devices(), len(self.starts())], [2, 3])
            with patch.object(gateways, "IDLE", 0):  # The computer was asleep.
                self.assertEqual([devices(), len(self.starts())], [2, 4])
            self.assert_nothing_left()  # The timer has closed that one.
            self.assertEqual([devices(), len(self.starts())], [2, 5])
            self.assertEqual([devices("old"), devices("old")], [2, 2])  # Another context
        self.assert_nothing_left()
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)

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
            (signal.SIGINT, 130, "silent", ["--once"]),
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


class Fanout(unittest.TestCase):
    def test_https_is_remembered_per_exporter_uid_and_context(self):
        options = SimpleNamespace(
            context="a",
            audit_log=None,
            no_metrics=False,
            exporter_namespace=None,
            exporter_port=PORT,
            tolerate=[],
            user_keys=[],
        )
        node = {
            "metadata": {"name": "worker"},
            "spec": {},
            "status": {
                "allocatable": {cluster.GPU: 1},
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        pod = {
            "metadata": {"namespace": "ml", "name": "dcgm-exporter-a", "uid": "alpha"},
            "spec": {"nodeName": "worker", "containers": []},
            "status": {"phase": "Running"},
        }
        options.inventory = lambda: ([node], [pod])
        attempts = []

        def fetch(address, path, timeout):
            attempts.append(path)
            return (200, SAMPLE.decode()) if "/https:" in path else (400, "")

        with (
            patch.object(
                cluster, "gateway", side_effect=lambda *args: contextlib.nullcontext("gate")
            ),
            patch.object(cluster, "fetch", side_effect=fetch),
        ):
            for uid, context, count in (
                ("alpha", "a", 2),
                ("alpha", "a", 1),
                ("beta", "a", 2),
                ("beta", "b", 2),
            ):
                attempts.clear()
                options.context = context
                pod["metadata"]["uid"] = uid
                *_, data = cluster.collect(options)
                self.assertEqual(len(attempts), count)
                self.assertTrue(data["nodes"][0]["verified"])
                self.assertGreater(data["nodes"][0]["readAt"], 0)
                self.assertIn("/https:", attempts[-1])

    def test_slow_targets_cannot_block_a_round_or_mutate_a_final_reading(self):
        done = threading.Event()
        release = threading.Event()

        def hang(name, timeout, health):
            release.wait(5)
            done.set()
            return [{"id": 0}], ""

        results = scrape.Results(SimpleNamespace())
        start = time.monotonic()
        try:
            scrape.parallel({"node": "key"}, results, hang, 0.1)
            self.assertLess(time.monotonic() - start, 2)
        finally:
            release.set()
        self.assertTrue(done.wait(2))
        self.assertEqual(results["node"][0], [])
        self.assertIn("deadline", results["node"][1])
        self.assertFalse(results.read_at)
        self.assertEqual(results.stats["expired"], 1)
        self.assertEqual(results.stats["skipped"], 0)
        self.assertIsNone(results.stats["meanReadMs"])
        self.assertIsNone(results.stats["p95ReadMs"])
        self.assertFalse(results.current["key"].ok)

    def test_pool_saturation_preserves_health_of_unstarted_reads(self):
        options = SimpleNamespace(
            _exporter_health={"key": scrape.Health(ok=True, last_try=123, tls=True)}
        )
        results = scrape.Results(options)
        queued = cf.Future()
        with patch.object(scrape._POOL, "submit", return_value=queued):
            scrape.parallel({"node": "key"}, results, self.fail, 0.02)
        self.assertTrue(queued.cancelled())
        self.assertIn("before the exporter read started", results["node"][1])
        self.assertEqual(results.stats["skipped"], 1)
        self.assertEqual(results.stats["expired"], 0)
        self.assertEqual(results.stats["failed"], 0)
        self.assertIsNone(results.stats["maxStartDelayMs"])
        self.assertEqual(results.current["key"], scrape.Health(ok=True, last_try=123, tls=True))

        def healthy(name, timeout, hint):
            self.assertTrue(hint.ok and hint.tls)
            return [{"id": 0}], ""

        next_round = scrape.Results(options)
        scrape.parallel({"node": "key"}, next_round, healthy, 1)
        self.assertEqual(next_round.stats["withDevices"], 1)
        self.assertEqual(next_round.stats["skipped"], 0)
        self.assertGreaterEqual(next_round.stats["meanReadMs"], 0)
        self.assertEqual(next_round.stats["meanReadMs"], next_round.stats["p95ReadMs"])
        self.assertEqual(results["node"][0], [])

    def test_gateway_failure_reports_only_sanitized_counts_and_preserves_health(self):
        opts = SimpleNamespace(_exporter_health={"previous": scrape.Health(ok=True)})
        results = scrape.Results(opts)
        with (
            patch.object(cluster, "gateway", side_effect=OSError("private-path")),
            patch("sys.stderr"),
        ):
            cluster.telemetry(Mock(), "lab", 9400, {"node": ()}, results)
        self.assertTrue(results.stats["gatewayFailed"])
        self.assertEqual(results.stats["targets"], results.stats["skipped"])
        self.assertEqual(results.stats["withDevices"], 0)
        self.assertNotIn("private-path", repr(results))
        self.assertNotIn("private-path", repr(results.stats))
        self.assertTrue(opts._exporter_health["previous"].ok)

    def test_skipped_round_does_not_evict_a_healthy_gateway(self):
        gateways = Mock(return_value=contextlib.nullcontext("gate"))
        results = scrape.Results(SimpleNamespace())
        meta = {"namespace": "lab", "name": "dcgm-exporter"}
        exports = {"node": (["node"], meta, 9400, 0.02)}
        with patch.object(scrape._POOL, "submit", return_value=cf.Future()):
            cluster.telemetry(Mock(), "lab", 9400, exports, results, gateways)
        self.assertEqual(results.stats["skipped"], 1)
        gateways.distrust.assert_not_called()

    def test_failed_hosts_get_recovery_capacity_without_blocking_healthy_work(self):
        keys = {i: i for i in range(96)}
        results = scrape.Results(SimpleNamespace())
        results.prior = {i: scrape.Health(ok=i >= 64) for i in keys}
        release = threading.Event()
        probed = threading.Event()
        good = []

        def read(name, timeout, health):
            if name < 64:
                probed.set()
                if not release.wait(2):
                    return [], "stalled"
            else:
                good.append(name)
                if len(good) == 32:
                    release.set()
            return [{"id": 0}], ""

        scrape.parallel(keys, results, read, 1)
        self.assertTrue(probed.is_set())
        self.assertEqual(len(good), 32)
        self.assertTrue(all(result[0] for result in results.values()))
