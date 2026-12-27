"""A loopback-only dashboard with an explicit asset allowlist."""

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .cluster import reason

PUBLIC = {
    "/": ("index.html", "text/html"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
ASSETS = Path(__file__).with_name("static")


class Cache:
    def __init__(self, fetch):
        self.fetch = fetch
        self.last = None
        self.lock = threading.Lock()

    def read(self):
        with self.lock:
            if self.last is None or time.monotonic() - self.last > 8:
                try:
                    self.result = (200, json.dumps(self.fetch(), allow_nan=False).encode())
                except Exception as exc:
                    print(f"Refresh failed. {reason(exc)}", file=sys.stderr)
                    self.result = (503, b'{"error":"Cluster unavailable"}')
                self.last = time.monotonic()
            return self.result


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # On Windows this would share a port that is in use.


def create_server(port, fetch):
    cache = Cache(fetch)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # The port can differ behind an SSH tunnel. The name keeps other websites out.
            if self.headers.get("Host", "").partition(":")[0] not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return
            if self.headers.get("Sec-Fetch-Site") == "cross-site" and self.path != "/":
                self.send_error(403)
                return
            if self.path in PUBLIC:
                filename, mime = PUBLIC[self.path]
                code, body = 200, (ASSETS / filename).read_bytes()
            elif self.path == "/status":
                mime = "application/json"
                code, body = cache.read()
            else:
                self.send_error(404)
                return
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                pass

        def log_message(self, *args):
            pass

    return Server(("127.0.0.1", port), Handler)
