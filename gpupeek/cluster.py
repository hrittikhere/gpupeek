"""Read Kubernetes through the user's kubectl. No writes or pod exec."""

import concurrent.futures as cf
import datetime as dt
import json
import subprocess
from collections import Counter
from urllib.parse import urlencode

from . import dcgm
from .identity import attribution, audit_index

GPU = "nvidia.com/gpu"


def kubectl(*args, timeout=45):
    return subprocess.run(
        ["kubectl", *args], check=True, capture_output=True, timeout=timeout + 5, encoding="utf-8"
    ).stdout


def read(context, path, timeout=45):
    return kubectl(
        "--context", context, f"--request-timeout={timeout}s", "get", "--raw", path, timeout=timeout
    )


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


def metrics(context, hosts, meta, port):
    path = f"/api/v1/namespaces/{meta['namespace']}/pods/{meta['name']}:{port}/proxy/metrics"
    try:
        # Without NODE_NAME the exporter labels samples with its own hostname, the pod name.
        return dcgm.parse(read(context, path, 15), *hosts, meta["name"])
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def request(container):
    r = container.get("resources", {})
    return max(int(r.get(k, {}).get(GPU, 0)) for k in ("limits", "requests"))


def demand(spec):
    # Restartable init containers keep running alongside later containers.
    sidecars = peak = 0
    for init in spec.get("initContainers", []):
        peak = max(peak, sidecars + request(init))
        if init.get("restartPolicy") == "Always":
            sidecars += request(init)
    return max(peak, sidecars + sum(map(request, spec["containers"]))) + int(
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
    cap = int(status.get("allocatable", {}).get(GPU, 0))
    size = max(cap, int(status.get("capacity", {}).get(GPU, 0)), int(labels.get(GPU + ".count", 0)))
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
    with cf.ThreadPoolExecutor(max_workers=12) as pool:
        a, b = [pool.submit(items, context, name) for name in ("nodes", "pods")]
        nodes, pods = a.result(), b.result()
        hosts = {n["metadata"]["name"]: host_names(n) for n in nodes}
        stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        exports, jobs = {}, {}
        audit = audit_index(options.audit_log)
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
                exports[host] = pool.submit(metrics, context, hosts[host], m, options.exporter_port)
            count = demand(s)
            if count and host:
                jobs.setdefault(host, []).append(
                    dict(
                        pod=m["namespace"] + "/" + m["name"],
                        count=count,
                        **attribution(p, audit, options.user_keys),
                    )
                )
            elif count:
                waiting += count
        rows = []
        for n in nodes:
            host = n["metadata"]["name"]
            devices = exports[host].result() if host in exports else []
            rows.append(inventory(n, jobs.get(host, []), devices, options.tolerate))
    return dict(
        time=stamp,
        cluster=context,
        waiting=waiting,
        nodes=sorted(rows, key=lambda r: (-r["free"], r["name"])),
    )
