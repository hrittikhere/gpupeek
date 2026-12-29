"""Exercise the actual scheduler and cache, replacing kubectl and network calls with fakes."""

import contextlib
import json
import statistics
import time
from types import SimpleNamespace
from unittest.mock import patch

from legacy.gpupeek import cluster as old_cluster
from legacy.gpupeek import server as old_server

from gpupeek import cluster, server

N = 10
names = [f"case-{i:02}" for i in range(N)]
options = SimpleNamespace(
    context="lab",
    exporter_namespace="test",
    exporter_port=9400,
    no_metrics=False,
    tolerate=[],
    audit_log=[],
    user_keys=[],
)
resources = {
    "nodes": [
        {
            "metadata": {"name": name},
            "spec": {},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {cluster.GPU: "4"},
            },
        }
        for name in names
    ],
    "pods": [
        {
            "metadata": {"name": "dcgm-exporter-" + name, "namespace": "test"},
            "spec": {"nodeName": name, "containers": [{"name": "dcgm-exporter"}]},
            "status": {"phase": "Running"},
        }
        for name in names
    ],
}


METRICS = "".join('DCGM_FI_DEV_GPU_UTIL{gpu="%d"} 0\n' % i for i in range(4))


def fetch(gate, path, timeout):
    if names[-1] in path:
        time.sleep(2.5)
        raise TimeoutError
    time.sleep(0.08)
    return 200, METRICS


def run(collector, http):
    cache = http.Cache(lambda: collector.collect(options))
    started = time.perf_counter()
    seen = 0
    trace = []
    with (
        patch.object(collector, "items", lambda context, name, **kwargs: resources[name]),
        patch.object(
            collector, "gateway", side_effect=lambda *args: contextlib.nullcontext("gate")
        ),
        patch.object(collector, "fetch", fetch),
    ):
        while True:
            status, body = cache.read(seen)
            elapsed = 1000 * (time.perf_counter() - started)
            assert status == 200
            obj = json.loads(body)
            seen = obj.get("partial", 0)
            trace.append(
                (
                    round(elapsed, 2),
                    sum(bool(n["verified"]) for n in obj["nodes"]),
                    sum(n["free"] for n in obj["nodes"]),
                )
            )
            if not seen:
                break
    assert [r[1:] for r in trace] == [(0, 40), (9, 40), (9, 40)], trace
    return [r[0] for r in trace]


if __name__ == "__main__":
    for pod in resources["pods"]:
        pod["metadata"]["uid"] = pod["metadata"]["name"]
    times = {"v020": [], "v030": []}
    for _ in range(3):
        times["v020"].append(run(old_cluster, old_server))
        times["v030"].append(run(cluster, server))
    result = {
        name: {"runs_ms": rows, "median_ms": [statistics.median(c) for c in zip(*rows)]}
        for name, rows in times.items()
    }
    print(json.dumps(result, indent=2))
