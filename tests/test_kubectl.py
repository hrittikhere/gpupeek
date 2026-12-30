"""Read a small stand-in for the API server with the real kubectl, if there is one."""

import json
import os
import shutil
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs

from gpupeek import cluster
from gpupeek.server import Server

METRICS = "/api/v1/namespaces/ml/pods/dcgm-exporter-{}:9400/proxy/metrics"
PORTS = "/api/v1/namespaces/monitoring/pods/node-exporter-{}:9100/proxy/metrics"


def node(name):
    ready = [{"type": "Ready", "status": "True"}]
    status = {"allocatable": {cluster.GPU: "2"}, "conditions": ready}
    return {"metadata": {"name": name}, "spec": {}, "status": status}


def exporter(name, namespace="ml", kind="dcgm-exporter-"):
    return {
        "metadata": {"namespace": namespace, "name": kind + name},
        "spec": {"nodeName": name, "containers": []},
        "status": {"phase": "Running"},
    }


@unittest.skipUnless(shutil.which("kubectl"), "kubectl is not installed")
class RealKubectl(unittest.TestCase):
    def setUp(self):
        self.asked = asked = []
        self.queries = queries = []
        self.wired = wired = []  # Not empty once the nodes have node exporters as well

        class Api(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                asked.append(self.path.partition("?")[0])
                path = asked[-1].removeprefix("/project/x")
                code, body = (
                    200,
                    b'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 5\nDCGM_FI_DEV_GPU_UTIL{gpu="1"} 5\n',
                )
                if path == "/api/v1/nodes":
                    body = json.dumps({"items": [node("honest"), node("hostile")]}).encode()
                elif path == "/api/v1/pods":
                    pods = [exporter("honest"), exporter("hostile")]
                    if wired:
                        pods += [exporter(n, "monitoring", "node-exporter-") for n in wired]
                    body = json.dumps({"items": pods}).encode()
                elif path == METRICS.format("hostile"):
                    code, body = 302, b""
                elif "node-exporter" in path:
                    queries.append(self.path.partition("?")[2])
                    place = '{device="mlx5_0",port="1"}'
                    body = (
                        f"node_infiniband_state_id{place} 4\n"
                        f"node_infiniband_physical_state_id{place} 5\n"
                    ).encode()
                self.send_response(code)
                self.send_header("Location", "/stolen")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = Server(("127.0.0.1", 0), Api)
        server.handle_error = lambda *_: None  # kubectl is ended with its connections open.
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.shutdown)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.address = f"http://127.0.0.1:{server.server_port}"
        self.connect(self.address)
        home = {"HOME": str(self.home), "USERPROFILE": str(self.home), "NO_PROXY": "127.0.0.1"}
        change = patch.dict(os.environ, KUBECONFIG=str(self.home / "config"), **home)
        change.start()
        self.addCleanup(change.stop)

    def connect(self, address):
        config = {
            "apiVersion": "v1",
            "kind": "Config",
            "clusters": [{"name": "lab", "cluster": {"server": address}}],
            "contexts": [{"name": "lab", "context": {"cluster": "lab", "user": ""}}],
        }
        (self.home / "config").write_text(json.dumps(config))

    def collect(self, **changes):
        options = SimpleNamespace(
            context="lab",
            audit_log=None,
            no_metrics=False,
            exporter_namespace="ml",
            exporter_port=9400,
            tolerate=[],
            user_keys=[],
            **changes,
        )
        *_, reading = cluster.collect(options)
        return {n["name"]: n for n in reading["nodes"]}

    def test_redirect_is_not_followed(self):
        nodes = self.collect()
        self.assertTrue(nodes["honest"]["verified"], nodes["honest"]["telemetry"])
        self.assertIn("HTTP 302", nodes["hostile"]["telemetry"])
        paths = ["/api/v1/nodes", "/api/v1/pods", *map(METRICS.format, ("honest", "hostile"))]
        self.assertEqual(sorted(self.asked), sorted(paths))

    def test_node_exporter_is_asked_for_one_collector(self):
        """kubectl proxy accepts a path whatever query follows it, and passes the query on."""
        self.wired.extend(("honest", "hostile"))
        nodes = self.collect(
            infiniband=True, node_exporter_namespace="monitoring", node_exporter_port=9100
        )
        self.assertTrue(nodes["honest"]["verified"], nodes["honest"]["telemetry"])
        self.assertIn("HTTP 302", nodes["hostile"]["telemetry"])
        for name in ("honest", "hostile"):
            link = nodes[name]["links"]
            self.assertEqual([(p["device"], p["up"]) for p in link["ports"]], [("mlx5_0", True)])
            self.assertEqual(link["note"], "")
        self.assertEqual(list(map(parse_qs, self.queries)), [{"collect[]": ["infiniband"]}] * 2)
        paths = [PORTS.format(name) for name in ("honest", "hostile")]
        self.assertEqual(sorted(p for p in self.asked if "node-exporter" in p), paths)

    def test_server_url_with_a_path(self):
        version = json.loads(cluster.kubectl("version", "--client", "--output=json"))
        if int(version["clientVersion"]["minor"].rstrip("+")) < 34:
            self.skipTest("This kubectl leaves the path out of the lists")
        self.connect(self.address + "/project/x")
        self.assertTrue(self.collect()["honest"]["verified"])
        self.assertEqual([p for p in self.asked if not p.startswith("/project/x/api/")], [])

    def test_saved_defaults_do_no_harm(self):
        """Since version 1.34 kubectl adds these to the flags that a command does not have."""
        saved = {"get": {"output": "wide", "selector": "a=b"}, "proxy": {"port": "9001"}}
        defaults = [
            {"command": command, "options": [{"name": k, "default": v} for k, v in values.items()]}
            for command, values in saved.items()
        ]
        folder = self.home / ".kube"
        folder.mkdir()
        header = {"apiVersion": "kubectl.config.k8s.io/v1beta1", "kind": "Preference"}
        (folder / "kuberc").write_text(json.dumps({**header, "defaults": defaults}))
        nodes = self.collect()
        self.assertTrue(nodes["honest"]["verified"], nodes["honest"]["telemetry"])
