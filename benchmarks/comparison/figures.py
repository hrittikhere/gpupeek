"""Audit saved measurements, then regenerate the CSV and 24-hour median figure."""

import csv
import json
import math
import statistics
from pathlib import Path


def read(step, name):
    return json.loads(Path(str(step), name + ".json").read_text())


def check(row, n, prefix=""):
    seq = row[prefix + "durations_ms"]
    assert len(seq) == n and min(seq) > 0
    median = statistics.median(seq)
    p95 = sorted(seq)[math.ceil(0.95 * n) - 1]
    assert (median, p95) == (row[prefix + "median_ms"], row[prefix + "p95_ms"])
    return median, p95


def rows():
    shared = set()
    for step in (60, 30):
        build = read(step, "build")
        shared.add((build["start"], build["end"], build["shared_raw_sha256"]))
        assert build["step_seconds"] == step and build["gpus"] == 512
        assert build["end"] - build["start"] == 1460 * 60
        assert build["samples"] == 1460 * 60 // step + 1
        assert build["tsdb_samples"] == build["samples"] * 2051
        watch = read(step, "watch")
        assert watch["step_seconds"] == step
        assert abs(watch["timestamp_gap_seconds"] - step) <= 1
        assert watch["requests"] == {"lists": 2, "watches": 2, "metrics": 22}
        assert watch["first"]["verified_gpus"] == watch["repeat"]["verified_gpus"] == 44
        times = read(step, "times")
        assert set(times) == {"15", "60", "1440"}
        for case, row in read(step, "smoke")["15"].items():
            assert row["points"] == times["15"][case]["points"]
            check(row, 1)
        for window, cases in times.items():
            assert set(cases) == {"gpupeek_full", "gpupeek_charts", "grafana_raw", "grafana_pre"}
            for case, row in cases.items():
                assert row["points"] == int(window) * 60 // step + 1
                yield step, window, case, 1, 21, *check(row, 21), row["bytes"]
                if window == "1440":
                    yield step, window, case, 5, 25, *check(row, 25, "five_clients_"), row["bytes"]
        snap = read(step, "snapshot")
        assert snap["values_verified"] == 2048
        assert snap["cached_loads"] == 1 and snap["serialize_loads"] == 32
        for case, row in snap["paths"].items():
            yield step, "instant", case, 1, 31, *check(row, 31), row["bytes"]
    assert len(shared) == 1


def figure():
    svg = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="860" height="370" viewBox="0 0 860 370">',
        '<rect width="100%" height="100%" fill="#f7fafc"/>',
        '<g font-family="Helvetica,Arial,sans-serif" fill="#16293a" font-size="16">',
        '<text x="25" y="36" font-size="22" font-weight="bold">24-hour chart query · median HTTP time</text>',
        '<text x="25" y="63">512 synthetic GPUs · one client · 21 warm reads · milliseconds, log scale</text>',
    ]

    def x(ms):
        return 290 + 245 * math.log10(ms)

    for tick in (1, 2, 5, 10, 20, 50, 100):
        svg.append(f'<path d="M{x(tick)} 90 v230" stroke="#d7dee6"/>')
        svg.append(f'<text x="{x(tick)}" y="346" text-anchor="middle">{tick}</text>')
    for i, (step, color) in enumerate([(60, "#156290"), (30, "#a9420f")]):
        results = read(step, "times")["1440"]
        for j, (key, name) in enumerate(
            [
                ("gpupeek_charts", "GPUpeek charts"),
                ("grafana_pre", "Grafana · rule output"),
                ("grafana_raw", "Grafana · raw PromQL"),
            ]
        ):
            y = 110 + 80 * j + 29 * i
            ms = results[key]["median_ms"]
            svg.extend(
                [
                    f'<text x="25" y="{y + 5}">{name}</text>',
                    f'<text x="224" y="{y + 5}" fill="{color}">{step} s</text>',
                    f'<path d="M290 {y} H{x(ms)}" stroke="{color}" stroke-width="3"/>',
                    f'<circle cx="{x(ms)}" cy="{y}" r="6" fill="{color}"/>',
                    f'<text x="{x(ms) + 11}" y="{y + 5}" fill="{color}">{ms:.3f}</text>',
                ]
            )
    Path("chart.svg").write_text("\n".join(svg + ["</g></svg>"]))


if __name__ == "__main__":
    data = list(rows())
    assert len(data) == 42
    with open("summary.csv", "w", newline="") as out:
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(
            ["step_s", "minutes", "case", "clients", "n", "median_ms", "p95_ms", "example_bytes"]
        )
        writer.writerows(data)
    figure()
