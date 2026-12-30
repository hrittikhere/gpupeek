# GPUpeek

Find available GPUs, inspect a pod's devices side by side and see which GPU is falling behind. GPUpeek runs on localhost with Python 3.10+ and reads NVIDIA DCGM Exporter directly. It needs no Python runtime dependencies, Prometheus server or Grafana installation.

| Mode | What you can see | Requirements |
| --- | --- | --- |
| [Kubernetes](#connect-to-a-cluster) | Free GPU indices, job placement, pods, submitter evidence, DCGM telemetry and optional [InfiniBand and RoCE port state](#optional-infiniband-and-roce-port-check) | `kubectl`, cluster access and DCGM Exporter for device details |
| [Direct DCGM](#connect-directly-to-dcgm-exporter) | Device activity, VRAM, temperature, power, NVLink and available workload labels | One reachable exporter URL per node |
| [Offline demo](#try-it-in-30-seconds) | A fictional cluster, usage history and a multi-GPU performance gap | Python only |

[See the v0.3.0 benchmarks](#performance-benchmarks) · [Metric reference](#metric-reference) · [Run in a container](#run-in-a-container) · [Local history](#record-usage-locally) · [Move the history](#move-the-history)

## Try it in 30 seconds

From the repository root, run the demo with **Python 3.10+**. It uses fictional data and never calls Kubernetes.

```sh
python3 -m gpupeek --demo
```

Open [127.0.0.1:8794](http://127.0.0.1:8794/) if your browser doesn't open automatically. Press Ctrl-C to stop.

Without Python, run the same demo from the [container image](#run-in-a-container).

```sh
docker run --rm -p 127.0.0.1:8794:8794 ghcr.io/hrittikhere/gpupeek --demo
```

## Features

All screenshots use fictional data. The Kubernetes views come from `--demo`. The direct view uses [local example exporters](benchmarks/exporter.py).

### Find free GPUs across nodes

See how many GPUs are free, filter for nodes with capacity, and copy the names of fully free nodes. In this example, **11 of 24 GPUs** are available, but only **two nodes** can fit a job that needs four GPUs on one host.

![GPUpeek showing six nodes, 11 free GPUs, five pods, memory bars and free device indices](docs/images/overview.png)

### Spot a persistent GPU performance gap

Expand **GPU performance** to compare devices assigned to the same pod on one node. On `worker-03`, GPU 2 uses 229 GiB of VRAM yet reports 24% utilization. The median of its three peers is 91%. Check the 67-point gap alongside board power, temperature and NVLink traffic. Use the arrows to compare other pods.

![GPU 2 of vision/train-iris-0 trails its three peers by 67 percentage points across three observations](docs/images/diagnostics.png)

A **persistent gap** requires the same lowest-utilization GPU to trail the median of the other GPUs by at least 30 percentage points across three readings. The peer median must be at least 50%. GPUpeek counts readings at least 30 seconds apart, resets after a gap over 330 seconds, and uses exporter timestamps when supplied. Mixed models, shared devices, incomplete readings and unverified Kubernetes assignments are skipped. A change to the pod or the device set resets the comparison. A gap can also reflect intentionally uneven work.

Diagnostics run in memory without a history database. The demo supplies two preceding fictional observations. On a real dashboard, a new process builds its own streak. A single `--once` request shows the current comparison.

### Inspect GPU activity without Kubernetes

With three direct exporters, seven of the twelve devices below are active. Expanding `compute-1` shows two GPUs labeled with a training pod and two at 0% utilization. A quiet device can still be reserved.

![Direct DCGM dashboard showing seven active GPUs, five quiet GPUs, three reporting nodes and per-device metrics](docs/images/direct.png)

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

GPUpeek gives exporters a 100 ms head start after inventory arrives. You can see scheduler counts while the slower devices are still being checked. The page receives changed nodes in batches about 150 ms apart and a complete result at the end. Failed devices stay unverified.

Lists show up to 50 entries per page. Larger inventories and workload lists have search fields. Search and copy work across matching pages. Usage history loads when you open it.

### Know when a number is uncertain

GPUpeek withholds what it cannot verify and gives the reason when you expand the node. It also points out:

- GPUs that Kubernetes cannot allocate, for example after a hardware failure
- GPUs in use although no pod holds them
- nodes that offer MIG slices or time-sliced GPUs, which it leaves out of the totals
- the tolerations a pod needs to run on a tainted node

See [how availability works](#how-availability-works) for the exact rules.

### Check InfiniBand and RoCE links against peers

Start with `--infiniband` to read the ports of each GPU node from its node exporter. GPUpeek names a port that is down, missing or slower on one node while the other nodes with the same GPU model have it up. Try it on fictional adapters with `python3 -m gpupeek --demo --infiniband`. There `worker-04` has lost one link, and one port of `worker-06` runs at 100 Gb/s where its peers run at 400 Gb/s.

The check reads port state only. See [what it can and cannot show](#optional-infiniband-and-roce-port-check).

### Find out who submitted a workload

Open **Submitter diagnostics** under GPU workloads to see which identities are audited, declared or unknown. Check the audit file status and the configured annotation and label keys. [How attribution works](#who-submitted-the-workload) explains what each source establishes.

![Five demo workloads with two audited submitters, one declared identity and two unknowns, plus the keys checked](docs/images/submitters.png)

### Read a cluster safely

GPUpeek only reads from the cluster, and its page is available only on your computer. It doesn't trust exporter pods: it never follows their redirects, which could otherwise [send your login token elsewhere](#access-requirements).

### Review usage and sustained idle time

Expand **Usage history** directly below the summary cards. Choose **15 min**, **1 hour** or **24 hours**. Move the slider or point at a chart to compare free GPUs, utilization, VRAM and power at the same instant. Each metric shows how many GPUs contributed. The break in the demo charts is a gap in collection.

The demo includes a fictional timeline. On a live dashboard the panel appears only when you [enable local recording](#record-usage-locally). Charts show totals and averages across the fleet. Expand a node to see current readings for individual GPUs.

![An hour of GPU capacity and DCGM readings, GPU-hours by submitter, and a notebook with 15 minutes of verified zero utilization](docs/images/history.png)

The demo notebook holds **19 GiB** even after 15 minutes of zero utilization. It remains allocated. The tables show estimated reserved, idle and skipped GPU-hours by submitter and the evidence for each current pod. See [local history](#record-usage-locally) for setup and [metric reference](#metric-reference) for the calculations.

## Performance benchmarks

**GPUpeek returned 24 hours of charts in 3.24 ms at the median and 3.56 ms at the 95th percentile.** The same query through Grafana and Prometheus took 89.19 ms at the median using raw metrics or 5.11 ms using precomputed series.

The history test used 512 simulated GPUs on 64 nodes, 128 pods and 1,461 one-minute readings. It ran against local installations of Grafana OSS 13.4.1 and Prometheus 3.17.0. The [live Kubernetes check](#live-kubernetes-refresh-times) separately measures collection time.

### Equivalent DCGM charts

Each request returned mean GPU utilization, VRAM occupancy and total board power. The benchmark checked every timestamp and value, including all 1,441 points per series in the 24-hour window. Each cell shows **median / p95** in milliseconds.

| Time window | GPUpeek v0.3.0 | Grafana + Prometheus, raw metrics | Grafana + Prometheus, precomputed series |
| --- | ---: | ---: | ---: |
| 15 minutes | 1.09 / 1.22 | 5.59 / 10.23 | 2.84 / 5.48 |
| 1 hour | 1.18 / 1.46 | 9.44 / 12.84 | 2.82 / 5.37 |
| 24 hours | 3.24 / 3.56 | 89.19 / 96.88 | 5.11 / 7.47 |
| 24 hours, five concurrent clients | 4.74 / 9.95 | 164.11 / 234.15 | 10.36 / 16.28 |

Each single-client case used 21 warm requests. The concurrent case used five rounds of five clients, with 25 timings per method. The p95 is the nearest-rank 95th percentile of the [recorded request times](benchmarks/results/times.json).

GPUpeek saves summaries with each sample. The precomputed Prometheus case loads equivalent series in advance. Timings cover a localhost request through the final response byte on an Apple M5 with 24 GB of memory. They exclude scraping, rule evaluation, browser rendering and network latency to a cluster.

### Changes since v0.2.0

The full history response also includes availability, GPU-hours and idle reservations. The benchmark checked that both GPUpeek versions returned identical results.

| Same workload across GPUpeek releases | v0.2.0 | v0.3.0 |
| --- | ---: | ---: |
| Full 15-minute history, median | 67.68 ms | 9.00 ms |
| Full 1-hour history, median | 168.32 ms | 9.36 ms |
| Full 24-hour history, median | 3,453.77 ms | 17.30 ms |
| First scheduler counts, ten nodes with one delayed exporter | 1,006 ms | 106 ms |
| Nine healthy nodes verified in the same test | 2,005 ms | 157 ms |
| Browser processing through layout, 500 nodes and 4,000 GPUs | 252.1 ms | 43.5 ms |
| Database size for 1,461 readings, including indexes | 184.1 MiB | 17.3 MiB |
| Median time to write one reading, including commit | 1.64 ms | 3.33 ms |

The ten-node test still finished in about 2.5 seconds, when the delayed exporter failed. The difference is how early the other nine become useful. The browser test excludes paint. Compression and indexing reduced disk space by 90.6% on this dataset and added about 1.7 ms per write. Results vary with hardware, workload churn and available metrics.

### Reading a fixed snapshot

The [snapshot test](benchmarks/results/snapshot.json) checked 2,048 device values in every response over 31 requests per method. GPUpeek can reuse serialized JSON. Prometheus executes an instant query, and Grafana returns additional series metadata. These timings measure access to existing readings. They cannot establish how soon a physical GPU change appears.

| Request path | Median | p95 | Response bytes |
| --- | ---: | ---: | ---: |
| GPUpeek, cached JSON | 0.72 ms | 0.90 ms | 135,909 |
| GPUpeek, serialize each response | 1.84 ms | 2.16 ms | 135,909 |
| Prometheus, one instant query | 5.05 ms | 6.51 ms | 236,819 |
| Grafana + Prometheus, four queries in one request | 58.92 ms | 67.55 ms | 1,069,788 |
| Grafana + Prometheus, one combined query | 63.29 ms | 72.21 ms | 1,069,510 |

[Run the synthetic benchmarks](benchmarks/README.md) · [Inspect individual timings](benchmarks/results/)

### Live Kubernetes refresh times

On a live cluster, the two repeat refreshes averaged **9.54 seconds with v0.3.0 and `--watch`** versus **17.17 seconds with v0.2.0**. That is about 44% less time in this run. The first counts came from the Kubernetes inventory. Confirming every GPU still required fresh DCGM reads.

| Version and request | First scheduler counts | First verified node | All nodes verified |
| --- | ---: | ---: | ---: |
| v0.2.0, first collection | 12.136 s | 17.140 s | 20.581 s |
| v0.2.0, refresh 1 | 8.685 s | 13.694 s | 17.123 s |
| v0.2.0, refresh 2 | 8.711 s | 13.725 s | 17.225 s |
| v0.3.0 with `--watch`, first collection | 7.796 s | 12.905 s | 17.268 s |
| v0.3.0 with `--watch`, refresh 1 | 0.110 s | 5.237 s | 9.545 s |
| v0.3.0 with `--watch`, refresh 2 | 0.117 s | 5.549 s | 9.526 s |

Each version ran separately against the same cluster. A local client requested a reading from the running dashboard, followed progressive updates and waited 31 seconds after each completed collection before refreshing. All six collections verified the full inventory. The timer included Kubernetes and exporter requests, response transfer and JSON decoding. It excluded process startup, authentication at startup and browser rendering. History recording was off.

First collections varied. A separate v0.2.0 process finished in 16.937 seconds, slightly faster than the v0.3.0 first collection above. This small sample illustrates the effect of reusing inventory under these network conditions. The live test compared GPUpeek releases only. The Grafana and Prometheus measurements above used synthetic data. Only elapsed times are published from the live check.

## Connect directly to DCGM Exporter

Specify a unique display name and URL for each exporter. The following example uses two locally forwarded endpoints.

```sh
python3 -m gpupeek \
  --endpoint compute-1=http://127.0.0.1:9400/metrics \
  --endpoint compute-2=http://127.0.0.1:9401/metrics
```

For a single fictional exporter, start `python3 benchmarks/exporter.py` in another terminal, then use just the first `--endpoint` above. Add `--history local.sqlite` to chart DCGM metrics. Direct mode bypasses Kubernetes and makes no inference about reservations, schedulability or the person who submitted a pod.

- **Active** means utilization is above zero, **Quiet** means exactly zero, and **Unknown** means the reading is missing, conflicting or stale.
- The endpoint must be HTTP or HTTPS with the path `/metrics`. GPUpeek checks TLS certificates and rejects embedded credentials, query strings, fragments and redirects. Use trusted addresses. Separate nodes need distinct URLs.
- A pod label can support a current comparison. To track the same pod across readings, direct mode needs matching `pod_uid` labels on the devices. [NVIDIA exporter labels](https://docs.nvidia.com/datacenter/dcgm/latest/reference/dcgm-exporter-metrics.html)
- A new HTTP response may repeat a hardware observation. The exporter collection interval is configurable and defaults to 30 seconds. [NVIDIA exporter settings](https://docs.nvidia.com/datacenter/dcgm/latest/reference/command-line-reference/dcgm-exporter.html)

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
| Reuse Kubernetes inventory between refreshes, for large or distant clusters | `gpupeek --watch` |
| Check InfiniBand and RoCE ports on GPU nodes | `gpupeek --infiniband --node-exporter-namespace monitoring` |
| Read an exporter without Kubernetes | `gpupeek --endpoint compute-1=http://127.0.0.1:9400/metrics` |
| Start without opening a browser | `gpupeek --no-browser` |

### Optional inventory watches

Use `--watch` on large clusters to keep a compact in-memory index of nodes, GPU workloads and exporters. It needs the additional `watch` verb on nodes and pods across namespaces. A disconnected or expired stream triggers a fresh list on the next read. GPUpeek also relists after 125 seconds without an event or bookmark. If watch access is denied, GPUpeek keeps listing normally and retries the watch later. The default mode needs only list access for inventory. [Kubernetes API watches](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes)

### Optional InfiniBand and RoCE port check

With `--infiniband`, GPUpeek reads the InfiniBand collector of [node exporter](https://github.com/prometheus/node_exporter#collectors) on every node that has GPUs. The collector is on by default. It reports each port under `/sys/class/infiniband`, which includes the RoCE ports of the same adapters. Node exporter does not say which of the two a port is.

- **Discovery.** GPUpeek looks for running pods with names, container names or app labels containing `node-exporter`. It reads one per node on port 9100, or on `--node-exporter-port`. If other people can create pods in the cluster, set `--node-exporter-namespace` to the namespace you trust.
- **Access.** The account needs permission to get `pods/proxy` in the node exporter's namespace. Create and bind the `gpupeek-telemetry` role [below](#access-requirements) in that namespace as well. Reads go through the same `kubectl proxy` as DCGM reads, with the same limits and without following redirects. GPUpeek asks for this one collector with `/metrics?collect[]=infiniband`.
- **Up.** A port counts as up in state 4 (active) with physical state 5 (link up). A dual-port adapter often has one cable, so a port that is down is no fault by itself.
- **Comparison.** Each node is compared with the other nodes that have the same GPU model and reported ports in the same reading. At least two others are needed. GPUpeek names a port that is missing or not active when the same device and port number is up on at least two of the others and on two thirds of them. It names a port that is up at a lower rate than the rate that two thirds of those share. Device names such as `mlx5_0` must mean the same adapter on each node for this to hold.
- **Timing.** Ports appear as each node exporter answers. Nodes are compared once all have answered or run out of time, and the page keeps the last comparison while a refresh is under way. Port reads use at most 8 requests at a time, apart from the 32 for DCGM reads.

Expand a node for the reason when its ports are missing. A GPU node without a node exporter says so. A node exporter with the collector turned off says so. One that expects its own login, for example behind kube-rbac-proxy, cannot be read this way and shows the HTTP status. A port in state 2 (initializing) with a physical link is usually waiting for a subnet manager.

**What the check cannot show.** GPUpeek sends no traffic and runs nothing on a node. A port that is up says nothing about the far end. The check cannot establish that two nodes reach each other, that they share a partition, or that a workload uses RDMA and not TCP. `--infiniband` works with `--watch` and `--history`, and not with `--endpoint` or `--no-metrics`.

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

Anyone who can create a pod can give it an exporter's name, so GPUpeek does not trust exporter replies. `kubectl get --raw` would follow a redirect from such a pod and send your token to its target. GPUpeek instead reads exporters through a `kubectl proxy` that accepts only exporter metrics paths. A dashboard keeps it running between refreshes, because a new connection to a distant cluster starts slowly. It ends with GPUpeek, or after five and a half minutes without a refresh. With `--once` it runs for that one reading. It listens on a Unix socket that only your user can open. On Windows it is a loopback port that answers only under a random path, which other local users cannot guess. GPUpeek never follows a redirect and shows no telemetry for that node. The numbers are still whatever a pod reports, so `--exporter-namespace` remains the way to say which exporters you trust.

## Run in a container

The image `ghcr.io/hrittikhere/gpupeek` contains GPUpeek and `kubectl` for `linux/amd64` and `linux/arm64`. Options after the image name are the same as for `gpupeek`. Open [127.0.0.1:8794](http://127.0.0.1:8794/) once it is running.

**Keep `127.0.0.1:` in `-p`.** The dashboard has no login, and `-p 8794:8794` would offer it to your network.

| Tag | Contents |
| --- | --- |
| `latest`, `X.Y.Z`, `X.Y` | Releases |
| `edge` | The current `main` branch |

### Kubernetes

Mount your kubeconfig read-only. `--user` lets the container read a file that only you can open.

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$HOME/.kube/config:/kube/config:ro" \
  -p 127.0.0.1:8794:8794 \
  ghcr.io/hrittikhere/gpupeek
```

Add `--context NAME` at the end to choose a context. Two kinds of kubeconfig need more than this:

- **Login helpers and separate certificate files.** The image has no `aws`, `gke-gcloud-auth-plugin`, `kubelogin` or similar programs, and it cannot see files that the kubeconfig refers to by path. Use a kubeconfig with an embedded token or certificate, or run GPUpeek without a container.
- **Clusters on `127.0.0.1`, such as kind.** Inside a container that address is the container itself. On Linux, replace `-p` with `--network host` and add `--listen 127.0.0.1` after the image name. Without `--listen`, host networking would offer the dashboard to your network.

### Usage history

Mount a folder at `/data`, which is the working directory.

```sh
mkdir -p gpupeek-data
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$HOME/.kube/config:/kube/config:ro" \
  -v "$PWD/gpupeek-data:/data" \
  -p 127.0.0.1:8794:8794 \
  ghcr.io/hrittikhere/gpupeek --history usage.sqlite --retention-days 7
```

You can bring an existing database, or take this one elsewhere. See [Move the history](#move-the-history).

### Direct DCGM

No kubeconfig is needed. Use an exporter address that the container can reach.

```sh
docker run --rm -p 127.0.0.1:8794:8794 ghcr.io/hrittikhere/gpupeek \
  --endpoint compute-1=http://compute-1.example:9400/metrics
```

### One JSON reading

```sh
docker run --rm --user "$(id -u):$(id -g)" \
  -v "$HOME/.kube/config:/kube/config:ro" \
  ghcr.io/hrittikhere/gpupeek --once
```

### Verify the image

Each published image has a signed record of the workflow and commit that built it.

```sh
gh attestation verify oci://ghcr.io/hrittikhere/gpupeek:latest --repo hrittikhere/gpupeek
```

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

For controller-created pods, propagate a submitter annotation through the workload's pod template or supply an authorized audit export containing the relevant create events. GPUpeek reuses unchanged audit indexes in memory. On append it checks the existing file prefix and parses new lines. Rotation, truncation or a changed prefix rebuilds that file’s index. Keep that file private and scoped to the selected cluster.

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

### Identity, timestamps and diagnostic fields

| Field | Meaning |
| --- | --- |
| `nodes[].readAt` | Unix seconds when GPUpeek received a successful exporter result |
| `devices[].sampleAt` | Earliest explicit timestamp for that device, converted from Prometheus text milliseconds to Unix seconds. Omitted if the exporter supplies none. |
| `devices[].uuid`, `podUid` | GPU identifier and optional exporter pod UID. Conflicts prevent verified placement. |
| `standalone` | True for direct mode. Node scheduling fields and waiting demand are null. Activity appears in `devices[].state`. |
| `diagnostics.groups[]` | Pod and node, lowest device index, peer median and gap in percentage points, candidate status, qualifying observation count and persistent flag |
| `diagnostics.skipped` | Multi-GPU groups with insufficient or conflicting evidence |
| `historyEnabled` | Whether the server offers a recorded or simulated timeline |

GPUpeek prefers whole-device samples over virtual per-pod duplicates and current metric names over legacy aliases at the same scope. Conflicting device IDs and mismatched pod UIDs prevent verification. Explicit timestamps over 90 seconds old or more than 5 seconds ahead are rejected. Repeated timestamps cannot establish sustained zero utilization. Read time is shown separately where sample time is available.

### InfiniBand and RoCE ports

With `--infiniband`, a GPU node with a node exporter has `nodes[].links`. The first column omits the common `node_infiniband_` prefix of the [node exporter metrics](https://github.com/prometheus/node_exporter/blob/master/collector/infiniband_linux.go). Stored fields live in `links.ports[]`.

| Node exporter metric | Stored field | Meaning |
| --- | --- | --- |
| Labels `device`, `port` | `device`, `port` | Adapter name such as `mlx5_0` and its port number |
| `state_id` | `state` | 1 down, 2 initializing, 3 armed, 4 active, 5 active deferred |
| `physical_state_id` | `physical` | 1 sleep, 2 polling, 3 disabled, 4 training, 5 link up, 6 error recovery, 7 test |
| `rate_bytes_per_second` | `rate` in bytes/s | The page shows rate × 8 ÷ 10⁹ as Gb/s |
| `link_downed_total` | `downed` | Times the link went down, as a running total |
| `link_error_recovery_total` | `recoveries` | Times the link recovered from an error |
| `symbol_error_total` | `symbolErrors` | Symbol errors on the link |
| `port_errors_received_total` | `receiveErrors` | Packets received with errors |
| `info`, labels `hca_type` and `firmware_version` | `adapter`, `firmware` | Adapter type and firmware version, when reported |
| Derived | `up` | True for state 4 with physical state 5. Absent without both readings. |
| Derived | `conflict` | The node exporter gave two values for one reading. The port has no other fields and no verdict. |

| Field in `links` | Meaning |
| --- | --- |
| `pending` | The node exporter has not answered yet. Only in partial readings. |
| `note` | Why there are no ports, or empty |
| `readAt` | Unix seconds when GPUpeek received the ports |
| `peers` | Number of other nodes this node was compared with. Absent when there were fewer than two. |
| `issues[]` | `device`, `port`, `problem` (`down`, `missing` or `slow`) and a sentence in `text` |

A saved history snapshot includes these fields. Charts, GPU-hours and idle detection do not use them.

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

**History is off by default.** Start GPUpeek with a local database, then expand **Usage history** below the summary cards. The first reading appears after collection completes. Leave the server running for a few minutes to see a trend.

```sh
python3 -m gpupeek --history usage.sqlite --retention-days 7
```

The server samples about once per minute even with the browser closed. Browser refreshes share the same collector. GPUpeek cannot reconstruct readings from before recording started. Restart with the same database and context to resume the timeline. Stop the process to stop background collection. Keep the database private because it contains device and workload details.

The report command reads the file locally and prints per-pod JSON across all saved contexts.

```sh
python3 -m gpupeek --report usage.sqlite
```

The example removes samples older than seven days for the selected context on each write. Omit `--retention-days` to keep existing rows. Deleting rows lets SQLite reuse space and may leave the file size unchanged.

The plain `--demo` dashboard generates a fictional timeline in memory. Running `--demo --history demo.sqlite` instead shows only the demo samples you actually record. No simulated backlog is written.

### Move the history

The history is one SQLite file. You can move it to another folder or computer, or between a local installation and the [container](#usage-history), and the timeline continues.

1. Stop GPUpeek with Ctrl-C or `docker stop`. Do not let two running copies write to the same file.
2. Move the file. For the container, put it in the folder that you mount at `/data`.
3. Start GPUpeek with `--history` and the new path. Use the same GPUpeek version or a newer one.

The time in between stays a gap in the charts. Readings belong to the name of the Kubernetes context, so **keep the context name the same**. After a rename the old readings stay in the file but the dashboard no longer shows them. `kubectl config rename-context` restores the name. In direct mode they belong to the `--endpoint` names and URLs, so changing an address starts a new timeline.

To copy the file without stopping GPUpeek, let SQLite make the copy.

```sh
python3 -c 'import sqlite3, sys; a, b = map(sqlite3.connect, sys.argv[1:]); a.backup(b)' usage.sqlite copy.sqlite
```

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

GPUpeek records complete readings only. Each context and Unix second maps to one `samples` row and one indexed `rollups` row. Another reading in the same second replaces both atomically. The context is the startup Kubernetes context or a fingerprint of the configured direct endpoints. Display names and available pod labels remain in the data.

- `samples.payload` is zlib-compressed JSON. The snapshot contains normalized measurements and any available scheduling and workload fields. Raw manifests, audit events, kubeconfig credentials, exporter URLs and full exporter responses are excluded.
- `rollups` contains chart values, coverage counts, totals, compressed assignment data and per-pod observation summaries. Both tables follow the same retention setting. The live comparison streak stays in memory.
- **Upgrading from v0.2.0** works with existing JSON rows. GPUpeek creates missing summaries for the requested window on first access. Older releases cannot read the new compressed snapshots. Keep a backup before writing to an existing database if you might downgrade.

The page asks for `/status?seen=0` and follows partial readings until every target has finished or timed out. Pending nodes are marked `pending`. Plain `/status` returns the complete observation. Automatic readers share a refresh, including staggered tabs. Manual refresh can start a new round. Plain script reads without a sampler reuse the completed snapshot for eight seconds. Cache hits do not write extra history.

For compact chart data, request `/charts?minutes=60`. The response has ordered `columns` and matching `rows`. Add `&metrics=dcgm` to return only timestamp, mean utilization, VRAM occupancy and board watts. The full `/history` endpoint includes the user and reservation tables. Both endpoints accept 15, 60 or 1440 minutes and share identical queries while they overlap.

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

The web server listens on IPv4 loopback only, unless you change `--listen`. The [container image](#run-in-a-container) listens on all of its own addresses, so there `-p` decides who can connect. Anyone with access to that local port can read the dashboard. To open it from another machine, start GPUpeek with `--no-browser` and forward the port, for example with `ssh -L 8794:127.0.0.1:8794 server`. Treat cluster names, snapshots, audit files and history databases as private. Keep them out of source control. The screenshots in this README use only fictional workloads.

If a refresh fails, the page marks its last reading as stale, and the terminal shows the message from `kubectl`. If only device metrics are missing, expand a node to see why. The Kubernetes exporter round has a shared deadline of 15 to 30 seconds after the proxy starts. Unready nodes get up to 3 seconds. Direct mode uses a 15-second round. Healthy exporters get priority, and a portion of the available requests is reserved for recovery checks. GPUpeek remembers when a Kubernetes exporter requires HTTPS and negotiates gzip with an 8 MiB limit on both wire and expanded replies. When `kubectl proxy` cannot start, GPUpeek prints the reason. If your `kubectl` has a temporary folder of its own, set `TMPDIR` to a folder that both can use.

## Development

```sh
python3 -m unittest discover -s tests -v
node --test tests/*.test.mjs
python3 -m gpupeek --demo --once
```

The web assets live in [gpupeek/static](gpupeek/static). Edit them directly without a JavaScript build step. See [CONTRIBUTING.md](CONTRIBUTING.md) for the review checklist.

[MIT license](LICENSE) · [NVIDIA DCGM Exporter](https://github.com/NVIDIA/dcgm-exporter) · [Kubernetes audit events](https://kubernetes.io/docs/reference/config-api/apiserver-audit.v1/)
