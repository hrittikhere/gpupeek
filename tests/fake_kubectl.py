"""Stands in for kubectl in test_exporters.py. The context says how `kubectl proxy` behaves."""

import fcntl
import json
import os
import re
import signal
import socketserver
import sys
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path

NODE = {
    "metadata": {"name": "worker"},
    "spec": {},
    "status": {
        "allocatable": {"nvidia.com/gpu": "2"},
        "conditions": [{"type": "Ready", "status": "True"}],
    },
}
EXPORTER = {
    "metadata": {"namespace": "ml", "name": "dcgm-exporter-a"},
    "spec": {"nodeName": "worker", "containers": []},
    "status": {"phase": "Running"},
}
NODE_EXPORTER = {
    "metadata": {"namespace": "monitoring", "name": "node-exporter-a"},
    "spec": {"nodeName": "worker", "containers": []},
    "status": {"phase": "Running"},
}
DCGM = b'DCGM_FI_DEV_GPU_UTIL{gpu="0"} 5\nDCGM_FI_DEV_GPU_UTIL{gpu="1"} 5\n'
PORTS = (
    b'node_infiniband_state_id{device="mlx5_0",port="1"} 4\n'
    b'node_infiniband_physical_state_id{device="mlx5_0",port="1"} 5\n'
)
_, _, behaviour, *args = sys.argv
given = dict(arg.split("=", 1) for arg in args if "=" in arg)


def hang():
    Path("hanging").touch()
    time.sleep(60)


class Proxy(BaseHTTPRequestHandler):
    def do_GET(self):
        if behaviour == "hang":
            hang()
        _, key, path = self.path.partition(given["--api-prefix"])
        path = path.partition("?")[0]  # As kubectl does. test_kubectl.py checks the real one.
        allowed = key and re.search(given["--accept-paths"], path) and self.headers["Host"] == ""
        self.send_response(200 if allowed and os.environ["KUBERC"] == "off" else 403)
        self.end_headers()
        self.wfile.write(PORTS if "node-exporter" in path else DCGM)

    def log_message(self, *args):
        pass


if "proxy" not in args:
    lists = {"/api/v1/nodes": [NODE], "/api/v1/pods": [EXPORTER, NODE_EXPORTER]}
    print(json.dumps({"items": lists[args[-1].partition("?")[0]]}))
    sys.exit()

signal.alarm(120)  # A failing test must not leave this process behind
# Held until this process ends
fcntl.flock(os.open("running", os.O_CREAT | os.O_RDWR), fcntl.LOCK_SH)
with open("started", "a") as log:
    print(json.dumps(args), file=log)
if behaviour == "broken":
    sys.exit("error: not allowed here")
if behaviour == "old" and "--append-server-path" in args:
    sys.exit("Error: unknown flag: --append-server-path")
print("A wrapper script can print more than kubectl", flush=True)
time.sleep(0.2)
if behaviour == "silent":
    hang()
if "--unix-socket" in given:
    address = given["--unix-socket"]
    server = socketserver.ThreadingUnixStreamServer(address, Proxy)
else:
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Proxy)
    address = "127.0.0.1:" + str(server.server_address[1])
print("Starting to serve on", address, flush=True)
server.serve_forever()
