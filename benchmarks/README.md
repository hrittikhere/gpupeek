# GPUpeek benchmarks

## Compare GPUpeek with Prometheus and Grafana

The [current comparison](https://github.com/hrittikhere/gpupeek/blob/1455641e8c45baaa939b3da21584c07f54d063df/benchmarks/comparison/README.md) tests the same 512 synthetic GPUs at 30- and 60-second intervals. It covers instant reads, charts, full history, five concurrent readers, storage and a separate 44-GPU collector check. Follow the [reproduction steps](https://github.com/hrittikhere/gpupeek/blob/1455641e8c45baaa939b3da21584c07f54d063df/benchmarks/comparison/README.md#reproduce) to run both cadences or audit the saved timings. The [v0.3.0 results](#reproduce-the-gpupeek-v030-measurements) use the earlier one-minute fixture.

## Collection and dashboard load

Read the [results and architecture plan](SCALING.md). Run from the repository root using Python 3.10+ and the standard library. The following commands use fictional data. Only the HTTP experiments open sockets, all on loopback.

```sh
python3 -m benchmarks.fleet
python3 -m benchmarks.fleet --paced
python3 -m benchmarks.sampler
python3 -m benchmarks.outage
python3 -m benchmarks.fleet_cadence
python3 -m benchmarks.fleet_reads
python3 -m benchmarks.read_load --smoke
python3 -m benchmarks.read_load
```

- [fleet.py](fleet.py) first runs 40, 44, 80 and 90 GPUs through the collector, with a slow node, total outage and recovery. It simulates 8–13 s replies and a 15 s budget at 1/50 time. It then runs 44, 80 and 90 simultaneous contexts through the shared exporter pool at 1/100 time, comparing unbounded starts with two contexts at once. The burst timer includes admission. Individual scrape deadlines begin on admission.
- `--paced` runs only the staggered experiment. Each context gets one start per minute over three minutes at 1/20 time. Sample delays range from 8 to 13 s in 0.5 s steps, divided by 1, 5 or 10 depending on the case. Each pool has 32 exporter workers. These are queue sensitivity tests. Timings in JSON are actual test-clock milliseconds. CPU costs and OS scheduling do not scale with the delays.
- [sampler.py](sampler.py) exercises the installed fleet scheduler and production collector for 44, 80 and 90 simulated contexts. It reports scheduled-to-complete percentiles including admission, coverage and recovery with a failed collection. [outage.py](outage.py) stalls all exporters for nine contexts in the same pool for one attempt. Multiply test-clock milliseconds by 20 to get modeled milliseconds.
- [fleet_cadence.py](fleet_cadence.py) runs six scheduled 30-second intervals per context, compares two and three pools and changes how nine contexts with a shared outage are assigned. It reports missed starts separately from late completions and measures coverage against the planned number of observations. Its latency fields in seconds already include the time scale.
- [fleet_reads.py](fleet_reads.py) verifies the four fleet read paths with 90 fictional contexts, two history writers, one failed context and 16 concurrent clients. It asserts no extra collections and checks selected-context data during the writes.
- [read_load.py](read_load.py) exercises cached status, chart and full history routes with one or 16 clients. It validates successful responses, reports connection errors separately, counts backend calls and removes its temporary databases. Smoke mode uses 15 minutes instead of 24 hours and one round per case. Check the `errors` objects even when the script succeeds.

Each command prints JSON. The original `fleet.py` and `read_load.py` baselines used GPUpeek at `e351e83`. To compare those cases with another checkout, copy those two scripts into its `benchmarks/` folder and run there. The newer scenarios require fleet mode. Keep the hardware, Python version and background load comparable.

## Measure local kubectl overhead

[resources.py](resources.py) uses a temporary HOME and kubeconfig, four loopback API fixtures and the installed `kubectl`. It requires `pgrep` and `ps` on macOS or Linux to count its own child processes and sum their resident sizes. It never uses the active kubeconfig. These two runs compare list and watch collection, then closing each proxy between rounds.

```sh
python3 -m benchmarks.resources
python3 -m benchmarks.resources --ephemeral-proxies
```

## Run a bounded watch trial

This optional test uses **one live Kubernetes context**. It reads nodes, active pods and DCGM exporter metrics once per minute with inventory watches and a reusable proxy. It needs the [dashboard credentials and permissions](../README.md#access-requirements). Authenticate before starting. The current context is resolved once unless you pass `--context NAME`. Use a new private output directory and keep it outside version control.

```sh
python3 -m benchmarks.soak --hours 14 --output snapshots/watch-14h
```

The test writes aggregate `samples.jsonl` and atomically updates `report.json`. Run the following in a second terminal to maintain a local `analysis.md`. Omit `--follow` to print the analysis once. The analysis only reads the local aggregates.

```sh
python3 -m benchmarks.soak_report snapshots/watch-14h --follow
```

Use a timezone-aware `--until` timestamp instead of `--hours` for a fixed cutoff. Creating `snapshots/watch-14h/STOP` stops after the current collection. The sampler starts no new rounds after its cutoff. A pending request may take longer to drain. Keep the computer awake and connected throughout.

The in-memory SQLite measurement includes packing, rollup and commit. It excludes disk sync and leaves no on-disk workload snapshots. Failed inventories and missed minutes are counted separately from the whole-GPU coverage denominator. List passes include the initial inventory and count each resource separately. The report distinguishes successful exporter transport from usable data and compares later lists with watch reuse. It projects worker demand under similar delays without contacting additional clusters.

### Model context worker demand

```sh
python3 -m benchmarks.capacity snapshots/watch-14h
```

[capacity.py](capacity.py) replays collection durations including inventory, proxy and exporter time at the trial's sampling interval. It compares synchronized slow periods with different starting positions in the same trace. Each pool admits four contexts at once, skipping ticks during an outstanding collection. This models the effect of queueing only. The production scheduler tests separately model contention among exporter workers.

### Collect additional fields and compare cadence

For a faster live trial, use a separate output directory and set the cutoff to fit the available access window. This uses the same permissions as watch mode. The report includes aggregate performance and field counts, successive observations whose core values changed, and positive or zero energy differences across adjacent matched GPU UUIDs. Counter decreases, gaps and missing devices are excluded. The identifiers exist only in process memory.

```sh
python3 -m benchmarks.soak --hours 1 --output snapshots/faster --background-watch --sample-seconds 30
python3 -m benchmarks.soak_report snapshots/faster
python3 -m benchmarks.capacity snapshots/faster
```

If the two trials overlap, compare the same window of scheduled starts. The report uses whole cycles of both schedules, anchored to the control, and counts missed slots and failed attempts separately. Overlapping collectors add load to the same endpoints. Without source timestamps, the number of observations cannot establish the number of distinct sensor updates.

```sh
python3 -m benchmarks.soak_report snapshots/watch-14h --compare snapshots/faster
```

To compare the disk and history effects without a cluster, run `python3 -m benchmarks.history_cadence`. It builds two fictional 44-GPU, 24-hour SQLite recordings and checks time-based accounting and every chart point.

## Check a local recording

The optional [coverage report](coverage.py) reads an existing history file with SQLite read-only mode. It outputs aggregate counts and timings without identifiers or raw error text. Keep live results private.

```sh
python3 -m benchmarks.coverage usage.sqlite
```

Use `--limit N` to take the first N stored rows in context and time order. The denominator is whole GPU observations. Total loss means a nonempty inventory with no usable utilization, VRAM or power measurements. A context change or gap longer than 90 seconds ends a run. In direct mode a silent exporter may have no known device count, so also monitor exporter outcomes. The last receipt time relative to the stored timestamp excludes inventory and storage and can include up to a second of timestamp rounding.

## Reproduce the GPUpeek v0.3.0 measurements

All inputs below are fictional. These scripts run on the benchmark machine, without kubectl or a GPU. The [measured results](results/) include individual request times. No exporter URLs, database files or live snapshots are required.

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
