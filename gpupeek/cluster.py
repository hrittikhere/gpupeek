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


def metrics(context, host, meta, port):
    path = f"/api/v1/namespaces/{meta['namespace']}/pods/{meta['name']}:{port}/proxy/metrics"
    try:
        return dcgm.parse(read(context, path, 15), host)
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


def blocked(n):
    m, s, status = n["metadata"], n["spec"], n["status"]
    labels = m.get("labels", {})
    if not any(
        c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", [])
    ):
        return "Not ready"
    if m.get("deletionTimestamp") or s.get("unschedulable"):
        return "Cordoned"
    if any(t["effect"] in ("NoSchedule", "NoExecute") for t in s.get("taints", [])):
        return "Tainted"
    if (
        labels.get(GPU + ".sharing-strategy", "none") not in ("", "none")
        or labels.get(GPU + ".replicas", "1") != "1"
        or labels.get("nvidia.com/mig.config", "").startswith("all-")
        and labels.get("nvidia.com/mig.config") != "all-disabled"
    ):
        return "Shared / MIG"
    return ""


def inventory(n, assigned, devices):
    m, status = n["metadata"], n["status"]
    labels = m.get("labels", {})
    cap = int(status.get("allocatable", {}).get(GPU, 0))
    size = max(cap, int(status.get("capacity", {}).get(GPU, 0)), int(labels.get(GPU + ".count", 0)))
    reason = blocked(n)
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
                host
                and not options.no_metrics
                and host not in exports
                and exporter(p, options.exporter_namespace)
            ):
                exports[host] = pool.submit(metrics, context, host, m, options.exporter_port)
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
            rows.append(inventory(n, jobs.get(host, []), devices))
    return dict(
        time=stamp,
        cluster=context,
        waiting=waiting,
        nodes=sorted(rows, key=lambda r: (-r["free"], r["name"])),
    )
