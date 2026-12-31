"""Wire independent cluster collectors to a summary-only fleet view."""

import contextlib
import copy
import hashlib
import sys
import time

from . import cluster, demo, health, history
from .diagnostics import Diagnostics
from .fleet import Fleet
from .watch import Inventory

EXAMPLES = ("training-west", "inference-east", "sandbox", "research", "batch", "staging")
# At a one-minute cadence a five-minute stream started after a list often
# expires before the sixth tick. Spread initial renewals within each pool.
FIRST_WATCH_SECONDS = (300, 150, 30, 210, 90, 270)


def simulated(name, reading):
    """Apply the same fictional placements to current and historical demo readings."""
    index = EXAMPLES.index(name)
    reading["cluster"] = name
    reading["nodes"] = reading["nodes"][: (6, 4, 2, 5, 3, 6)[index]]
    for i, node in enumerate(reading["nodes"]):
        if (index == 3 and i == 0) or index == 5:
            node.update(devices=[], verified=False, telemetry="No running DCGM exporter pod.")
            continue
        for d in node["devices"]:
            d.update(xid=0, eccSbe=0, eccDbe=0)
            if index == 0:
                d.update(
                    tensorUtil=d["util"] * 0.65,
                    dramUtil=d["util"] * 0.42,
                    memoryTempC=d["temperature"] + 5,
                    smClockHz=1.8e9 if d["util"] else 4.5e8,
                    pcieRx=4e9 * d["util"],
                    pcieTx=2e9 * d["util"],
                    pcieReplays=0,
                    remapFailed=0,
                )
            if index == 1 and i == 0 and d["id"] == 0:
                d.update(xid=79, eccSbe=3)
    return reading


def aggregate(rows, distinct):
    """Only sum across operator-confirmed disjoint contexts with fresh data."""
    fresh = [r for r in rows if r["state"] == "fresh"]
    reporting = sum(bool(r["utilCount"] or r["memoryCount"] or r["powerCount"]) for r in fresh)
    result = dict(contexts=len(rows), fresh=len(fresh), reporting=reporting, distinct=distinct)
    counts = (
        "gpuCount",
        "allocated",
        "free",
        "verifiedGpus",
        "utilCount",
        "memoryCount",
        "powerCount",
    )
    if not distinct or not fresh:
        return dict(result, **dict.fromkeys((*counts, "powerW", "utilPct", "memoryPct")))

    def total(key):
        return sum(r[key] or 0 for r in fresh)

    result.update({k: total(k) for k in counts})
    result["powerW"] = round(total("powerW"), 4) if result["powerCount"] else None
    count, capacity = result["utilCount"], total("memoryCapacity")
    result["utilPct"] = round(total("utilSum") / count, 4) if count else None
    result["memoryPct"] = round(100 * total("memoryUsed") / capacity, 4) if capacity else None
    return result


def database(folder, name):
    """A kubeconfig context is an opaque key, never a path component."""
    basename = hashlib.sha256(name.encode()).hexdigest()
    return folder / (basename + ".sqlite")


def public_summary(row, now):
    """Keep scheduler data usable when a metric in the cached aggregate expires."""
    identifiers = row.pop("_ids", [])
    if "telemetryExpiresAt" in row and now > row["telemetryExpiresAt"]:
        # A summary has no individual devices to subtract. Withhold this context's
        # telemetry until the next sample instead of serving a mixed-age average.
        empty = health.summarize({"nodes": []})
        for field in ("gpuCount", "free", "allocated"):
            empty.pop(field)
        row.pop("performance", None)
        row.pop("supplementalExpiresAt", None)
        row.pop("deviceExpiries", None)
        row.update(empty, telemetryExpired=True)
    else:
        health.expire_supplemental(row, now)
    return identifiers


class Dashboard:
    """Own watchers, gateways and diagnostics for the lifetime of a fleet session."""

    def __init__(self, options):
        self.demo = options.demo_fleet
        self.names = EXAMPLES if self.demo else tuple(options.fleet)
        self.distinct = self.demo or options.disjoint
        self.options = options
        self.paths = {
            name: database(options.history, name) if options.history else None
            for name in self.names
        }
        self.sources = {}
        self.diagnostics = {}
        self.resources = contextlib.ExitStack()
        self.sampler = Fleet(
            self.names,
            self.fetch,
            self.summarize,
            pools=options.fleet_pools,
            workers=options.fleet_workers,
            interval=getattr(options, "sample_seconds", 60),
            spread=0 if self.demo or options.once else None,
            once=options.once,
        )

    def __enter__(self):
        try:
            for index, name in enumerate(self.names):
                opts = copy.copy(self.options)
                opts.context = name
                opts._scrape_pool = self.sampler.scrape_pool(name)
                opts.inventory = None
                if opts.watch:
                    position = index // opts.fleet_pools
                    timeout = FIRST_WATCH_SECONDS[position % len(FIRST_WATCH_SECONDS)]
                    opts.inventory = self.resources.enter_context(
                        Inventory(
                            opts, timeout, background=getattr(opts, "background_watch", False)
                        )
                    )
                opts.gateways = None
                if not (
                    opts.once
                    or self.demo
                    or opts.no_metrics
                    or getattr(opts, "ephemeral_proxies", False)
                ):
                    opts.gateways = self.resources.enter_context(cluster.Gateways())
                self.sources[name] = opts
                self.diagnostics[name] = Diagnostics()
            self.resources.enter_context(self.sampler)
        except BaseException:
            self.resources.close()
            raise
        return self

    def __exit__(self, *exc):
        self.resources.close()

    def fetch(self, name):
        if self.demo:
            sample = simulated(name, demo.example())
        else:
            for sample in cluster.collect(self.sources[name]):
                pass
        if sample.get("partial") or sample.get("cluster") != name:
            raise ValueError("Invalid collection")
        path = self.paths[name]
        sample["historyEnabled"] = bool(path or self.demo)
        if self.options.no_metrics:
            sample["metricsDisabled"] = True
        if path:
            exc = history.record_live(path, sample, self.options.retention_days)
            if exc is not None:
                with contextlib.suppress(OSError):
                    print(f"Reading for {name!r} not saved to {path}. {exc}", file=sys.stderr)
        self.diagnostics[name].observe(sample)
        return sample

    def summarize(self, sample):
        row = health.summarize(sample)
        row.update(
            waiting=sample.get("waiting"),
            metricsDisabled=self.options.no_metrics,
            unsaved=bool(sample.get("unsaved")),
            collection=sample.get("collection"),
        )
        if self.distinct:
            # Keep identifiers inside the sampler. A repeated physical UUID invalidates
            # the disjointness claim even if the clusters report different names.
            row["_ids"] = [
                d["uuid"]
                for n in sample["nodes"]
                if history.whole(n)
                for d in history.fresh_devices(n)
                if d.get("uuid")
            ]
        return row

    def overview(self):
        rows = self.sampler.rows()
        now = time.time()
        seen = set()
        distinct = self.distinct
        for row in rows:
            identifiers = public_summary(row, now)
            if row["state"] == "fresh":
                if seen.intersection(identifiers) or len(set(identifiers)) != len(identifiers):
                    distinct = False
                seen.update(identifiers)
        return dict(
            version=1,
            demo=self.demo,
            interval=self.sampler.interval,
            now=now,
            totals=aggregate(rows, distinct),
            rows=rows,
        )

    def detail(self, index):
        sample = self.sampler.detail(index)
        if sample is None:
            row = self.sampler.rows()[index]
            public_summary(row, time.time())
            return 503, dict(error=row["error"] or "Waiting for first collection", fleet=row)
        public_summary(sample["fleet"], time.time())
        return 200, sample

    def window(self, index, minutes, charts=False, dcgm=False):
        name = self.names[index]
        now = int(time.time())
        path = self.paths[name]
        if not path and not self.demo:
            return {"enabled": False}
        if self.demo:
            readings = ((ts, simulated(name, data)) for ts, data in demo.timeline(minutes, now))
            data = history.summarize(readings, minutes, now)
        if charts:
            columns = history.DCGM_KEYS if dcgm else history.CHART_KEYS
            if self.demo:
                rows = [tuple(row[k] for k in columns) for row in data["series"]]
            else:
                rows = history.chart_rows(path, name, minutes, now, columns=columns, readonly=True)
            data = dict(columns=columns, rows=rows)
        elif not self.demo:
            data = history.dashboard(path, name, minutes, now, readonly=True)
        return dict(data, enabled=True, simulated=self.demo, now=now)
