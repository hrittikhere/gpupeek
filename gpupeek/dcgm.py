"""Normalize NVIDIA DCGM exporter Prometheus samples into per-device readings."""

import math
import re
import time

MiB = 1024**2
FIELDS = {
    "GPU_UTIL_RATIO": ("util", 1),
    "GPU_UTIL": ("util", 0.01),
    "FB_USED_BYTES": ("used", 1),
    "FB_USED": ("used", MiB),
    "FB_FREE_BYTES": ("freeBytes", 1),
    "FB_FREE": ("freeBytes", MiB),
    "FB_RESERVED_BYTES": ("reserved", 1),
    "FB_RESERVED": ("reserved", MiB),
    "FB_CAPACITY_BYTES": ("capacity", 1),
    "FB_TOTAL": ("capacity", MiB),
    "GPU_TEMP_CELSIUS": ("temperature", 1),
    "GPU_TEMP": ("temperature", 1),
    "BOARD_POWER_WATTS": ("watts", 1),
    "POWER_USAGE": ("watts", 1),
    "NVLINK_THROUGHPUT_BYTES_PER_SECOND": ("nvlink", 1),
    "NVLINK_THROUGHPUT_TOTAL": ("nvlink", 1e6),
    "NVLINK_BANDWIDTH_TOTAL": ("nvlink", 1e6),
}
# Linear even on a long line with an open quote, which anyone's pod can send.
READINGS = {name for name, _ in FIELDS.values()} - {"capacity"}  # What depends on the workload
MEMORY = {"used", "freeBytes", "reserved", "capacity"}
MODEL = re.compile(r"[\w .()/+-]{1,64}", re.ASCII)
LABELS = re.compile(r'\b(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')


# Earlier names have priority (SI units before legacy equivalents). A physical
# reading always wins over a per-pod virtual sample, regardless of line order.
BY_NAME = {"DCGM_FI_DEV_" + key: (*field, i) for i, (key, field) in enumerate(FIELDS.items())}
GPU_ID = re.compile("[0-9]{1,3}")
IDENTIFIER = re.compile(r"[A-Za-z0-9._/-]{1,128}")
WORKLOAD = re.compile(r"[A-Za-z0-9._-]{1,253}")
SAMPLE_AGE = 90


def labels(body, hosts):
    tags = {k.lower(): v for k, v in LABELS.findall(body)}
    host = tags.get("hostname", "").lower()
    if host and hosts and host not in hosts:
        return None
    if not GPU_ID.fullmatch(tags.get("gpu", "")):
        return None
    model = tags.get("modelname", "")
    model = model.replace(" ", "-") if MODEL.fullmatch(model) else ""
    uuid = tags.get("uuid", "")
    mig = bool(
        tags.get("gpu_i_id")
        or tags.get("gpu_i_profile")
        or tags.get("gpu_ci_id")
        or uuid.startswith("MIG-")
    )
    pod = tags.get("pod") or tags.get("pod_name", "")
    ns = tags.get("namespace") or tags.get("pod_namespace", "")
    uid = tags.get("pod_uid", "")
    container = tags.get("container") or tags.get("container_name", "")
    # Bad identity labels must never turn a claimed device into an empty one.
    invalid = (
        (uuid and not IDENTIFIER.fullmatch(uuid))
        or (uid and (not pod or not IDENTIFIER.fullmatch(uid)))
        or (pod and not WORKLOAD.fullmatch(pod))
        or (ns and not WORKLOAD.fullmatch(ns))
    )
    if invalid:
        pod = uuid = uid = ""
    if container and not WORKLOAD.fullmatch(container):
        container = ""
    return (
        int(tags["gpu"]),
        host,
        model,
        uuid,
        mig,
        ns + "/" + pod if pod else "",
        uid,
        container,
        invalid,
    )


def parse(raw, *hosts, now=None):
    """Normalize one exporter. Untrusted identities and stale samples cannot verify a GPU."""
    now = time.time() if now is None else now
    known = {h.lower() for h in hosts}
    # Repeated labels across metric families are common. Bound cache memory per scrape.
    cache = {}
    data, priorities = {}, {}
    reported_host = ""
    for line in raw.splitlines():
        if not line.startswith("DCGM_FI_DEV_"):
            continue
        key, _, part = line.partition("{")
        field = BY_NAME.get(key)
        if not field:
            continue
        body, _, values = part.rpartition("}")
        if body in cache:
            record = cache[body]
        else:
            record = labels(body, known)
            if len(cache) < 16 and len(body) <= 1024:
                cache[body] = record
        if record is None:
            continue
        name, factor, priority = field
        parts = values.split(maxsplit=2)
        try:
            v = float(parts[0]) * factor
        except (ValueError, IndexError):
            continue
        if not math.isfinite(v) or v < 0 or v >= 1e16 or (name == "util" and v > 1):
            continue
        idx, host, model, uuid, mig, pod, uid, container, invalid = record
        if host and not known:
            # One standalone endpoint represents one node, regardless of the user-facing alias.
            if reported_host and host != reported_host:
                return []
            reported_host = host
        dev = data.get(idx)
        if dev is None:
            data[idx] = dev = dict(id=idx, pod="")
        if invalid:
            dev["conflict"] = True
        if model:
            dev["model"] = model
        if mig:
            # Do not blend different GPU or compute instances with their parent.
            dev.update(conflict=True, mig=True)
            continue
        if uuid and dev.setdefault("uuid", uuid) != uuid:
            dev["conflict"] = dev["identityConflict"] = True
        if len(parts) > 1:
            try:
                # The requested Prometheus text representation uses Unix milliseconds.
                at = int(parts[1]) / 1000
                if not 0 <= at < 253402300800:  # Unix epoch through year 9999
                    raise ValueError
                dev["sampleAt"] = min(at, dev.get("sampleAt", at))
                if not -5 <= now - at <= SAMPLE_AGE:
                    dev["stale"] = True
            except (ValueError, OverflowError):
                dev["stale"] = True
        if pod:
            if dev["pod"] and dev["pod"] != pod:
                dev["conflict"] = True
            dev["pod"] = pod
            if uid and dev.setdefault("podUid", uid) != uid:
                dev["conflict"] = True
        if container:
            dev["container"] = container
        if pod:
            priority += len(FIELDS)
        identity = idx, name
        before = priorities.get(identity)
        if before is None or priority < before:
            priorities[identity] = priority
            dev[name] = v
        elif priority == before and dev[name] != v:
            # A higher-priority physical reading can still resolve this ambiguity.
            dev[name] = None

    by_uuid = {}
    for dev in data.values():
        uuid = dev.get("uuid")
        if uuid:
            other = by_uuid.setdefault(uuid, dev)
            if other is not dev:
                for d in (dev, other):
                    d["identityConflict"] = d["conflict"] = True
    for dev in data.values():
        clash = None in dev.values()
        if clash:
            dev["conflict"] = True
        if (
            clash
            or dev.get("stale")
            or dev.get("identityConflict")
            or (dev.get("conflict") and not dev.get("mig"))
        ):
            for field in READINGS | {"capacity", "container", "podUid"}:
                dev.pop(field, None)
            dev["pod"] = ""
            if dev.get("identityConflict"):
                dev.pop("uuid", None)
            continue
        if "capacity" not in dev and "used" in dev and "freeBytes" in dev:
            dev["capacity"] = dev["used"] + dev["freeBytes"] + dev.get("reserved", 0)
        if dev.get("capacity", 1) <= 0 or dev.get("used", 0) > dev.get("capacity", math.inf):
            dev.pop("capacity", None)
    return [data[i] for i in sorted(data)]
