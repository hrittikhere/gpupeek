# Reproduce the GPUpeek v0.3.0 measurements

All inputs are fictional. These scripts run on the benchmark machine, without kubectl or a GPU. The [measured results](results/) include individual request times. No exporter URLs, database files or live snapshots are required.

## Setup

Start at the repository root with Python 3.10+ and the v0.2.0 tag available locally. Use a fresh folder for each run. Allow about 1 GiB of scratch space plus the Grafana and Prometheus distributions.

```sh
export ROOT="$PWD"
export WORK="$(mktemp -d)"
mkdir "$WORK/legacy" "$WORK/run"
git archive v0.2.0 gpupeek | tar -xf - -C "$WORK/legacy"
export PYTHONPATH="$ROOT:$WORK" PYTHONDONTWRITEBYTECODE=1
python3 benchmarks/progress.py
```

The [progress test](progress.py) runs the collector and server cache of each version. It supplies ten synthetic four-GPU nodes, with nine responses at 80 ms and one timeout at 2.5 seconds. Each of three paired trials checks that nine nodes become verified and the timed-out node stays unverified. The timers start before collection and stop as each response reaches the cache reader. [Raw timings](results/progress.json)

## Query comparison

Use extracted standalone distributions of [Grafana OSS](https://grafana.com/grafana/download) and [Prometheus and promtool](https://prometheus.io/download/). Set `GRAFANA_HOME` to the folder containing `bin/grafana`, `conf` and `public`. Set `PROMETHEUS` to the executable beside `promtool`.

```sh
export GRAFANA_HOME=/absolute/path/to/grafana
export PROMETHEUS=/absolute/path/to/prometheus
(
  set -e
  cd "$WORK/run"
  python3 "$ROOT/benchmarks/fixture.py"
  "$(dirname "$PROMETHEUS")/promtool" tsdb create-blocks-from openmetrics test.om tsdb
  python3 "$ROOT/benchmarks/measure.py" --smoke
  python3 "$ROOT/benchmarks/measure.py"
  python3 "$ROOT/benchmarks/snapshot.py"
)
```

The fixture writes 1,461 complete one-minute readings using each release's `history.record` function. It independently computes the three chart values from 512 GPUs on 64 nodes with 128 pods. The timestamps allow a 24-hour inclusive query plus extra context for accounting. The input has no missing data or workload churn. Measured disk usage includes GPUpeek's raw snapshots, summaries and indexes. [Fixture results](results/build.json)

Prometheus gets the same per-device series and three precomputed series via [OpenMetrics backfill](https://prometheus.io/docs/prometheus/latest/storage/#backfilling-from-openmetrics-format). The precomputed case simulates the output of [recording rules](https://prometheus.io/docs/prometheus/latest/configuration/recording_rules/). It measures query time only. Neither evaluation of rules nor ingestion is timed. The comparison launches temporary loopback-only instances, with no scrape targets, a fresh Grafana database and an anonymous viewer. It stops them on exit. Use only a new benchmark directory for these scripts.

The [history test](measure.py) compares equivalent series through GPUpeek's `/charts?minutes=1440&metrics=dcgm` and Grafana's [data source query API](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/api-legacy/data_source/#query-a-data-source). The three queries are batched. They calculate mean utilization, sum of VRAM used divided by sum of capacity, and total power. Every response is checked after timing, with absolute tolerance 0.000051 for four-decimal rounding. The full GPUpeek history endpoints also return scheduler counts, idle reservations and GPU-hours. The test compares complete v0.2.0 and v0.3.0 results before measuring. [History timings](results/times.json)

The [snapshot test](snapshot.py) uses a fixed sample already in memory or stored in Prometheus. It checks all 2,048 values by timestamp, device and metric for every response. GPUpeek can reuse serialized bytes. Grafana runs instant queries and returns series metadata. The extra serialization case forces GPUpeek to re-encode the in-memory reading. No path includes a new exporter scrape. [Snapshot timings](results/snapshot.json)

All request timings use new uncompressed connections on loopback, from client request through the final byte. After warm-up, single-client cases run in shuffled order. There are 21 observations per history query except five for v0.2.0's 24-hour window. The separate concurrent test sends five batches of five simultaneous requests per method. GPUpeek shares queries while they overlap and drops the result when the query finishes. The instant comparison runs 31 times per method. The included run used macOS arm64, Apple M5, 24 GB, Python 3.14.7, Prometheus 3.17.0 and Grafana OSS 13.4.1.

## Browser rendering

For this optional group install Playwright Core into a scratch directory. Supply the executable path to a Chromium headless shell, or leave `CHROMIUM` unset if a matching Playwright browser is installed.

```sh
npm install --prefix "$WORK" --no-save playwright-core@1.66.1
export NODE_PATH="$WORK/node_modules"
export CHROMIUM=/absolute/path/to/chrome-headless-shell
node benchmarks/render.cjs "$WORK/legacy" > "$WORK/browser-v020.json"
node benchmarks/render.cjs "$ROOT" > "$WORK/browser-v030.json"
```

[The browser harness](render.cjs) uses Chromium 159 at 1440 × 950 offline. It processes the same JSON input in the main dashboard renderer through synchronous layout. The cold step includes neither network and collection time nor paint, history and optional diagnostics. Check the five cold results for 500 nodes and three for 1,000. [v0.2.0 results](results/browser-v020.json) · [v0.3.0 results](results/browser-v030.json)

## Try direct mode locally

For an interactive example, run `python3 benchmarks/exporter.py` in one terminal and `python3 -m gpupeek --endpoint compute-1=http://127.0.0.1:9400/metrics` in another. This tiny server returns fictional GPU data and listens only on loopback. Stop both processes with Ctrl-C.
