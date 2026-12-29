import argparse
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

from . import cluster, demo, history
from .identity import DEFAULT_KEYS
from .server import create_server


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


def run():
    parser = argparse.ArgumentParser(
        prog="gpupeek", description="Inspect Kubernetes GPU availability on localhost."
    )
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--demo", action="store_true", help="Use fictional data without kubectl")
    source.add_argument(
        "--context", help="Kubernetes context (default: current context at startup)"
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
        "--no-browser", action="store_true", help="Print the URL without opening a browser"
    )
    parser.add_argument("--once", action="store_true", help="Print one JSON snapshot and exit")
    parser.add_argument(
        "--no-metrics", action="store_true", help="Read only Kubernetes scheduling data"
    )
    parser.add_argument(
        "--exporter-namespace", help="Restrict exporter discovery to this namespace"
    )
    parser.add_argument(
        "--exporter-port", type=port_number, default=9400, help="Exporter HTTP port (default: 9400)"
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
        help="Save readings to SQLite and sample every minute while serving",
    )
    parser.add_argument(
        "--retention-days",
        type=int,
        metavar="DAYS",
        help="Prune older samples for this context on each write (default: keep all)",
    )
    options = parser.parse_args()
    if options.retention_days is not None and (not options.history or options.retention_days < 1):
        parser.error("--retention-days needs --history and a positive number of days.")
    if options.report:
        try:
            print(json.dumps(history.report(options.report), indent=2))
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.error(f"Cannot read the history. {exc}")
        return
    for path in options.audit_log or ():
        if not os.path.isfile(path):
            print(
                f"Cannot read the audit log {path}. Identity coverage may be incomplete.",
                file=sys.stderr,
            )
    if options.history and not os.path.isdir(options.history.parent):
        parser.error(f"There is no folder {options.history.parent} for the history.")
    options.user_keys = options.user_keys or DEFAULT_KEYS
    if not options.demo:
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

    def readings():
        """Yield readings that get more complete. Only the last one is worth keeping."""
        for reading in [demo.example()] if options.demo else cluster.collect(options):
            if options.history and not reading.get("partial"):
                try:
                    history.record(options.history, reading, options.retention_days)
                except (OSError, sqlite3.Error) as exc:
                    reading["unsaved"] = True
                    with contextlib.suppress(OSError):  # The log can be on the same full disk.
                        print(f"Reading not saved to {options.history}. {exc}", file=sys.stderr)
            yield reading

    if options.once:
        try:
            for reading in readings():
                pass
            print(json.dumps(reading, allow_nan=False))
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            sys.exit(f"GPUpeek cannot read this cluster. {cluster.reason(exc)}")
        if reading.get("unsaved"):
            sys.exit(1)
        return

    def timeline(minutes):
        now = int(time.time())
        if options.history:
            context = demo.CLUSTER if options.demo else options.context
            result = history.dashboard(options.history, context, minutes, now)
        elif options.demo:
            result = history.summarize(demo.timeline(minutes, now), minutes, now)
        else:
            return {"enabled": False}
        return dict(result, enabled=True, simulated=options.demo and not options.history, now=now)

    try:
        server = create_server(options.port, readings, timeline)
    except OSError:
        parser.error(f"Cannot bind 127.0.0.1:{options.port}. Try another --port.")
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"GPUpeek at {url}   Press Ctrl-C to stop.", flush=True)
    with server:
        if options.history:
            server.start_sampler()
        if not options.no_browser:
            # A text browser keeps this call waiting, and needs the server meanwhile.
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
