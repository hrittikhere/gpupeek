"""Verify one simulated missing GPU through GPUpeek and the loopback comparison stack.

Run with the comparison README's PYTHONPATH, PROMETHEUS, and GRAFANA_HOME.
Use --gpupeek-only to check the fixture without starting services.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlencode

from fixture import CLUSTER, RAW, iso

from gpupeek import history

STEP = 60
GIB = 2**30
CAPACITY = 80 * GIB
READINGS = (
    ((0.25, 16, 100), (0.75, 64, 300)),
    ((0.40, 24, 140), None),
    ((0.50, 40, 200), (0.25, 20, 120)),
)
KEYS = ("utilPct", "memoryPct", "powerW", "utilCount")
OBSERVED = [(50, 50, 400, 2), (40, 30, 140, 1), (37.5, 37.5, 320, 2)]
CARRIED = [OBSERVED[0], (57.5, 55, 440, 2), OBSERVED[2]]


def build(folder, stamps):
    """Store the same readings in SQLite and OpenMetrics, omitting the missing device."""
    path = folder / "history.sqlite"
    with (folder / "test.om").open("w") as output:
        for ts, row in zip(stamps, READINGS):
            devices = []
            for idx, reading in enumerate(row):
                if reading is None:
                    continue
                util, used, watts = reading
                used *= GIB
                devices.append(
                    dict(
                        id=idx,
                        pod="",
                        state="free",
                        util=util,
                        used=used,
                        capacity=CAPACITY,
                        watts=watts,
                        sampleAt=ts,
                    )
                )
                for metric, value in zip(RAW, (util, used, CAPACITY, watts)):
                    print(f'{metric}{{Hostname="gap-node",gpu="{idx}"}} {value} {ts}', file=output)
            node = dict(
                name="gap-node",
                total=2,
                allocated=0,
                free=2,
                devices=devices,
                verified=len(devices) == 2,
            )
            history.record(path, dict(cluster=CLUSTER, time=iso(ts), nodes=[node]))
        print("# EOF", file=output)
    (folder / "anchor").write_text(str(stamps[-1]))
    (folder / "build.json").write_text(json.dumps({"step_seconds": STEP}))
    points = history.charts(path, CLUSTER, 15, stamps[-1])
    assert [point["ts"] for point in points] == stamps
    assert [tuple(point[k] for k in KEYS) for point in points] == OBSERVED
    for point in points:
        assert point["gpuCount"] == point["free"] == 2
        assert point["memoryCount"] == point["powerCount"] == point["utilCount"]
    return [{k: point[k] for k in KEYS} for point in points]


def grafana_points(call, payload, port, stamps, selectors, reference):
    util, used, capacity, watts = selectors
    exprs = [f"100*avg({util})", f"100*sum({used})/sum({capacity})", f"sum({watts})"]
    query = json.loads(payload(15, exprs))
    query["queries"].append(dict(query["queries"][0], refId="D", expr=f"count({util})"))
    replies = json.loads(call(port, "/api/ds/query", json.dumps(query).encode()))["results"]
    columns = []
    for key in "ABCD":
        result = replies[key]
        assert not result.get("error") and len(result["frames"]) == 1, result
        times, values = result["frames"][0]["data"]["values"]
        assert times == [ts * 1000 for ts in stamps], times
        columns.append([round(v, 4) for v in values])
    values = list(zip(*columns))
    assert values == reference, (values, reference)
    return [dict(zip(KEYS, row)) for row in values]


def verify_stack(stamps):
    # measure reads anchor and build.json from the current fixture on import.
    from measure import call, payload, stack

    promtool = Path(os.environ["PROMETHEUS"]).with_name("promtool")
    subprocess.run(
        [promtool, "tsdb", "create-blocks-from", "openmetrics", "test.om", "tsdb"],
        check=True,
        env={"HOME": str(Path.cwd())},
        stdout=sys.stderr,
    )
    bounded = [f"last_over_time({name}[{STEP}s])" for name in RAW]
    with stack() as (grafana, prom):
        for selector, expected in ((RAW[0], {"0": 0.4, "1": 0.75}), (bounded[0], {"0": 0.4})):
            args = urlencode(dict(query=selector, time=stamps[1]))
            reply = json.loads(call(prom, "/api/v1/query?" + args))
            assert reply["status"] == "success" and reply["data"]["resultType"] == "vector"
            series = reply["data"]["result"]
            assert len(series) == len(expected)
            assert all(item["value"][0] == stamps[1] for item in series)
            assert {item["metric"]["gpu"]: float(item["value"][1]) for item in series} == expected
        return dict(
            prometheus_default_lookback=grafana_points(
                call,
                payload,
                grafana,
                stamps,
                RAW,
                CARRIED,
            ),
            prometheus_last_over_time_60s=grafana_points(
                call,
                payload,
                grafana,
                stamps,
                bounded,
                OBSERVED,
            ),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gpupeek-only", action="store_true", help="Verify only the SQLite output")
    options = parser.parse_args()
    # Align to the evaluation step and keep the block away from the TSDB head.
    end = int(time.time()) // 7200 * 7200 - 8 * 3600
    stamps = [end - 2 * STEP, end - STEP, end]
    with tempfile.TemporaryDirectory(prefix="gpupeek-gap-") as temp:
        values = {"gpupeek": build(Path(temp), stamps)}
        if not options.gpupeek_only:
            previous = Path.cwd()
            try:
                os.chdir(temp)
                values.update(verify_stack(stamps))
            finally:
                os.chdir(previous)
    print(
        json.dumps(
            dict(
                scenario="SIMULATED one missing device at the middle tick, with no staleness marker",
                step_seconds=STEP,
                devices=2,
                rows=[
                    dict(offset_seconds=i * STEP, **{k: row[i] for k, row in values.items()})
                    for i in range(len(stamps))
                ],
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
