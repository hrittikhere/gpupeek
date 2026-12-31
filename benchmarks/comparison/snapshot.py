"""Warm per-device response test. No physical sensors or collection in the timed path."""

import contextlib
import json
import random
import sqlite3
import statistics
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

from fixture import iso
from measure import CLUSTER, END, RAW, call, p95, payload, stack

from gpupeek import history, server
from gpupeek.diagnostics import Diagnostics

KEYS = ["util", "used", "capacity", "watts"]
SELECTOR = '{__name__=~"' + "|".join(RAW) + '"}'


def devices(snapshot):
    assert snapshot["time"] == iso(END)
    values = {}
    for node in snapshot["nodes"]:
        for gpu in node["devices"]:
            for name, key in zip(RAW, KEYS):
                identity = node["name"], str(gpu["id"]), name
                assert identity not in values
                values[identity] = float(gpu[key])
    return values


def verify(case, buf, ref):
    doc = json.loads(buf)
    if case.startswith("gpupeek"):
        return devices(doc) == ref
    found = {}

    def add(labels, stamp, value):
        k = labels["Hostname"], labels["gpu"], labels["__name__"]
        assert k not in found and stamp == END
        found[k] = float(value)

    if case == "prometheus":
        assert doc["status"] == "success"
        for item in doc["data"]["result"]:
            add(item["metric"], *item["value"])
    else:
        for response in doc["results"].values():
            assert not response.get("error")
            for frame in response["frames"]:
                labels = frame["schema"]["fields"][1]["labels"]
                [[ms], [v]] = frame["data"]["values"]
                add(labels, ms / 1000, v)
    return found == ref


def instant(single):
    q = json.loads(payload(15, RAW))
    q["queries"].append({**q["queries"][0], "refId": "D", "expr": RAW[3]})
    if single:
        q["queries"] = [{**q["queries"][0], "expr": SELECTOR}]
    for item in q["queries"]:
        item.update(instant=True, range=False)
    return json.dumps(q).encode()


def main():
    with contextlib.closing(sqlite3.connect("file:history.sqlite?mode=ro", uri=True)) as db:
        data = history.decode_payload(
            db.execute(
                "SELECT payload FROM samples WHERE cluster=? AND ts=?", (CLUSTER, END)
            ).fetchone()[0]
        )
    Diagnostics().observe(data)
    ref = devices(data)
    assert len(ref) == 512 * 4
    with contextlib.ExitStack() as context:
        graf, prom = context.enter_context(stack())
        counts = {False: 0, True: 0}

        def listen(rebuild):
            def load():
                counts[rebuild] += 1
                yield data

            srv = context.enter_context(server.create_server(0, load))
            threading.Thread(target=srv.serve_forever, args=(0.05,), daemon=True).start()
            context.callback(srv.shutdown)
            return srv

        cached, rebuilt = listen(False), listen(True)
        cases = {
            "gpupeek_cached": (cached.server_port, "/status"),
            "gpupeek_serialize": (rebuilt.server_port, "/status"),
            "prometheus": (prom, "/api/v1/query?" + urlencode({"time": END, "query": SELECTOR})),
            "grafana_batched": (graf, "/api/ds/query", instant(False)),
            "grafana_single": (graf, "/api/ds/query", instant(True)),
        }
        samples = {name: [] for name in cases}
        sizes = {}
        rng = random.Random(310)
        repeats = 31
        for rep in range(repeats + 1):
            order = list(cases)
            rng.shuffle(order)
            for name in order:
                if name == "gpupeek_serialize":
                    rebuilt.cache.last = 0
                start = time.perf_counter_ns()
                buf = call(*cases[name])
                ms = (time.perf_counter_ns() - start) / 1e6
                assert verify(name, buf, ref), name
                if rep:
                    samples[name].append(ms)
                sizes[name] = len(buf)
        assert counts[True] == repeats + 1, counts
        results = {
            "gpus": 512,
            "values_verified": len(ref),
            "cached_loads": counts[False],
            "serialize_loads": counts[True],
            "paths": {},
        }
        for name, seq in samples.items():
            results["paths"][name] = {
                "n": len(seq),
                "p95_ms": p95(seq),
                "bytes": sizes[name],
                "median_ms": round(statistics.median(seq), 3),
                "durations_ms": [round(x, 3) for x in seq],
            }
            print(name, sizes[name], "bytes, median ms", round(statistics.median(seq), 3))
        print("Number of cached-path snapshot loads including warm-up", counts[False])
        Path("snapshot.json").write_text(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
