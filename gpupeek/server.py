"""A loopback-only dashboard with an explicit asset allowlist."""

import json
import os
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from .cluster import reason

PUBLIC = {
    "/": ("index.html", "text/html"),
    "/history.js": ("history.js", "text/javascript"),
    "/history.css": ("history.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
}
ASSETS = Path(__file__).with_name("static")


class Cache:
    """Run one refresh at a time in the background. All requests share its readings."""

    def __init__(self, fetch):
        self.fetch = fetch  # Yields readings. The last one is complete.
        self.changed = threading.Condition()
        self.running = False
        self.last = 0

    def refresh(self):
        try:
            for reading in self.fetch():
                body = json.dumps(reading, allow_nan=False).encode()
                self.publish(result=(200, body), number=reading.get("partial", 0))
        except Exception as exc:
            self.publish(result=(503, b'{"error":"Cluster unavailable"}'))
            print(f"Refresh failed. {reason(exc)}", file=sys.stderr)
        finally:  # The terminal can be gone. Requests must not wait forever then.
            self.publish(running=False, last=time.time())

    def publish(self, **state):
        with self.changed:
            vars(self).update(state)
            self.changed.notify_all()

    def read(self, seen=None):
        """Return the complete reading, or with `seen` one after the partial reading `seen`."""
        with self.changed:
            # Not time.monotonic(), which can stand still while the computer sleeps.
            if not self.running and not 0 <= time.time() - self.last <= 8:
                threading.Thread(target=self.refresh, daemon=True).start()
                self.running, self.result = True, None
            self.changed.wait_for(lambda: self.result)
            # Exporters often answer within a second. Then the first answer is the complete one.
            self.changed.wait_for(
                lambda: not self.running or (seen and self.number > seen),
                timeout=1 if seen == 0 else None,
            )
            return self.result


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # On Windows this would share a port that is in use.

    def server_bind(self):
        # HTTPServer also looks up the name of the address, which can take many seconds on macOS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def start_sampler(self, interval=60):
        """Use the same cache as the browser, even when no page is open."""
        self.stop_sampling = threading.Event()

        def sample():
            while not self.stop_sampling.is_set():
                started = time.monotonic()
                self.cache.read()
                # Slow reads must never queue a backlog or spin on the eight-second cache.
                if self.stop_sampling.wait(max(10, started + interval - time.monotonic())):
                    return

        threading.Thread(target=sample, daemon=True, name="gpupeek-sampler").start()

    def server_close(self):
        if hasattr(self, "stop_sampling"):
            self.stop_sampling.set()
        super().server_close()


def create_server(port, fetch, timeline=None):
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
            elif window := re.fullmatch(r"/history\?minutes=(15|60|1440)", self.path):
                mime = "application/json"
                try:
                    data = timeline(int(window[1])) if timeline else {"enabled": False}
                    code, body = 200, json.dumps(data, allow_nan=False).encode()
                except Exception as exc:
                    code, body = 503, b'{"error":"History unavailable"}'
                    print(f"History unavailable. {reason(exc)}", file=sys.stderr)
            elif asked := re.fullmatch(r"/status(?:\?seen=(\d{1,9}))?", self.path):
                mime = "application/json"
                code, body = cache.read(asked[1] and int(asked[1]))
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

    server = Server(("127.0.0.1", port), Handler)
    server.cache = cache
    return server
