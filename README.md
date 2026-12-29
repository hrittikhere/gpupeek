# GPUpeek

Find a free GPU on a Kubernetes cluster, see which pods hold the others, and check how much memory each device is using. GPUpeek runs on your laptop with Python and `kubectl`. It reads NVIDIA DCGM Exporter directly through the Kubernetes API, so you can use it without running Prometheus or Grafana.

## Try it in 30 seconds

From the repository root, run the demo with **Python 3.10+**. It uses fictional data and never calls Kubernetes.

```sh
python3 -m gpupeek --demo
```

Open [127.0.0.1:8794](http://127.0.0.1:8794/) if your browser doesn't open automatically. Press Ctrl-C to stop.

## Features

These screenshots come from the offline demo. Run `python3 -m gpupeek --demo` to explore the same nodes and pods.

### Find free GPUs across nodes

See how many GPUs are free, filter for nodes with capacity, and copy the names of fully free nodes. In this example, **11 of 24 GPUs** are available, but only **two nodes** can fit a job that needs four GPUs on one host.

![GPUpeek showing six nodes, 11 free GPUs, five pods, memory bars and free device indices](docs/images/overview.png)

### Check whether a job fits

Set the **free GPUs per node**, **nodes needed** and **GPU model**. For three nodes with four GB300s each, the demo is one node short. **Copy matching nodes** puts all eligible hostnames on the clipboard, one per line. The finder checks GPU capacity only. Review taints, CPU, memory, quotas and placement rules before submitting a job.

![The finder lists worker-01 and worker-02 and shows a one-node shortfall for three four-GPU nodes](docs/images/finder.png)

**DCGM verified** requires fresh, confirmed free device IDs. Choose **Scheduler only** when exporters are unavailable. This mode relies on Kubernetes reservations. Both modes exclude nodes with unresolved activity on unreserved GPUs, uncertain whole-GPU counts or scheduling restrictions.

### Match each GPU to a workload

Expand **worker-05** to see the pod, namespace, submitter source, service account and Linux container UID. GPU 2 has 0% utilization, but the notebook still holds it. GPU 3 is free.

![Expanded worker-05 with a two-GPU speech job, an idle notebook and one free device](docs/images/devices.png)

### Compare per-GPU DCGM metrics

On **worker-06**, the same pod holds GPUs 0 and 1. GPU 1 draws more power even though its utilization is lower in this sample. The compact view shows memory used and capacity, utilization, temperature, board power and NVLink throughput side by side for each reading.

<img src="docs/images/gpu-pair.png" width="710" alt="Compact GPU cards for inference-blue showing 119.0 and 119.6 GiB used, 12% and 8% utilization, 32 and 36 degrees Celsius, 300 and 465 watts, and 14.2 and 19.6 GB/s of NVLink traffic">

### See free counts before the metrics arrive

Free counts appear as soon as Kubernetes lists the nodes and pods. Device details follow as each exporter answers, so one slow or dead exporter doesn't hold up the page.

### Know when a number is uncertain

GPUpeek withholds what it cannot verify and gives the reason when you expand the node. It also points out:

- GPUs that Kubernetes cannot allocate, for example after a hardware failure
- GPUs in use although no pod holds them
- nodes that offer MIG slices or time-sliced GPUs, which it leaves out of the totals
- the tolerations a pod needs to run on a tainted node

See [how availability works](#how-availability-works) for the exact rules.

### Find out who submitted a workload

Open **Submitter diagnostics** under GPU workloads to see which identities are audited, declared or unknown. Check the audit file status and the configured annotation and label keys. [How attribution works](#who-submitted-the-workload) explains what each source establishes.

![Five demo workloads with two audited submitters, one declared identity and two unknowns, plus the keys checked](docs/images/submitters.png)

### Read a cluster safely

GPUpeek only reads from the cluster, and its page is available only on your computer. It doesn't trust exporter pods: it never follows their redirects, which could otherwise [send your login token elsewhere](#access-requirements).

### Review usage and sustained idle time

Open **Usage history** to explore the last 15 minutes, hour or day. Move the slider or point at a chart to compare free GPUs, utilization, VRAM and power at the same instant. Each metric shows how many GPUs contributed. The break in the demo charts is a gap in collection.

![An hour of GPU capacity and DCGM readings, GPU-hours by submitter, and a notebook with 15 minutes of verified zero utilization](docs/images/history.png)

The demo notebook holds **19 GiB** even after 15 minutes of zero utilization. It remains allocated. The tables show estimated reserved, idle and skipped GPU-hours by submitter and the evidence for each current pod. See [local history](#record-usage-locally) for setup and [metric reference](#metric-reference) for the calculations.

## Connect to a cluster

Check the context first. GPUpeek selects the current context at startup and keeps using it until you restart.

```sh
kubectl config current-context
python3 -m gpupeek
```

For a reusable command, install the checkout inside a virtual environment. There are no Python runtime dependencies outside the standard library.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
gpupeek --help
```

On Windows use `.venv\Scripts\Activate.ps1` in PowerShell. Each command below also works with `python -m gpupeek` instead of `gpupeek`.

| Goal | Command |
| --- | --- |
| Choose a context and local port | `gpupeek --context research --port 8800` |
| Limit exporter discovery to a trusted namespace | `gpupeek --exporter-namespace gpu-operator --exporter-port 9400` |
| Show scheduler counts without contacting exporters | `gpupeek --no-metrics` |
| Count nodes with a custom taint as available | `gpupeek --tolerate dedicated=ml` |
| Collect one JSON reading for a script | `gpupeek --once` |
| Collect history in the background and keep seven days | `gpupeek --history usage.sqlite --retention-days 7` |
| Start without opening a browser | `gpupeek --no-browser` |

### Access requirements

Use an existing kubeconfig with permission to list nodes and pods across namespaces. If its server URL has a path, as with vCluster Platform or Rancher, you need `kubectl` 1.34 or newer. Older versions leave the path out of these reads. To read telemetry, the account also needs permission to get the `pods/proxy` subresource in the exporter namespace. Check the relevant permissions with your cluster administrator or run these checks, replacing `gpu-operator` as appropriate.

```sh
kubectl auth can-i list nodes
kubectl auth can-i list pods --all-namespaces
kubectl auth can-i get pods --subresource=proxy -n gpu-operator
```

The built-in `view` role is not enough. An administrator can grant the missing access with these two roles. Replace `gpu-operator` with the exporter's namespace. The second role allows GET requests to any port of any pod in that namespace.

```yaml
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: gpupeek}
rules:
- {apiGroups: [""], resources: [nodes, pods], verbs: [list]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: gpupeek-telemetry, namespace: gpu-operator}
rules:
- {apiGroups: [""], resources: [pods/proxy], verbs: [get]}
```

They take effect once they are bound to the user.

```sh
kubectl create clusterrolebinding gpupeek --clusterrole=gpupeek --user=NAME
kubectl create rolebinding gpupeek-telemetry -n gpu-operator --role=gpupeek-telemetry --user=NAME
```

GPUpeek discovers running pods by names, container names or app labels containing `dcgm-exporter`. It reads `/metrics` from one exporter per node on port 9400 by default. If other people can create pods in the cluster, set `--exporter-namespace` to the namespace you trust. The dashboard makes no cluster changes and never executes commands in pods.

Anyone who can create a pod can give it an exporter's name, so GPUpeek does not trust exporter replies. `kubectl get --raw` would follow a redirect from such a pod and send your token to its target. GPUpeek instead reads exporters through a `kubectl proxy` that runs only during a refresh and accepts only exporter metrics paths. It listens on a Unix socket that only your user can open. On Windows it is a loopback port that answers only under a random path, which other local users cannot guess. GPUpeek never follows a redirect and shows no telemetry for that node. The numbers are still whatever a pod reports, so `--exporter-namespace` remains the way to say which exporters you trust.

## How availability works

- **Free** counts allocatable `nvidia.com/gpu` units remaining after bound, nonterminal pod requests. GPUpeek excludes unready, cordoned and deleting nodes, and nodes with a `NoSchedule` or `NoExecute` taint. CPU, memory, affinity and quotas can still prevent scheduling. Only pods that your account can list count. If several clusters use the same nodes, treat free counts as an upper limit.
- **Taints** keyed `nvidia.com/gpu` don't hide a node. By Kubernetes convention that key keeps a node for pods that request GPUs. Some clusters add the matching toleration for you. On others your pod must declare it, so expand a node to see which tolerations it needs. Use `--tolerate KEY` or `--tolerate KEY=VALUE` for other taints your pods accept, and repeat the flag for more.
- **Allocated** includes reservations while containers start or terminate. **Idle** means an allocated device reported 0% utilization in this sample. A short gap between kernels can produce this reading.
- **Provisional** means a pod is less than a minute old or lacks a start time. Old exporter readings can name a previous pod. GPUpeek keeps the scheduler count, withholds the ambiguous assignment and waits to confirm free indices on that node.
- **Activity without a pod** flags a scheduler-free device showing at least 5% utilization or over 1 GiB used on repeated readings at least 55 seconds apart. A process outside Kubernetes can cause this. The scheduler count stays visible. The page remembers the warning by context, node and device through exporter failures. A fresh assignment or clear reading can resolve it. The warning lasts only in the open page.
- **Unverified** means the device count or pod mappings disagree, or exporter data is missing. GPUpeek keeps scheduler counts visible and withholds uncertain device assignments. Cached readings carry their age and do not count toward current DCGM verification. Expand the node to see the reason.
- **Memory** is device-wide VRAM from DCGM. Power and NVLink throughput appear when the exporter exposes them. A dash means no reading.
- **Shared / MIG** marks nodes that offer MIG slices or time-sliced GPUs. GPUpeek targets exclusive whole GPUs, so it leaves these nodes out of the totals. A node that offers whole GPUs next to MIG slices stays in, with its whole GPUs. GPUpeek recognizes the labels of NVIDIA's GPU Operator and GKE. A **GPU count discrepancy** also excludes a node from whole-GPU totals and history. For example, 32 allocatable units with a physical count label of four stay excluded even if the exporter fails. A large unexplained shortfall in devices seen by DCGM can also trigger this safeguard. Expand the row for the raw counts. MPS and DRA allocation accounting are outside its scope.

### Who submitted the workload?

GPUpeek shows the source beside each identity. It never uses the computer's login name, file owner, service account or container UID as the human submitter.

1. With `--audit-log /path/to/events.jsonl`, GPUpeek reads a local Kubernetes audit export with one event per line. Repeat the flag for rotated files or several API servers. It matches the events that created a pod or its workload by namespace, name and UID, skips system identities, and follows the controller references recorded at creation. **Owner reference** marks a name found through a link that someone could have made up. Such a link comes from the pod as it is now, or from an account outside the [explicit controller list](gpupeek/identity.py). A custom service account in `kube-system` alone cannot establish an audited parent link. If a portal acts for a person, GPUpeek names the person and adds `via` and the portal's account. With `kubectl --as-group=system:masters` an administrator can type any name, so GPUpeek names the account that signed in and adds `as` and the typed name. The name is the creator of the workload. GPUpeek doesn't show who scaled or changed it later. An audit identity can still represent a shared account.
2. Otherwise it checks pod annotations and labels in order of key preference. Defaults are `submitted-by`, `kubeflow.org/user`, `hub.jupyter.org/username` and `username`. Set `--user-key team.example/submitter` to replace the defaults. Repeat the flag to supply more keys. These are declared values and can be edited.
3. **Unknown** means neither source provided a usable identity. The expanded view lists the service account and Linux container UID separately. A missing or unreadable audit file leaves the dashboard usable with reduced attribution coverage.

For controller-created pods, propagate a submitter annotation through the workload's pod template or supply an authorized audit export containing the relevant create events. GPUpeek reads the audit file on each refresh. Keep that file private and scoped to the selected cluster.

Only the `RequestResponse` audit level records the UID of a new object. This rule is enough if it comes first in the policy, because the first matching rule counts. Add the API groups of other controllers that create GPU pods, such as `kubeflow.org`. Server-side apply creates objects with `patch`.

```yaml
- level: RequestResponse
  verbs: [create, patch]
  resources:
  - {group: "", resources: [pods]}
  - {group: apps}
  - {group: batch}
```

Cloud services often wrap each event. Extract the original events first, for example with `jq -r '.events[].message' export.json > events.jsonl`.

## Metric reference

### Device telemetry

GPUpeek reads the following subset of [NVIDIA DCGM Exporter metrics](https://github.com/NVIDIA/dcgm-exporter/blob/main/etc/default-counters.csv). The first column omits the common `DCGM_FI_DEV_` prefix. For example, the full name for GPU utilization is `DCGM_FI_DEV_GPU_UTIL_RATIO`. JSON fields below live in `nodes[].devices[]`. SQLite stores the same normalized readings when history is enabled.

| DCGM metric suffix | Stored field and unit | Report field | Calculation |
| --- | --- | --- | --- |
| `FB_USED_BYTES` | `used` in bytes | `memory_used_gib` | Used bytes ÷ 2³⁰ |
| `FB_CAPACITY_BYTES` | `capacity` in bytes | `memory_capacity_gib` | Capacity bytes ÷ 2³⁰ |
| `FB_FREE_BYTES` | `freeBytes` in bytes | `memory_free_gib` | Free bytes ÷ 2³⁰ |
| `FB_RESERVED_BYTES` | `reserved` in bytes | `memory_reserved_gib` | Reserved bytes ÷ 2³⁰ |
| Derived VRAM occupancy | Calculated from `used` and `capacity` | `memory_used_pct` | 100 × used ÷ capacity |
| `GPU_UTIL_RATIO` | `util` as a fraction from 0 to 1 | `utilization_pct` | 100 × utilization ratio |
| `GPU_TEMP_CELSIUS` | `temperature` in °C | `temperature_c` | Direct reading |
| `BOARD_POWER_WATTS` | `watts` in W | `power_w` | Direct reading of board power |
| `NVLINK_THROUGHPUT_BYTES_PER_SECOND` | `nvlink` in bytes/s | `nvlink_gb_s` | Throughput across all lanes ÷ 10⁹ |

**Reading the numbers.** VRAM occupancy and GPU utilization measure different things. GPU 0 in the [compact view](#compare-per-gpu-dcgm-metrics) holds 119.0 GiB out of 277.5 GiB, or **42.9% of capacity**. Its utilization ratio of 0.12 displays as **12%**. The exporter already supplies an NVLink rate, so 14,200,000,000 bytes/s displays as **14.2 GB/s**. The dashboard rounds for display. Reports use the underlying readings.

**Compatibility.** GPUpeek also accepts the older suffixes `FB_USED`, `FB_FREE`, `FB_RESERVED` and `FB_TOTAL` (MiB × 2²⁰), `GPU_UTIL` (percent ÷ 100), `GPU_TEMP` (°C), `POWER_USAGE` (W), and `NVLINK_BANDWIDTH_TOTAL` or `NVLINK_THROUGHPUT_TOTAL` (MB/s × 10⁶). If capacity is absent, GPUpeek adds used and free bytes, plus reserved bytes when available. It omits invalid capacity and skips missing readings. A dash in the dashboard means unavailable. A measured zero is retained.

### Kubernetes fields and calculated status

| Dashboard field | Stored JSON fields | Source or rule |
| --- | --- | --- |
| Device and workload | `devices[].id`, `pod`, `container` | DCGM's node-local GPU index, namespace/pod and container labels. Match within the same node. The exporter's hostname label must be the node name, its hostname label or address, or the exporter pod's own name. |
| Allocation | `devices[].state`, `idle` | Devices are `allocated` when DCGM and Kubernetes agree on the pod. The others are `free` or `held` on a verified node, and otherwise `unknown`. Held means that the node is blocked, or that Kubernetes cannot allocate every GPU on it. Only an allocated device with an exact zero utilization reading is marked idle. |
| Mapping confidence | `nodes[].verified`, `provisional`, `telemetry`, optional `devices[].conflict`, `mig` | Device count must equal the node total. Per-pod GPU counts must agree with bound requests. Conflicting claims or identified sharing prevent verification. `telemetry` says why a node with GPUs is not verified. |
| Node status | `nodes[].name`, `model`, `ready`, `reason`, `shared`, `taints` | Node name, product label or else DCGM's model name, Ready condition, the reason a node is excluded, whether it offers MIG slices or time-sliced GPUs, and its `NoSchedule` and `NoExecute` taints. |
| GPU units | `nodes[].capacity`, `allocatable`, optional `physical`, `uncertain` | Raw Kubernetes units and physical GPU count label, when present. A discrepancy can make the conversion to whole GPUs uncertain. |
| Node capacity | `nodes[].total`, `allocated`, `free` | Total is the maximum of GPU capacity, allocatable count, GPU count label and bound pod demand. The label doesn't count on nodes that offer MIG slices, because it includes the GPUs that are split. Allocated sums bound pod demand. Eligible nodes have `max(0, allocatable − allocated)` free, otherwise zero. |
| Pod reservation | `nodes[].jobs[].pod`, `uid`, `count`, `started`, optional `recent` | Namespace/pod, Kubernetes pod UID, requested GPUs and the pod's start time. `recent` marks a pod in its first minute. Use the larger of request and limit per container. Compare steady-state demand against peak init demand, including restartable sidecars, then add pod overhead. |
| Identity checks | `identity.audit`, `identity.keys`, optional `jobs[].identityReason` | Audit availability, ordered metadata keys and a diagnostic when attribution fails. |
| Submitted by | `jobs[].user`, `source` | Audit actor or declared metadata and its provenance. An empty user displays as Unknown, and the source can say why. |
| Runtime identity | `jobs[].account`, `runtime` | Pod service account and a map of container name to numeric Linux UID from container status. UID 0 is valid and does not identify a human submitter. |
| Cluster summary | `cluster`, `time`, `waiting`, `nodes[]`, optional `demo`, `unsaved` | Context, UTC reading time, GPU demand from unscheduled pods, node list, demo flag, and whether saving this reading failed. Pending demand is excluded from allocated counts. |

The header sums the free and total counts of nodes with whole GPUs. Free percentage is `100 × sum(free) ÷ sum(total)`, rounded to a whole percent when total is positive. A fully free node has `free = total > 0`. A fully allocated node has `allocated ≥ total > 0`. Free VRAM on a reserved device does not increase scheduler availability.

## Record usage locally

**History is off by default.** With `--history`, the server starts collecting right away and samples about once per minute even with the browser closed. Browser refreshes share the same collector. Stop the process to stop background collection. The report command reads the file locally and prints per-pod JSON across all saved contexts.

```sh
gpupeek --history usage.sqlite
# After taking several readings, stop the server with Ctrl-C.
gpupeek --report usage.sqlite
```

Add `--retention-days 7` to remove samples older than seven days for the selected context on each write. Without this option, existing rows are kept. Deleting rows lets SQLite reuse space and may leave the file size unchanged.

The plain `--demo` dashboard generates a fictional timeline in memory. Running `--demo --history demo.sqlite` instead shows only the demo samples you actually record. No simulated backlog is written.

### How to read the charts and tables

The local endpoint `/history?minutes=15` also accepts `60` and `1440`. It returns aggregates for the startup context. Each chart point represents a completed reading. Missing values are null and intervals over 90 seconds break the line.

| Display | Calculation |
| --- | --- |
| Free GPUs | Sum of scheduler-free whole GPUs in that reading |
| Utilization | Mean of measured GPU utilization ratios × 100, including free devices |
| VRAM used | 100 × sum of used bytes ÷ sum of capacities for GPUs that report both |
| Board power | Sum of measured watts ÷ 1,000 in kW. Partial coverage can understate power. |
| GPU-hours by submitter | Group by user and identity source. Count only the part of each reservation interval in the selected window. Idle hours are a subset of reserved hours. Skipped hours cover gaps longer than six minutes. |
| Current reservations | Reservation age from pod start time or first observation. Utilization and GiB per GPU average available verified device readings over the last 15 minutes. |
| Samples | Number of one-minute periods with complete utilization readings for the pod, out of the expected periods in the last 15 minutes of its lifetime. |

**Sustained idle** requires at least 16 confirmed zero readings spanning at least 15 minutes on the same assigned GPUs, with no gap over 90 seconds. Activity, missing utilization, an unverified mapping, a changed assignment or a replacement pod interrupts the streak. Once confirmed, the full observed streak contributes to estimated idle GPU-hours within the selected window. A single zero only affects the live view. GPUpeek never releases a reservation.

### What gets stored

With `--history`, every successful collection writes one row to `samples`. The primary key is `(cluster, ts)`. Here `cluster` is the context name, `ts` is Unix time in whole seconds, and `payload` contains the JSON snapshot returned by `--once` or `/status`. A second reading for the same context and second replaces that row. The server reuses cached results for eight seconds. Cache hits do not write extra rows. Allow about 2.6 kB per 8-GPU node and reading. Twenty such nodes read every minute add about 75 MB a day.

The page shows free counts before all exporters have answered. It asks for `/status?seen=0` and then for newer readings until one has no `partial` number. In a partial reading, `pending` marks nodes whose exporter has not answered yet. Plain `/status` waits for the complete reading, and only that is stored.

The snapshot includes the device readings, workload identities and scheduling fields listed [above](#metric-reference). Raw manifests, audit events, kubeconfig credentials and full exporter responses are excluded. Derived percentages, report summaries and GPU-hours are computed on demand.

### Reproduce the two-GPU example

Use a fresh demo database to compare the [screenshot](#compare-per-gpu-dcgm-metrics) with the report.

```sh
python3 -m gpupeek --demo --once --history demo.sqlite
python3 -m gpupeek --report demo.sqlite
```

The `serving/inference-blue` entry contains a `dcgm` object. Each metric has `samples`, `mean` and `peak`. One snapshot of two assigned GPUs gives two observations per available metric.

| Metric | GPU 0 | GPU 1 | Mean | Peak |
| --- | ---: | ---: | ---: | ---: |
| VRAM used (GiB) | 119.0 | 119.6 | 119.3 | 119.6 |
| VRAM capacity (GiB) | 277.5 | 277.5 | 277.5 | 277.5 |
| VRAM occupancy | 42.9% | 43.1% | 43.0% | 43.1% |
| GPU utilization | 12% | 8% | 10% | 12% |
| Temperature (°C) | 32 | 36 | 34 | 36 |
| Board power (W) | 300 | 465 | 382.5 | 465 |
| NVLink (GB/s) | 14.2 | 19.6 | 16.9 | 19.6 |

**DCGM statistics** group readings by context, submitter, identity source and namespace/pod. Each `allocated` device contributes one observation per available metric per snapshot. Mean is the arithmetic average across those observations. Peak is the largest individual reading. For example, the 382.5 W mean describes one GPU on average. The two boards together draw 765 W in that sample. The report rounds results to four decimal places, while this table rounds occupancy to one decimal place. Missing fields are skipped independently. With no such readings, `dcgm` is empty.

**Estimated GPU-hours** use scheduler reservations, including those without device telemetry. GPUpeek matches consecutive readings on the same node by namespace, pod name and pod UID. When a UID is missing it compares pod start times. For legacy readings with neither identifier, only the CLI report retains the older submitter-based estimate. A replacement UID breaks continuity even when the name stays the same. For a continuous reservation GPUpeek adds `min(previous count, current count) × elapsed seconds ÷ 3600`. A single snapshot gives zero hours. Two GPUs held over a three-minute interval add 0.1 GPU-hours. Intervals longer than six minutes count as `skipped_gpu_hours` instead. Each pod loses about one interval on average, so sample every minute if your jobs are short. Nodes that offer MIG slices or time-sliced GPUs are left out. These estimates are unsuitable for billing.

Browser polling pauses in a hidden tab. The server sampler continues with `--history`. To collect a single reading from a scheduled task without running a server, use the following command. The scheduler's `PATH` must include `kubectl` and any login plugin.

```sh
gpupeek --context research --once --history usage.sqlite > /dev/null
```

## Privacy and troubleshooting

The web server listens on IPv4 loopback only. Anyone with access to that local port can read the dashboard. To open it from another machine, start GPUpeek with `--no-browser` and forward the port, for example with `ssh -L 8794:127.0.0.1:8794 server`. Treat cluster names, snapshots, audit files and history databases as private. Keep them out of source control. The screenshots in this README come from `--demo`.

If a refresh fails, the page marks its last reading as stale, and the terminal shows the message from `kubectl`. If only device metrics are missing, expand a node to see why. Each exporter has 15 to 30 seconds to answer, depending on how long the node and pod lists took. Nodes that are not ready get 3 seconds. When `kubectl proxy` cannot start, GPUpeek prints the reason. If your `kubectl` has a temporary folder of its own, set `TMPDIR` to a folder that both can use.

## Development

```sh
python3 -m unittest discover -s tests -v
node --test tests/*.test.mjs
python3 -m gpupeek --demo --once
```

The web assets live in [gpupeek/static](gpupeek/static). Edit them directly without a JavaScript build step. See [CONTRIBUTING.md](CONTRIBUTING.md) for the review checklist.

[MIT license](LICENSE) · [NVIDIA DCGM Exporter](https://github.com/NVIDIA/dcgm-exporter) · [Kubernetes audit events](https://kubernetes.io/docs/reference/config-api/apiserver-audit.v1/)
