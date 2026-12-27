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

    return Server(("127.0.0.1", port), Handler)
