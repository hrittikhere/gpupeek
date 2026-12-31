"""Standalone exporters only. No cluster, real GPU, credentials or proxy needed."""

import contextlib
import gzip
import io
import json
import ssl
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cli, cluster, dcgm, endpoints, history


class Standalone(unittest.TestCase):
    def exporter(self, body, status=200):
        requests = []

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                requests.append((self.path, self.headers))
                self.send_response(status)
                data = gzip.compress(body)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}/metrics", requests

    def test_only_explicit_endpoints_no_credentials(self):
        for bad in (
            "",
            "http://host/metrics",
            "x=file:///metrics",
            "x=http://host",
            "x=http://host/admin",
            "x=http://host/metrics?query",
            "x=http://host/metrics#fragment",
            "x=http://host:0/metrics",
            "x=http://host:65536/metrics",
            "x=http://host:/metrics",
            "x=https://name:secret@host/metrics",
            "x=http://[::1]other/metrics",
            "x=http://host\n/metrics",
            "<script>=https://host/metrics",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as error:
                endpoints.validate([bad])
            self.assertNotIn("secret", str(error.exception))
        a = "a=http://host/metrics"
        for entries in ([], [a, "A=http://other/metrics"], [a, "b=http://HOST:80/metrics"]):
            self.assertRaises(ValueError, endpoints.validate, entries)

    def test_context_tracks_the_target_set_without_storing_addresses(self):
        a = "a=http://worker.example:9400/metrics"
        b = "b=https://[::1]:9400/metrics"
        key = endpoints.validate([a, b])
        self.assertEqual(key, endpoints.validate([b, a]))
        self.assertNotIn("worker", key)
        self.assertNotIn("::1", key)
        self.assertNotEqual(key, endpoints.validate([a]))
        self.assertNotEqual(key, endpoints.validate([a.replace("9400", "9401"), b]))

    def test_supplemental_pod_label_does_not_attribute_direct_activity(self):
        devices = dcgm.parse(
            'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 75\n'
            'DCGM_FI_DEV_XID_ERROR{gpu="0",pod="old",namespace="ml",pod_uid="a"} 79'
        )
        (device,) = endpoints.row("alias", devices)["devices"]
        self.assertEqual((device["state"], device["util"]), ("active", 0.75))
        self.assertEqual(device["pod"], "")
        self.assertNotIn("podUid", device)

    def test_multiple_exporters_are_telemetry_only(self):
        now = int(time.time())
        sample = (
            'DCGM_FI_DEV_GPU_UTIL{gpu="0",Hostname="real",UUID="GPU-a",pod="train",'
            f'namespace="ml",container="trainer",pod_uid="job-1"}} 66 {now * 1000}\n'
            'DCGM_FI_DEV_GPU_UTIL{gpu="1",Hostname="real"} 0\n'
            'DCGM_FI_DEV_FB_USED{gpu="1",Hostname="real"} 512\n'
            'DCGM_FI_DEV_GPU_TEMP{gpu="2",Hostname="real"} 53\n'
        )
        url, asked = self.exporter(sample.encode())
        bad, redirected = self.exporter(b"do not display", 302)
        options = SimpleNamespace(endpoints=["alias=" + url, "failed=" + bad])
        with patch.object(cluster, "kubectl", side_effect=AssertionError):
            first, *_, final = cluster.collect(options)
        self.assertTrue(all(n["pending"] for n in first["nodes"]))
        self.assertTrue(final["standalone"])
        self.assertNotIn("partial", final)
        self.assertNotIn("collection", first)
        stats = final["collection"]["exporters"]
        self.assertEqual(stats["targets"], 2)
        self.assertEqual(stats["withDevices"], 1)
        self.assertEqual(stats["failed"], 1)
        self.assertEqual(stats["skipped"] + stats["expired"], 0)
        self.assertEqual(final["cluster"], endpoints.validate(options.endpoints))
        self.assertNotIn(url, json.dumps(final))
        self.assertNotIn("do not display", json.dumps(final))
        self.assertEqual([p for p, _ in redirected], ["/metrics"])
        self.assertEqual([p for p, _ in asked], ["/metrics"])
        headers = asked[0][1]
        self.assertEqual(headers["Accept-Encoding"], "gzip")
        self.assertIsNone(headers["Authorization"])
        self.assertIsNone(headers["Cookie"])
        ok, failed = final["nodes"]
        self.assertEqual(ok["name"], "alias")
        self.assertGreaterEqual(ok["readAt"], now)
        self.assertFalse(ok["verified"])
        self.assertEqual(
            (ok["total"], ok["free"], ok["allocated"], ok["jobs"]), (3, None, None, [])
        )
        self.assertEqual([d["state"] for d in ok["devices"]], ["active", "quiet", "unknown"])
        train, quiet, _ = ok["devices"]
        self.assertEqual(train["sampleAt"], now)
        self.assertEqual(train["uuid"], "GPU-a")
        self.assertEqual(train["pod"], "ml/train")
        self.assertEqual(train["podUid"], "job-1")
        self.assertEqual(train["container"], "trainer")
        self.assertFalse(quiet["idle"])
        self.assertEqual(quiet["used"], 512 * 2**20)
        self.assertIn("302", failed["telemetry"])
        self.assertNotIn("pending", failed)
        self.assertNotIn("readAt", failed)
        self.assertEqual(failed["devices"], [])

    def test_cli_diagnostics_and_history_need_no_scheduler(self):
        raw = b"\n".join(
            f'DCGM_FI_DEV_GPU_UTIL{{gpu="{idx}",pod="train",namespace="ml",pod_uid="uniq"}} {value}'.encode()
            for idx, value in enumerate((5, 95))
        )
        url, _ = self.exporter(raw)
        out = io.StringIO()
        with TemporaryDirectory() as folder:
            store = Path(folder, "local.sqlite")
            argv = ["gpupeek", "--endpoint", "alias=" + url, "--history", str(store), "--once"]
            with (
                patch.object(sys, "argv", argv),
                patch.object(cluster, "kubectl", side_effect=AssertionError),
                contextlib.redirect_stdout(out),
            ):
                cli.main()
            data = json.loads(out.getvalue())
            (group,) = data["diagnostics"]["groups"]
            self.assertEqual((group["gapPct"], group["low"]), (90, 0))
            self.assertTrue(group["identified"])
            self.assertFalse(group["persistent"])
            timeline = history.dashboard(store, data["cluster"], 15)
            (point,) = timeline["series"]
            self.assertEqual(point["utilPct"], 50)
            self.assertIsNone(point["free"])
            self.assertIsNone(point["allocated"])
            self.assertEqual(timeline["idle"], [])
            self.assertEqual(timeline["users"], [])

    def test_https_verifies_certificate_and_never_tries_plaintext(self):
        options = SimpleNamespace(endpoints=["worker=https://worker.example:9400/metrics"])
        with (
            patch("http.client.HTTPSConnection") as https,
            patch("http.client.HTTPConnection") as plain,
        ):
            https.return_value.request.side_effect = ssl.SSLCertVerificationError()
            *_, final = cluster.collect(options)
        self.assertEqual(https.call_count, 1)
        self.assertFalse(plain.called)
        context = https.call_args.kwargs["context"]
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(context.check_hostname)
        self.assertIn("certificate", final["nodes"][0]["telemetry"])

    def test_mixed_hostname_response_rejected(self):
        raw = (
            'DCGM_FI_DEV_GPU_UTIL{gpu="0",Hostname="alpha"} 17\n'
            'DCGM_FI_DEV_FB_USED{gpu="0",Hostname="beta"} 10\n'
        )
        self.assertEqual(cluster.dcgm.parse(raw), [])

    def test_stale_and_conflicting_assignments_are_unknown(self):
        for labels in (
            'gpu="0",pod="old",namespace="ml"} 99 100000',
            'gpu="0",pod="old",namespace="ml",GPU_I_ID="0"} 99',
        ):
            devices = cluster.dcgm.parse("DCGM_FI_DEV_GPU_UTIL{" + labels)
            row = endpoints.row("example", devices)
            self.assertEqual(row["devices"][0]["state"], "unknown")
            self.assertEqual(row["devices"][0]["pod"], "")
            self.assertTrue(row["telemetry"])
