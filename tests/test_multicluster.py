"""Public fleet routes must remain cache-only, authenticated, and context scoped."""

import contextlib
import gzip
import http.client
import io
import json
import sqlite3
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cli, cluster, dcgm, demo, history, multicluster, server


def options(**changes):
    return SimpleNamespace(
        **{
            "demo_fleet": False,
            "fleet": ["a", "b"],
            "disjoint": True,
            "fleet_pools": 2,
            "fleet_workers": 2,
            "watch": False,
            "once": True,
            "history": None,
            "no_metrics": False,
            "retention_days": None,
            **changes,
        }
    )


def reading(opts):
    sample = demo.example()
    sample["cluster"] = opts.context
    sample["nodes"] = sample["nodes"][: 1 if opts.context == "a" else 2]
    for node in sample["nodes"]:
        for d in node["devices"]:
            d.update(
                util=0 if opts.context == "a" else 0.75,
                used=0 if opts.context == "a" else 12,
                capacity=8 if opts.context == "a" else 16,
            )
    yield dict(sample, partial=1)
    yield sample


class Dashboard(unittest.TestCase):
    def start(self, fetch=reading, **changes):
        mock = self.enter(patch.object(cluster, "collect", side_effect=fetch))
        view = self.enter(multicluster.Dashboard(options(**changes)))
        self.assertTrue(view.sampler.wait_initial(5))
        return view, mock

    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.enter = stack.enter_context

    def serve(self, view):
        srv = self.enter(server.create_server(0, None, access_key="private", fleet=view))
        threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(srv.shutdown)

        def get(route, code=200, key=True, **extra):
            headers = {"Accept-Encoding": "gzip", **extra}
            if key:
                headers["X-GPUpeek-Key"] = "private"
            with contextlib.closing(
                http.client.HTTPConnection(*srv.server_address, timeout=5)
            ) as c:
                c.request("GET", route, headers=headers)
                with c.getresponse() as r:
                    body = r.read()
                    self.assertEqual(r.status, code, route)
                    if r.getheader("Content-Encoding") == "gzip":
                        body = gzip.decompress(body)
                    return (
                        json.loads(body)
                        if "application/json" in r.getheader("Content-Type")
                        else body
                    )

        return get

    def test_authentication_scope_and_weighted_totals(self):
        view, mock = self.start()
        get = self.serve(view)
        self.assertIn(b'data-fleet="true"', get("/", key=False))
        self.assertIn(b'data-fleet-detail="true"', get("/cluster/0/", key=False))
        for route in (
            "/fleet",
            "/cluster/0/status",
            "/cluster/0/history?minutes=15",
            "/cluster/1/charts?minutes=60",
        ):
            get(route, 401, key=False)
            get(route, 403, **{"Sec-Fetch-Site": "cross-site"})
        for route in (
            "/status",
            "/history?minutes=15",
            "/cluster/0/fleet",
            "/cluster/2/status",
            "/cluster/../status",
            "/cluster/01/status",
            "/cluster/0/status?context=b",
        ):
            get(route, 404)
        report = get("/fleet")
        self.assertEqual(report["totals"]["gpuCount"], 12)
        self.assertEqual(report["totals"]["utilPct"], 50)
        self.assertEqual(report["totals"]["memoryPct"], 60)
        self.assertNotIn("worker-01", json.dumps(report))
        self.assertNotIn("_ids", json.dumps(report))
        for i, name in enumerate(("a", "b")):
            data = get(f"/cluster/{i}/status?seen=0", **{"X-GPUpeek-Interval": "manual"})
            self.assertEqual(data["cluster"], name)
            self.assertEqual(data["fleet"]["revision"], 1)
            self.assertFalse(get(f"/cluster/{i}/history?minutes=15")["enabled"])
        self.assertEqual(mock.call_count, 2)
        self.assertIsNot(view.sources["a"]._scrape_pool, view.sources["b"]._scrape_pool)

    def test_disjoint_opt_in_and_conflicting_uuids(self):
        view, _ = self.start(disjoint=False)
        self.assertIsNone(view.overview()["totals"]["gpuCount"])

        def duplicate(opts):
            data = list(reading(opts))[-1]
            data["nodes"][0]["devices"][0]["uuid"] = "GPU-duplicate"
            yield data

        view, _ = self.start(duplicate)
        report = view.overview()
        self.assertFalse(report["totals"]["distinct"])
        self.assertIsNone(report["totals"]["powerW"])
        self.assertNotIn("GPU-duplicate", json.dumps(report))
        self.assertNotIn("_ids", view.detail(1)[1]["fleet"])

    def test_first_watch_renewals_are_spread_within_each_pool(self):
        names = [str(i) for i in range(12)]
        view, _ = self.start(watch=True, fleet=names)
        for offset in range(2):
            durations = []
            for name in names[offset::2]:
                nodes, pods = view.sources[name].inventory.sources
                self.assertEqual(nodes.next_timeout, pods.next_timeout)
                durations.append(nodes.next_timeout)
            self.assertEqual(sorted(durations), [30, 90, 150, 210, 270, 300])

    def test_shorter_sampling_interval_changes_cache_expiry(self):
        view, _ = self.start(sample_seconds=30)
        row = view.overview()
        self.assertEqual(row["interval"], 30)
        self.assertEqual(view.detail(0)[1]["fleet"]["interval"], 30)
        with patch("gpupeek.fleet.time.time", return_value=row["now"] + 61):
            self.assertEqual(view.overview()["totals"]["fresh"], 0)

    def test_ephemeral_proxies_bound_the_number_kept_between_refreshes(self):
        for ephemeral in (False, True):
            with self.subTest(ephemeral=ephemeral):
                view, _ = self.start(once=False, fleet=["a"], ephemeral_proxies=ephemeral)
                self.assertEqual(view.sources["a"].gateways is None, ephemeral)
                self.assertEqual(view.overview()["totals"]["gpuCount"], 4)

    def test_expired_source_retains_capacity_but_withholds_cached_metrics(self):
        now = time.time()

        def dated(opts):
            data = list(reading(opts))[-1]
            if opts.context == "a":
                data["nodes"][0]["devices"][0]["sampleAt"] = now - 88
                data["nodes"][0]["readAt"] = now
            yield data

        view, _ = self.start(dated)
        self.assertIsNone(view.sources["a"].gateways)
        self.assertEqual(view.overview()["totals"]["utilCount"], 12)
        with patch("gpupeek.multicluster.time.time", return_value=now + 4):
            report = view.overview()
            first = report["rows"][0]
            self.assertEqual(first["lastReadAt"], now)
            self.assertTrue(first["telemetryExpired"])
            self.assertTrue(view.detail(0)[1]["fleet"]["telemetryExpired"])
            self.assertEqual(first["state"], "fresh")
            self.assertIsNone(first["utilPct"])
            self.assertEqual(report["totals"]["gpuCount"], 12)
            self.assertEqual(report["totals"]["utilCount"], 8)
            self.assertEqual(report["totals"]["utilPct"], 75)
            self.assertNotIn("_ids", json.dumps(report))

    def test_expired_optional_fields_do_not_discard_current_utilization(self):
        now = int(time.time())

        def dated(opts):
            data = list(reading(opts))[-1]
            data["nodes"][0]["devices"] = dcgm.parse(
                f'DCGM_FI_DEV_GPU_UTIL{{gpu="0"}} 75 {now * 1000}\n'
                f'DCGM_FI_DEV_XID_ERRORS{{gpu="0"}} 79 {(now - 85) * 1000}\n'
                f'DCGM_FI_PROF_PIPE_TENSOR_ACTIVE{{gpu="0"}} 0.9 {(now - 85) * 1000}\n'
                f'DCGM_FI_DEV_SM_CLOCK{{gpu="0"}} 1500 {(now - 30) * 1000}',
                now=now,
            )
            yield data

        view, _ = self.start(dated, fleet=["a"])
        initial = view.overview()["rows"][0]
        self.assertEqual(initial["xidGpus"], 1)
        self.assertEqual(initial["supplementalExpiresAt"]["tensorUtil"], now + 5)
        with patch("gpupeek.multicluster.time.time", return_value=now + 10):
            overview = view.overview()
            self.assertEqual(overview["totals"]["utilPct"], 75)
            for row in (overview["rows"][0], view.detail(0)[1]["fleet"]):
                self.assertIsNone(row["xidGpus"])
                self.assertEqual((row["deviceCount"], row["xidCount"]), (1, 0))
                self.assertEqual(list(row["performance"]), ["smClockHz"])
                self.assertEqual(row["telemetryExpiresAt"], now + 90)
        self.assertEqual(view.overview()["rows"][0]["xidGpus"], 1)

    def test_failed_record_does_not_discard_live_data(self):
        folder = Path(self.enter(TemporaryDirectory()))
        with (
            patch.object(history, "record", side_effect=sqlite3.OperationalError("private")),
            contextlib.redirect_stderr(io.StringIO()) as log,
        ):
            view, _ = self.start(history=folder)
        self.assertIn("Reading for 'a' not saved", log.getvalue())
        self.assertIn("private", log.getvalue())
        row = view.overview()["rows"][0]
        self.assertTrue(row["unsaved"])
        self.assertEqual(row["gpuCount"], 4)
        self.assertEqual(row["state"], "fresh")
        self.assertNotIn("private", json.dumps(row))
        self.assertNotIn("private", json.dumps(view.detail(0)))

    def test_failed_or_stale_context_excluded_and_error_sanitized(self):
        def offline(opts):
            if opts.context == "b":
                raise OSError("private-token")
            yield from reading(opts)

        view, _ = self.start(offline)
        get = self.serve(view)
        report = get("/fleet")
        self.assertEqual(report["totals"]["fresh"], 1)
        self.assertEqual(report["totals"]["gpuCount"], 4)
        self.assertNotIn("private-token", json.dumps(report))
        self.assertEqual(get("/cluster/1/status", 503)["fleet"]["state"], "failed")
        with patch("gpupeek.fleet.time.time", return_value=report["now"] + 180):
            self.assertTrue(view.detail(0)[1]["fleet"]["stale"])
            self.assertIsNone(view.overview()["totals"]["gpuCount"])

    def test_history_is_local_to_selected_context(self):
        folder = Path(self.enter(TemporaryDirectory()))
        view, _ = self.start(history=folder, fleet=["a", "../b"])
        get = self.serve(view)
        self.assertEqual(len(list(folder.glob("*.sqlite"))), 2)
        for i, name in enumerate(view.names):
            path = view.paths[name]
            self.assertEqual(path.parent, folder)
            self.assertEqual(history.contexts(path)[0][:2], (name, 1))
            self.assertIn("commitMs", view.detail(i)[1]["collection"])
            history_data = get(f"/cluster/{i}/history?minutes=15")
            self.assertEqual(history_data["series"][-1]["gpuCount"], (4, 8)[i])
            charts = get(f"/cluster/{i}/charts?minutes=15&metrics=dcgm")
            self.assertEqual(charts["rows"][-1][1], (0, 75)[i])

    def test_cli_fleet_validation_and_demo_do_not_use_kubectl(self):
        with patch.object(cluster, "kubectl", side_effect=AssertionError):
            for args in (
                ["--fleet", "a", "a"],
                ["--fleet", "a", "--context", "a"],
                ["--fleet", "a", "--audit-log", "file"],
                ["--demo-fleet", "--watch"],
                ["--fleet-workers", "0"],
                ["--fleet", "a", "--fleet-pools", "0"],
                ["--scrape-budget", "31"],
                ["--ephemeral-proxies"],
                ["--fleet", "a", "--ephemeral-proxies", "--no-metrics"],
                ["--sample-seconds", "30"],
                ["--fleet", "a", "--sample-seconds", "1"],
                ["--fleet", "a", "--sample-seconds", "61"],
                ["--fleet", "a", "--once", "--sample-seconds", "30"],
                ["--demo-fleet", "--background-watch"],
                ["--background-watch"],
                ["--demo", "--fleet", "a"],
            ):
                with (
                    self.subTest(args=args),
                    patch.object(sys, "argv", ["gpupeek", *args]),
                    contextlib.redirect_stderr(io.StringIO()),
                    self.assertRaises(SystemExit) as exc,
                ):
                    cli.run()
                self.assertEqual(exc.exception.code, 2)
            out = io.StringIO()
            with (
                patch.object(sys, "argv", ["gpupeek", "--demo-fleet", "--once"]),
                contextlib.redirect_stdout(out),
            ):
                cli.run()
            result = json.loads(out.getvalue())
            self.assertEqual(result["totals"]["fresh"], len(multicluster.EXAMPLES))
            self.assertIn(0, [r["utilCount"] for r in result["rows"]])
