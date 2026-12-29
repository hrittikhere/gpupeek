import io
import json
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
