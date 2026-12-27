import json
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cluster, dcgm
from gpupeek.cluster import GPU, inventory


def container(count):
    return {"name": "train", "resources": {"limits": {GPU: str(count)}}}


def node():
    return {
        "metadata": {"name": "worker"},
        "spec": {},
        "status": {"allocatable": {GPU: "2"}, "conditions": [{"type": "Ready", "status": "True"}]},
    }


class Scheduling(unittest.TestCase):
    def test_restartable_init(self):
        pod = {
            "containers": [container(1), container(1)],
            "initContainers": [dict(container(2), restartPolicy="Always"), container(3)],
        }
        self.assertEqual(cluster.demand(pod), 5)

    def test_quantities_as_the_api_server_stores_them(self):
        for text, count in (
            ("4", 4),
            ("+4", 4),
            ("4.", 4),
            ("1k", 1000),
            ("+2Ki", 2048),
            ("2E0", 2),
            ("1e+3", 1000),
            ("100e4998", 10**9),
        ):
            self.assertEqual(cluster.demand({"containers": [container(text)]}), count, text)
        n = node()
        n["metadata"]["labels"] = {GPU + ".count": "unknown"}
        self.assertEqual(inventory(n, [], [])["total"], 2)

    def test_do_not_double_count(self):
        c = container(2)
        c["resources"]["requests"] = {GPU: "2"}
        self.assertEqual(cluster.demand({"containers": [c], "initContainers": [container(1)]}), 2)

    def test_non_schedulable(self):
        for spec in (
            {"unschedulable": True},
            {"taints": [{"key": "dedicated", "effect": "NoSchedule"}]},
        ):
            n = node()
            n["spec"] = spec
            self.assertEqual(inventory(n, [], [])["free"], 0)
        n = node()
        n["status"]["conditions"][0]["status"] = "False"
        self.assertFalse(inventory(n, [], [])["ready"])
        self.assertEqual(inventory(n, [], [])["free"], 0)

    def test_gpu_taint_does_not_hide_capacity(self):
        n = node()
        n["spec"] = {"taints": [{"key": GPU, "value": "present", "effect": "NoSchedule"}]}
        row = inventory(n, [], [])
        self.assertEqual((row["free"], row["reason"]), (2, ""))
        self.assertEqual(row["taints"], ["nvidia.com/gpu=present:NoSchedule"])

    def test_tolerate_by_key_or_value(self):
        n = node()
        n["spec"] = {
            "taints": [
                {"key": GPU, "effect": "NoSchedule"},
                {"key": "team", "value": "a", "effect": "NoExecute"},
                {"key": "spare", "effect": "PreferNoSchedule"},
            ]
        }
        for given, free in (([], 0), (["team"], 2), (["team=a"], 2), (["team=b"], 0)):
            row = inventory(n, [], [], given)
            self.assertEqual(row["free"], free, given)
            self.assertEqual(row["reason"], "" if free else "Tainted")
            self.assertEqual(row["taints"], ["nvidia.com/gpu:NoSchedule", "team=a:NoExecute"])

    def test_missing_telemetry(self):
        row = inventory(node(), [{"pod": "ml/train", "count": 1}], [])
        self.assertEqual(row["free"], 1)
        self.assertFalse(row["verified"])

    def test_mismatch_and_conflict(self):
        for pod, conflict in (("else/train", False), ("ml/train", True)):
            devices = [{"id": 0, "pod": pod, "conflict": conflict}, {"id": 1, "pod": ""}]
            row = inventory(node(), [{"pod": "ml/train", "count": 1}], devices)
            self.assertFalse(row["verified"])
            self.assertTrue(all(d["state"] == "unknown" for d in row["devices"]))

    def test_zero_util_stays_allocated(self):
        devices = [{"id": 0, "pod": "", "util": 0}, {"id": 1, "pod": "ml/train", "util": 0}]
        row = inventory(node(), [{"pod": "ml/train", "count": 1}], devices)
        self.assertTrue(row["verified"])
        self.assertEqual(row["free"], 1)
        self.assertFalse(row["devices"][0]["idle"])
        self.assertTrue(row["devices"][1]["idle"])

    def test_collect_over_mock_api(self):
        pod = {
            "metadata": {"namespace": "ml", "name": "train", "labels": {"username": "sam"}},
            "spec": {"containers": [container(1)], "nodeName": "worker"},
        }
        finished = {**pod, "status": {"phase": "Succeeded"}}
        waiting = {**pod, "spec": {"containers": [container(2)]}}
        exporter = {
            "metadata": {"namespace": "observability", "name": "nvidia-dcgm-exporter-a"},
            "spec": {"containers": [], "nodeName": "worker"},
            "status": {"phase": "Running"},
        }
        dead = node()
        dead["metadata"]["name"] = "dead"
        dead["status"]["conditions"][0]["status"] = "Unknown"
        lost = {
            **exporter,
            "metadata": {"namespace": "observability", "name": "nvidia-dcgm-exporter-b"},
            "spec": {"containers": [], "nodeName": "dead"},
        }
        opts = SimpleNamespace(
            context="research",
            audit_log=None,
            no_metrics=False,
            exporter_namespace="observability",
            exporter_port=9400,
            tolerate=[],
            user_keys=["username"],
        )

        listed, fetched = [], {}

        def read(ctx, path, timeout=45):
            self.assertEqual(ctx, "research")
            listed.append(path.partition("?")[0])
            if path.startswith("/api/v1/nodes?"):
                return json.dumps({"items": [node(), dead]})
            return json.dumps({"items": [finished, waiting, pod, exporter, lost]})

        def fetch(address, path, timeout):
            self.assertEqual(address, "gateway")
            fetched[path] = timeout
            # NODE_NAME is unset here, so the exporter reports its own pod name.
            host = 'Hostname="nvidia-dcgm-exporter-a"'
            return (
                f'DCGM_FI_DEV_GPU_UTIL{{gpu="0",{host},pod="train",namespace="ml"}} 99\n'
                f'DCGM_FI_DEV_GPU_UTIL{{gpu="1",{host}}} 0'
            )

        with (
            patch.object(cluster, "read", side_effect=read),
            patch.object(cluster, "fetch", side_effect=fetch),
            patch.object(cluster, "gateway", return_value=nullcontext("gateway")),
        ):
            data = cluster.collect(opts)
            self.assertEqual(data["waiting"], 2)
            self.assertTrue(data["nodes"][0]["verified"])
            self.assertEqual(data["nodes"][0]["jobs"][0]["user"], "sam")
            # kubectl get --raw follows redirects, so it must read nothing but the lists.
            self.assertEqual(sorted(listed), ["/api/v1/nodes", "/api/v1/pods"])
            pods = "/api/v1/namespaces/observability/pods/nvidia-dcgm-exporter-"
            self.assertEqual(
                fetched, {pods + "a:9400/proxy/metrics": 15, pods + "b:9400/proxy/metrics": 3}
            )
            opts.no_metrics = True
            self.assertFalse(cluster.collect(opts)["nodes"][0]["verified"])

    def test_pagination(self):
        with patch.object(
            cluster,
            "read",
            side_effect=['{"metadata":{"continue":"t+1"},"items":[1]}', '{"items":[2]}'],
        ) as read:
            self.assertEqual(cluster.items("lab", "pods"), [1, 2])
            self.assertIn("continue=t%2B1", read.call_args.args[1])


class Exporter(unittest.TestCase):
    def test_legacy_and_bytes(self):
        raw = """DCGM_FI_DEV_GPU_UTIL{gpu="0",Hostname="worker"} 45
DCGM_FI_DEV_FB_USED{gpu="0"} 512
DCGM_FI_DEV_FB_FREE{gpu="0"} 512
DCGM_FI_DEV_FB_CAPACITY_BYTES{gpu="1"} 1.073741824e9
DCGM_FI_DEV_GPU_UTIL_RATIO{gpu="1"} 0.45
DCGM_FI_DEV_GPU_TEMP_CELSIUS{gpu="1"} NaN
DCGM_FI_DEV_GPU_UTIL_RATIO{hostname="else",gpu="2"} 0.7"""
        a, b = dcgm.parse(raw, "worker")
        self.assertEqual(a["util"], b["util"])
        self.assertEqual(a["capacity"], b["capacity"])
        self.assertEqual(a["used"], 2**29)
        self.assertNotIn("temperature", b)

    def test_accepted_host_names(self):
        n = node()
        n["metadata"]["labels"] = {"kubernetes.io/hostname": "gpu-7"}
        n["status"]["addresses"] = [{"type": "InternalIP", "address": "192.0.2.7"}]
        known = cluster.host_names(n)
        for name, count in (("worker", 1), ("GPU-7", 1), ("192.0.2.7", 1), ("other", 0)):
            raw = f'DCGM_FI_DEV_GPU_UTIL{{gpu="0",Hostname="{name}"}} 5'
            self.assertEqual(len(dcgm.parse(raw, *known)), count, name)

    def test_older_nvlink_names_are_megabytes(self):
        for name in ("NVLINK_BANDWIDTH_TOTAL", "NVLINK_THROUGHPUT_TOTAL"):
            device = dcgm.parse(f'DCGM_FI_DEV_{name}{{gpu="0"}} 14200', "worker")[0]
            self.assertEqual(device["nvlink"], 14_200_000_000)

    def test_long_line_does_not_freeze_the_parser(self):
        for rest in ("b" * 10**5, 'x="' + "b" * 10**5, 'x="' + r"\"" * 10**5):
            started = time.process_time()
            device = dcgm.parse('DCGM_FI_DEV_GPU_UTIL{gpu="0",' + rest + "} 5", "worker")[0]
            self.assertEqual(device["util"], 0.05)
            self.assertLess(time.process_time() - started, 5)

    def test_multiple_claimants(self):
        raw = "\n".join(
            'DCGM_FI_DEV_GPU_UTIL{gpu="0",namespace="lab",pod="' + p + '"} 0' for p in ["a", "b"]
        )
        self.assertTrue(dcgm.parse(raw, "worker")[0]["conflict"])
