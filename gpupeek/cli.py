import argparse
import contextlib
import json
import os
import secrets
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import cluster, demo, endpoints, health, history
from .diagnostics import Diagnostics
from .identity import DEFAULT_KEYS, AuditFiles
from .server import create_server
from .watch import Inventory


def port_number(text):
    port = int(text)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("Use a port between 1 and 65535.")
    return port


def main():
    try:
        run()
    except KeyboardInterrupt:
        sys.exit(130)


def log_in(context, timeout):
    """Make the cheapest request that needs a login. Even one node can take seconds."""
    try:
        cluster.read(context, "/version", timeout=timeout)
    except subprocess.CalledProcessError:  # Some accounts cannot read the version.
        cluster.read(context, "/api/v1/nodes?limit=1", timeout=timeout)


def chart_data(path, context, minutes, now, dcgm_only=False, readonly=False):
    columns = history.DCGM_KEYS if dcgm_only else history.CHART_KEYS
    if path:
        rows = history.chart_rows(path, context, minutes, now, columns=columns, readonly=readonly)
    elif context == demo.CLUSTER:
        series = history.summarize(demo.timeline(minutes, now), minutes, now)["series"]
        rows = [tuple(row[k] for k in columns) for row in series]
    else:
        return {"enabled": False}
    return dict(columns=columns, rows=rows, enabled=True, simulated=not path, now=now)


def day(ts):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def choose_saved(path, wanted):
    """Pick a context from a history file, the most recent one unless the user names another."""
    saved = history.contexts(path)
    if not saved:
        raise ValueError("It has no readings.")
    names = [row[0] for row in saved]
    if wanted and wanted not in names:
        raise ValueError(f"It has no context {wanted}. Saved contexts: {', '.join(names)}")
    name, count, first, last = saved[names.index(wanted) if wanted else 0]
    print(f"{name}: {count} readings, {day(first)} to {day(last)}.", file=sys.stderr)
    others = [n for n in names if n != name]
    if others and not wanted:
        print(f"Use --context for another one: {', '.join(others)}", file=sys.stderr)
    return name


def run():
    parser = argparse.ArgumentParser(
        prog="gpupeek",
        description="Inspect DCGM telemetry and Kubernetes GPU availability on localhost.",
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--endpoint",
        action="append",
        dest="endpoints",
        metavar="NAME=URL",
        help="Read one DCGM exporter directly without Kubernetes (repeatable, /metrics only)",
    )
    parser.add_argument(
        "--watch",
        action="store_true",
        help="Watch nodes and pods between refreshes, falling back to lists",
    )
    parser.add_argument(
        "--background-watch",
        action="store_true",
        help="Watch nodes and pods, renewing valid streams ahead of expiry for active samplers",
    )
    parser.add_argument(
        "--sample-seconds",
        type=int,
        metavar="N",
        help="Collect every 15 to 60 seconds with live --fleet or --history (default 60)",
    )
    source.add_argument("--demo", action="store_true", help="Use fictional data without kubectl")
    source.add_argument(
        "--fleet",
        nargs="+",
        action="extend",
        metavar="CONTEXT",
        help="Monitor named Kubernetes contexts together (space-separated or repeatable)",
    )
    source.add_argument(
        "--demo-fleet", action="store_true", help="Explore a fictional fleet without kubectl"
    )
    parser.add_argument("--fleet-pools", type=int, help="Independent exporter pools (default 2)")
    parser.add_argument(
        "--fleet-workers", type=int, help="Concurrent contexts per pool (default 4)"
    )
    parser.add_argument(
        "--ephemeral-proxies",
        action="store_true",
        help="In fleet mode, close each Kubernetes proxy after its exporter round",
    )
    parser.add_argument(
        "--disjoint",
        action="store_true",
        help="Enable fleet totals only if you know the contexts use distinct hardware",
    )
    parser.add_argument(
        "--scrape-budget",
        type=int,
        metavar="SECONDS",
        help="Set an explicit Kubernetes exporter round budget, 1–30 seconds",
    )
    parser.add_argument(
        "--context",
        help="Kubernetes context (default: current context at startup), or a saved one for --open",
    )
    source.add_argument(
        "--open",
        type=Path,
        metavar="DB",
        help="Browse saved readings from SQLite without a cluster. Never changes the file",
    )
    source.add_argument(
        "--report",
        type=Path,
        metavar="DB",
        help="Print reserved GPU-hours and per-pod DCGM statistics from SQLite and exit",
    )
    parser.add_argument(
        "--port", type=port_number, default=8794, help="Local HTTP port (default: 8794)"
    )
    parser.add_argument(
        "--listen",
        default="127.0.0.1",
        metavar="IPV4",
        help="Address to listen on (default: 127.0.0.1). Meant for containers: "
        "there is no login without --private",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="Print the URL without opening a browser"
    )
    parser.add_argument(
        "--private",
        action="store_true",
        help="Require a new key for each run, for computers that you share with other users",
    )
    parser.add_argument("--once", action="store_true", help="Print one JSON snapshot and exit")
    parser.add_argument(
        "--no-metrics", action="store_true", help="Read only Kubernetes scheduling data"
    )
    parser.add_argument(
        "--exporter-namespace", help="Restrict exporter discovery to this namespace"
    )
    parser.add_argument(
        "--exporter-port", type=port_number, default=None, help="Exporter HTTP port (default: 9400)"
    )
    parser.add_argument(
        "--tolerate",
        action="append",
        default=[],
        metavar="KEY[=VALUE]",
        help=f"Count nodes with this taint as available (repeatable, {cluster.GPU} is always included)",
    )
    parser.add_argument(
        "--user-key",
        action="append",
        dest="user_keys",
        help="Override declared user label/annotation keys (repeatable)",
    )
    parser.add_argument(
        "--audit-log",
        action="append",
        type=Path,
        metavar="JSONL",
        help="Match an authorized Kubernetes audit export by UID (repeatable)",
    )
    parser.add_argument(
        "--history",
        type=Path,
        metavar="DB",
        help="Save readings to SQLite (a directory for --fleet, a file otherwise)",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        metavar="DAYS",
        help="Prune older samples for this context on each write (default: keep all)",
    )
    options = parser.parse_args()
    fleet_mode = bool(options.fleet or options.demo_fleet)
    if options.sample_seconds is not None or options.background_watch:
        if (
            options.once
            or options.demo
            or options.demo_fleet
            or options.open
            or options.report
            or not (options.fleet or options.history)
        ):
            parser.error(
                "Use --sample-seconds or --background-watch with live --fleet or --history."
            )
    if options.sample_seconds is None:
        options.sample_seconds = 60
    if not 15 <= options.sample_seconds <= 60:
        parser.error("--sample-seconds requires a value from 15 to 60.")
    if options.background_watch:
        options.watch = True
    if options.ephemeral_proxies and (not options.fleet or options.no_metrics):
        parser.error("--ephemeral-proxies requires --fleet with Kubernetes telemetry.")
    if options.scrape_budget is not None and (
        not 1 <= options.scrape_budget <= 30
        or options.demo
        or options.demo_fleet
        or options.endpoints
        or options.report
        or options.open
        or options.no_metrics
    ):
        parser.error("--scrape-budget requires Kubernetes telemetry and a value from 1 to 30.")
    if not fleet_mode and (
        options.fleet_pools is not None or options.fleet_workers is not None or options.disjoint
    ):
        parser.error("--fleet-pools, --fleet-workers and --disjoint require --fleet.")
    if fleet_mode:
        if options.context or options.audit_log:
            parser.error(
                "Use --fleet without --context or --audit-log. Audit files are context-specific."
            )
        if options.demo_fleet and (
            options.history
            or options.watch
            or options.no_metrics
            or options.exporter_namespace
            or options.exporter_port
            or options.tolerate
            or options.user_keys
        ):
            parser.error("--demo-fleet uses only its fictional inventory and history.")
        if options.fleet and (
            len(set(options.fleet)) != len(options.fleet)
            or not all(n.strip() for n in options.fleet)
        ):
            parser.error("Supply unique, nonempty Kubernetes context names.")
        if options.fleet_pools is None:
            options.fleet_pools = 2
        if options.fleet_workers is None:
            options.fleet_workers = 4
        if not 1 <= options.fleet_pools <= 16 or not 1 <= options.fleet_workers <= 32:
            parser.error("Use 1–16 fleet pools and 1–32 workers per pool.")
    if options.retention_days is not None and (not options.history or options.retention_days < 1):
        parser.error("--retention-days needs --history and a positive number of days.")
    if options.context and (options.demo or options.endpoints or options.report):
        parser.error("--context works with a cluster or --open only.")
    if options.private and (options.report or options.once):
        parser.error("--private is for a running dashboard.")
    if options.open and (
        options.history
        or options.watch
        or options.no_metrics
        or options.exporter_port
        or options.exporter_namespace
        or options.audit_log
        or options.user_keys
        or options.tolerate
    ):
        parser.error("--open only reads a file. It cannot use collection or --history options.")
    if options.watch and (options.demo or options.endpoints or options.report or options.once):
        parser.error("--watch is for a running Kubernetes dashboard.")
    if options.endpoints:
        if (
            options.no_metrics
            or options.exporter_port
            or options.audit_log
            or options.user_keys
            or options.tolerate
            or options.exporter_namespace
        ):
            parser.error(
                "--endpoint cannot use Kubernetes discovery, scheduling, identity or --no-metrics options."
            )
        try:
            options.context = endpoints.validate(options.endpoints)
        except ValueError as exc:
            parser.error(str(exc))
    options.exporter_port = options.exporter_port or 9400
    if fleet_mode:
        from .multicluster import Dashboard

        if options.history:
            try:
                options.history.mkdir(exist_ok=True, mode=0o700)
            except OSError:
                parser.error("--history must be a writable directory for --fleet.")
            if history.exposed(options.history):
                print("Other accounts have access to the fleet history directory.", file=sys.stderr)
        options.user_keys = options.user_keys or DEFAULT_KEYS
        dashboard = Dashboard(options)
        if options.once:
            with dashboard:
                dashboard.sampler.wait_initial()
                overview = dashboard.overview()
            print(json.dumps(overview, allow_nan=False))
            if any(row["state"] != "fresh" or row.get("unsaved") for row in overview["rows"]):
                sys.exit(1)
            return
        return serve(parser, options, None, fleet=dashboard)
    if options.report:
        try:
            print(json.dumps(history.report(options.report), indent=2))
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.error(f"Cannot read the history. {exc}")
        return
    if options.open:
        try:
            options.context = choose_saved(options.open, options.context)
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.error(f"Cannot open {options.open}. {exc}")
    for path in options.audit_log or ():
        if not os.path.isfile(path):
            print(
                f"Cannot read the audit log {path}. Identity coverage may be incomplete.",
                file=sys.stderr,
            )
    if options.history and not os.path.isdir(options.history.parent):
        parser.error(f"There is no folder {options.history.parent} for the history.")
    saved = options.open or options.history
    if saved and history.exposed(saved):
        # The user may share it on purpose, so do not change it for them.
        print(
            f"Other accounts have access to {saved}. "
            f"To keep it private, run: chmod 600 {shlex.quote(str(saved))}",
            file=sys.stderr,
        )
    options.user_keys = options.user_keys or DEFAULT_KEYS
    if not (options.demo or options.endpoints or options.open):
        try:
            if not options.context:
                options.context = cluster.kubectl("config", "current-context").strip()
            # A login helper can ask the user something here, before reads run side by side. That
            # takes time. A scheduled run has nobody to ask.
            person = not options.once or (sys.stdin and sys.stdin.isatty())
            log_in(options.context, 300 if person else 45)
        except FileNotFoundError:
            sys.exit("GPUpeek needs kubectl, and it is not on your PATH. Try --demo without it.")
        except (OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"GPUpeek cannot read this cluster. {cluster.reason(exc)}")

    if options.audit_log:
        options.audit_log = AuditFiles(options.audit_log)
    options.inventory = (
        Inventory(options, background=options.background_watch) if options.watch else None
    )
    direct = options.demo or options.endpoints or options.open
    options.gateways = None if options.once or direct else cluster.Gateways()
    diagnostics = Diagnostics()
    if options.demo:
        demo.seed_diagnostics(diagnostics)

    def annotate(reading):
        diagnostics.observe(reading)
        if not reading.get("partial"):
            reading["health"] = dict(
                health.summarize(reading),
                collection=reading.get("collection"),
                metricsDisabled=reading.get("metricsDisabled", False),
            )
            if options.history and not options.once:
                reading["health"]["interval"] = options.sample_seconds
        return reading

    def readings():
        """Yield readings that get more complete. Only the last one is worth keeping."""
        if options.open:
            reading = history.latest(options.open, options.context)
            reading.update(recorded=True, historyEnabled=True)
            yield annotate(reading)
            return
        for reading in [demo.example()] if options.demo else cluster.collect(options):
            reading["historyEnabled"] = bool(options.history or options.demo)
            if options.no_metrics:
                reading["metricsDisabled"] = True
            if options.history and not reading.get("partial"):
                exc = history.record_live(options.history, reading, options.retention_days)
                if exc is not None:
                    with contextlib.suppress(OSError):  # The log can be on the same full disk.
                        print(f"Reading not saved to {options.history}. {exc}", file=sys.stderr)
            yield annotate(reading)

    if options.once:
        try:
            for reading in readings():
                pass
            print(json.dumps(reading, allow_nan=False))
        except (OSError, subprocess.SubprocessError, ValueError, sqlite3.Error) as exc:
            what = options.open or "this cluster"
            sys.exit(f"GPUpeek cannot read {what}. {cluster.reason(exc)}")
        if reading.get("unsaved"):
            sys.exit(1)
        return

    def timeline(minutes):
        now = int(time.time())
        if options.open:
            now = history.window_end(options.open, options.context, now)
            result = history.dashboard(options.open, options.context, minutes, now, readonly=True)
            return dict(result, enabled=True, recorded=True, simulated=False, now=now)
        if options.history:
            context = demo.CLUSTER if options.demo else options.context
            result = history.dashboard(options.history, context, minutes, now)
        elif options.demo:
            result = history.summarize(demo.timeline(minutes, now), minutes, now)
        else:
            return {"enabled": False}
        return dict(result, enabled=True, simulated=options.demo and not options.history, now=now)

    def charts(minutes, dcgm_only):
        if options.open:
            now = history.window_end(options.open, options.context, int(time.time()))
            args = options.open, options.context, minutes, now, dcgm_only
            return dict(chart_data(*args, readonly=True), recorded=True)
        if not (options.demo or options.history):
            return {"enabled": False}
        context = demo.CLUSTER if options.demo else options.context
        return chart_data(options.history, context, minutes, int(time.time()), dcgm_only)

    serve(parser, options, readings, timeline, charts)


def serve(parser, options, readings, timeline=None, charts=None, fleet=None):
    key = secrets.token_urlsafe(32) if options.private else None
    try:
        server = create_server(
            options.port,
            readings,
            timeline,
            charts,
            listen=options.listen,
            access_key=key,
            fleet=fleet,
        )
    except OSError:
        parser.error(f"Cannot bind {options.listen}:{options.port}. Try another --port.")
    url = f"http://127.0.0.1:{server.server_port}/"
    if key:
        url += "#key=" + key  # Browsers keep a fragment to themselves.
    print(f"GPUpeek at {url}   Press Ctrl-C to stop.", flush=True)
    with server, contextlib.ExitStack() as stack:
        if fleet is not None:
            stack.enter_context(fleet)
        else:
            for resource in (options.inventory, options.gateways):
                if resource:
                    stack.enter_context(resource)
            if options.history:
                server.start_sampler(interval=options.sample_seconds)
        if key:
            # Other users can see the arguments of a browser command, and so the key.
            print("Open this address yourself. The key in it gives access to the data.", flush=True)
        elif not options.no_browser:
            # A text browser keeps this call waiting, and needs the server meanwhile.
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
