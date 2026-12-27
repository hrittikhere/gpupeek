import argparse
import json
import os
import sqlite3
import subprocess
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
    parser = argparse.ArgumentParser(
        description="Inspect Kubernetes GPU availability on localhost."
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
        help="Append each successful reading to this local SQLite database",
    )
    options = parser.parse_args()
    if options.report:
        try:
            print(json.dumps(history.report(options.report), indent=2))
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.error(f"Cannot read history ({type(exc).__name__})")
        return
    for path in options.audit_log or ():
        if not os.path.isfile(path):
            parser.error(f"Cannot read the audit log {path}.")
    options.user_keys = options.user_keys or DEFAULT_KEYS
    if not options.demo and not options.context:
        try:
            options.context = cluster.kubectl("config", "current-context").strip()
        except (OSError, subprocess.SubprocessError):
            parser.error(
                "Cannot get the current context. Check kubectl and kubeconfig, or use --demo."
            )
        if not options.context:
            parser.error("Set --context or try --demo.")

    def snapshot():
        result = demo.example() if options.demo else cluster.collect(options)
        if options.history:
            history.record(options.history, result)
        return result

    if options.once:
        try:
            print(json.dumps(snapshot(), allow_nan=False))
        except (OSError, subprocess.SubprocessError, ValueError, sqlite3.Error) as exc:
            parser.error(
                f"Cannot collect a snapshot ({type(exc).__name__}). Check kubectl access and optional files."
            )
        return
    try:
        server = create_server(options.port, snapshot)
    except OSError:
        parser.error(f"Cannot bind 127.0.0.1:{options.port}. Try another --port.")
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"GPUpeek at {url}   Press Ctrl-C to stop.", flush=True)
    with server:
        if not options.no_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
