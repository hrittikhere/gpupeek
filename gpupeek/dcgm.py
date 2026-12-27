"""Normalize NVIDIA DCGM exporter Prometheus samples into per-device readings."""

import math
import re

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
LABELS = re.compile(r'\b(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')


def parse(raw, *hosts):
    """Return one reading per GPU. Samples that name a host outside `hosts` are skipped."""
    data = {}
    known = {h.lower() for h in hosts}
    for line in raw.splitlines():
        if not line.startswith("DCGM_FI_DEV_"):
            continue
        key, _, part = line.partition("{")
        field = FIELDS.get(key.removeprefix("DCGM_FI_DEV_"))
        if not field:
            continue
        body, _, values = part.rpartition("}")
        tags = {k.lower(): v for k, v in LABELS.findall(body)}
        if tags.get("hostname") and tags["hostname"].lower() not in known:
            continue
        if not tags.get("gpu", "").isdigit():
            continue
        try:
            v = float(values.split()[0]) * field[1]
        except (ValueError, IndexError):
            continue
        if not math.isfinite(v) or v < 0 or v >= 1e16 or (field[0] == "util" and v > 1):
            continue
        idx = int(tags["gpu"])
        dev = data.setdefault(idx, dict(id=idx, pod=""))
        if tags.get("gpu_i_id") or tags.get("gpu_i_profile"):
            dev["conflict"] = True
        if tags.get("pod"):
            pod = tags.get("namespace", "") + "/" + tags["pod"]
            if dev["pod"] and dev["pod"] != pod:
                dev["conflict"] = True
            dev.update(pod=pod, container=tags.get("container", ""))
        dev[field[0]] = v
    for dev in data.values():
        if "capacity" not in dev and "used" in dev and "freeBytes" in dev:
            dev["capacity"] = dev["used"] + dev["freeBytes"] + dev.get("reserved", 0)
        if dev.get("capacity", 1) <= 0 or dev.get("used", 0) > dev.get("capacity", math.inf):
            dev.pop("capacity", None)
    return [data[i] for i in sorted(data)]
