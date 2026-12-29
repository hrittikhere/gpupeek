"""Loopback-only comparison. Run from a fresh benchmark folder prepared by fixture.py and promtool."""

import concurrent.futures as cf
import contextlib
import http.client
import json
import math
import os
import random
import secrets
import socket
import statistics
import subprocess as sp
import sys
import tempfile
import threading
import time
from pathlib import Path

from fixture import CLUSTER, PRE, RAW
from legacy.gpupeek import history as baseline
from legacy.gpupeek import server as old_server

from gpupeek import cli, history, server

if (
    not all(
        Path(p).is_file()
        for p in ("build.json", "points.json", "v3.sqlite", "raw.sqlite", "anchor")
    )
    or not Path("tsdb").is_dir()
):
    raise SystemExit("Run in the synthetic scratch folder created by fixture.py and promtool.")
END = int(Path("anchor").read_text())
NAMES = ["utilPct", "memoryPct", "powerW"]
EXPRS = [f"100*avg({RAW[0]})", f"100*sum({RAW[1]})/sum({RAW[2]})", f"sum({RAW[3]})"]
LOCAL = "127.0.0.1"


def free_port():
    with socket.socket() as sock:
        sock.bind((LOCAL, 0))
        return sock.getsockname()[1]


def call(port, path, payload=None):
    con = http.client.HTTPConnection(LOCAL, port, timeout=60)
    with contextlib.closing(con):
        con.request(
            "GET" if payload is None else "POST",
            path,
            body=payload,
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
        )
        r = con.getresponse()
        data = r.read()
        if r.status != 200:
            raise ValueError((r.status, data[:200]))
    return data


@contextlib.contextmanager
def process(name, command, cwd, env, port, ready):
    clean = {"HOME": str(cwd), "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8", **env}
    with open(name + ".log", "w") as log:
        proc = sp.Popen(command, cwd=cwd, env=clean, stdout=log, stderr=log, stdin=sp.DEVNULL)
        try:
            for i in range(750):
                if proc.poll() is not None:
                    raise RuntimeError(name + " exited, check log")
                try:
                    call(port, ready)
                    break
                except (ValueError, OSError):
                    time.sleep(0.12)
            else:
                raise RuntimeError(name + " not ready")
            yield proc
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()


@contextlib.contextmanager
def stack():
    with tempfile.TemporaryDirectory(dir=".") as scratch:
        root = Path(scratch).resolve()
        prometheus = Path(os.environ["PROMETHEUS"]).resolve()
        gf = Path(os.environ["GRAFANA_HOME"]).resolve()
        (root / "prom.yml").write_text("global:\n  scrape_interval: 60s\nscrape_configs: []\n")
        prom = free_port()
        cmd = [
            prometheus,
            "--config.file=prom.yml",
            f"--storage.tsdb.path={Path('tsdb').resolve()}",
            f"--web.listen-address={LOCAL}:{prom}",
        ]
        with process("prom", cmd, root, {}, prom, "/-/ready"):
            graf = free_port()
            prov = root / "provisioning"
            for d in ("datasources", "dashboards", "alerting", "plugins", "access-control"):
                (prov / d).mkdir(parents=True, exist_ok=True)
            (prov / "datasources" / "bench.yaml").write_text(f"""apiVersion: 1
datasources:
  - name: Synthetic
    uid: benchtsdb
    type: prometheus
    access: proxy
    url: http://{LOCAL}:{prom}
    isDefault: true
    jsonData:
      timeInterval: 60s
      prometheusType: Prometheus
""")
            env = {
                "GF_SERVER_HTTP_ADDR": LOCAL,
                "GF_SERVER_HTTP_PORT": str(graf),
                "GF_PATHS_PROVISIONING": str(prov),
                "GF_PATHS_DATA": str(root / "data"),
                "GF_PATHS_LOGS": str(root / "logs"),
                "GF_PATHS_PLUGINS": str(root / "plugins"),
                "GF_AUTH_ANONYMOUS_ENABLED": "true",
                "GF_AUTH_ANONYMOUS_ORG_ROLE": "Viewer",
                "GF_SECURITY_ADMIN_PASSWORD": secrets.token_urlsafe(),
                "GF_ANALYTICS_REPORTING_ENABLED": "false",
                "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
                "GF_ANALYTICS_CHECK_FOR_PLUGIN_UPDATES": "false",
                "GF_PLUGINS_PREINSTALL_DISABLED": "true",
                "GF_PLUGINS_PUBLIC_KEY_RETRIEVAL_DISABLED": "true",
                "GF_NEWS_NEWS_FEED_ENABLED": "false",
                "GF_LOG_LEVEL": "warn",
            }
            with process(
                "grafana",
                [gf / "bin/grafana", "server", "--homepath", gf],
                root,
                env,
                graf,
                "/api/health",
            ):
                yield graf, prom


def current(m):
    return history.dashboard(Path("v3.sqlite"), CLUSTER, m, END)


def charts(m, dcgm_only):
    return cli.chart_data(Path("v3.sqlite"), CLUSTER, m, END, dcgm_only)


def legacy(m):
    return baseline.dashboard(Path("raw.sqlite"), CLUSTER, m, END)


def payload(m, expr):
    return json.dumps(
        {
            "from": str((END - m * 60) * 1000),
            "to": str(END * 1000),
            "queries": [
                {
                    "refId": key,
                    "datasource": {"uid": "benchtsdb", "type": "prometheus"},
                    "expr": query,
                    "interval": "60s",
                    "intervalMs": 60000,
                    "maxDataPoints": 2000,
                    "format": "time_series",
                    "instant": False,
                    "range": True,
                }
                for key, query in zip("ABC", expr)
            ],
        }
    ).encode()


def verify(name, capture, ref):
    obj = json.loads(capture)
    if name.startswith("grafana"):
        columns = []
        for key in "ABC":
            result = obj["results"][key]
            assert not result.get("error"), result.get("error")
            assert len(result["frames"]) == 1
            ts, values = result["frames"][0]["data"]["values"]
            assert [v / 1000 for v in ts] == [p[0] for p in ref], (
                name,
                len(ts),
                len(ref),
                ts[:2],
                ref[0],
                ts[-1],
            )
            columns.append(values)
        rows = list(zip([p[0] for p in ref], *columns))
    elif name.endswith("_full"):
        rows = [[p["ts"]] + [p[k] for k in NAMES] for p in obj["series"]]
    else:
        assert obj["columns"] == ["ts"] + NAMES
        rows = obj["rows"]
    assert len(rows) == len(ref), (name, len(rows), len(ref))
    for a, b in zip(rows, ref):
        assert len(a) == 4 and all(
            math.isclose(x, y, abs_tol=0.000051, rel_tol=0) for x, y in zip(a, b)
        ), (name, a, b)


def concurrent_reads(cases, ref, stats):
    """Five simultaneous clients per round, with verification outside the timed section."""

    def measure(args):
        start = time.perf_counter_ns()
        response = call(*args)
        return (time.perf_counter_ns() - start) / 1e6, response

    with cf.ThreadPoolExecutor(max_workers=5) as pool:
        for name in ("gpupeek_charts", "gpupeek_full", "grafana_raw", "grafana_pre"):
            times = []
            for _ in range(5):
                for ms, body in pool.map(measure, [cases[name]] * 5):
                    verify(name, body, ref)
                    times.append(ms)
            stats[name]["five_clients_median_ms"] = round(statistics.median(times), 3)
            stats[name]["five_clients_durations_ms"] = [round(d, 3) for d in times]


def main(smoke):
    points = json.loads(Path("points.json").read_text())
    with contextlib.ExitStack() as stackctx:
        graf, _ = stackctx.enter_context(stack())
        latest = stackctx.enter_context(server.create_server(0, list, current, charts))
        old = stackctx.enter_context(old_server.create_server(0, list, legacy))
        for srv in (latest, old):
            threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
            stackctx.callback(srv.shutdown)
        results = {}
        rng = random.Random(310)
        for minutes in [15] if smoke else [15, 60, 1440]:
            ref = points[-minutes - 1 :]
            assert len(ref) == minutes + 1
            cases = {
                "v020_full": (old.server_port, f"/history?minutes={minutes}"),
                "gpupeek_full": (latest.server_port, f"/history?minutes={minutes}"),
                "gpupeek_charts": (latest.server_port, f"/charts?minutes={minutes}&metrics=dcgm"),
            }
            cases["grafana_raw"] = (graf, "/api/ds/query", payload(minutes, EXPRS))
            cases["grafana_pre"] = (graf, "/api/ds/query", payload(minutes, PRE))
            dashboards = []
            for name, args in cases.items():
                answer = call(*args)
                verify(name, answer, ref)
                if name.endswith("_full"):
                    dashboards.append(json.loads(answer))
                print("Verified", name, minutes, len(answer), flush=True)
            assert dashboards[0] == dashboards[1], "Different full history results"
            samples = {name: [] for name in cases}
            counts = {
                name: 1 if smoke else (5 if minutes == 1440 and name == "v020_full" else 21)
                for name in cases
            }
            for i in range(max(counts.values())):
                order = list(cases)
                rng.shuffle(order)
                for name in order:
                    if i >= counts[name]:
                        continue
                    start = time.perf_counter_ns()
                    buf = call(*cases[name])
                    duration = (time.perf_counter_ns() - start) / 1e6
                    verify(name, buf, ref)
                    samples[name].append(duration)
            stats = {}
            for name, seq in samples.items():
                stats[name] = {
                    "n": len(seq),
                    "median_ms": round(statistics.median(seq), 3),
                    "durations_ms": [round(x, 3) for x in seq],
                }
                print(minutes, name, "median ms", stats[name]["median_ms"], flush=True)
            if minutes == 1440:
                concurrent_reads(cases, ref, stats)
            results[str(minutes)] = stats
            Path("smoke.json" if smoke else "times.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main("--smoke" in sys.argv)
