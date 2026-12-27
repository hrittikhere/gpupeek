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
READINGS = {name for name, _ in FIELDS.values()} - {"capacity"}  # What depends on the workload
MEMORY = {"used", "freeBytes", "reserved", "capacity"}
MODEL = re.compile(r"[\w .()/+-]{1,64}", re.ASCII)
LABELS = re.compile(r'\b(\w+)="([^"\\]*(?:\\.[^"\\]*)*)"')


def parse(raw, *hosts):
    """Return one reading per GPU. Samples that name a host outside `hosts` are skipped."""
    data = {}
    whole = set()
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
        if not re.fullmatch("[0-9]{1,3}", tags.get("gpu", "")):
            continue
        try:
            v = float(values.split()[0]) * field[1]
        except (ValueError, IndexError):
            continue
        if not math.isfinite(v) or v < 0 or v >= 1e16 or (field[0] == "util" and v > 1):
            continue
        idx = int(tags["gpu"])
        dev = data.setdefault(idx, dict(id=idx, pod=""))
        # Anyone's pod can send this, so it has to look like a model. Spelled like the product label
        if MODEL.fullmatch(tags.get("modelname", "")):
            dev["model"] = tags["modelname"].replace(" ", "-")
        mig = tags.get("gpu_i_id") or tags.get("gpu_i_profile")
        if mig:
            dev.update(conflict=True, mig=True)
        if tags.get("pod"):
            pod = tags.get("namespace", "") + "/" + tags["pod"]
            if dev["pod"] and dev["pod"] != pod:
                dev["conflict"] = True
            dev.update(pod=pod, container=tags.get("container", ""))
        if mig and field[0] in MEMORY:
            continue  # This is one slice, and the exporter has no total.
        # With KUBERNETES_VIRTUAL_GPUS the exporter adds a sample per pod, often with a zero.
        if not tags.get("pod"):
            whole.add((idx, field[0]))
        elif (idx, field[0]) in whole:
            continue
        dev[field[0]] = v
    for dev in data.values():
        if "capacity" not in dev and "used" in dev and "freeBytes" in dev:
            dev["capacity"] = dev["used"] + dev["freeBytes"] + dev.get("reserved", 0)
        if dev.get("capacity", 1) <= 0 or dev.get("used", 0) > dev.get("capacity", math.inf):
            dev.pop("capacity", None)
    return [data[i] for i in sorted(data)]
