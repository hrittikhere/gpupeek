"""A dashboard that is loopback-only by default, with an explicit asset allowlist."""

import datetime as dt
import gzip
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from .cluster import reason

PUBLIC = {
    "/": ("index.html", "text/html"),
    "/history.js": ("history.js", "text/javascript"),
    "/history.css": ("history.css", "text/css"),
    "/diagnostics.js": ("diagnostics.js", "text/javascript"),
    "/diagnostics.css": ("diagnostics.css", "text/css"),
    "/fleet.js": ("fleet.js", "text/javascript"),
    "/fleet.css": ("fleet.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/style.css": ("style.css", "text/css"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}
ASSETS = Path(__file__).with_name("static")


def accepts_gzip(header):
    return any(
        re.fullmatch(r"gzip(?:\s*;\s*q\s*=\s*(?:1(?:\.0{0,3})?|0?\.\d{1,3}))?", item)
        and ("=" not in item or float(item.split("=")[1]) > 0)
        for item in (s.strip().lower() for s in header.split(","))
    )


def observed_at(reading, started):
    """A saved reading is as old as its own timestamp, however recently it left the file."""
    if not reading.get("recorded"):
        return started
    return min(started, dt.datetime.fromisoformat(reading["time"]).timestamp())


class Frame:
    """One immutable observation. Encode at most once per representation for all tabs."""

    def __init__(self, data, started, previous=None, code=200):
        self.data, self.code, self.started = data, code, started
        self.revision = secrets.token_hex(8)
        self.number = data.get("partial", 0)
        self.base = ""
        self.delta = None
        self.encoded = {}
        self.lock = threading.Lock()
        if self.number and previous and previous.number and "nodes" in data:
            # Never keep a chain of earlier observations. A skipped update gets the full frame.
            old = {n["name"]: n for n in previous.data.get("nodes", ())}
            nodes = data["nodes"]
            changed = [n for n in nodes if n != old.get(n["name"])]
            if len(changed) < len(nodes):
                self.base = previous.revision
                self.delta = dict(data, delta=True, order=[n["name"] for n in nodes], nodes=changed)

    def body(self, revision="", compress=False):
        delta = bool(self.base and self.base == revision)
        with self.lock:
            if (delta, False) not in self.encoded:
                obj = self.delta if delta else self.data
                opts = {"separators": (",", ":")} if len(obj.get("nodes", ())) > 1 else {}
                self.encoded[delta, False] = json.dumps(obj, allow_nan=False, **opts).encode()
            raw = self.encoded[delta, False]
            if not compress or len(raw) < 4096:
                return raw, False
            if (delta, True) not in self.encoded:
                self.encoded[delta, True] = gzip.compress(raw, compresslevel=1)
            return self.encoded[delta, True], True


class Cache:
    """One refresh per context. A tab joins the sampler's round or starts the next due round."""

    def __init__(self, fetch):
        self.fetch = fetch
        self.changed = threading.Condition()
        self.running = False
        self.last = self.started = 0
        self.frame = None
        self.sampling = None

    def refresh(self):
        try:
            frame = None
            for reading in self.fetch():
                frame = Frame(reading, observed_at(reading, self.started), frame)
                if not frame.number:
                    frame.body()  # Prepare one complete response even when only sampling.
                self.publish(frame=frame)
            if frame is None or frame.number:
                raise ValueError("Missing complete reading")
        except Exception as exc:
            self.publish(frame=Frame({"error": "Cluster unavailable"}, self.started, code=503))
            try:
                print(f"Refresh failed. {reason(exc)}", file=sys.stderr)
            except OSError:
                pass  # The launching terminal may have been closed.
        finally:
            self.publish(running=False, last=time.time())

    def publish(self, **state):
        with self.changed:
            vars(self).update(state)
            self.changed.notify_all()

    def observation(self, seen=None, interval=None):
        with self.changed:
            # Use wall time so waking after sleep immediately invalidates an old generation.
            now = time.time()
            if interval == "manual":
                due = True
            elif interval or seen is not None or self.sampling:
                # Automatic readers share the server's collection cadence.
                period = self.sampling or interval or 60
                due = not 0 <= now - self.started < period - 0.05
            else:
                due = not 0 <= now - self.last <= 8  # Script requesting /status.
            if not self.running and (self.frame is None or (due and not seen)):
                self.started = now
                threading.Thread(target=self.refresh, daemon=True).start()
                self.running, self.frame = True, None
            self.changed.wait_for(lambda: self.frame is not None)
            self.changed.wait_for(
                lambda: (
                    self.frame is not None
                    and (not self.running or (seen and self.frame.number > seen))
                ),
                timeout=0.1 if seen == 0 else None,
            )
            # A manual reload may have begun while a different reader waited for
            # progress, replacing the frame it was about to receive.
            return self.changed.wait_for(lambda: self.frame)

    def read(self, seen=None, interval=None):
        frame = self.observation(seen, interval)
        return frame.code, frame.body()[0]


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"
    # Several dashboards can poll together. The default backlog of five can drop
    # connections before the handler even has a chance to share the cached frame.
    request_queue_size = max(64, ThreadingHTTPServer.request_queue_size)

    def server_bind(self):
        # HTTPServer also looks up the name of the address, which can take many seconds on macOS.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address

    def start_sampler(self, interval=60):
        self.stop_sampling = threading.Event()
        self.cache.sampling = interval

        def sample():
            while not self.stop_sampling.is_set():
                self.cache.read(interval=interval)
                # Re-align with any collection already started by a viewer. No catch-up backlog.
                delay = min(interval, self.cache.started + interval - time.time())
                if self.stop_sampling.wait(max(1, delay)):
                    return

        threading.Thread(target=sample, daemon=True, name="gpupeek-sampler").start()

    def server_close(self):
        if hasattr(self, "stop_sampling"):
            self.stop_sampling.set()
        super().server_close()


class ConcurrentReads:
    """Share in-flight queries, discarding results immediately after the response is ready."""

    def __init__(self):
        self.lock = threading.Lock()
        self.pending = {}

    def read(self, key, query):
        with self.lock:
            future = self.pending.get(key)
            if future is None:
                self.pending[key] = own = Future()
        if future is not None:
            return future.result()
        try:
            result = query()
            own.set_result(result)
            return result
        except BaseException as exc:
            own.set_exception(exc)
            raise
        finally:
            with self.lock:
                del self.pending[key]


def create_server(
    port, fetch, timeline=None, charts=None, access_key=None, *, listen="127.0.0.1", fleet=None
):
    """Serve the dashboard. With an access key, every request for data has to send it in a header."""
    cache = Cache(fetch)
    requests = ConcurrentReads()

    def encode(data, compress):
        body = json.dumps(data, allow_nan=False, separators=(",", ":")).encode()
        if compress and len(body) >= 4096:
            return gzip.compress(body, compresslevel=1), True
        return body, False

    def history_body(window, compress, index):
        minutes = int(window[2])
        if fleet is not None:
            data = fleet.window(index, minutes, window[1] == "charts", bool(window[3]))
        elif window[1] == "charts":
            data = charts(minutes, bool(window[3])) if charts else {"enabled": False}
        else:
            data = timeline(minutes) if timeline else {"enabled": False}
        return encode(data, compress)

    def detail_body(index, compress):
        code, data = fleet.detail(index)
        row = data["fleet"]
        return code, row["ageSeconds"], row["revision"], encode(data, compress)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Host", "").partition(":")[0] not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return
            # Another port on localhost is "same-site", so that is not enough to trust a page.
            site = self.headers.get("Sec-Fetch-Site", "none")
            if site not in ("same-origin", "none") and self.path != "/":
                self.send_error(403)
                return
            extra = {}
            compress = accepts_gzip(self.headers.get("Accept-Encoding", ""))
            zipped = False
            index, route = None, self.path
            if fleet is not None and (
                match := re.fullmatch(r"/cluster/(0|[1-9][0-9]{0,6})(/.*)", route)
            ):
                index, route = int(match[1]), match[2]
            if self.path in PUBLIC or (index is not None and route == "/"):
                filename, mime = PUBLIC[route]
                code, body = 200, (ASSETS / filename).read_bytes()
                if fleet is not None and route == "/":
                    mode = b"data-fleet" if index is None else b"data-fleet-detail"
                    body = body.replace(b"<html ", b"<html " + mode + b'="true" ', 1)
            elif access_key and not hmac.compare_digest(
                self.headers.get("X-GPUpeek-Key", "").encode(), access_key.encode()
            ):
                mime = "application/json"
                code, body = 401, b'{"error":"Open the address that GPUpeek printed"}'
            elif fleet is not None and self.path == "/fleet":
                mime, code = "application/json", 200
                body, zipped = requests.read(
                    (self.path, compress), lambda: encode(fleet.overview(), compress)
                )
            elif fleet is not None and (index is None or index >= len(fleet.names)):
                # Fleet readers must select a configured context explicitly.
                self.send_error(404)
                return
            elif window := re.fullmatch(
                r"/(history|charts)\?minutes=(15|60|1440)(&metrics=dcgm)?", route
            ):
                mime = "application/json"
                if window[1] == "history" and window[3]:
                    self.send_error(404)
                    return
                try:
                    code = 200
                    body, zipped = requests.read(
                        (self.path, compress, cache.frame),
                        lambda: history_body(window, compress, index),
                    )
                except Exception as exc:
                    code, body = 503, b'{"error":"History unavailable"}'
                    print(f"History unavailable. {reason(exc)}", file=sys.stderr)
            elif fleet is not None and re.fullmatch(r"/status(?:\?seen=(\d{1,9}))?", route):
                mime = "application/json"
                code, age, revision, (body, zipped) = requests.read(
                    (index, compress), lambda: detail_body(index, compress)
                )
                extra["X-GPUpeek-Revision"] = f"{index}-{revision}"
                extra["X-GPUpeek-Age"] = str(age or 0)
            elif asked := re.fullmatch(r"/status(?:\?seen=(\d{1,9}))?", route):
                mime = "application/json"
                seen = asked[1] and int(asked[1])
                interval = self.headers.get("X-GPUpeek-Interval")
                if seen != 0 or interval not in ("manual", "0", "60", "120", "300"):
                    interval = None
                elif interval != "manual":
                    interval = int(interval)
                frame = cache.observation(seen, interval)
                code = frame.code
                prior = self.headers.get("X-GPUpeek-Revision", "") if seen else ""
                body, zipped = frame.body(prior, compress)
                extra["X-GPUpeek-Revision"] = frame.revision
                extra["X-GPUpeek-Age"] = str(round(max(0, time.time() - frame.started), 3))
            else:
                self.send_error(404)
                return
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if zipped:
                self.send_header("Content-Encoding", "gzip")
            for key, value in extra.items():
                self.send_header(key, value)
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'",
            )
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionResetError, BrokenPipeError):
                pass

        def log_message(self, *args):
            pass

    server = Server((listen, port), Handler)
    server.cache = cache
    return server
