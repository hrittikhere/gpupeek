"""Normalize NVIDIA DCGM exporter Prometheus samples into per-device readings."""

import math
import re
import time

MiB = 1024**2
NANOSECOND = 1e-9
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
    # XID is the last code, while the ECC fields are volatile error counters.
    "XID_ERROR": ("xid", 1),
    "XID_ERRORS": ("xid", 1),
    "ECC_SBE_VOL_TOTAL": ("eccSbe", 1),
    "ECC_DBE_VOL_TOTAL": ("eccDbe", 1),
    "GPU_POWER_THROTTLE_SECONDS_TOTAL": ("powerThrottleSeconds", 1),
    "GPU_THERMAL_THROTTLE_SECONDS_TOTAL": ("thermalThrottleSeconds", 1),
    # DCGM passes through NVML's nanosecond counters under the legacy names.
    "POWER_VIOLATION": ("powerThrottleSeconds", NANOSECOND),
    "THERMAL_VIOLATION": ("thermalThrottleSeconds", NANOSECOND),
}
DEVICE_PERFORMANCE = {
    "SM_CLOCK_HERTZ": ("smClockHz", 1),
    "SM_CLOCK": ("smClockHz", 1e6),
    "MEMORY_CLOCK_HERTZ": ("memoryClockHz", 1),
    "MEM_CLOCK": ("memoryClockHz", 1e6),
    "MEMORY_TEMP_CELSIUS": ("memoryTempC", 1),
    "MEMORY_TEMP": ("memoryTempC", 1),
    "MEMORY_UTIL_RATIO": ("memoryUtil", 1),
    "MEM_COPY_UTIL": ("memoryUtil", 0.01),
    "ENC_UTIL_RATIO": ("encoderUtil", 1),
    "ENC_UTIL": ("encoderUtil", 0.01),
    "DEC_UTIL_RATIO": ("decoderUtil", 1),
    "DEC_UTIL": ("decoderUtil", 0.01),
    "GPU_ENERGY_JOULES_TOTAL": ("energyJoules", 1),
    "TOTAL_ENERGY_CONSUMPTION": ("energyJoules", 0.001),
    "PCIE_REPLAY_TOTAL": ("pcieReplays", 1),
    "PCIE_REPLAY_COUNTER": ("pcieReplays", 1),
    "ROW_REMAP_CORRECTABLE_TOTAL": ("correctableRows", 1),
    "CORRECTABLE_REMAPPED_ROWS": ("correctableRows", 1),
    "ROW_REMAP_UNCORRECTABLE_TOTAL": ("uncorrectableRows", 1),
    "UNCORRECTABLE_REMAPPED_ROWS": ("uncorrectableRows", 1),
    "ROW_REMAP_FAILED": ("remapFailed", 1),
    "ROW_REMAP_FAILURE": ("remapFailed", 1),
}
PROFILING = {
    "TENSOR_UTIL_RATIO": ("tensorUtil", 1),
    "PIPE_TENSOR_ACTIVE": ("tensorUtil", 1),
    "DRAM_UTIL_RATIO": ("dramUtil", 1),
    "DRAM_ACTIVE": ("dramUtil", 1),
    "GR_ENGINE_UTIL_RATIO": ("engineUtil", 1),
    "GR_ENGINE_ACTIVE": ("engineUtil", 1),
    "PCIE_RX_BYTES_PER_SECOND": ("pcieRx", 1),
    "PCIE_RX_BYTES": ("pcieRx", 1),
    "PCIE_TX_BYTES_PER_SECOND": ("pcieTx", 1),
    "PCIE_TX_BYTES": ("pcieTx", 1),
}
PERFORMANCE = {name for name, _ in (DEVICE_PERFORMANCE | PROFILING).values()}
RATIOS = {name for name in PERFORMANCE if name.endswith("Util")} | {"util"}
READINGS = ({name for name, _ in FIELDS.values()} - {"capacity"}) | PERFORMANCE
READINGS.add("supplementalExpiresAt")
MEMORY = {"used", "freeBytes", "reserved", "capacity"}
INTEGER_HEALTH = {
    "xid",
    "eccSbe",
    "eccDbe",
    "pcieReplays",
    "correctableRows",
    "uncorrectableRows",
    "remapFailed",
}
HEALTH_FIELDS = INTEGER_HEALTH | {"powerThrottleSeconds", "thermalThrottleSeconds"} | PERFORMANCE
# NVIDIA DCGM's dcgm_structs.h reserves the ranges starting at these values.
BLANK_INT32 = 0x7FFFFFF0
BLANK_INT64 = 0x7FFFFFFFFFFFFFF0
BLANK_FP64 = 2**47
MODEL = re.compile(r"[\w .()/+-]{1,64}", re.ASCII)
# Linear even on a long line with an open quote, which anyone's pod can send.
LABELS = re.compile(r'\b(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')


# Earlier names have priority (SI units before legacy equivalents). A physical
# reading always wins over a per-pod virtual sample, regardless of line order.
BY_NAME = {
    prefix + key: (*field, i)
    for prefix, fields in (
        ("DCGM_FI_DEV_", FIELDS | DEVICE_PERFORMANCE),
        ("DCGM_FI_PROF_", PROFILING),
    )
    for i, (key, field) in enumerate(fields.items())
}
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
    core_claims = {}
    reported_host = ""
    for line in raw.splitlines():
        if not line.startswith("DCGM_FI_"):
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
            sample = float(parts[0])
        except (ValueError, IndexError):
            continue
        # Check before scaling: conversion from nanoseconds would hide the int64 sentinel.
        if not 0 <= sample < BLANK_INT64:
            continue
        if factor != NANOSECOND and BLANK_FP64 <= sample < BLANK_FP64 + 16:
            continue
        v = sample * factor
        if v >= 1e16 or ((name in RATIOS or name == "remapFailed") and v > 1):
            continue
        if name in INTEGER_HEALTH:
            if not v.is_integer() or BLANK_INT32 <= v < BLANK_INT32 + 16:
                continue
            v = int(v)
        at = None
        stale = False
        if len(parts) > 1:
            try:
                # The requested Prometheus text representation uses Unix milliseconds.
                stamp = int(parts[1]) / 1000
                if 0 <= stamp < 253402300800:  # Unix epoch through year 9999
                    at = stamp
            except (ValueError, OverflowError):
                pass
            stale = at is None or not -5 <= now - at <= SAMPLE_AGE
        health = name in HEALTH_FIELDS
        if health and stale:
            # A counter or the last XID can be older than the workload readings.
            # Discard its labels along with its value before resolving device identity.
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
        if not health:
            if pod or idx not in core_claims:
                core_claims[idx] = pod
            if at is not None:
                dev["sampleAt"] = min(at, dev.get("sampleAt", at))
            if stale:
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
            priority += len(BY_NAME)
        identity = idx, name
        before = priorities.get(identity)
        if before is None or priority < before:
            priorities[identity] = priority
            dev[name] = v
            # Only the chosen alias contributes to expiry. A preferred untimed
            # reading must also supersede a timestamp from a lower priority one.
            if health and "supplementalExpiresAt" in dev:
                dev["supplementalExpiresAt"].pop(name, None)
                if not dev["supplementalExpiresAt"]:
                    del dev["supplementalExpiresAt"]
        elif priority == before and dev[name] != v:
            # A higher-priority physical reading can still resolve this ambiguity.
            dev[name] = None
        if health and at is not None and priority == priorities[identity]:
            deadlines = dev.setdefault("supplementalExpiresAt", {})
            expiry = at + SAMPLE_AGE
            deadlines[name] = min(expiry, deadlines.get(name, expiry))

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
        # A health counter can name an older workload or provide the only
        # evidence for a GPU index. Neither can establish current placement.
        if not dev.get("mig") and core_claims.get(dev["id"]) != dev["pod"]:
            dev["unconfirmedMapping"] = True
        if "capacity" not in dev and "used" in dev and "freeBytes" in dev:
            dev["capacity"] = dev["used"] + dev["freeBytes"] + dev.get("reserved", 0)
        if dev.get("capacity", 1) <= 0 or dev.get("used", 0) > dev.get("capacity", math.inf):
            dev.pop("capacity", None)
    return [data[i] for i in sorted(data)]
