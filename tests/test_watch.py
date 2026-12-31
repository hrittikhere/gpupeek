import contextlib
import io
import json
import queue
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from gpupeek import cluster, watch


def pod(uid="uid", gpu="2"):
    return {
        "metadata": {
            "name": "trainer",
            "namespace": "a",
            "uid": uid,
            "annotations": {"creator": "maya", "unused": "large"},
        },
        "spec": {
            "nodeName": "worker",
            "containers": [
                {"name": "main", "resources": {"limits": {cluster.GPU: gpu}}, "env": ["unused"]}
            ],
        },
        "status": {"phase": "Running"},
    }


def listing(*pods):
    return json.dumps({"items": pods, "metadata": {"resourceVersion": "23"}})


class Inventory(unittest.TestCase):
    def setUp(self):
        self.options = SimpleNamespace(
            context="test", exporter_namespace=None, user_keys=["creator"]
        )
        self.source = watch.Resource(self.options, "pods")
        self.addCleanup(self.source.close)

    def test_slim_projection_ignores_non_gpu_work_but_keeps_exporters(self):
        row = watch.compact(pod(), self.options)
        self.assertEqual(row["metadata"]["annotations"], {"creator": "maya"})
        self.assertEqual(cluster.demand(row["spec"]), 2)
        self.assertNotIn("env", row["spec"]["containers"][0])
        exporter = pod(gpu="0")
        self.assertIsNone(watch.compact(exporter, self.options))
        exporter["metadata"]["name"] = "dcgm-exporter-123"
        self.assertIsNotNone(watch.compact(exporter, self.options))

    def test_update_and_old_delete_do_not_remove_the_new_pod(self):
        rows = {}
        self.source.apply(rows, pod())
        self.source.apply(rows, pod("new", "4"))
        self.source.apply(rows, pod(), deleted=True)
        self.assertEqual(cluster.demand(rows["a", "trainer"]["spec"]), 4)
        self.source.apply(rows, pod("new", "0"))
        self.assertFalse(rows)

    def test_only_the_first_watch_uses_the_pool_offset(self):
        source = watch.Resource(self.options, "pods", initial_timeout=90)
        self.addCleanup(source.close)
        with (
            patch.object(cluster, "read", return_value=listing(pod())),
            patch("gpupeek.watch.subprocess.Popen") as start,
            patch("gpupeek.watch.threading.Thread"),
        ):
            source.read()
            self.assertIn("timeoutSeconds=90", start.call_args.args[0][-1])
            source.stop()
            source.read()
            self.assertIn("timeoutSeconds=300", start.call_args.args[0][-1])
            self.assertEqual(source.lists, 2)

    def test_stream_error_or_disconnect_forces_a_new_list(self):
        for body in (b'{"type":"ERROR","object":{"code":410}}\n', b"", b"bad json\n"):
            source = watch.Resource(self.options, "pods")
            self.addCleanup(source.close)
            proc = Mock(stdout=io.BytesIO(body))
            proc.poll.return_value = None
            with (
                patch.object(cluster, "read", side_effect=[listing(pod()), listing()]) as read,
                patch("gpupeek.watch.subprocess.Popen", return_value=proc) as start,
            ):
                self.assertEqual(len(source.read()), 1)
                for _ in range(100):
                    if source.process is None:
                        break
                    time.sleep(0.005)
                self.assertIsNone(source.process)
                self.assertEqual(source.read(), [])
                self.assertEqual(read.call_count, 2)
                self.assertEqual(start.call_count, 1)
                self.assertIn("resourceVersion=23", start.call_args.args[0][-1])

    def test_watch_without_consumer_is_closed_and_falls_back_to_lists(self):
        proc = Mock(stdout=io.BytesIO())
        proc.poll.return_value = None
        with (
            patch.object(cluster, "read", side_effect=[listing(pod()), listing()]),
            patch("gpupeek.watch.subprocess.Popen", return_value=proc) as start,
            patch.object(threading.Thread, "start", side_effect=RuntimeError("thread limit")),
        ):
            self.assertEqual(len(self.source.read()), 1)
            self.assertIsNone(self.source.process)
            self.assertTrue(proc.stdout.closed)
            proc.terminate.assert_called_once()
            proc.wait.assert_called_once()
            self.assertEqual(self.source.read(), [])
            self.assertEqual(self.source.lists, 2)
            start.assert_called_once()

    def test_live_stream_reuses_inventory_and_handles_changed_pods(self):
        seen, stop = threading.Event(), threading.Event()
        self.addCleanup(stop.set)

        def events():
            for kind in ("BOOKMARK", "MODIFIED"):
                yield json.dumps({"type": kind, "object": pod("uid", "3")}).encode()
            seen.set()
            stop.wait(3)

        proc = Mock()
        proc.poll.return_value = None
        proc.stdout = io.BytesIO()
        with (
            patch.object(cluster, "read", return_value=listing(pod())) as read,
            patch("gpupeek.watch.subprocess.Popen", return_value=proc),
        ):
            from contextlib import nullcontext

            proc.stdout = nullcontext(events())
            self.source.read()
            self.assertTrue(seen.wait(1))
            self.assertEqual(cluster.demand(self.source.read()[0]["spec"]), 3)
            read.assert_called_once()
            stop.set()


class Stream:
    """Block like a watch pipe; acknowledge each update after the consumer applies it."""

    def __init__(self):
        self.messages = queue.Queue()
        self.closed = threading.Event()
        self.terminated = threading.Event()
        self.proc = Mock(stdout=self)
        self.proc.poll.return_value = None
        self.proc.terminate.side_effect = self.terminate

    def terminate(self):
        self.messages.put(None)
        self.terminated.set()

    def __enter__(self):
        return self

    def close(self):
        self.closed.set()

    def __exit__(self, *exc):
        self.close()

    def __iter__(self):
        while message := self.messages.get(timeout=5):
            event, done = message
            yield json.dumps(event).encode()
            done.set()

    def update(self, action, obj):
        done = threading.Event()
        self.messages.put(({"type": action, "object": obj}, done))
        if not done.wait(2):
            raise TimeoutError("Consumer did not apply watch update")


class Background(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        options = SimpleNamespace(context="test", exporter_namespace=None, user_keys=[])
        inventory = stack.enter_context(watch.Inventory(options, background=True))
        self.assertTrue(all(source.background for source in inventory.sources))
        self.nodes = inventory.sources[0]
        self.source = inventory.sources[1]
        self.old, self.new = Stream(), Stream()
        self.read = stack.enter_context(patch.object(cluster, "read", return_value=listing(pod())))
        self.start = stack.enter_context(
            patch.object(watch.subprocess, "Popen", side_effect=[self.old.proc, self.new.proc])
        )
        stack.enter_context(patch.object(watch, "START_GRACE", 0))
        self.assertEqual(self.gpus(), 2)
        # Fire the actual callback manually rather than sleeping through a five-minute stream.
        self.timer = self.source.timer
        self.assertEqual(self.timer.interval, 270)
        self.timer.cancel()
        self.timer.join(1)

    def gpus(self):
        return cluster.demand(self.source.read()[0]["spec"])

    def renew(self):
        self.timer.function(*self.timer.args)

    @contextlib.contextmanager
    def slow_renewal(self, result):
        entered, release = threading.Event(), threading.Event()

        def delayed(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise TimeoutError
            return result

        self.read.side_effect = delayed
        thread = threading.Thread(target=self.renew)
        thread.start()
        try:
            self.assertTrue(entered.wait(2))
            yield
        finally:
            release.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.read.side_effect = None

    def test_slow_background_list_does_not_block_reads_and_hands_over(self):
        with self.slow_renewal(listing(pod(gpu="4")).replace('"23"', '"new-version"')):
            for _ in range(10):
                self.assertEqual(self.gpus(), 2)
            self.assertEqual(self.source.lists, 2)
        self.assertTrue(self.old.closed.wait(2))
        self.assertIn("resourceVersion=new-version", self.start.call_args.args[0][-1])
        self.assertEqual(self.gpus(), 4)
        self.new.update("MODIFIED", pod(gpu="3"))
        self.assertEqual(self.gpus(), 3)
        self.assertEqual(self.source.renewals, 1)
        self.assertEqual(self.source.renewal_failures, 0)
        self.assertEqual(self.source.renewal_failure_reasons, {})
        timer = self.source.timer
        self.source.close()
        timer.join(1)
        self.assertFalse(timer.is_alive())
        self.assertTrue(self.new.closed.wait(2))

    def test_old_watch_events_override_a_stale_background_list(self):
        with self.slow_renewal(listing(pod())):
            self.old.update("MODIFIED", pod(gpu="4"))
            self.assertEqual(self.gpus(), 4)
        self.assertEqual(self.gpus(), 4)
        self.assertIs(self.source.process, self.old.proc)
        self.assertEqual(self.source.renewal_failures, 1)
        self.assertEqual(self.source.renewal_failure_reasons, {"conflict": 1})
        self.assertEqual(self.source.renewals, 0)
        self.assertTrue(self.new.closed.wait(2))
        self.new.proc.terminate.assert_called_once()

    def test_failed_background_list_keeps_working_stream_until_expiry(self):
        self.read.side_effect = TimeoutError
        self.renew()
        self.old.update("MODIFIED", pod(gpu="3"))
        self.assertEqual(self.gpus(), 3)
        self.assertEqual(self.source.renewal_failures, 1)
        self.assertEqual(self.source.renewal_failure_reasons, {"listError": 1})
        self.assertEqual(self.source.lists, 2)
        self.read.side_effect = None
        self.source.expires = time.monotonic() - 1
        self.assertEqual(self.gpus(), 2)
        self.assertEqual(self.source.lists, 3)
        self.assertTrue(self.old.closed.wait(2))

    def test_replacement_receiving_api_error_before_handoff_is_rejected(self):
        self.new.messages.put(({"type": "ERROR", "object": {"code": 410}}, threading.Event()))
        with patch.object(watch, "time", wraps=time) as clock:
            clock.sleep.side_effect = lambda _: self.new.terminated.wait(2)
            self.renew()
        self.assertIs(self.source.process, self.old.proc)
        self.assertEqual(self.source.renewal_failures, 1)
        self.assertEqual(self.source.renewal_failure_reasons, {"watchError": 1})
        self.assertTrue(self.new.closed.is_set())

    def test_candidate_eof_is_distinct_from_a_watch_error(self):
        self.new.messages.put(None)
        with patch.object(watch, "time", wraps=time) as clock:
            clock.sleep.side_effect = lambda _: self.new.terminated.wait(2)
            self.renew()
        self.assertIs(self.source.process, self.old.proc)
        self.assertEqual(self.source.renewal_failure_reasons, {"earlyExit": 1})
        self.assertEqual(self.source.renewal_failures, 1)

    def test_timer_failure_does_not_invalidate_new_stream(self):
        with patch.object(threading.Timer, "start", side_effect=RuntimeError("thread limit")):
            self.renew()
        self.assertIs(self.source.process, self.new.proc)
        self.assertEqual(self.source.renewal_failure_reasons, {"timerError": 1})
        self.assertEqual(self.source.renewals, 1)
        self.assertEqual(self.source.renewal_failures, 1)

    def test_collector_reports_only_nonzero_counts_per_resource(self):
        inventory = Mock(return_value=([], []), sources=[self.nodes, self.source])
        options = SimpleNamespace(
            context="test",
            inventory=inventory,
            background_watch=True,
            no_metrics=True,
            exporter_namespace=None,
            audit_log=None,
            user_keys=[],
        )

        def diagnostics():
            (reading,) = cluster.collect(options)
            return reading["collection"]["backgroundWatch"]

        self.assertEqual(diagnostics(), {"lists": 1, "renewals": 0, "failures": 0})
        self.start.side_effect = OSError("private-token")
        self.renew()
        with self.nodes.lock:
            self.nodes._failed_renewal("slotBusy")
        first = diagnostics()
        self.assertEqual(first["failures"], 2)
        self.assertEqual(
            first["failureReasons"], {"nodes": {"slotBusy": 1}, "pods": {"watchError": 1}}
        )
        self.assertNotIn("private-token", json.dumps(first))
        self.renew()
        self.assertEqual(first["failureReasons"]["pods"], {"watchError": 1})
        second = diagnostics()
        self.assertEqual(second["failures"], 3)
        self.assertEqual(second["failureReasons"]["pods"], {"watchError": 2})
        inventory.sources = [SimpleNamespace(lists=3, renewals=1, renewal_failures=1)]
        self.assertEqual(diagnostics(), {"lists": 3, "renewals": 1, "failures": 1})

    def test_candidate_applies_events_privately_until_atomic_handoff(self):
        def during_startup(_):
            self.new.update("MODIFIED", pod(gpu="4"))
            self.assertEqual(self.gpus(), 2)

        with patch.object(watch, "time", wraps=time) as clock:
            clock.sleep.side_effect = during_startup
            self.renew()
        self.assertEqual(self.gpus(), 4)
        self.assertEqual(self.source.renewals, 1)

    def test_no_speculative_list_when_background_capacity_is_exhausted(self):
        with patch.object(watch, "_RENEWALS", threading.BoundedSemaphore(0)):
            self.renew()
        self.assertIs(self.source.process, self.old.proc)
        self.assertEqual(self.source.renewal_failures, 1)
        self.assertEqual(self.source.renewal_failure_reasons, {"slotBusy": 1})
        self.assertEqual(self.source.lists, 1)
        self.read.assert_called_once()

    def test_disconnect_during_relist_never_installs_superseded_inventory(self):
        with self.slow_renewal(listing(pod(gpu="4"))):
            self.old.messages.put(None)
            self.assertTrue(self.old.closed.wait(2))
            self.assertTrue(self.old.terminated.wait(2))
        self.read.return_value = listing(pod(gpu="1"))
        self.assertEqual(self.gpus(), 1)
        self.assertEqual(self.source.lists, 3)
        self.assertEqual(self.source.renewals, 0)
        self.assertEqual(self.source.renewal_failure_reasons, {"sourceInvalid": 1})

    def test_quiet_watch_cannot_be_reused_or_renewed(self):
        self.source.last_event -= 126
        self.renew()
        self.read.return_value = listing(pod(gpu="1"))
        self.assertEqual(self.gpus(), 1)
        self.assertEqual(self.source.lists, 2)
        self.assertEqual(self.source.renewals, 0)

    def test_close_cancels_handoff_and_remaining_pages(self):
        page = json.dumps({"items": [], "metadata": {"continue": "page2"}})
        with self.slow_renewal(page):
            self.source.close()
        self.assertEqual(self.read.call_count, 2)
        self.assertEqual(self.source.renewal_failure_reasons, {})
        self.start.assert_called_once()
        self.assertTrue(self.old.closed.wait(2))
        with self.assertRaises(RuntimeError):
            self.source.read()
