# Scaling GPUpeek from 44 GPUs to a fleet

**Use one collector for 80–90 GPUs in a single Kubernetes context. For 80–90 distinct contexts with 11 exporters each, pilot two pools at 60 seconds or three pools at 30 seconds.** Measure queue delay during outages before expanding. These sizes assume the simulated service times below. The pools in [fleet mode](../README.md#monitor-multiple-contexts) run in one local process. Moving collectors near the exporters remains a deployment option for high-latency environments.

The tests measure telemetry collection and HTTP reads on Python 3.14.7 on macOS. All devices, exporters and jobs below are synthetic. GPU compute throughput and Kubernetes control-plane limits require separate tests. [Run these experiments](README.md#collection-and-dashboard-load).

## What broke and what changed

| Finding | Change in this checkout | Verification |
| --- | --- | --- |
| Bursts of 16 simultaneous clients produced connection errors with a backlog of five. | Raise the HTTP listen backlog from five on this machine to at least 64. Handle disconnects while flushing headers. | 116 failures in 480 burst requests before, zero in 480 after. |
| A queued scrape could be labeled unhealthy without ever running. | Preserve health and retry order for skipped reads. Keep the gateway when the entire round was skipped. Never reuse old device readings. | In a 90-context burst, 926 reads never started in both runs. Incorrect health penalties went from 926 to zero. Capacity is still limited. |
| A deadline message could mean the worker pool was full or an exporter was slow. | Report inventory time, exporter budget, elapsed time, latest start delay, mean and p95 worker time, and four outcome counts in complete snapshots. | Tests cover returned devices, empty or failed replies, expired attempts, skipped work, recovery and late results. [Field definitions](../README.md#identity-timestamps-and-diagnostic-fields) |

## One cluster

The real collector parsed DCGM text and matched fictional inventory. One exporter serves up to four GPUs. All four sizes fit in the 32-worker pool. Inventory and the network are simulated. The fixture has no assigned workloads, so verification here checks that reported devices match the available inventory.

| GPUs | Exporters | Verified normally | One silent node | All silent | First healthy round |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 40 | 10 | 40 | 36 | 0 | 40 |
| 44 | 11 | 44 | 40 | 0 | 44 |
| 80 | 20 | 80 | 76 | 0 | 80 |
| 90 | 23 | 90 | 86 | 0 | 90 |

The scheduler totals remained available through the outage. With 23 exporters, differences in network service time and inventory size matter more than increasing the 32-worker cap in this test. [Baseline](results/fleet-before.json) · [Updated](results/fleet-after.json)

## Multiple clusters

Each simulated context has 11 exporters, 44 logical GPUs and isolated health state. A single shared pool runs the actual scrape scheduler and parser. With all deadlines starting together and 8–13 seconds of modeled work per exporter, a second wave cannot finish inside 15 seconds. Admitting two contexts at once gives each admitted context its full budget, while the rest wait outside it.

| Contexts | Total device readings | Received in burst | Received with two active | Queue drained with two active, test clock |
| ---: | ---: | ---: | ---: | ---: |
| 44 | 1,936 | 128 | 1,936 | 2.96 s |
| 80 | 3,520 | 128 | 3,520 | 5.37 s |
| 90 | 3,960 | 128 | 3,960 | 6.03 s |

The burst experiment compresses delays and deadlines by 100. One simulated minute lasts 0.60 s on the test clock. Limiting admission restored coverage but exceeded the refresh period at every size.

### Can staggered starts keep up?

The [paced test](results/fleet-paced.json) spreads each pool's contexts evenly over three simulated minutes, with a 15-second deadline per context. A round is complete only if all 44 devices arrive. The 45- and 13-context rows exercise one group in isolation. They do not measure multiple groups sharing an upstream network.

| Contexts per pool | Modeled mean service per exporter | Complete rounds | Device readings |
| ---: | ---: | ---: | ---: |
| 90 | 10.50 s | 2 / 270 | 132 / 11,880 |
| 90 | 2.10 s | 152 / 270 | 8,440 / 11,880 |
| 90 | 1.05 s | 270 / 270 | 11,880 / 11,880 |
| 45 | 2.10 s | 135 / 135 | 5,940 / 5,940 |
| 13 | 10.50 s | 39 / 39 | 1,716 / 1,716 |

A [repeat with worker timing enabled](results/fleet-paced-repeat.json) completed 151 of 270 rounds in the 90-context, 2.1 s case. The four other completion counts were unchanged.

A 90-context fleet needs 990 reads per minute. At 32 workers the ideal ceiling is **1.94 seconds of mean worker time per read** (32 × 60 / 990). Targeting 80% occupancy leaves **1.55 seconds**. Use `collection.exporters.meanReadMs` on fully completed rounds. This includes connection, reply and parsing. A whole refresh's duration cannot substitute for that mean. Excluding expired requests biases timing toward faster exporters during an outage.

For initial sizing, divide the expected worker-seconds per minute by 1,536 (32 workers × 60 s × 0.8), rounding up. At 2.1 s, pilot two pools of 45 contexts. At 10.5 s, the math suggests seven pools of up to 13. First try moving collection closer to the exporters to reduce service time. Recheck under real network and API limits before provisioning. The 80% target is a proposed margin.

### What the fleet scheduler changes

The earlier paced test starts work without a context admission limit. The [fleet scheduler test](results/sampler.json) runs the production scheduler with four concurrent collections per pool. Each collection owns a context, uses that pool’s 32 exporter workers, and starts its exporter budget on admission. The scheduler skips missed ticks and prevents overlapping attempts for the same context. Scheduled-to-complete time includes time waiting for admission.

| Contexts | Pools | Complete attempts | Modeled p95 scheduled to complete | Past next tick |
| ---: | ---: | ---: | ---: | ---: |
| 44 | 2 | 132 / 132 | 3.02 s | 0 |
| 80 | 2 | 240 / 240 | 2.95 s | 0 |
| 90 | 1 | 270 / 270 | 34.01 s | 0 |
| 90 | 2 | 270 / 270 | 3.05 s | 0 |

All cases use a modeled 2.1 s mean service time, 15 s scrape budget and 60 s cadence. The first three attempts per context are measured at 20× speed with mocked inventory and network. Delays scale down, while CPU and scheduling overhead do not. At 90 contexts a single pool spends a modeled 30.94 s at p95 waiting to start. A short run can finish all attempts and still be unsustainable at that demand.

An injected collection timeout on the second attempt for one context left all 267 peer attempts complete. The timed-out context recovered on its next attempt. The two-pool p95 was 3.04 s across all attempts. A timeout before inventory follows the collection retry path. A partial exporter outage preserves inventory and continues on the normal cadence.

### What happens when nine contexts lose all their exporters?

The [correlated outage test](results/outage.json) stalls all 99 exporter requests in nine adjacent assignments to one pool on their second attempt. Scheduler counts remained available. Core measurements fell from 3,960 to 3,564 and returned to 3,960 on the next attempts. No healthy context lost coverage.

| Group | Contexts | Baseline p95 | Outage p95 |
| --- | ---: | ---: | ---: |
| Affected | 9 | 3.00 s | 34.94 s |
| Healthy in the same pool | 36 | 3.00 s | 24.77 s |
| Healthy in the other pool | 45 | 3.00 s | 2.99 s |

Times include admission and use the same modeled seconds as above. Admission delay alone rose to 20.77 s at p95 for same-pool peers. Monitor each pool separately. A healthy fleet-wide median can hide that delay. The test uses staggered starts and at most four concurrent contexts per pool. It counts the first 270 attempts, excluding five later background attempts.

## Dashboard load

Each size used 1,441 readings in a fresh SQLite file, one two-GPU job per node, a warmed snapshot and gzip. Each route received 21 serial requests and five synchronized bursts of 16 new loopback connections. The table covers the bursts only. Latency runs through the final byte, excluding client validation. A failed request never enters a latency percentile.

| GPUs | Valid before | Valid after | Cached status p95 after | DCGM charts p95 after | Full history p95 after |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 44 | 179 / 240 | 240 / 240 | 2.92 ms | 4.23 ms | 7.80 ms |
| 90 | 185 / 240 | 240 / 240 | 2.92 ms | 4.25 ms | 7.00 ms |

The updated server shared each 16-reader burst of identical chart or history requests in one backend query. Cached status requests triggered zero additional collections. Serial requests passed in both versions. These are warm reads with no concurrent writer, workload churn or browser rendering. The larger listen queue absorbs a burst. It does not impose a handler concurrency limit. [Baseline](results/read-load-before.json) · [Updated](results/read-load-after.json)

### Reads while writing fleet history

The [90-context HTTP test](results/fleet-reads.json) warmed 89 fictional 44-GPU snapshots and left one context failed. Two SQLite writers completed 63 and 66 commits during five bursts of 16 requests per route. All 320 responses passed content and context checks. No request triggered another collection. The test used short histories and no background collection during reads.

| Route | Valid responses | p95 on loopback |
| --- | ---: | ---: |
| Fleet summary | 80 / 80 | 27.93 ms |
| Selected status | 80 / 80 | 5.94 ms |
| Selected charts | 80 / 80 | 7.77 ms |
| Selected history | 80 / 80 | 11.84 ms |

A [repeat on the final dashboard code](results/fleet-reads-repeat.json) verified another 320 responses during 100 commits, with zero extra collections. Fleet summary p95 was 16.11 ms. Treat the difference between runs as timing variation.

## Local resource cost

We ran the actual `kubectl` against four isolated loopback Kubernetes API fixtures. Each context had 11 exporters and 44 GPUs. The dashboard ran two rounds three seconds apart using two pools with two context workers each. All 176 GPUs were verified every time. Each mode completed 88 exporter requests. The watch test also confirmed a node update arrived via the correct context.

| Mode | Lists / watches opened | Idle child processes | Summed child RSS | Median repeat collection |
| --- | ---: | ---: | ---: | ---: |
| [List, reuse proxy](results/resources.json) | 16 / 0 | 8 | 239.81 MiB | 73.06 ms |
| [Watch, reuse proxy](results/resources.json) | 8 / 8 | 16 | 579.75 MiB | 15.06 ms |
| [List, close proxies after use](results/resources-ephemeral.json) | 16 / 0 | 0 | 0 MiB | 163.40 ms |

Use `--ephemeral-proxies` with list mode when idle processes are the binding constraint. Check connection setup and the cost of new API requests first. For high-latency environments, pilot watch reuse on smaller groups close to the exporters. The RSS snapshot excludes GPUpeek itself and transient list processes. It counts shared pages repeatedly. These values cannot predict unique or peak memory on a 90-context deployment.

## Timing the inventory renewals

A watch avoids frequent lists but eventually expires. Contexts started during one minute can all need fresh node and pod lists during the same later minute. Measure the average duration of the entire collection as well as mean exporter time. For example, at 90 contexts a four-second average collection occupies six context workers before headroom. The [capacity replay](README.md#model-context-worker-demand) checks how much worse a burst could be than this average suggests.

Fleet mode requests different initial watch lifetimes within each pool. The first six assignments use 300, 150, 30, 210, 90 and 270 seconds, then the pattern repeats. Both resources in a context request the same lifetime. Later watches request 300 seconds. This spreads the expected renewal over six collection ticks when lists are fast and streams stay open until their timeout. Idle streams, server-side timeouts and shared disconnects can still align. A disconnected stream always requires a fresh list.

### Keep relists off the foreground collection path

With `--background-watch`, the collector tries to replace each five-minute stream 30 seconds before expiry. A bounded set of background workers lists and opens replacements, while the foreground reads the active, valid map. New events apply to a private map until handover. Concurrent updates that disagree with the replacement block the swap. Each watch has at most one speculative attempt and all contexts share a limit of eight concurrent attempts per process. Track both renewal failures and collection latency. In a shared disconnect, ordinary foreground lists can still dominate latency.

### Cost of faster collection

The [24-hour SQLite test](results/history-cadence.json) used 44 fictional GPUs. Both cadences recorded 528 reserved GPU-hours and 48 sustained idle GPU-hours with no skipped hours. Sampling twice as often doubled storage. The full history query loads more data per request than the chart path. These figures are local backend timings with synthetic payloads and no network traffic.

| Cadence | Chart points | SQLite bytes | Write p95 | Chart query p95 | Full history query p95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 60 seconds | 1,441 | 3,112,960 | 0.684 ms | 0.801 ms | 25.167 ms |
| 30 seconds | 2,881 | 6,250,496 | 0.695 ms | 1.181 ms | 44.794 ms |

For a separate HTTP comparison with Prometheus and Grafana, see the [512-GPU fixture at both intervals](https://github.com/hrittikhere/gpupeek/blob/1455641e8c45baaa939b3da21584c07f54d063df/benchmarks/comparison/README.md). Both fixtures use synthetic data. The workload size and the timed portions of the request differ.

### Can 90 contexts refresh every 30 seconds?

At 30 seconds, 90 contexts of 11 exporters require 1,980 requests per minute. A 2.1 s mean response time would occupy 69.3 exporter workers before headroom. At an 80% target use three 32-worker pools as a starting estimate. Check end-to-end context duration separately. In production, reserve faster collection for contexts where the source updates often enough to justify the extra requests.

The [30-second scheduler test](results/fleet-cadence.json) counts six planned starts per context, including any starts the scheduler missed. It uses four context workers per pool and the same modeled 2.1 s mean service time, 15 s scrape budget and 20× time scale as the 60-second test.

| Contexts | Pools | Complete / planned | Missed starts | p95 queue | p95 scheduled to complete |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 80 | 2 | 480 / 480 | 0 | 10.99 s | 14.22 s |
| 80 | 3 | 480 / 480 | 0 | 0.12 s | 2.96 s |
| 90 | 2 | 499 / 540 | 41 | 31.07 s | 34.16 s |
| 90 | 3 | 540 / 540 | 0 | 0.10 s | 2.96 s |

With 90 contexts and two pools, every attempt that started returned all five metrics, yet only 92.4% of planned observations arrived. Of the 499 attempts, 90 finished after their next tick. Overruns can fall beyond the test window and overlap with missed starts. Monitor both counters separately. The test mocks the network and inventory and omits persistent writes.

### Ordering contexts that share an outage

We made 99 exporters in nine contexts silent for their second scheduled attempt. We kept the three pools and changed the positions of those contexts in the startup list. Position determines both the pool and the scheduled start. Peer p95 below covers healthy contexts in affected pools during that attempt.

| Positions in the startup list, starting at zero | Healthy peer attempts with complete coverage, all six intervals | Outage peer p95 | Affected contexts recovered next tick |
| --- | ---: | ---: | ---: |
| 0, 3, …, 24 in one pool | 486 / 486 | 28.96 s | 8 / 9 |
| 0 through 8 in three pools | 483 / 486 | 15.20 s | 9 / 9 |
| 0, 10, …, 80 in three pools, three repeats | 1,458 / 1,458 | 8.65–8.84 s | 27 / 27 |

With one affected pool, its 21 healthy neighbors waited the longest. The other 60 contexts saw a p95 of 2.96 s. Assigning the first nine entries across all three pools put three silent contexts in each pool in quick succession. Three healthy collections returned partial measurements. Interleaving those entries gave each pool ten modeled seconds between affected starts. Only the nine deliberately silent collections lost coverage in each repeat.

For contexts that share a gateway or provider, distribute their entries across the list and check the resulting pool assignments. The CLI assigns position `i` to pool `i % pools` and spreads the starts over the sampling interval. A spacing that is a multiple of the pool count will keep every affected context in the same pool. Check the real topology before applying this pattern. The experiment changes the timing of the failure as well as its distribution, and cannot predict a simultaneous control-plane outage.

A [second run](results/fleet-cadence-repeat.json) checked the dashboard's new completed-attempt and missed-start counters against the next scheduled slot. At 90 healthy contexts, two pools missed 47 starts while three completed all 540. The interleaved arrangement again preserved 1,458 of 1,458 healthy peer attempts across three repeats. Its outage peer p95 ranged from 8.76 to 8.95 s.

## Routing and rollout

1. **Check a single live context.** Use the [watch trial](README.md#run-a-bounded-watch-trial) for a sustained measurement spanning cold start, relists and workload changes. Compare total duration with inventory, gateway, first device, queue and worker time. Compare coverage with placement verification. A fresh pod can cause GPUpeek to withhold readings intentionally. Check two consecutive rounds of lost telemetry separately from collection errors.
2. **Pilot a few explicit contexts.** The CLI assigns contexts to pools round-robin in input order. Staggered starts, per-context health and diagnostics, capped retry delays with jitter and context-specific SQLite files limit interference. Keep unrelated workloads away from a known unreliable route. Put contexts with separate access requirements in separate processes. The key covers the entire startup list.
3. **Serve summaries first.** The server publishes a complete cached sample and a small summary together. Overview reads never call Kubernetes. Read node, pod and history details only for the selected context. Weight utilization by contributing GPU count and memory by measured capacity. Show watts with coverage. Keep sums disabled for overlapping or unverified hardware. A repeated UUID can invalidate the operator’s disjointness claim, but missing UUIDs can hide overlap.
4. **Validate resource limits.** Each live watched context can retain two watch processes plus one gateway and its guard. At 90 contexts, budget for up to 360 children and 270 persistent pipes before transient reads and sockets. Worker limits apply to active collections, not retained processes. Measure file handles, CPU, RSS, authentication refreshes, API throttling and simultaneous watch restarts on a small sample. If a collector reaches its host or API limit, split responsibility across hosts near the exporters. The current CLI does not federate remote GPUpeek instances.
5. **Expand only on evidence.** Suggested pilot gates are at least 99% usable observations per core metric, p95 scheduled-to-complete under 30 seconds per healthy pool at a 60-second cadence, recovery on the next healthy cycle, and zero extra exporter reads or errors in a cached 16-reader burst. Count missed slots and failed inventories separately. Stop expanding if one failure degrades another context’s coverage. Validate with real history retention, concurrent readers and an observed full watch renewal.

For operator triage, the fleet table shows status, last sample age, coverage, capacity, failures and gaps. Open **Collection health** to compare placement, transport and optional device counters. Inspect Xid, ECC or throttle data only where the exporter supplies them. A zero and an absent reading have different meanings. [Metric definitions](../README.md#metric-reference)
