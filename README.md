# GPUpeek

Find a free GPU on a Kubernetes cluster, see which pods hold the others, and check how much memory each device is using. GPUpeek runs on your laptop with Python and `kubectl`. It reads NVIDIA DCGM Exporter directly through the Kubernetes API, so you can use it without running Prometheus or Grafana.

## Try it in 30 seconds

From the repository root, run the demo with **Python 3.10+**. It uses fictional data and never calls Kubernetes.

```sh
python3 -m gpupeek --demo
```

Open [127.0.0.1:8794](http://127.0.0.1:8794/) if your browser doesn't open automatically. Press Ctrl-C to stop.

![GPUpeek demo showing 11 free GPUs across six nodes, five pods, memory bars and a filterable node inventory](docs/images/overview.png)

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
| Collect one JSON reading for a script | `gpupeek --once` |
| Start without opening a browser | `gpupeek --no-browser` |

### Access requirements

Use an existing kubeconfig with permission to list nodes and pods across namespaces. To read telemetry, the account also needs permission to get the `pods/proxy` subresource in the exporter namespace. Check the relevant permissions with your cluster administrator or run these checks, replacing `gpu-operator` as appropriate.

```sh
kubectl auth can-i list nodes
kubectl auth can-i list pods --all-namespaces
kubectl auth can-i get pods --subresource=proxy -n gpu-operator
```

GPUpeek discovers running pods by names, container names or app labels containing `dcgm-exporter`. It reads `/metrics` from one exporter per node on port 9400 by default. In a shared cluster, set `--exporter-namespace` to the namespace you trust. The dashboard makes no cluster changes and never executes commands in pods.

## Read the device view

Expand a node to see the GPU indices and workload assignments. In the demo below, a notebook holds GPU 2 even though utilization is zero. GPU 3 is available.

![Expanded worker-05 showing two GPUs for speech recognition, one idle GPU reserved by a notebook and one free GPU](docs/images/devices.png)

- **Free** counts allocatable `nvidia.com/gpu` units remaining after bound, nonterminal pod requests. GPUpeek excludes unready, cordoned, deleting and hard-tainted nodes. CPU, memory, affinity and quotas can still prevent scheduling.
- **Allocated** includes reservations while containers start or terminate. **Idle** means an allocated device reported 0% utilization in this sample. A short gap between kernels can produce this reading.
- **Unverified** means the device count or pod mappings disagree, or exporter data is missing. GPUpeek keeps scheduler counts visible and withholds uncertain device assignments. Check exporter permissions, node hostname labels and Kubernetes pod mapping.
- **Memory** is device-wide VRAM from DCGM. Power and NVLink throughput appear when the exporter exposes them. A dash means no reading. GPUpeek targets exclusive whole GPUs. MIG, time slicing, MPS and DRA allocation accounting are outside its scope.

### Who submitted the workload?

GPUpeek shows the source beside each identity. It never uses the computer's login name, file owner, service account or container UID as the human submitter.

1. With `--audit-log /path/to/events.jsonl`, GPUpeek reads a local Kubernetes audit export. It matches successful create events by namespace, name and UID, skips system identities, and follows recorded controller references when available. An audit identity can still represent a shared account. A log without matching UIDs cannot establish who submitted a pod.
2. Otherwise it checks pod annotations and labels in order of key preference. Defaults are `submitted-by`, `kubeflow.org/user`, `hub.jupyter.org/username` and `username`. Set `--user-key team.example/submitter` to replace the defaults. Repeat the flag to supply more keys. These are declared values and can be edited.
3. **Unknown** means neither source provided a usable identity. The expanded view lists the service account and Linux container UID separately.

For controller-created pods, propagate a submitter annotation through the workload's pod template or supply an authorized audit export containing the relevant create events. GPUpeek reads the audit file on each refresh. Keep that file private and scoped to the selected cluster.

## Record usage locally

History is off by default. To save readings while the dashboard is open, specify a SQLite file. The report command reads the file locally and prints JSON.

```sh
gpupeek --history usage.sqlite
# After taking several readings, stop the server with Ctrl-C.
gpupeek --report usage.sqlite
```

The report estimates reserved GPU-hours by context, submitter, source and pod. It uses the smaller reservation across consecutive samples of the same assignment on the same node. Gaps over six minutes are skipped. The browser refreshes once per minute by default and pauses polling in a hidden tab. For unattended sampling, schedule `gpupeek --once --history usage.sqlite` externally. These estimates are unsuitable for billing.

## Privacy and troubleshooting

The web server listens on IPv4 loopback only. Anyone with access to that local port can read the dashboard. Treat cluster names, snapshots, audit files and history databases as private. Keep them out of source control. The screenshots in this README come from `--demo`.

If a refresh fails, the page marks its last reading as stale. Check your connection, context, optional files and permissions. If only device metrics are missing, try `--no-metrics` to check the Kubernetes path independently.

## Development

```sh
python3 -m unittest discover -s tests -v
python3 -m gpupeek --demo --once
```

The web assets live in [gpupeek/static](gpupeek/static). Edit them directly without a JavaScript build step. See [CONTRIBUTING.md](CONTRIBUTING.md) for the review checklist.

[MIT license](LICENSE) · [NVIDIA DCGM Exporter](https://github.com/NVIDIA/dcgm-exporter) · [Kubernetes audit events](https://kubernetes.io/docs/reference/config-api/apiserver-audit.v1/)
