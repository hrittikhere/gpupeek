"""Identity-free scheduler and DCGM coverage for a single context reading."""

from . import dcgm, history


EXTRA_METRICS = {
    "temperature": ("temperatureCount", "maxTempC"),
    "nvlink": ("nvlinkCount", "nvlinkBytesPerSecond"),
    "xid": ("xidCount", "xidGpus"),
    "eccSbe": ("eccSbeCount", "eccSbeTotal"),
    "eccDbe": ("eccDbeCount", "eccDbeTotal"),
    "powerThrottleSeconds": ("powerThrottleCount", "powerThrottleSeconds"),
    "thermalThrottleSeconds": ("thermalThrottleCount", "thermalThrottleSeconds"),
}


def summarize(snapshot):
    """Use whole GPUs and fresh device readings. Missing measurements stay null.

    Raw sums and their coverage counts can be combined without averaging averages.
    XID counts devices with a nonzero last code. ECC and throttle totals sum the
    reported cumulative readings for each field. Active power pairs watts and
    positive utilization on the same GPU.
    """
    fleet = history.FleetReading()
    active_power = history.ReadingStats()
    stats = {field: history.ReadingStats() for field in EXTRA_METRICS}
    performance = {}
    deadlines, device_expiries = {}, []
    devices = verified = active = provisional = 0
    last_read = oldest = None
    for node in snapshot.get("nodes", ()):
        if not history.whole(node):
            continue
        fleet.add_node(node)
        if snapshot.get("partial"):
            continue
        if node.get("readAt") is not None and not (
            node.get("pending") or node.get("stale") or node.get("cachedAt") is not None
        ):
            last_read = max(last_read or 0, node["readAt"])
        placement = bool(node.get("verified") and not node.get("provisional"))
        for device in history.fresh_devices(node):
            if device.get("provisional"):
                provisional += 1
                continue
            stamp = device.get("sampleAt")
            if stamp is not None and (oldest is None or stamp < oldest):
                oldest = stamp
            fleet.add_device(device)
            util = history.measured(device, "util", 1)
            watts = history.measured(device, "watts")
            if util is not None and util > 0:
                active += 1
                if watts is not None:
                    active_power.add(watts)
            observed = set()
            for field in dcgm.PERFORMANCE.intersection(device):
                maximum = 1 if field in dcgm.RATIOS or field == "remapFailed" else float("inf")
                value = history.measured(device, field, maximum)
                if value is not None:
                    if field not in performance:
                        performance[field] = history.ReadingStats()
                    performance[field].add(value)
                    observed.add(field)
            for field, reading in stats.items():
                value = history.measured(device, field)
                if value is not None:
                    reading.add(int(value > 0) if field == "xid" else value)
                    observed.add(field)
            core = util is not None or watts is not None or any(
                history.measured(device, field) is not None for field in dcgm.MEMORY
            )
            devices += core or bool(observed)
            # Withhold a metric when its oldest contributor expires. A device
            # still reports until its last measurement expires, independently.
            expiry = device.get("supplementalExpiresAt")
            if expiry:
                for field in observed.intersection(expiry):
                    end = expiry[field]
                    deadlines[field] = min(end, deadlines.get(field, end))
                if not core and observed and observed.issubset(expiry):
                    device_expiries.append(max(expiry[field] for field in observed))
            verified += placement

    point = fleet.summary(None)
    point.pop("ts")
    if oldest is not None:
        point.update(oldestSampleAt=oldest, telemetryExpiresAt=oldest + dcgm.SAMPLE_AGE)
    if deadlines:
        point["supplementalExpiresAt"] = deadlines
    if device_expiries:
        point["deviceExpiries"] = sorted(device_expiries)
    if last_read is not None:
        point["lastReadAt"] = last_read
    if performance:
        point["performance"] = {}
        for field, reading in sorted(performance.items()):
            if field in dcgm.RATIOS or field in {"smClockHz", "memoryClockHz"}:
                value = reading.total / reading.count
            elif field == "memoryTempC":
                value = reading.peak
            else:
                value = reading.total
            point["performance"][field] = dict(count=reading.count, value=round(value, 8))
    if snapshot.get("standalone"):
        point.update(allocated=None, free=None)
    point.update(
        deviceCount=devices,
        provisionalGpus=provisional,
        verifiedGpus=verified,
        utilSum=100 * fleet.util.total if fleet.util.count else None,
        memoryUsed=fleet.used.total if fleet.used.count else None,
        memoryCapacity=fleet.memory_capacity if fleet.used.count else None,
        powerW=fleet.power.total if fleet.power.count else None,
        activeGpus=active,
        activePowerCount=active_power.count,
        activePowerW=active_power.total if active_power.count else None,
        wattsPerActiveGpu=history.mean(active_power),
    )
    for field, (count, value) in EXTRA_METRICS.items():
        reading = stats[field]
        point[count] = reading.count
        total = reading.peak if field == "temperature" else reading.total
        point[value] = total if reading.count else None
    return point


def expire_supplemental(row, now):
    """Apply per-metric expiry to a detached live summary, preserving core readings."""
    for field, end in row.get("supplementalExpiresAt", {}).items():
        if now < end:
            continue
        if field in dcgm.PERFORMANCE:
            row.get("performance", {}).pop(field, None)
        else:
            count, value = EXTRA_METRICS[field]
            row[count], row[value] = 0, None
    if not row.get("performance"):
        row.pop("performance", None)
    if deadlines := row.pop("deviceExpiries", None):
        remaining = [end for end in deadlines if now < end]
        row["deviceCount"] -= len(deadlines) - len(remaining)
        if remaining:
            row["deviceExpiries"] = remaining
