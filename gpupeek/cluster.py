"""Read Kubernetes through the user's kubectl. No writes or pod exec."""

import concurrent.futures as cf
import contextlib
import datetime as dt
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path
from urllib.parse import urlencode

from . import dcgm
from .identity import attribution, audit_index

GPU = "nvidia.com/gpu"
WAIT = 15  # Seconds for kubectl proxy to start, and for each exporter
MAX_REPLY = 8 * 2**20
READY = r"Starting to serve on .*?(\d*)\n"  # From kubectl proxy. The number is a loopback port.
# Runs kubectl while GPUpeek holds the other end of a pipe. The system closes that however GPUpeek
# ends, even by kill -9. kubectl can be a wrapper script or a Windows shim, so everything it started
# has to end with it.
GUARD = """
import os, shutil, subprocess, sys, time
folder, *command = sys.argv[1:]
proxy = subprocess.Popen(command, stdout=2, start_new_session=True)  # 2 is the log
try:
    while proxy.poll() is None:
        os.write(1, b".")
        time.sleep(0.02)
except (OSError, KeyboardInterrupt):  # Ctrl-C gets here on Windows only
    if os.name == "nt":
        subprocess.call(["taskkill", "/F", "/T", "/PID", str(proxy.pid)], timeout=5)
    else:
        os.killpg(proxy.pid, 15)
    proxy.wait(5)
    shutil.rmtree(folder, ignore_errors=True)
"""
SCALE = {"": 1}
SCALE.update({unit: 1000**i for i, unit in enumerate("kMGTPE", 1)})
SCALE.update({unit + "i": 1024**i for i, unit in enumerate("KMGTPE", 1)})


def kubectl(*args, timeout=50):
    # Its errors and login prompts go straight to the terminal.
    return subprocess.run(
        ["kubectl", *args], check=True, stdout=subprocess.PIPE, timeout=timeout, encoding="utf-8"
    ).stdout


def reason(exc):
    if isinstance(exc, subprocess.CalledProcessError):
        return "See the message from kubectl above."
    return f"{type(exc).__name__}: {exc}"


def read(context, path, timeout=45):
    # Users can save defaults for these options (kubectl kuberc), and --raw rejects them.
    options = ("--output=", "--selector=", f"--request-timeout={timeout}s")
    return kubectl("--context", context, "get", *options, "--raw", path, timeout=timeout + 5)


def items(context, resource):
    base = "/api/v1/" + resource
    result = []
    token = ""
    while True:
        params = {"limit": 500}
        if token:
            params["continue"] = token
        page = json.loads(read(context, base + "?" + urlencode(params)))
        result.extend(page["items"])
        token = page.get("metadata", {}).get("continue")
        if not token:
            return result


def exporter(pod, namespace):
    meta = pod["metadata"]
    if namespace and meta["namespace"] != namespace:
        return False
    if pod.get("status", {}).get("phase") != "Running" or meta.get("deletionTimestamp"):
        return False
    labels = meta.get("labels", {})
    names = [meta["name"], labels.get("app", ""), labels.get("app.kubernetes.io/name", "")]
    names.extend(c["name"] for c in pod["spec"]["containers"])
    return any("dcgm-exporter" in name for name in names)


def host_names(n):
    """Names an exporter on this node may report. NODE_NAME is optional in its deployment."""
    m = n["metadata"]
    addresses = [a["address"] for a in n["status"].get("addresses", [])]
    return [m["name"], m.get("labels", {}).get("kubernetes.io/hostname", ""), *addresses]


@contextlib.contextmanager
def gateway(context, port, owner):
    """Run kubectl proxy for one refresh. It accepts nothing but exporter reads.

    kubectl get --raw follows a redirect sent by a pod and gives its target the user's token.
    kubectl proxy hands the redirect back, and http.client does not follow it.
    """
    private = hasattr(socket, "AF_UNIX")  # Windows has to do with a loopback port
    # macOS allows 104 bytes for the path of a socket, and temporary folders can be long.
    parent = "/tmp" if private and len(os.fsencode(tempfile.gettempdir())) > 80 else None
    key = "/" + secrets.token_hex()  # Other users can reach a loopback port, but not guess this
    command = ["kubectl", "--context", context, "proxy", "--api-prefix=" + key]
    command += ["--accept-hosts=^$", "--reject-methods=^[^G]"]
    command.append(rf"--accept-paths=^/api/v1/namespaces/[^/]+/pods/[^/]+:{port}/proxy/metrics$")
    # The server URL can have a path. kubectl before 1.23 never adds it and rejects this flag.
    for extra in (["--append-server-path"], []):
        with tempfile.TemporaryDirectory(
            prefix="gpupeek-", dir=parent, ignore_cleanup_errors=True
        ) as folder:  # Other users cannot open it
            address = os.path.join(folder, "api")
            where = "--unix-socket=" + address if private else "--port=0"
            with running([*command, where, *extra], folder, owner) as output:
                if ready := re.search(READY, output):
                    if not private:
                        address = ("127.0.0.1", int(ready[1]))
                    yield address, key
                    return
        if "unknown flag" not in output:
            break  # Without its path, the URL can lead to a server that must not get the token
    raise OSError(f"kubectl proxy did not start. {output[-200:]}".strip())


@contextlib.contextmanager
def running(command, folder, owner):
    """Run kubectl proxy and yield its output once it is ready, has ended or takes too long."""
    log = Path(folder, "log")
    with log.open("wb") as out:
        guard = subprocess.Popen(
            # Without -I, Python would import modules from the current folder.
            [sys.executable, "-I", "-c", GUARD, folder, *command],
            stdout=subprocess.PIPE,
            stderr=out,
            env={**os.environ, "KUBERC": "off"},  # The user's defaults could undo our options
            start_new_session=True,  # Ctrl-C or a closed terminal must not end it too early
        )
    with guard:
        deadline = time.monotonic() + WAIT
        while guard.poll() is None and time.monotonic() < deadline:
            owner.submit(int)  # Raises RuntimeError once GPUpeek is quitting
            if re.search(READY, log.read_text("utf-8", "replace")):
                break
            time.sleep(0.02)
        yield log.read_text("utf-8", "replace")


class Timed(socket.socket):
    """One deadline for a whole exchange, so that a slow drip cannot extend it."""

    def recv_into(self, *args):
        # Negative once the deadline has passed, which raises ValueError. Zero would mean no wait.
        self.settimeout(self.deadline - time.monotonic() or -1)
        return super().recv_into(*args)


class Connection(http.client.HTTPConnection):
    """HTTP to a gateway, whose address is the path of a socket or a (host, port) pair."""

    def __init__(self, address, timeout):
        super().__init__("localhost", timeout=timeout)
        self.address = address

    def connect(self):
        self.sock = Timed(socket.AF_UNIX if isinstance(self.address, str) else socket.AF_INET)
        self.sock.deadline = time.monotonic() + self.timeout
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.address)


def fetch(gate, path, timeout):
    """Return a complete reply with status 200. Pods are not trusted, so give up on any other."""
    address, key = gate
    with contextlib.closing(Connection(address, timeout)) as client:
        # kubectl before 1.21 sends our Host to the server, where it can lead to another backend.
        # It fills in an empty one. A browser never sends that, so the gateway accepts no other.
        client.request("GET", key + path, headers={"Host": ""})
        reply = client.getresponse()
        if reply.status != 200:
            raise ValueError(f"HTTP {reply.status}")
        body = reply.read(MAX_REPLY + 1)
        if len(body) > MAX_REPLY or reply.length:
            raise ValueError("Reply is too long or was cut off")
        return body.decode()


def metrics(gate, hosts, meta, port, timeout):
    path = f"/api/v1/namespaces/{meta['namespace']}/pods/{meta['name']}:{port}/proxy/metrics"
    try:
        # Without NODE_NAME the exporter labels samples with its own hostname, the pod name.
        return dcgm.parse(fetch(gate, path, timeout), *hosts, meta["name"])
    except (OSError, http.client.HTTPException, ValueError):
        return []


def telemetry(owner, context, port, exports):
    """Read all exporters. Run this in a thread of the pool `owner`.

    Ctrl-C interrupts only the main thread, and Python waits for pool threads before it exits, so
    the gateway is always closed. It closes before the inner pool, which ends reads in progress.
    """
    try:
        with cf.ThreadPoolExecutor(max_workers=12) as pool, gateway(context, port, owner) as gate:
            reads = {
                host: pool.submit(metrics, gate, names, meta, port, wait)
                for host, (names, meta, wait) in exports.items()
            }
            while cf.wait(reads.values(), 0.2).not_done:
                owner.submit(int)  # Raises RuntimeError once GPUpeek is quitting
            return {host: read.result() for host, read in reads.items()}
    except RuntimeError:
        return {}
    except OSError as exc:
        print(f"No telemetry from any exporter: {exc}", file=sys.stderr)
        return {}


def units(quantity):
    """Read a count as the API server stores it, such as "4", "1k", "+2Ki", "2E0" or "100e4998"."""
    text = str(quantity)
    number = text.rstrip("kKMGTPEi")
    try:
        return round(min(float(number) * SCALE[text[len(number) :]], 1e9))
    except (KeyError, ValueError):
        return 0


def request(container):
    r = container.get("resources", {})
    return max(units(r.get(k, {}).get(GPU, 0)) for k in ("limits", "requests"))


def demand(spec):
    # Restartable init containers keep running alongside later containers.
    sidecars = peak = 0
    for init in spec.get("initContainers", []):
        peak = max(peak, sidecars + request(init))
        if init.get("restartPolicy") == "Always":
            sidecars += request(init)
    return max(peak, sidecars + sum(map(request, spec["containers"]))) + units(
        spec.get("overhead", {}).get(GPU, 0)
    )


def hard_taints(n):
    return [t for t in n["spec"].get("taints", []) if t["effect"] in ("NoSchedule", "NoExecute")]


def taint_text(t):
    return t["key"] + ("=" + t["value"] if t.get("value") else "") + ":" + t["effect"]


def tolerated(t, tolerate):
    """By convention, a taint keyed by the resource name keeps a node for pods that request it."""
    return t["key"] in (GPU, *tolerate) or f"{t['key']}={t.get('value', '')}" in tolerate


def blocked(n, tolerate=()):
    m, s, status = n["metadata"], n["spec"], n["status"]
    labels = m.get("labels", {})
    if not any(
        c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])
    ):
        return "Not ready"
    if m.get("deletionTimestamp") or s.get("unschedulable"):
        return "Cordoned"
    if not all(tolerated(t, tolerate) for t in hard_taints(n)):
        return "Tainted"
    if (
        labels.get(GPU + ".sharing-strategy", "none") not in ("", "none")
        or labels.get(GPU + ".replicas", "1") != "1"
        or labels.get("nvidia.com/mig.config", "").startswith("all-")
        and labels.get("nvidia.com/mig.config") != "all-disabled"
    ):
        return "Shared / MIG"
    return ""


def inventory(n, assigned, devices, tolerate=()):
    m, status = n["metadata"], n["status"]
    labels = m.get("labels", {})
    cap = units(status.get("allocatable", {}).get(GPU, 0))
    size = max(
        cap, units(status.get("capacity", {}).get(GPU, 0)), units(labels.get(GPU + ".count", 0))
    )
    reason = blocked(n, tolerate)
    if not reason and not size:
        reason = "No GPUs"
    busy = sum(j["count"] for j in assigned)
    free = 0 if reason else max(0, cap - busy)
    # A reservation is a count. Only show indices when the exporter agrees on every pod.
    mapped = Counter(d["pod"] for d in devices if d["pod"])
    verified = bool(
        size
        and len(devices) == size == cap
        and busy <= cap
        and reason != "Shared / MIG"
        and not any(d.get("conflict") for d in devices)
        and mapped == {j["pod"]: j["count"] for j in assigned}
    )
    for d in devices:
        if not verified:
            d["state"] = "unknown"
            d["pod"] = ""
        else:
            d["state"] = "allocated" if d["pod"] else ("held" if reason else "free")
        d["idle"] = d["state"] == "allocated" and d.get("util") == 0
    return dict(
        name=m["name"],
        model=labels.get(GPU + ".product", "NVIDIA GPU" if size else "CPU only").replace(
            "NVIDIA-", "NVIDIA "
        ),
        ready=reason != "Not ready",
        reason=reason,
        taints=[taint_text(t) for t in hard_taints(n)],
        total=size,
        allocated=busy,
        free=free,
        jobs=assigned,
        devices=devices,
        verified=verified,
    )


def collect(options):
    context = options.context
    with cf.ThreadPoolExecutor(max_workers=2) as pool:
        a, b = [pool.submit(items, context, name) for name in ("nodes", "pods")]
        nodes, pods = a.result(), b.result()
        hosts = {n["metadata"]["name"]: host_names(n) for n in nodes}
        down = {n["metadata"]["name"] for n in nodes if blocked(n) == "Not ready"}
        stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        exports, jobs = {}, {}
        audit, missing = audit_index(options.audit_log)
        waiting = 0
        for p in pods:
            m, s = p["metadata"], p["spec"]
            if p.get("status", {}).get("phase") in ("Succeeded", "Failed"):
                continue
            host = s.get("nodeName")
            if (
                host in hosts
                and not options.no_metrics
                and host not in exports
                and exporter(p, options.exporter_namespace)
            ):
                # A dead node keeps its exporter pod in phase Running, so do not wait long for it.
                exports[host] = (hosts[host], m, 3 if host in down else WAIT)
            count = demand(s)
            if count and host:
                jobs.setdefault(host, []).append(
                    dict(
                        pod=m["namespace"] + "/" + m["name"],
                        count=count,
                        **attribution(p, audit, options.user_keys, missing),
                    )
                )
            elif count:
                waiting += count
        found = {}
        if exports:
            found = pool.submit(telemetry, pool, context, options.exporter_port, exports).result()
        rows = []
        for n in nodes:
            host = n["metadata"]["name"]
            devices = found.get(host, [])
            rows.append(inventory(n, jobs.get(host, []), devices, options.tolerate))
    return dict(
        time=stamp,
        cluster=context,
        waiting=waiting,
        nodes=sorted(rows, key=lambda r: (-r["free"], r["name"])),
    )
