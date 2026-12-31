import datetime as dt
import json
import threading
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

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

    def test_slices_are_not_free_gpus(self):
        mig = {"nvidia.com/mig-1g.10gb": "14"}
        slice_ = {"conflict": True, "mig": True}
        for name, labels, offered, devices, shared in (
            ("no label", {}, {GPU: "2"}, [], False),
            ("replicas", {GPU + ".replicas": "4"}, {GPU: "8"}, [], True),
            ("strategy", {GPU + ".sharing-strategy": "time-slicing"}, {GPU: "8"}, [], True),
            ("not shared", {GPU + ".sharing-strategy": "none"}, {GPU: "2"}, [], False),
            ("MIG config", {"nvidia.com/mig.config": "all-1g.10gb"}, {GPU: "14"}, [], True),
            ("MIG off", {"nvidia.com/mig.config": "all-disabled"}, {GPU: "2"}, [], False),
            ("MIG product", {GPU + ".product": "A100-MIG-1g.10gb"}, {GPU: "14"}, [], True),
            ("GKE MIG", {"cloud.google.com/gke-gpu-partition-size": "1g"}, {GPU: "7"}, [], True),
            ("GKE", {"cloud.google.com/gke-gpu-sharing-strategy": "mps"}, {GPU: "7"}, [], True),
            ("only slices", {}, mig, [], True),
            ("DCGM sees slices", {}, {GPU: "14"}, [slice_, slice_], True),
            ("two whole, two split", {}, {GPU: "2", **mig}, [{}, {}, slice_, slice_], False),
            ("one of four missing in DCGM", {}, {GPU: "4", **mig}, [{}] * 3 + [slice_], False),
            ("incomplete exporter", {GPU + ".count": "8"}, {GPU: "8"}, [{}, {}], False),
            ("one GPU missing in DCGM", {}, {GPU: "8"}, [{}] * 7, False),
        ):
            n = node()
            n["metadata"]["labels"] = labels
            n["status"]["allocatable"] = offered
            devices = [{"id": i, "pod": "", **d} for i, d in enumerate(devices)]
            row = inventory(n, [], devices)
            count = int(offered.get(GPU, 0))
            self.assertEqual(row["free"], 0 if shared else count, name)
            self.assertEqual(row["reason"], "Shared / MIG" if shared else "", name)
            self.assertEqual(row["shared"], shared, name)
            self.assertEqual(row["model"] == "CPU only", False, name)
            n["spec"] = {"unschedulable": True}  # Its slices still are not whole GPUs.
            row = inventory(n, [], devices)
            self.assertEqual((row["reason"], row["shared"]), ("Cordoned", shared), name)

    def test_count_discrepancy_outlives_exporter_failure(self):
        n = node()
        n["metadata"]["labels"] = {GPU + ".count": "4"}
        n["status"].update(capacity={GPU: "32"}, allocatable={GPU: "32"})
        for count, note in ((0, ""), (4, ""), (0, "No answer."), (4, ""), (32, "")):
            with self.subTest(count=count, note=note):
                devices = [{"id": i, "pod": ""} for i in range(count)]
                row = inventory(n, [], devices, note=note)
                self.assertEqual((row["free"], row["total"], row["physical"]), (0, 32, 4))
                self.assertEqual((row["allocatable"], row["capacity"]), (32, 32))
                self.assertEqual(row["reason"], "GPU count discrepancy")
                self.assertIn("The GPU count label reports 4", row["telemetry"])
                self.assertIn(note, row["telemetry"])
                self.assertTrue(row["uncertain"])
                self.assertFalse(row["shared"])
                self.assertFalse(row["verified"])
        n["metadata"]["labels"][GPU + ".sharing-strategy"] = "time-slicing"
        row = inventory(n, [], [])
        self.assertTrue(row["uncertain"])
        self.assertTrue(row["shared"])

    def test_dcgm_only_count_discrepancy_is_not_sharing_evidence(self):
        n = node()
        n["status"]["allocatable"] = {GPU: "32", "nvidia.com/mig-1g.10gb": "4"}
        devices = [{"id": i, "pod": "", "mig": i >= 4} for i in range(8)]
        row = inventory(n, [], devices)
        self.assertTrue(row["uncertain"])
        self.assertIn("DCGM reports 4 whole GPUs", row["telemetry"])
        self.assertEqual((row["free"], row["shared"], row["verified"]), (0, False, False))

    def test_mixed_node_counts_its_whole_gpus(self):
        """Feature discovery counts split GPUs too, so its label is no sign of a failed GPU."""
        n = node()
        n["metadata"]["labels"] = {GPU + ".count": "4"}
        n["status"]["allocatable"] = {GPU: "2", "nvidia.com/mig-1g.10gb": "14"}
        n["status"]["capacity"] = n["status"]["allocatable"]
        slice_ = {"pod": "", "conflict": True, "mig": True}
        devices = [
            {"id": 0, "pod": ""},
            {"id": 1, "pod": ""},
            {"id": 2, **slice_},
            {"id": 3, **slice_},
        ]
        for seen, text in (([], ""), (devices, "several pods or slices")):
            row = inventory(n, [], seen)
            self.assertEqual((row["free"], row["total"], row["shared"]), (2, 2, False))
            self.assertIn(text, row["telemetry"])

    def test_gpus_without_a_device_plugin(self):
        """The kubelet reports 0 some minutes after the plugin has stopped."""
        job = [{"pod": "ml/train", "count": 2}]
        for counts, labels, jobs, total, reason in (
            ({GPU: "0"}, {}, job, 2, "No allocatable GPUs"),
            ({GPU: "0"}, {GPU + ".count": "8"}, job, 8, "No allocatable GPUs"),
            ({GPU: "0"}, {}, [], 0, "No allocatable GPUs"),
            ({}, {GPU + ".present": "true"}, [], 0, "No allocatable GPUs"),
            ({}, {}, [], 0, "No GPUs"),
        ):
            n = node()
            n["metadata"]["labels"] = labels
            n["status"].update(capacity=counts, allocatable=counts)
            row = inventory(n, jobs, [])
            self.assertEqual((row["total"], row["free"], row["reason"]), (total, 0, reason))
            self.assertEqual(row["model"] == "CPU only", reason == "No GPUs")
        self.assertEqual(inventory(n, [], [], note="No exporter")["telemetry"], "")
        row = inventory(n, [], [{"id": 0, "pod": ""}])  # Never registered, but DCGM sees a GPU
        self.assertEqual((row["reason"], row["model"]), ("No allocatable GPUs", "NVIDIA GPU"))
        self.assertIn("different numbers of GPUs: 1 and 0", row["telemetry"])

    def test_failed_gpu_keeps_the_mapping(self):
        """Nothing says which of the unassigned devices is the failed one."""
        n = node()
        n["status"]["capacity"] = {GPU: "3"}
        for held, free, states in (
            (["ml/train", "", ""], 1, ["allocated", "held", "held"]),
            (["ml/train"] * 3, 0, ["allocated"] * 3),
        ):
            devices = [{"id": i, "pod": pod} for i, pod in enumerate(held)]
            row = inventory(n, [{"pod": "ml/train", "count": held.count("ml/train")}], devices)
            self.assertTrue(row["verified"])
            self.assertEqual((row["total"], row["free"]), (3, free))
            self.assertEqual([d["state"] for d in row["devices"]], states)

    def test_job_change_does_not_hide_other_pods(self):
        devices = [{"id": i, "pod": pod} for i, pod in enumerate(["ml/a", "ml/old", "", ""])]
        jobs = [{"pod": "ml/a", "count": 1}, {"pod": "ml/new", "count": 1}]
        n = node()
        n["status"]["allocatable"] = {GPU: "4"}
        row = inventory(n, jobs, devices)
        self.assertFalse(row["verified"])
        self.assertIn("different pods", row["telemetry"])
        self.assertEqual(
            [(d["pod"], d["state"]) for d in row["devices"]],
            [("ml/a", "allocated"), ("", "unknown"), ("", "unknown"), ("", "unknown")],
        )
        # A pod that was replaced under the same name can hold another GPU now.
        jobs[0]["recent"] = True
        devices = [{"id": i, "pod": pod} for i, pod in enumerate(["ml/a", "ml/old", "", ""])]
        states = {d["state"] for d in inventory(n, jobs, devices)["devices"]}
        self.assertEqual(states, {"unknown"})

    def test_new_pod_does_not_inherit_a_reading(self):
        now = dt.datetime.fromisoformat("2026-01-01T10:01:00+00:00")
        for start, recent in (
            (None, True),
            ("10:00", True),
            ("unknown", True),
            ("10:00:30Z", True),
            ("10:00:00Z", False),
            ("11:00:00+01:00", False),
        ):
            status = {"startTime": "2026-01-01T" + start} if start else {}
            self.assertEqual(cluster.just_started({"status": status}, now), recent)
            reading = {"used": 70 * 2**30, "util": 0, "watts": 600, "capacity": 80 * 2**30}
            job = {"pod": "ml/new", "count": 2, "recent": recent}
            devices = [{"id": i, "pod": "ml/new", **reading} for i in range(2)]
            row = inventory(node(), [job], devices)
            self.assertEqual(row["verified"], not recent)
            self.assertEqual(row["provisional"], recent)
            for d in row["devices"]:
                self.assertEqual(("used" in d, "watts" in d, d["idle"]), (not recent,) * 3)
                self.assertEqual(d.get("provisional", False), recent)
                self.assertIn("capacity", d)

    def test_recent_replacement_has_no_confirmed_free_index(self):
        job = {"pod": "ml/train", "count": 1, "uid": "replacement", "recent": True}
        for index in (0, 1):
            devices = [{"id": i, "pod": job["pod"] if i == index else ""} for i in range(2)]
            row = inventory(node(), [job], devices)
            self.assertEqual((row["allocated"], row["free"]), (1, 1))
            self.assertFalse(row["verified"])
            self.assertTrue(row["provisional"])
            self.assertIn("provisional", row["telemetry"])
            self.assertEqual(
                [(d["state"], d["pod"]) for d in row["devices"]], [("unknown", "")] * 2
            )

    def test_reason_for_missing_device_details(self):
        job = [{"pod": "ml/train", "count": 1}]
        for devices, jobs, note, text in (
            ([], [], "No exporter.", "No exporter."),
            ([{"id": i, "pod": ""} for i in range(3)], [], "", "3 and 2"),
            ([{"id": 0, "pod": "", "conflict": True}, {"id": 1, "pod": ""}], [], "", "several"),
            ([{"id": 0, "pod": ""}, {"id": 1, "pod": ""}], job, "", "names no pods"),
            (
                [{"id": 0, "pod": ""}, {"id": 1, "pod": ""}],
                [{**job[0], "recent": True}],
                "",
                "normal",
            ),
            ([{"id": 0, "pod": "ml/train"}, {"id": 1, "pod": ""}], job, "", ""),
        ):
            row = inventory(node(), jobs, devices, note=note)
            self.assertIn(text, row["telemetry"])
            self.assertEqual(row["verified"], not row["telemetry"])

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
            "metadata": {
                "namespace": "ml",
                "name": "train",
                "uid": "train-uid",
                "labels": {"username": "sam"},
            },
            "spec": {"containers": [container(1)], "nodeName": "worker"},
            "status": {"startTime": "2026-01-01T10:00:00Z"},
        }
        waiting = {**pod, "spec": {"containers": [container(2)]}}
        exporter = {
            "metadata": {"namespace": "observability", "name": "nvidia-dcgm-exporter-a"},
            "spec": {"containers": [], "nodeName": "worker"},
            "status": {"phase": "Running"},
        }
        cpu = node()
        cpu["metadata"]["name"] = "a-cpu"
        del cpu["status"]["allocatable"]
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
                return json.dumps({"items": [cpu, dead, node()]})
            # The API server leaves finished pods out.
            query = parse_qs(path.partition("?")[2])
            live = ["status.phase!=Succeeded,status.phase!=Failed"]
            self.assertEqual(query.get("fieldSelector"), live)
            return json.dumps({"items": [waiting, pod, exporter, lost]})

        def fetch(address, path, timeout):
            self.assertEqual(address, "gateway")
            fetched[path] = timeout
            # NODE_NAME is unset here, so the exporter reports its own pod name.
            host = 'Hostname="nvidia-dcgm-exporter-a"'
            return 200, (
                f'DCGM_FI_DEV_GPU_UTIL{{gpu="0",{host},pod="train",namespace="ml"}} 99\n'
                f'DCGM_FI_DEV_GPU_UTIL{{gpu="1",{host}}} 0'
            )

        with (
            patch.object(cluster, "read", side_effect=read),
            patch.object(cluster, "fetch", side_effect=fetch),
            patch.object(cluster, "gateway", return_value=nullcontext("gateway")),
        ):
            first, data = cluster.collect(opts)
            self.assertEqual(first["partial"], 1)
            self.assertNotIn("collection", first)
            self.assertGreaterEqual(data["collection"]["inventoryMs"], 0)
            stats = data["collection"]["exporters"]
            self.assertEqual(stats["budgetMs"], 15000)
            self.assertEqual(stats["targets"], 2)
            # Both replies name exporter A. Its data cannot count for B.
            self.assertEqual(stats["withDevices"], 1)
            self.assertEqual(stats["failed"], 1)
            self.assertLessEqual(stats["maxStartDelayMs"], stats["elapsedMs"])
            waits = {n["name"]: n.get("pending", False) for n in first["nodes"]}
            self.assertEqual(waits, {"worker": True, "dead": True, "a-cpu": False})
            self.assertFalse(any("pending" in n for n in data["nodes"]))
            for field in ("waiting", "cluster", "time"):
                self.assertEqual(first[field], data[field])
            for reading in (first, data):  # Free nodes first, and nodes without a GPU last
                self.assertEqual(
                    [(n["name"], n["free"], n["allocated"]) for n in reading["nodes"]],
                    [("worker", 1, 1), ("dead", 0, 0), ("a-cpu", 0, 0)],
                )
            self.assertNotIn("partial", data)
            self.assertEqual(data["waiting"], 2)
            self.assertTrue(data["nodes"][0]["verified"])
            self.assertEqual(data["nodes"][0]["jobs"][0]["user"], "sam")
            self.assertEqual(data["nodes"][0]["jobs"][0]["started"], "2026-01-01T10:00:00Z")
            self.assertEqual(data["nodes"][0]["jobs"][0]["uid"], "train-uid")
            self.assertEqual(
                data["identity"], {"audit": "Audit log not configured", "keys": ["username"]}
            )
            # kubectl get --raw follows redirects, so it must read nothing but the lists.
            self.assertEqual(sorted(listed), ["/api/v1/nodes", "/api/v1/pods"])
            pods = "/api/v1/namespaces/observability/pods/nvidia-dcgm-exporter-"
            self.assertEqual(
                fetched, {pods + "a:9400/proxy/metrics": 15, pods + "b:9400/proxy/metrics": 3}
            )
            for seconds, limit in ((10, 30), (7, 21), (1, 15), (40, 30)):  # A slow connection
                clock = iter((100, 100 + seconds))
                with patch.object(cluster, "time", Mock(monotonic=lambda: next(clock))):
                    list(cluster.collect(opts))
                self.assertEqual(sorted(fetched.values()), [3, limit])
            opts.scrape_budget = 2
            data = list(cluster.collect(opts))[-1]
            self.assertEqual(data["collection"]["exporters"]["budgetMs"], 2000)
            self.assertEqual(sorted(fetched.values()), [2, 2])
            opts.no_metrics = True
            (data,) = cluster.collect(opts)
            self.assertIsNone(data["collection"]["exporters"])
            self.assertFalse(data["nodes"][0]["verified"])
            texts = [n["telemetry"] for n in data["nodes"]]
            self.assertEqual(texts, ["Device telemetry is off."] * 2 + [""])  # No GPU, no news

    def test_readings_of_fast_exporters_do_not_wait_for_slow_ones(self):
        slow = threading.Event()
        self.addCleanup(slow.set)

        def telemetry(owner, context, port, exports, found):
            found["fast"] = [{"id": i, "pod": "", "model": "H100"} for i in range(2)], ""
            slow.wait(20)
            found["slow"] = [], "No answer."

        nodes = [node(), node()]
        for n, name in zip(nodes, ("fast", "slow")):
            n["metadata"]["name"] = name
        pods = [
            {
                "metadata": {"namespace": "gpu", "name": "dcgm-exporter-" + name},
                "spec": {"nodeName": name, "containers": []},
                "status": {"phase": "Running"},
            }
            for name in ("fast", "slow")
        ]
        options = SimpleNamespace(
            context="lab",
            audit_log=None,
            no_metrics=False,
            exporter_namespace=None,
            exporter_port=9400,
            tolerate=[],
            user_keys=[],
        )
        with (
            patch.object(
                cluster, "items", side_effect=lambda _, name, **q: [nodes, pods][name == "pods"]
            ),
            patch.object(cluster, "telemetry", side_effect=telemetry),
        ):
            readings = cluster.collect(options)
            seen = [next(readings), next(readings)]
            slow.set()
            seen.extend(readings)
        self.assertEqual([r.get("partial") for r in seen], [1, 2, None])
        for reading in seen[1:]:  # The same devices are used twice
            fast, slow_row = reading["nodes"]
            self.assertEqual((fast["verified"], fast["model"]), (True, "H100"))
            self.assertEqual("pending" in slow_row, "partial" in reading)
        self.assertEqual(slow_row["telemetry"], "No answer.")

    def test_no_node_stays_pending(self):
        pod = {
            "metadata": {"namespace": "gpu", "name": "dcgm-exporter-a"},
            "spec": {"nodeName": "worker", "containers": []},
            "status": {"phase": "Running"},
        }
        options = SimpleNamespace(
            context="lab",
            audit_log=None,
            no_metrics=False,
            exporter_namespace=None,
            exporter_port=9400,
            tolerate=[],
            user_keys=[],
        )
        with patch.object(
            cluster,
            "items",
            side_effect=lambda _, name, **q: [node()] if name == "nodes" else [pod],
        ):
            with patch.object(cluster, "telemetry"):
                *_, reading = cluster.collect(options)
            self.assertNotIn("pending", reading["nodes"][0])
            self.assertIn("could not read", reading["nodes"][0]["telemetry"])
            # A refresh without threads has not read the exporters, so it is no reading at all.
            with patch.object(cluster, "gateway", side_effect=RuntimeError("no new thread")):
                self.assertRaises(RuntimeError, list, cluster.collect(options))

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

    def test_virtual_gpu_samples_do_not_hide_the_device(self):
        """KUBERNETES_VIRTUAL_GPUS adds a sample per pod, which is zero for a whole GPU."""
        device = 'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 97'
        pod = 'DCGM_FI_DEV_GPU_UTIL{gpu="0",pod="train",namespace="ml",vgpu="0"} 0'
        for lines in ([device, pod], [pod, device]):
            (reading,) = dcgm.parse("\n".join(lines), "worker")
            self.assertEqual((reading["util"], reading["pod"]), (0.97, "ml/train"))

    def test_slice_memory_is_not_the_memory_of_the_gpu(self):
        raw = """DCGM_FI_DEV_POWER_USAGE{gpu="0"} 410
DCGM_FI_DEV_FB_USED{gpu="0",GPU_I_ID="7",GPU_I_PROFILE="1g.10gb"} 0
DCGM_FI_DEV_FB_FREE{gpu="0",GPU_I_ID="7",GPU_I_PROFILE="1g.10gb"} 9728"""
        (reading,) = dcgm.parse(raw, "worker")
        self.assertEqual((reading["watts"], reading["mig"]), (410, True))
        self.assertFalse({"used", "freeBytes", "capacity"} & set(reading))

    def test_model_without_a_product_label(self):
        raw = 'DCGM_FI_DEV_GPU_UTIL{gpu="0",modelName="NVIDIA H100 80GB HBM3"} 5'
        n = node()
        self.assertEqual(
            inventory(n, [], dcgm.parse(raw, "worker"))["model"], "NVIDIA H100-80GB-HBM3"
        )
        n["metadata"]["labels"] = {GPU + ".product": "NVIDIA-H100"}
        self.assertEqual(inventory(n, [], dcgm.parse(raw, "worker"))["model"], "NVIDIA H100")
        for text in (
            "Your session has expired: run curl",
            "x" * 65,
            "H100\u00a0now",
        ):  # Not a model
            raw = f'DCGM_FI_DEV_GPU_UTIL{{gpu="0",modelName="{text}"}} 5'
            self.assertNotIn("model", dcgm.parse(raw, "worker")[0])

    def test_odd_gpu_numbers_are_skipped(self):
        for number in ("²", "9" * 5000, "-1", "0x1", ""):
            raw = f'DCGM_FI_DEV_GPU_UTIL{{gpu="{number}"}} 5\nDCGM_FI_DEV_GPU_UTIL{{gpu="1"}} 5'
            self.assertEqual([d["id"] for d in dcgm.parse(raw, "worker")], [1])

    def test_multiple_claimants(self):
        raw = "\n".join(
            'DCGM_FI_DEV_GPU_UTIL{gpu="0",namespace="lab",pod="' + p + '"} 0' for p in ["a", "b"]
        )
        self.assertTrue(dcgm.parse(raw, "worker")[0]["conflict"])


class Fidelity(unittest.TestCase):
    @staticmethod
    def parse(*rows):
        return dcgm.parse("\n".join("DCGM_FI_DEV_" + row for row in rows), "worker", now=1000)

    def test_modern_units_win_even_when_order_changes(self):
        rows = [
            'GPU_UTIL{gpu="1"} 7',
            'GPU_UTIL_RATIO{gpu="1"} 0.81',
            'FB_USED{gpu="1"} 5',
            'FB_USED_BYTES{gpu="1"} 9',
            'POWER_USAGE{gpu="1"} 99',
            'BOARD_POWER_WATTS{gpu="1"} 300',
        ]
        for sequence in (rows, reversed(rows)):
            (device,) = self.parse(*sequence)
            self.assertEqual((device["util"], device["used"], device["watts"]), (0.81, 9, 300))

    def test_uuid_collisions_leave_no_invented_metrics(self):
        for rows in (
            ['GPU_UTIL{gpu="0",UUID="GPU-A"} 5', 'FB_USED{gpu="0",uuid="GPU-B"} 1'],
            ['GPU_UTIL{gpu="0",UUID="GPU-A"} 5', 'FB_USED{gpu="1",UUID="GPU-A"} 1'],
        ):
            for sequence in (rows, reversed(rows)):
                devices = self.parse(*sequence)
                self.assertTrue(all(d["conflict"] for d in devices))
                self.assertFalse(any("util" in d or "used" in d for d in devices))
                self.assertFalse(inventory(node(), [], devices)["verified"])

    def test_supplemental_only_readings_cannot_verify_free_or_allocated_devices(self):
        devices = self.parse('XID_ERRORS{gpu="0"} 79', 'SM_CLOCK{gpu="1"} 1500')
        row = inventory(node(), [], devices)
        self.assertFalse(row["verified"])
        self.assertEqual(row["free"], 2)
        self.assertEqual([d["state"] for d in devices], ["unknown", "unknown"])
        self.assertEqual(devices[0]["xid"], 79)
        self.assertIn("health", row["telemetry"])

        jobs = [{"pod": "ml/a", "count": 1}, {"pod": "ml/b", "count": 1}]
        rows = (
            'GPU_UTIL{gpu="0",namespace="ml",pod="a"} 0',
            'XID_ERRORS{gpu="0",namespace="ml",pod="a"} 31',
            'XID_ERRORS{gpu="1",namespace="ml",pod="b",pod_uid="b"} 79 911000',
            'GPU_UTIL{gpu="1"} 0',
        )
        for order in (rows, tuple(reversed(rows))):
            devices = self.parse(*order)
            row = inventory(node(), jobs, devices)
            self.assertFalse(row["verified"])
            self.assertEqual([d["state"] for d in devices], ["allocated", "unknown"])
            self.assertEqual([d["pod"] for d in devices], ["ml/a", ""])
            self.assertNotIn("podUid", devices[1])
            self.assertFalse(devices[1]["idle"])
            self.assertEqual(devices[1]["util"], 0)
            matched = self.parse(*order, 'FB_USED{gpu="1",namespace="ml",pod="b"} 50')
            self.assertTrue(inventory(node(), jobs, matched)["verified"])
            conflict = self.parse(*order, 'FB_USED{gpu="1",namespace="ml",pod="c"} 50')
            self.assertTrue(conflict[1]["conflict"])

    def test_stale_explicit_samples_never_verify_a_free_gpu(self):
        for timestamp, stale in (
            ("1000000", False),
            ("910000", False),
            ("909999", True),
            ("1005001", True),
            ("invalid", True),
        ):
            devices = self.parse('GPU_UTIL{gpu="0"} 0 ' + timestamp, 'GPU_UTIL{gpu="1"} 0')
            row = inventory(node(), [], devices)
            self.assertEqual(row["verified"], not stale)
            self.assertEqual("util" in devices[0], not stale)
            self.assertNotIn("sampleAt", devices[1])
            if timestamp != "invalid":
                self.assertEqual(devices[0]["sampleAt"], int(timestamp) / 1000)

    def test_exporter_identity_prevents_reused_pod_name(self):
        job = {"pod": "ml/train", "count": 1, "uid": "new"}
        for uid in ("old", "new"):
            devices = self.parse(
                'GPU_UTIL{gpu="0",pod_name="train",pod_namespace="ml",'
                f'container_name="c",pod_uid="{uid}"}} 0',
                'GPU_UTIL{gpu="1"} 0',
            )
            row = inventory(node(), [job], devices)
            self.assertEqual(row["verified"], uid == "new")
            self.assertEqual(devices[0]["idle"], uid == "new")
            if uid == "old":
                self.assertTrue(devices[0]["stale"])
                self.assertNotIn("util", devices[0])
                self.assertFalse(devices[0]["pod"])
            else:
                self.assertEqual(devices[0]["container"], "c")

    def test_duplicate_readings_and_instance_data(self):
        for field in ("GPU_I_ID", "GPU_I_PROFILE", "GPU_CI_ID"):
            devices = self.parse(
                'GPU_UTIL{gpu="0"} 2',
                f'GPU_UTIL{{gpu="0",{field}="1"}} 99',
            )
            self.assertEqual(devices[0]["util"], 0.02)
            self.assertTrue(devices[0]["mig"])
            self.assertTrue(devices[0]["conflict"])
        (device,) = self.parse('GPU_UTIL{gpu="0"} 2', 'GPU_UTIL{gpu="0"} 99')
        self.assertTrue(device["conflict"])
        self.assertNotIn("util", device)

    def test_repeated_labels_do_not_cache_values(self):
        sample = 'GPU_UTIL{gpu="0",uuid="GPU-one"} '
        a, b = [self.parse(sample + str(v))[0] for v in (10, 20)]
        self.assertEqual((a["util"], b["util"]), (0.1, 0.2))

    def test_supplied_inventory_does_not_repeat_lists(self):
        options = SimpleNamespace(
            inventory=lambda: ([node()], []),
            context="a",
            audit_log=None,
            no_metrics=True,
            exporter_namespace=None,
            user_keys=[],
            tolerate=[],
        )
        with patch.object(cluster, "items", side_effect=AssertionError):
            (reading,) = cluster.collect(options)
        self.assertEqual(reading["nodes"][0]["free"], 2)
