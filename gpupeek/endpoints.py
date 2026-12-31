"""Read explicitly configured DCGM exporters without a Kubernetes client."""

import concurrent.futures as cf
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import re
import ssl
from urllib.parse import urlsplit

from . import dcgm, scrape

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")
HOST = re.compile(r"[A-Za-z0-9._:-]{1,253}")


def targets(entries):
    """Only allow GET /metrics. Keep secrets and malformed URLs out of error messages."""
    result = {}
    seen = set()
    for entry in entries:
        name, _, url = entry.partition("=")
        if not NAME.fullmatch(name) or name.lower() in seen:
            raise ValueError("Give each --endpoint a unique node name before the equals sign.")
        seen.add(name.lower())
        try:
            parsed = urlsplit(url)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            raise ValueError("Invalid host or port in --endpoint.") from None
        if (
            parsed.scheme not in ("http", "https")
            or not host
            or not HOST.fullmatch(host)
            or parsed.path != "/metrics"
            or parsed.username is not None
            or parsed.netloc.endswith(":")
            or port == 0
            or re.search(r"[^!-~]|[?#]", url)
            or (
                "]" in parsed.netloc
                and not re.fullmatch(r"\[[\da-fA-F:.]+\](?::\d+)?", parsed.netloc)
            )
        ):
            raise ValueError(
                "Use --endpoint NAME=http[s]://HOST[:PORT]/metrics without credentials, "
                "query parameters or fragments."
            )
        tls = parsed.scheme == "https"
        address = (host, port or (443 if tls else 80), tls)
        if address in seen:
            raise ValueError("Give each --endpoint a different exporter URL.")
        seen.add(address)
        result[name] = address
    if not result:
        raise ValueError("Supply at least one --endpoint.")
    return result


def validate(entries):
    """Key local history by the normalized set of targets without saving the URLs."""
    return _context(targets(entries))


def _context(addresses):
    encoded = json.dumps(addresses, sort_keys=True).encode()
    return "direct:" + hashlib.sha256(encoded).hexdigest()[:16]


def read(address, timeout, context):
    host, port, tls = address
    if tls:
        conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=context)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        # http.client ignores proxy settings, has no cookie jar and never follows redirects.
        with contextlib.closing(conn):
            conn.response_class = scrape.deadline_response(timeout)
            conn.request("GET", "/metrics", headers=scrape.HEADERS)
            with conn.getresponse() as reply:
                if reply.status != 200:
                    return [], f"Reading the exporter failed with HTTP {reply.status}."
                text = scrape.text(reply)
    except ssl.SSLCertVerificationError:
        return [], "The exporter TLS certificate could not be verified."
    except TimeoutError:
        return [], "The exporter did not answer in time."
    except (OSError, ValueError, http.client.HTTPException):
        return [], "The exporter sent no complete answer."
    # A configured alias may be unrelated to the hostname in DCGM. Only one host per URL.
    devices = dcgm.parse(text)
    return devices, "" if devices else "The exporter has no GPU readings."


def row(name, devices=(), note="", read_at=None, pending=False):
    """An activity sample never establishes scheduler capacity or ownership."""
    visible = []
    for device in devices:
        d = dict(device)
        ambiguous = d.get("stale") or d.get("conflict") or d.get("mig")
        if not ambiguous and "util" in d:
            d["state"] = "active" if d["util"] > 0 else "quiet"
        else:
            d["state"] = "unknown"
        if ambiguous or d.get("unconfirmedMapping"):
            d["pod"] = ""
            for key in ("container", "podUid"):
                d.pop(key, None)
        d["idle"] = False
        visible.append(d)
    if any(d.get("stale") for d in devices):
        note = "DCGM supplied an old or invalid sample time."
    elif any(d.get("conflict") for d in devices):
        note = "Conflicting device, pod or instance labels. Some readings are unavailable."
    models = {d["model"] for d in devices if d.get("model")}
    model = next(iter(models)) if len(models) == 1 else "NVIDIA GPU"
    return dict(
        name=name,
        model=model.replace("NVIDIA-", "NVIDIA "),
        ready=bool(devices),
        reason="",
        shared=any(d.get("mig") for d in devices),
        uncertain=False,
        provisional=False,
        taints=[],
        total=len(devices),
        capacity=None,
        allocatable=None,
        allocated=None,
        free=None,
        jobs=[],
        devices=visible,
        verified=False,
        telemetry=note,
        **({"readAt": read_at} if read_at is not None else {}),
        **({"pending": True} if pending else {}),
    )


def collect(options):
    addresses = targets(options.endpoints)
    context = _context(addresses)
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    tls = ssl.create_default_context() if any(a[2] for a in addresses.values()) else None
    found = scrape.Results(options)
    keys = {name: (context, name) for name in addresses}
    rows = {name: row(name, pending=True) for name in sorted(addresses)}

    def fetch(name, timeout, memory):
        return read(addresses[name], timeout, tls)

    with cf.ThreadPoolExecutor(max_workers=1) as owner:
        task = owner.submit(scrape.parallel, keys, found, fetch, 15)
        for partial, changed in scrape.updates(task, keys, found):
            for name in changed:
                rows[name] = row(name, *found[name], read_at=found.read_at.get(name))
            yield dict(
                cluster=context,
                standalone=True,
                time=now,
                waiting=None,
                nodes=list(rows.values()),
                **({"partial": partial} if partial else {"collection": {"exporters": found.stats}}),
            )
