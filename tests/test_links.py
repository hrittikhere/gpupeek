"""InfiniBand and RoCE ports as node exporter reports them. Every name here is invented."""

import contextlib
import io
import json
import sys
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import patch

from gpupeek import cli, cluster, links, watch
from gpupeek.cluster import GPU

GBIT = 125_000_000  # Bytes per second, as node exporter converts the rate


def port(device="mlx5_0", number=1, state=4, physical=5, gbit=400, **counters):
    """The lines of node exporter for one port."""
    where = f'{{device="{device}",port="{number}"}}'
    values = {
        "state_id": state,
        "physical_state_id": physical,
        "rate_bytes_per_second": gbit * GBIT,
        "link_downed_total": 0,
        "link_error_recovery_total": 0,
        "symbol_error_total": 0,
        "port_errors_received_total": 0,
        "port_data_received_bytes_total": 7e12,  # Not a sign of health, and not kept
        **counters,
    }
    return "".join(f"node_infiniband_{name}{where} {value}\n" for name, value in values.items())


def adapter(device="mlx5_0"):
    tags = f'board_id="MT_0000000838",device="{device}",firmware_version="28.43.2026"'
    return f'node_infiniband_info{{{tags},hca_type="MT4129"}} 1\n'


def row(name, *ports, model="NVIDIA H100"):
    return dict(name=name, model=model, links=links.field((links.parse("".join(ports)), "")))


def issues(rows):
    return {r["name"]: [i["text"] for i in r.get("links", {}).get("issues", ())] for r in rows}


class Parser(unittest.TestCase):
    def test_states_rate_counters_and_adapter(self):
        raw = (
            "# HELP node_infiniband_state_id State of the InfiniBand port\n"
            + adapter()
            + port(link_downed_total=3, symbol_error_total="4.1e+01")
            + port("mlx5_1", state=1, physical=2, gbit=2.5)
            + 'node_scrape_collector_success{collector="infiniband"} 1\n'
        )
        first, second = links.parse(raw)
        self.assertEqual(
            first,
            dict(
                device="mlx5_0",
                port=1,
                state=4,
                physical=5,
                rate=50_000_000_000,
                downed=3,
                recoveries=0,
                symbolErrors=41,
                receiveErrors=0,
                adapter="MT4129",
                firmware="28.43.2026",
                up=True,
            ),
        )
        self.assertEqual((second["up"], second["rate"]), (False, 312_500_000))
        self.assertNotIn("adapter", second)  # Nothing was said about this one

    def test_a_port_that_is_up_but_not_active_is_not_up(self):
        """The cable is fine and no subnet manager has configured the port."""
        (waiting,) = links.parse(port(state=2, physical=5))
        self.assertFalse(waiting["up"])

    def test_devices_in_the_order_people_count_them(self):
        raw = "".join(port(f"mlx5_{i}", n) for i in (10, 2, 0) for n in (2, 1))
        places = [(p["device"], p["port"]) for p in links.parse(raw)]
        self.assertEqual(places, [(f"mlx5_{i}", n) for i in (0, 2, 10) for n in (1, 2)])

    def test_half_a_reading_gives_no_verdict(self):
        (half,) = links.parse('node_infiniband_state_id{device="mlx5_0",port="1"} 4\n')
        self.assertEqual(half, dict(device="mlx5_0", port=1, state=4))
        self.assertEqual(links.parse("# nothing\n"), [])

    def test_readings_that_contradict_each_other_are_unknown(self):
        (unknown,) = links.parse(port() + port(state=1))
        self.assertEqual(unknown, dict(device="mlx5_0", port=1, conflict=True))
        (same,) = links.parse(port() + port())
        self.assertTrue(same["up"])

    def test_what_a_pod_must_not_get_onto_the_page(self):
        for line in (
            'node_infiniband_state_id{device="<img src=x>",port="1"} 4',
            'node_infiniband_state_id{device="mlx5_0",port="one"} 4',
            'node_infiniband_state_id{device="mlx5_0",port="1"} NaN',
            'node_infiniband_state_id{device="mlx5_0",port="1"} -4',
            'node_infiniband_state_id{device="mlx5_0",port="1"} 1e400',
            'node_infiniband_state_id{device="mlx5_0",port="1"}',
            'node_infiniband_state_id{port="1"} 4',
            'other_infiniband_state_id{device="mlx5_0",port="1"} 4',
            'node_infiniband_state_id{device="mlx5_0",port="1",x="' + "y" * 2000 + '"} 4',
        ):
            self.assertEqual(links.parse(line), [], line)
        (named,) = links.parse(port() + adapter().replace("MT4129", "<b>MT4129</b>"))
        self.assertEqual((named.get("adapter"), named["firmware"]), (None, "28.43.2026"))

    def test_no_more_ports_than_a_node_can_have(self):
        raw = "".join(port(f"mlx5_{i}") for i in range(links.MAX_PORTS + 20))
        self.assertEqual(len(links.parse(raw)), links.MAX_PORTS)

    def test_long_line_does_not_freeze_the_parser(self):
        started = time.monotonic()
        self.assertEqual(links.parse('node_infiniband_state_id{device="' + "\\" * 200_000), [])
        self.assertLess(time.monotonic() - started, 5)


class Peers(unittest.TestCase):
    def test_a_port_that_is_down_where_the_others_have_it_up(self):
        two = [port(), port("mlx5_1")]
        rows = links.compared(
            [row("a", *two), row("b", *two), row("c", port(), port("mlx5_1", state=1, physical=2))]
        )
        self.assertEqual(
            issues(rows),
            {
                "a": [],
                "b": [],
                "c": [
                    "mlx5_1 port 1 is not active (down, polling). "
                    "It is up on 2 of 2 other nodes with this GPU model."
                ],
            },
        )
        self.assertEqual([r["links"]["peers"] for r in rows], [2, 2, 2])
        self.assertEqual(rows[2]["links"]["issues"][0]["problem"], "down")

    def test_a_port_without_a_cable_on_every_node_is_no_news(self):
        spare = port("mlx5_0", 2, state=1, physical=3)
        rows = links.compared([row(name, port(), spare) for name in "abcd"])
        self.assertEqual(set(map(tuple, issues(rows).values())), {()})

    def test_missing_slow_and_waiting_ports(self):
        full = [port(), port("mlx5_1")]
        rows = links.compared(
            [
                row("a", *full),
                row("b", *full),
                row("c", *full),
                row("gone", port()),
                row("slow", port(gbit=100), port("mlx5_1")),
                row("fast", port(gbit=800), port("mlx5_1")),
                row("waiting", port(state=2), port("mlx5_1")),
            ]
        )
        found = issues(rows)
        self.assertEqual(
            found["gone"],
            ["mlx5_1 port 1 is missing. It is up on 6 of 6 other nodes with this GPU model."],
        )
        self.assertEqual(
            found["slow"],
            ["mlx5_0 port 1 runs at 100 Gb/s. 4 of 5 other nodes run it at 400 Gb/s."],
        )
        self.assertIn("is not active (initializing, link up)", found["waiting"][0])
        self.assertEqual([found[name] for name in ("a", "b", "c", "fast")], [[]] * 4)

    def test_two_nodes_cannot_say_which_one_is_wrong(self):
        rows = links.compared([row("a", port()), row("b", port(state=1, physical=2))])
        for r in rows:
            self.assertFalse({"peers", "issues"} & r["links"].keys())

    def test_only_the_same_gpu_model_is_a_peer(self):
        down = port(state=1, physical=2)
        rows = [row(name, port()) for name in "abc"]
        rows += [row(name, down, model="NVIDIA L4") for name in "xyz"]
        rows.append(row("lone", down, model="NVIDIA T4"))
        self.assertEqual(set(map(tuple, issues(links.compared(rows)).values())), {()})

    def test_unknown_and_unread_ports_take_no_side(self):
        unread = dict(name="unread", model="NVIDIA H100", links=links.field())
        failed = dict(name="failed", model="NVIDIA H100", links=links.field(([], "No answer.")))
        plain = dict(name="plain", model="NVIDIA H100")
        unknown = row("unknown", port() + port(state=1))
        rows = [row(name, port()) for name in "abc"] + [unread, failed, plain, unknown]
        before = json.dumps(rows)
        after = links.compared(rows)
        self.assertEqual(json.dumps(rows), before)  # Published rows stay as they were
        self.assertEqual(issues(after)["unknown"], [])
        self.assertEqual([r["links"]["peers"] for r in after[:3]], [3, 3, 3])
        for i in (3, 4, 5):
            self.assertIs(after[i], rows[i])


def node(name, gpus=2):
    status = {"conditions": [{"type": "Ready", "status": "True"}]}
    if gpus:
        status["allocatable"] = {GPU: str(gpus)}
    return {"metadata": {"name": name}, "spec": {}, "status": status}


def pod(namespace, name, host):
    return {
        "metadata": {"namespace": namespace, "name": f"{name}-{host}", "uid": f"{name}-{host}"},
        "spec": {"nodeName": host, "containers": []},
        "status": {"phase": "Running"},
    }


class Collector(unittest.TestCase):
    hosts = ("a", "b", "c", "cpu")

    def options(self, **changes):
        return SimpleNamespace(
            **{
                "context": "lab",
                "audit_log": None,
                "no_metrics": False,
                "exporter_namespace": None,
                "exporter_port": 9400,
                "infiniband": True,
                "node_exporter_namespace": None,
                "node_exporter_port": 9100,
                "tolerate": [],
                "user_keys": [],
                **changes,
            }
        )

    def collect(self, options, answers=None):
        """Return every reading, the paths read from exporters and the gateway's ports."""
        nodes = [node(name, 0 if name == "cpu" else 2) for name in self.hosts]
        pods = [pod("monitoring", "prom-node-exporter", host) for host in self.hosts]
        pods += [pod("gpu", "dcgm-exporter", host) for host in self.hosts[:3]]
        fetched, opened = [], []
        listed = {"nodes": nodes, "pods": pods}

        def fetch(gate, path, timeout):
            fetched.append(path)
            if "node-exporter" not in path:
                return 200, 'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 0\nDCGM_FI_DEV_GPU_UTIL{gpu="1"} 0\n'
            host = path.partition("?")[0].split("/")[6].rpartition(":")[0][-1]
            if answers:
                return answers[host]
            return 200, port() + port("mlx5_1", state=1 if host == "c" else 4, physical=5)

        def gateway(context, ports, owner):
            opened.append(ports)
            return nullcontext("gateway")

        with (
            patch.object(cluster, "items", side_effect=lambda _, kind, **q: listed[kind]),
            patch.object(cluster, "fetch", side_effect=fetch),
            patch.object(cluster, "gateway", side_effect=gateway),
        ):
            readings = list(cluster.collect(options))
        return readings, fetched, opened

    def test_ports_of_gpu_nodes_arrive_with_the_readings(self):
        readings, fetched, opened = self.collect(self.options())
        first, last = readings[0], readings[-1]
        waits = {n["name"]: n.get("links") for n in first["nodes"]}
        self.assertEqual(waits, {**dict.fromkeys("abc", links.field()), "cpu": None})
        rows = {n["name"]: n for n in last["nodes"]}
        self.assertNotIn("links", rows["cpu"])
        for name in "abc":
            link = rows[name]["links"]
            self.assertEqual([p["device"] for p in link["ports"]], ["mlx5_0", "mlx5_1"])
            self.assertEqual((link["note"], link["peers"]), ("", 2))
            self.assertGreater(link["readAt"], 0)
            # Devices are classified once, whichever exporter answers first.
            self.assertTrue(rows[name]["verified"], rows[name]["telemetry"])
        self.assertEqual(issues(last["nodes"][:3])["c"][0][:27], "mlx5_1 port 1 is not active")
        self.assertEqual(issues(last["nodes"][:3])["a"], [])
        for reading in readings[:-1]:  # Nodes are compared when all of them have answered.
            self.assertFalse(any("issues" in n.get("links", ()) for n in reading["nodes"]))
        wired = sorted(p for p in fetched if "node-exporter" in p)
        pods = "/api/v1/namespaces/monitoring/pods/prom-node-exporter-"
        query = ":9100/proxy/metrics?collect%5B%5D=infiniband"
        self.assertEqual(wired, [pods + host + query for host in "abc"])
        self.assertEqual(len(fetched), 6)
        self.assertEqual(opened, [{9400, 9100}])

    def test_off_unless_asked_and_only_in_a_trusted_namespace(self):
        readings, fetched, opened = self.collect(self.options(infiniband=False))
        self.assertFalse(any("links" in n for r in readings for n in r["nodes"]))
        self.assertEqual((len(fetched), opened), (3, [9400]))
        readings, fetched, opened = self.collect(self.options(node_exporter_namespace="elsewhere"))
        self.assertEqual((len(fetched), opened), (3, [9400]))
        why = "No running node exporter pod was found in namespace elsewhere."
        for reading in readings:  # Also after the DCGM exporters have answered
            notes = {n["name"]: n.get("links", {}).get("note") for n in reading["nodes"]}
            self.assertEqual(notes, {**dict.fromkeys("abc", why), "cpu": None})
        readings, fetched, _ = self.collect(self.options(node_exporter_namespace="monitoring"))
        self.assertEqual(len(fetched), 6)

    def test_ports_without_gpu_readings(self):
        readings, fetched, opened = self.collect(self.options(exporter_namespace="elsewhere"))
        self.assertEqual((len(fetched), opened), (3, [{9400, 9100}]))
        self.assertEqual(readings[-1]["nodes"][0]["links"]["peers"], 2)

    def test_a_node_says_why_it_has_no_ports(self):
        refused = "Couldn't create filtered metrics handler: disabled collector: infiniband"
        answers = {
            "a": (200, 'node_scrape_collector_success{collector="infiniband"} 0\n'),
            "b": (400, refused),
            "c": (403, 'User "kim" cannot get resource "pods/proxy"'),
        }
        readings, fetched, _ = self.collect(self.options(), answers)
        notes = {n["name"]: n["links"]["note"] for n in readings[-1]["nodes"] if "links" in n}
        self.assertEqual(notes["a"], "The node exporter reports no InfiniBand or RoCE ports here.")
        self.assertEqual(notes["b"], "The node exporter has its InfiniBand collector turned off.")
        self.assertEqual(notes["c"], "This account cannot get pods/proxy in namespace monitoring.")
        self.assertNotIn("Couldn't", json.dumps(readings))  # Never the words of a pod
        self.assertEqual(len([p for p in fetched if "node-exporter-b" in p]), 1)  # No TLS retry
        self.assertFalse(any("peers" in n.get("links", ()) for n in readings[-1]["nodes"]))

    def test_a_node_exporter_with_tls_is_read_like_a_dcgm_exporter(self):
        answers = [(400, "Client sent an HTTP request to an HTTPS server."), (200, port())]
        meta = {"namespace": "monitoring", "name": "node-exporter-a"}
        with patch.object(cluster, "fetch", side_effect=answers) as fetch:
            ports, why = cluster.port_states("gate", meta, 9100, 15, [])
        self.assertEqual((len(ports), why), (1, ""))
        self.assertIn("/pods/https:node-exporter-a:9100/", fetch.call_args.args[1])

    def test_no_node_exporter_keeps_a_node_waiting(self):
        nodes = [node("a")]
        listed = {"nodes": nodes, "pods": [pod("monitoring", "node-exporter", "a")]}
        with (
            patch.object(cluster, "items", side_effect=lambda _, kind, **q: listed[kind]),
            patch.object(cluster, "telemetry"),
        ):
            *_, reading = cluster.collect(self.options())
        link = reading["nodes"][0]["links"]
        self.assertEqual((link["ports"], "pending" in link), ([], False))
        self.assertIn("could not read", link["note"])

    def test_watched_inventory_keeps_node_exporters_only_when_asked(self):
        exporter = pod("monitoring", "node-exporter", "a")
        exporter["spec"]["containers"] = [{"name": "node-exporter", "image": "unused"}]
        self.assertIsNone(watch.compact(exporter, self.options(infiniband=False)))
        kept = watch.compact(exporter, self.options())
        self.assertTrue(cluster.link_exporter(kept, self.options()))
        self.assertFalse(cluster.link_exporter(kept, self.options(node_exporter_namespace="x")))


class CommandLine(unittest.TestCase):
    def run_cli(self, *args):
        out, err, code = io.StringIO(), io.StringIO(), 0
        with (
            patch.object(sys, "argv", ["gpupeek", *args]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_demo_shows_a_lost_and_a_slow_link(self):
        code, out, _ = self.run_cli("--demo", "--once", "--infiniband")
        self.assertEqual(code, 0)
        found = issues(json.loads(out)["nodes"])
        self.assertIn("mlx5_2 port 1 is not active (down, polling)", found["worker-04"][0])
        self.assertIn("runs at 100 Gb/s", found["worker-06"][0])
        self.assertEqual(sum(map(len, found.values())), 2)
        _, plain, _ = self.run_cli("--demo", "--once")
        self.assertNotIn("links", plain)

    def test_options_that_do_not_go_together(self):
        for args, reason in (
            (["--demo", "--node-exporter-port", "9100"], "need --infiniband"),
            (["--demo", "--node-exporter-namespace", "monitoring"], "need --infiniband"),
            (["--infiniband", "--no-metrics"], "Leave out --no-metrics"),
            (["--infiniband", "--endpoint", "a=http://127.0.0.1:9/metrics"], "--endpoint cannot"),
        ):
            code, _, err = self.run_cli(*args, "--once")
            self.assertEqual(code, 2, args)
            self.assertIn(reason, err)
