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
import threading
import time
from collections import Counter
from pathlib import Path
from time import perf_counter
from urllib.parse import urlencode

from . import dcgm, endpoints, links, scrape
from .identity import attribution, audit_index, audit_status

GPU = "nvidia.com/gpu"
LINKS = "links"  # With a node name, the key of what a node exporter said about its ports
WAIT = 15  # Seconds for kubectl proxy to start, and for each exporter on a fast connection
MAX_REPLY = scrape.MAX_REPLY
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
    # Its errors and the questions of login helpers go straight to the terminal.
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


def items(context, resource, **query):
    query["limit"] = 2000  # Every page starts another kubectl.
    result = []
    while True:
        page = json.loads(read(context, f"/api/v1/{resource}?{urlencode(query)}"))
        result.extend(page["items"])
        query["continue"] = page.get("metadata", {}).get("continue")
        if not query["continue"]:
            return result


def exporter(pod, namespace, kind="dcgm-exporter"):
    meta = pod["metadata"]
    if namespace and meta["namespace"] != namespace:
        return False
    if pod.get("status", {}).get("phase") != "Running" or meta.get("deletionTimestamp"):
        return False
    labels = meta.get("labels", {})
    names = [meta["name"], labels.get("app", ""), labels.get("app.kubernetes.io/name", "")]
    names.extend(c["name"] for c in pod["spec"]["containers"])
    return any(kind in name for name in names)


def link_exporter(pod, options):
    """Whether to ask this pod for the InfiniBand and RoCE ports of its node."""
    if not getattr(options, "infiniband", False):
        return False
    return exporter(pod, getattr(options, "node_exporter_namespace", None), links.NAME)


def host_names(n):
    """Names an exporter on this node may report. NODE_NAME is optional in its deployment."""
    m = n["metadata"]
    addresses = [a["address"] for a in n["status"].get("addresses", [])]
    return [m["name"], m.get("labels", {}).get("kubernetes.io/hostname", ""), *addresses]


@contextlib.contextmanager
def gateway(context, port, owner):
    """Run kubectl proxy. It accepts nothing but exporter reads.

    The port is a number, or several numbers when node exporters are read as well.

    kubectl get --raw follows a redirect sent by a pod and gives its target the user's token.
    kubectl proxy hands the redirect back, and http.client does not follow it.
    """
    private = hasattr(socket, "AF_UNIX")  # Windows has to do with a loopback port
    # macOS allows 104 bytes for the path of a socket, and temporary folders can be long.
    parent = "/tmp" if private and len(os.fsencode(tempfile.gettempdir())) > 80 else None
    key = "/" + secrets.token_hex()  # Other users can reach a loopback port, but not guess this
    command = ["kubectl", "--context", context, "proxy", "--api-prefix=" + key]
    command += ["--accept-hosts=^$", "--reject-methods=^[^G]"]
    ports = "|".join(map(str, sorted({port} if isinstance(port, int) else set(port))))
    ports = f"(?:{ports})" if "|" in ports else ports
    # kubectl matches the path alone, so a query after it is neither needed nor checked here.
    command.append(rf"--accept-paths=^/api/v1/namespaces/[^/]+/pods/[^/]+:{ports}/proxy/metrics$")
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


class Gateways:
    """Keep the gateway of one refresh for the next, while a dashboard is running.

    A new connection to a distant cluster is slow until it has carried some data. Only one refresh
    uses a gateway at a time. One that may no longer work is closed, never offered again.
    """

    IDLE = 330  # Seconds. The page refreshes every five minutes at most.

    def __init__(self):
        self.lock = threading.Lock()
        self.kept = None
        self.closed = False
        self.doubtful = set()

    @staticmethod
    def answers(address):
        kind = socket.AF_UNIX if isinstance(address, str) else socket.AF_INET
        with socket.socket(kind) as probe:
            probe.settimeout(1)
            return probe.connect_ex(address) == 0

    def distrust(self, gate):
        """Do not keep this gateway. A new one reads the kubeconfig and connects again."""
        self.doubtful.add(gate)

    @contextlib.contextmanager
    def __call__(self, context, port, owner):
        wanted = context, port
        with self.lock:
            kept, self.kept = self.kept, None
        if kept:
            made_for, opened, gate, used, timer = kept
            timer.cancel()
            # Wall time also counts while a laptop sleeps, which ends connections silently.
            fresh = 0 <= time.time() - used < self.IDLE
            if made_for != wanted or not fresh or not self.answers(gate[0]):
                opened.__exit__(None, None, None)
                kept = None
        if not kept:
            opened = gateway(context, port, owner)
            gate = opened.__enter__()
        keep = False
        try:
            yield gate
            keep = gate not in self.doubtful
        finally:
            self.doubtful.discard(gate)
            with self.lock:
                keep = keep and not self.closed and self.kept is None
                if keep:
                    timer = threading.Timer(self.IDLE, self.expire, [gate])
                    timer.daemon = True
                    timer.start()
                    self.kept = wanted, opened, gate, time.time(), timer
            if not keep:
                opened.__exit__(None, None, None)

    def expire(self, gate=None):
        """Close the kept gateway, or only this one if a gate is given."""
        with self.lock:
            if not self.kept or gate not in (None, self.kept[2]):
                return
            (_, opened, _, _, timer), self.kept = self.kept, None
        timer.cancel()
        opened.__exit__(None, None, None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        with self.lock:
            self.closed = True
        self.expire()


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
            stop_if_quitting(owner)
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
    """Return the status and text of a complete reply. Pods are not trusted, so there are limits."""
    address, key = gate
    with contextlib.closing(Connection(address, timeout)) as client:
        # kubectl before 1.21 sends our Host to the server, where it can lead to another backend.
        # It fills in an empty one. A browser never sends that, so the gateway accepts no other.
        client.request("GET", key + path, headers={"Host": "", **scrape.HEADERS})
        with client.getresponse() as reply:
            return reply.status, scrape.text(reply, MAX_REPLY)


def exposition(gate, meta, port, timeout, stalled, health=None, query="", refusals=()):
    """Return what one exporter pod says, or None and a reason why there is nothing."""
    if len(stalled) > 12:
        # So many failures have one cause. Do not wait the full time for each.
        timeout = min(timeout, max(4, timeout // 4))
    pod = f"{meta['name']}:{port}"
    # Some exporters use TLS, as in the CloudWatch add-on for EKS. They answer plain HTTP with 400.
    prefer_tls = bool(health and health.tls)
    started = perf_counter()
    for tls in (prefer_tls, not prefer_tls):
        if tls != prefer_tls:
            # Protocol fallback shares the first request's deadline.
            timeout -= perf_counter() - started
            if timeout <= 0:
                return None, "No time left to retry the exporter."
        target = "https:" + pod if tls else pod
        path = f"/api/v1/namespaces/{meta['namespace']}/pods/{target}/proxy/metrics{query}"
        try:
            status, text = fetch(gate, path, timeout)
        except TimeoutError:
            if timeout >= WAIT:
                stalled.append(pod)
            return None, (
                f"No answer in {timeout:g} seconds. The connection to the cluster can be slow, "
                f"or the control plane cannot reach port {port}."
            )
        except (OSError, http.client.HTTPException, ValueError):
            return None, "The exporter sent no complete answer."
        if status == 400:
            # The exporter explains itself here. Say so in our words, never in those of a pod.
            for said, meaning in dict(refusals).items():
                if said in text:
                    return None, meaning
        if status != 400 and not (
            tls and status == 503 and "error trying to reach service" in text
        ):
            break
    if status == 200:
        if health is not None and meta.get("uid"):
            health.tls = tls
        return text, ""
    # The API server explains itself in these two cases. Never repeat what a pod says. Any other
    # status can come from the pod, the API server or kubectl proxy.
    if "pods/proxy" in text:
        return None, f"This account cannot get pods/proxy in namespace {meta['namespace']}."
    if "error trying to reach service" in text:
        return None, f"The control plane got no valid answer from port {port} of the exporter."
    return None, f"Reading the exporter failed with HTTP {status}."


def metrics(gate, hosts, meta, port, timeout, stalled, health=None):
    """Return the devices of one node, or a reason why there are none."""
    text, why = exposition(gate, meta, port, timeout, stalled, health)
    if text is None:
        return [], why
    # Without NODE_NAME the exporter labels samples with its own hostname, the pod name.
    devices = dcgm.parse(text, *hosts, meta["name"])
    return devices, "" if devices else "The exporter has no GPU readings for this node."


def port_states(gate, meta, port, timeout, stalled, health=None):
    """Return the InfiniBand and RoCE ports of one node, or a reason why there are none."""
    text, why = exposition(
        gate, meta, port, timeout, stalled, health, links.QUERY, links.REFUSALS
    )
    if text is None:
        return [], why
    ports = links.parse(text)
    return ports, "" if ports else links.ABSENT


def patience(seconds):
    """Return the time limit for an exporter, given how long the lists took on this connection."""
    return min(30, max(WAIT, round(3 * seconds)))


def stop_if_quitting(owner):
    """End this thread without a message once GPUpeek shuts its thread pools down."""
    try:
        owner.submit(int)
    except RuntimeError:
        sys.exit()


def telemetry(owner, context, port, exports, found, wired=None, gateways=None):
    """Prioritize healthy exporters, keyed by context, exporter UID and port.

    wired names the node exporters to ask for port states, as (LINKS, host).
    """
    wired = wired or {}
    targets = {**exports, **wired}
    try:
        ports = {port, *(target[2] for target in wired.values())}
        opener = gateways or gateway
        with opener(context, port if len(ports) == 1 else ports, owner) as gate:
            # Silent node exporters say nothing about DCGM exporters, and the other way round.
            stalled, unwired = [], []
            keys = {
                name: (context, name, meta["namespace"], meta["name"], meta.get("uid"), port)
                for name, (_, meta, port, _) in targets.items()
            }

            def answer(host, timeout, health):
                hosts, meta, port, limit = exports[host]
                return metrics(gate, hosts, meta, port, min(limit, timeout), stalled, health)

            def state(name, timeout, health):
                _, meta, port, limit = wired[name]
                return port_states(gate, meta, port, min(limit, timeout), unwired, health)

            def quitting():
                stop_if_quitting(owner)

            budget = max(target[-1] for target in targets.values())
            side = None
            if wired:
                # GPU readings keep their share of the requests. Ports change far less often.
                side = threading.Thread(
                    target=scrape.parallel,
                    args=({n: keys[n] for n in wired}, found, state, budget, quitting),
                    kwargs={"workers": scrape.SIDE},
                    daemon=True,
                )
                side.start()
            if exports:
                scrape.parallel({n: keys[n] for n in exports}, found, answer, budget, quitting)
            if side:
                side.join()
            if gateways and (stalled or unwired or not any(found[n][0] for n in targets)):
                gateways.distrust(gate)
    except OSError as exc:
        print(f"No telemetry from any exporter: {exc}", file=sys.stderr)
        found.update(
            dict.fromkeys(targets, ([], "kubectl proxy did not start. The terminal shows why."))
        )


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
    if not any(
        c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])
    ):
        return "Not ready"
    if m.get("deletionTimestamp") or s.get("unschedulable"):
        return "Cordoned"
    if not all(tolerated(t, tolerate) for t in hard_taints(n)):
        return "Tainted"
    return ""


def offers(resources, *prefixes):
    return any(units(count) for key, count in resources.items() if key.startswith(prefixes))


def split(labels, cap, named, devices):
    """Whether explicit sharing or MIG evidence shows that a unit is a fraction of a GPU."""
    mig = labels.get("nvidia.com/mig.config", "")
    if (
        labels.get(GPU + ".sharing-strategy", "none") not in ("", "none")
        or labels.get(GPU + ".replicas", "1") != "1"
        or (mig.startswith("all-") and mig != "all-disabled")
        or "-MIG-" in labels.get(GPU + ".product", "")
        or "cloud.google.com/gke-gpu-partition-size" in labels
        or "cloud.google.com/gke-gpu-sharing-strategy" in labels
    ):
        return True
    if not cap:
        return named
    # With mixed MIG resources, DCGM can report MIG slices alongside dedicated GPUs.
    whole = sum(not d.get("mig") for d in devices)
    return whole < len(devices) and not named and cap > whole


def inventory(n, assigned, devices, tolerate=(), note=""):
    m, status = n["metadata"], n["status"]
    labels = m.get("labels", {})
    offered, installed = (status.get(k, {}) for k in ("allocatable", "capacity"))
    cap, capacity = (units(resources.get(GPU, 0)) for resources in (offered, installed))
    wanted = {j["pod"]: j["count"] for j in assigned}
    busy = sum(wanted.values())
    # With the mixed MIG strategy, the label also counts the GPUs that are split.
    mixed = offers(installed, "nvidia.com/mig-")
    physical = units(labels.get(GPU + ".count", 0))
    size = max(cap, capacity, 0 if mixed else physical, busy)
    named = offers(offered, GPU + ".shared", "nvidia.com/mig-")
    shared = split(labels, cap, named, devices)
    whole = sum(not d.get("mig") for d in devices)
    discrepancy = ""
    if 0 < physical < cap:
        discrepancy = f"Kubernetes offers {cap} GPU units. The GPU count label reports {physical}."
    # A large gap also warrants caution without a label. A small gap can be a missing DCGM sample.
    elif not shared and devices and cap > max(whole, physical) and cap >= 2 * whole:
        discrepancy = f"Kubernetes offers {cap} GPU units. DCGM reports {whole} whole GPUs."
    # The kubelet reports 0 a few minutes after it has lost the device plugin.
    present = GPU in installed or labels.get(GPU + ".present") == "true"
    gpus = size or shared or devices or present
    reason = blocked(n, tolerate)
    if not reason and shared:
        reason = "Shared / MIG"
    elif not reason and discrepancy:
        reason = "GPU count discrepancy"
    elif not reason and not cap:
        reason = "No allocatable GPUs" if gpus else "No GPUs"
    free = 0 if reason else max(0, cap - busy)
    model = labels.get(GPU + ".product") or next(
        (d["model"] for d in devices if d.get("model")), ""
    )
    model = model or ("NVIDIA GPU" if gpus else "CPU only")
    # A reservation is a count. Only show indices when the exporter agrees on the pod.
    mapped = Counter(d["pod"] for d in devices if d["pod"])
    uids = {j["pod"]: j.get("uid") for j in assigned}
    for d in devices:
        if d.get("podUid") and uids.get(d["pod"]) and d["podUid"] != uids[d["pod"]]:
            d["stale"] = True
            for field in dcgm.READINGS:
                d.pop(field, None)
    if shared:
        shared_note = "GPUpeek does not assign MIG slices or time-sliced GPUs to pods."
        note = " ".join(filter(None, (shared_note, discrepancy, note)))
    elif discrepancy:
        note = " ".join(filter(None, (discrepancy, note)))
    elif any(d.get("stale") for d in devices):
        note = "DCGM supplied an old or invalid sample time or a different pod UID."
    elif any(d.get("identityConflict") for d in devices):
        note = "DCGM reports conflicting GPU UUIDs or device indices."
    elif any(d.get("conflict") for d in devices):
        note = "DCGM names several pods or slices for one GPU, or reports conflicting readings."
    elif devices and len(devices) != size:
        note = f"DCGM and Kubernetes count different numbers of GPUs: {len(devices)} and {size}."
    known = bool(size and devices and not note)
    recent = {j["pod"] for j in assigned if j.get("recent")}
    verified = known and not recent and mapped == wanted
    if known and not mapped and wanted.keys() - recent:
        note = "The exporter names no pods here. Check that its Kubernetes pod mapping is on."
    elif known and mapped != wanted:
        note = "DCGM and Kubernetes name different pods. This is normal while a pod starts or ends."
    elif known and recent:
        note = "Device assignments are provisional while a recently started pod settles."
    for d in devices:
        # While pods change, an old reading can name an earlier pod with the same name.
        ambiguous = d["pod"] in recent
        if known and not ambiguous and d["pod"] and mapped[d["pod"]] == wanted.get(d["pod"]):
            d["state"] = "allocated"
        elif verified:
            # When a GPU is not allocatable, nothing here says which one it is.
            d["state"] = "free" if not reason and free == size - busy else "held"
        else:
            d.update(state="unknown", pod="")
            for field in ("container", "podUid"):
                d.pop(field, None)
        if ambiguous:
            for field in dcgm.READINGS:
                d.pop(field, None)
        d["idle"] = d["state"] == "allocated" and d.get("util") == 0
    return dict(
        name=m["name"],
        model=model.replace("NVIDIA-", "NVIDIA "),
        ready=reason != "Not ready",
        reason=reason,
        shared=shared,
        uncertain=bool(discrepancy),
        provisional=bool(recent),
        taints=[taint_text(t) for t in hard_taints(n)],
        total=size,
        capacity=capacity,
        allocatable=cap,
        allocated=busy,
        free=free,
        jobs=assigned,
        devices=devices,
        verified=verified,
        telemetry=note if gpus else "",
        **({"physical": physical} if physical else {}),
    )


def just_started(pod, now):
    """Exporters repeat readings for up to a minute, so these can still be about another pod."""
    start = pod.get("status", {}).get("startTime")
    if not start:
        return True
    try:
        started = dt.datetime.fromisoformat(start.replace("Z", "+00:00"))
    except ValueError:
        return True
    return started.tzinfo is None or now - started < dt.timedelta(minutes=1)


def collect(options):
    """Yield the scheduler counts as soon as they are known, and then what the exporters add.

    Readings before the last one have a number in `partial`, and `pending` on unfinished nodes.
    """
    if getattr(options, "endpoints", None):
        yield from endpoints.collect(options)
        return
    context, namespace = options.context, options.exporter_namespace
    with cf.ThreadPoolExecutor(max_workers=2) as pool:
        # Finished pods hold nothing, and a cluster can keep thousands of them.
        live = {"fieldSelector": "status.phase!=Succeeded,status.phase!=Failed"}
        started = time.monotonic()
        if getattr(options, "inventory", None):
            nodes, pods = options.inventory()
        else:
            a = pool.submit(items, context, "nodes")
            b = pool.submit(items, context, "pods", **live)
            nodes, pods = a.result(), b.result()
        wait = patience(time.monotonic() - started)
        hosts = {n["metadata"]["name"]: host_names(n) for n in nodes}
        down = {n["metadata"]["name"] for n in nodes if blocked(n) == "Not ready"}
        now = dt.datetime.now(dt.timezone.utc)
        exports, jobs, cabled = {}, {}, {}
        audit, missing = audit_index(options.audit_log)
        identity = dict(audit=audit_status(missing), keys=list(options.user_keys))
        waiting = 0
        for p in pods:
            m, s = p["metadata"], p["spec"]
            host = s.get("nodeName")
            if (
                host in hosts
                and not options.no_metrics
                and host not in exports
                and exporter(p, namespace)
            ):
                # A dead node keeps its exporter pod in phase Running, so do not wait long for it.
                limit = 3 if host in down else wait
                exports[host] = (hosts[host], m, options.exporter_port, limit)
            if host in hosts and host not in cabled and link_exporter(p, options):
                limit = 3 if host in down else wait
                cabled[host] = (hosts[host], m, options.node_exporter_port, limit)
            count = demand(s)
            if count and host:
                job = dict(pod=m["namespace"] + "/" + m["name"], count=count, uid=m.get("uid"))
                job.update(attribution(p, audit, options.user_keys, missing))
                job["started"] = p.get("status", {}).get("startTime")
                if just_started(p, now):
                    job["recent"] = True
                jobs.setdefault(host, []).append(job)
            elif count:
                waiting += count
        absent = "No running DCGM exporter pod was found here."
        if options.no_metrics:
            absent = "Device telemetry is off."
        elif namespace:
            absent = f"No running DCGM exporter pod was found in namespace {namespace}."

        found = scrape.Results(options)
        by_name = {n["metadata"]["name"]: n for n in nodes}
        rows = {}
        for host, n in by_name.items():
            pending = host in exports
            rows[host] = inventory(
                n, jobs.get(host, []), [], options.tolerate, "" if pending else absent
            )
            if pending:
                rows[host]["pending"] = True
        # Ports matter where the GPUs are. A large cluster has many more nodes than that.
        wired = {
            (LINKS, host): target
            for host, target in cabled.items()
            if rows[host]["model"] != "CPU only"
        }

        def ports(host):
            key = LINKS, host
            return links.field(found.get(key), found.read_at.get(key))

        for _, host in wired:
            rows[host]["links"] = ports(host)
        if getattr(options, "infiniband", False):
            where = getattr(options, "node_exporter_namespace", None)
            where = f"in namespace {where}" if where else "here"
            unread = links.field(([], f"No running node exporter pod was found {where}."))
            for host, row in rows.items():
                if row["model"] != "CPU only":
                    row.setdefault("links", unread)

        if exports or wired:
            args = (wired,) if wired else ()
            kept = getattr(options, "gateways", None)
            extra = {"gateways": kept} if kept else {}
            port = options.exporter_port
            reads = pool.submit(telemetry, pool, context, port, exports, found, *args, **extra)
            updates = scrape.updates(reads, {**exports, **wired}, found)
        else:
            updates = [(None, ())]
        for partial, changed in updates:
            # Reuse unchanged rows across progress batches. A row is never modified after publication.
            for name in changed:
                if name in wired:
                    # The devices of this row were classified once. Only its ports are new.
                    rows[name[1]] = dict(rows[name[1]], links=ports(name[1]))
                    continue
                devices, note = found[name]
                row = inventory(by_name[name], jobs.get(name, []), devices, options.tolerate, note)
                if name in found.read_at:
                    row["readAt"] = found.read_at[name]
                if (LINKS, name) in wired:
                    row["links"] = ports(name)
                elif "links" in rows[name]:
                    row["links"] = rows[name]["links"]
                rows[name] = row
            shown = rows.values()
            if wired and not partial:
                shown = links.compared(shown)  # Every node has answered or run out of time.
            yield dict(
                time=now.isoformat(timespec="seconds"),
                cluster=context,
                waiting=waiting,
                identity=identity,
                nodes=sorted(shown, key=lambda r: (-r["free"], not r["total"], r["name"])),
                **({"partial": partial} if partial else {}),
            )
