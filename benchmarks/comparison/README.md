# GPUpeek, Prometheus and Grafana at two sampling intervals

On 512 synthetic GPUs, GPUpeek returned a 24-hour chart at 30-second resolution in **2.742 ms median** (2.844 ms p95). Grafana queried the same data in Prometheus in **3.931 ms** (4.068 ms p95) with precomputed recording-rule output and **84.427 ms** (86.284 ms p95) with raw PromQL. At 60-second resolution the corresponding medians were **1.694, 2.712 and 48.082 ms**. Halving the interval increased GPUpeek’s median by 1.048 ms and roughly doubled its SQLite footprint. These warm loopback measurements cover HTTP reads of stored data. They exclude collection, rule evaluation and browser rendering.

![Median 24-hour chart query times at both cadences](chart.svg)

## HTTP results

Each pair is **median / p95 in milliseconds**. The first three methods return the same chart metrics. Full history adds scheduler and accounting data and is shown separately. Five-client rows pool individual request durations across five batches.

| Interval | Window | Points per series | GPUpeek charts | Grafana raw | Grafana rule output | GPUpeek full history |
|---|---|---:|---:|---:|---:|---:|
| 60 s | 15 min | 16 | 0.504 / 0.668 | 4.030 / 4.641 | 1.223 / 1.709 | 4.495 / 4.977 |
| 60 s | 1 h | 61 | 0.571 / 0.635 | 4.637 / 5.629 | 1.366 / 2.149 | 4.674 / 4.906 |
| 60 s | 24 h | 1,441 | 1.694 / 1.972 | 48.082 / 49.432 | 2.712 / 4.402 | 8.992 / 11.304 |
| 60 s | 24 h, five clients | 1,441 | 2.202 / 2.839 | 97.887 / 109.194 | 6.478 / 7.056 | 9.365 / 9.621 |
| 30 s | 15 min | 31 | 0.563 / 0.634 | 4.377 / 5.095 | 1.334 / 2.073 | 8.080 / 8.807 |
| 30 s | 1 h | 121 | 0.625 / 0.704 | 6.378 / 7.174 | 1.360 / 1.984 | 8.266 / 8.465 |
| 30 s | 24 h | 2,881 | 2.742 / 2.844 | 84.427 / 86.284 | 3.931 / 4.068 | 16.790 / 17.429 |
| 30 s | 24 h, five clients | 2,881 | 3.236 / 3.726 | 157.148 / 175.202 | 8.520 / 11.862 | 17.499 / 17.744 |

### Latest reading

| Interval | GPUpeek cached | GPUpeek re-encoded | Prometheus direct | Grafana four queries | Grafana one selector |
|---|---:|---:|---:|---:|---:|
| 60 s | 0.512 / 0.596 | 1.119 / 1.287 | 4.836 / 5.942 | 33.760 / 48.279 | 38.334 / 46.618 |
| 30 s | 0.501 / 0.587 | 1.131 / 1.605 | 5.125 / 6.579 | 33.947 / 38.081 | 37.337 / 41.554 |

Each response passed exact checks on 2,048 values keyed by timestamp, device and metric. GPUpeek served an in-memory sample, loading once on the cached path. The other systems ran instant queries. Response formats differ substantially, from 147 KB for GPUpeek to about 1.07 MB through Grafana. Both intervals end on the same reading. Small differences between runs do not establish an effect of cadence on instant reads.

## Storage and writes

| Interval | Readings over 24 h 20 min | SQLite MiB | Prometheus block MiB | GPUpeek record ms, median / p95 |
|---|---:|---:|---:|---:|
| 60 s | 1,461 | 17.96 | 6.29 | 1.731 / 2.008 |
| 30 s | 2,921 | 35.95 | 11.42 | 1.745 / 2.002 |

Logical file sizes cover different content. SQLite includes compressed workload snapshots, summaries and indexes. Prometheus stores four series per GPU plus three aggregate series in 14 backfilled blocks including indexes and metadata. Counts matched 2,996,511 and 5,990,971 samples respectively. The sizes exclude WAL, active head, Grafana state and input files. This is a short static fixture with no churn or missing samples. Long-term storage, ingestion throughput and the marginal cost of recording rules remain unmeasured. GPUpeek write timings cover history.record only.

## What if a GPU stops reporting?

The [missing-device test](gaps.py) backfills three fictional one-minute samples for two GPUs. One device is absent at the middle timestamp. All methods agreed before and after the gap. These are the [values in the middle](gaps.json).

| Method | Reporting GPUs | Mean utilization | VRAM occupancy | Total power |
|---|---:|---:|---:|---:|
| GPUpeek | 1 | 40% | 30% | 140 W |
| Grafana and Prometheus with default instant selectors | 2 | 57.5% | 55% | 440 W |
| Grafana and Prometheus with `last_over_time(metric[60s])` | 1 | 40% | 30% | 140 W |

This backfill contains no stale markers. The default selector reused an earlier sample. Live scrapes can mark missing series stale, which changes that behavior. [Prometheus lookback and staleness](https://prometheus.io/docs/prometheus/latest/querying/basics/#staleness)

The bounded query selects the most recent value within each aligned interval. Inspect scrape jitter and show the reporting device count alongside totals before choosing a range for live queries. This is a separate correctness check. The latency fixtures above have full coverage. [Prometheus range functions](https://prometheus.io/docs/prometheus/latest/querying/functions/#aggregation_over_time)

## Separate collector check

The local fleet scheduler ran with background inventory watches enabled at both intervals. A private kubeconfig pointed kubectl at one loopback Kubernetes fixture with 11 nodes and 44 GPUs. Two scheduled readings per run were exactly 60 and 30 seconds apart respectively. Each verified all GPUs, applied a node watch update, and required two lists, two watches and 22 exporter requests per run. First and repeat collection durations were 164.30 and 17.91 ms at 60 s, and 149.39 and 11.44 ms at 30 s. These are individual observations. No renewal occurred. This check cannot establish sustained coverage, production latency or a collection advantage over Prometheus.

## How to interpret the comparison

- Following the [prior protocol](../README.md#query-comparison), the query fixture writes deterministic readings directly through GPUpeek history and promtool. It uses 64 nodes, 128 pods, 512 GPUs and 20 extra minutes before the longest window. Both runs use the same end time. A SHA-256 digest matches every raw series at shared timestamps. The generator advances on a common 30-second grid, so the 60-second baseline is a fresh paired run.
- GPUpeek serves `/charts?minutes=…&metrics=dcgm`. Grafana batches three range queries via `/api/ds/query` with the matching interval and 4,000-point limit. Raw PromQL computes mean utilization in percent, total used VRAM divided by total capacity in percent, and summed watts. The second Grafana case reads three precomputed series backfilled alongside raw data, simulating recording-rule output. No live scrapes or rule evaluations run during reads.
- Every chart and full-history response was checked after timing against independently computed points, including both endpoints and all three values with absolute tolerance 0.000051. Each request used a fresh uncompressed loopback connection through the final byte. After one warm-up, single-client order was shuffled with seed 310 for 21 history or 31 instant observations per method. GPUpeek may share overlapping reads. The nearest-rank p95 is sensitive to individual observations in these small samples. The 60 s run preceded 30 s on a shared machine.
- [Summary CSV](summary.csv) includes example response sizes. The [60 s](60/) and [30 s](30/) folders contain build totals, smoke results, individual request timings and collector checks.

## Reproduce

To check the published numbers from a clean checkout, run `cd benchmarks/comparison && python3 -B figures.py` in a subshell. This audits the saved durations and regenerates the CSV and SVG using only the Python standard library.

To check the missing-device fixture without starting services, run `PYTHONPATH="$PWD" python3 benchmarks/comparison/gaps.py --gpupeek-only` from the repository root. The full sequence below also verifies the selectors through Prometheus and Grafana.

Run from the repository root with the local GPUpeek working tree, Python 3.10+ without optimization, kubectl, and standalone distributions. This run used Apple M5, macOS 27.3 arm64, Python 3.14.7, SQLite 3.53.4, Prometheus and promtool 3.17.0, Grafana OSS 13.4.1. Allow 2 GiB of scratch space beyond the distributions. The commands leave fresh results in WORK.

The [original source manifest](measured.sha256) matches commit `b0604ff`. We repeated the collector check after adding scheduler counters and renewal diagnostics. The stored-data tests bypass the scheduler. The [reviewed source manifest](source.sha256) below also includes the subsequent changes to metric expiry, placement checks, history diagnostics and server arguments. The published timings predate those review fixes.

```sh
set -e
export PYTHONPATH="$PWD" PYTHONDONTWRITEBYTECODE=1
export GRAFANA_HOME=/absolute/path/to/grafana-13.4.1
export PROMETHEUS=/absolute/path/to/prometheus-3.17.0.darwin-arm64/prometheus
SCRIPTS="$PWD/benchmarks/comparison"
shasum -a 256 -c "$SCRIPTS/source.sha256"
WORK="$(mktemp -d)"
cd "$WORK"
python3 "$SCRIPTS/build.py"
for step in 60 30; do
  (
    cd "$WORK/$step"
    export HOME="$PWD"
    python3 "$SCRIPTS/measure.py" --smoke
    python3 "$SCRIPTS/measure.py"
    python3 "$SCRIPTS/snapshot.py"
  )
done
python3 "$SCRIPTS/watch_check.py"
python3 "$SCRIPTS/gaps.py" > gaps.json
python3 "$SCRIPTS/figures.py"
```
