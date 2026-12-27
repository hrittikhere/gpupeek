const $ = (id) => document.getElementById(id);
const art = {
  chip: '<rect x="5" y="5" width="14" height="14" rx="3"/><path d="M9 2v3m6-3v3m-6 14v3m6-3v3M2 9h3m-3 6h3m14-6h3m-3 6h3"/><rect x="9" y="9" width="6" height="6" rx="1"/>',
  cluster: '<path d="m12 3 10 5-10 5L2 8zM2 12l10 5 10-5M2 16l10 5 10-5"/>',
  server:
    '<rect x="3" y="3" width="18" height="7" rx="2"/><rect x="3" y="14" width="18" height="7" rx="2"/><path d="M7 6.5h1M7 17.5h1"/>',
  check: '<path d="m5 12 4 4 10-10" stroke-width="2.6"/>',
  lock: '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
  circle: '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
  reload:
    '<path d="M21 5v6h-6M3 19v-6h6"/><path d="M5 8a8 8 0 0 1 14-1l2 4M3 13l2 4a8 8 0 0 0 14-1"/>',
  copy: '<rect x="8" y="8" width="13" height="13" rx="2"/><path d="M15 5V4a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1v10a1 1 0 0 0 1 1h1"/>',
  arrow: '<path d="m6 9 6 6 6-6"/>',
  info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v5m0-9v.5"/>',
};
const icon = (name, size = 17) =>
  '<svg aria-hidden="true" width="' +
  size +
  '" height="' +
  size +
  '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">' +
  art[name] +
  "</svg>";
const esc = (s) =>
  String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
let data = null,
  filter = "all",
  started = 0,
  pending = false,
  error = false,
  timer;
const opened = new Set();
$("logo").innerHTML = icon("chip", 22);

$("copy").innerHTML = icon("copy", 15) + "Copy fully free nodes";
$("reload").innerHTML = icon("reload", 16) + "Refresh";
$("definition").innerHTML =
  icon("info", 15) +
  "Free GPUs are unreserved on schedulable nodes. Select a node for device details.";
const fullyFree = (r) => r.free > 0 && r.free === r.total;
const full = (r) => r.total > 0 && r.allocated >= r.total;
const sum = (field) => data.nodes.reduce((v, r) => v + r[field], 0);
const names = {
  free: "Free",
  allocated: "Allocated",
  held: "Unavailable",
  unknown: "Unverified",
};
function status() {
  if (!data) {
    $("sync").textContent = error ? "Unavailable" : "Connecting…";
    $("loading").textContent = error
      ? "Check the server, kubectl context, permissions and optional files. Select Refresh to try again."
      : "Reading cluster inventory…";
    return;
  }
  const t = new Date(data.time),
    stale =
      error ||
      Date.now() - t > Math.max(120, Number($("interval").value) * 2) * 1000;
  const tm = t.toLocaleTimeString("en-GB", {
    hour12: false,
    timeZoneName: "short",
  });
  $("sync").className = "status " + (stale ? "stale" : "");
  $("sync").title = t.toString();
  const stamp =
    t.toLocaleDateString("en-GB", {
      day: "numeric",
      month: "short",
      year: "numeric",
    }) +
    " · " +
    tm;
  $("sync").innerHTML =
    "<i></i>" + (stale ? "Last read · " + stamp : "Updated " + tm);
  const alerts = [];
  if (error)
    alerts.push(
      "Refresh failed. Showing the last successful reading. Check your cluster connection and kubectl access.",
    );
  else if (stale)
    alerts.push(
      "This reading is out of date." +
        (pending
          ? " Checking the cluster…"
          : " Refresh to check current capacity."),
    );
  if (data.waiting)
    alerts.push(
      "Unscheduled pods are requesting " +
        data.waiting +
        " GPUs. These requests are excluded from allocations.",
    );
  if (data.nodes.some((n) => n.total && !n.verified))
    alerts.push(
      "Some device IDs could not be verified against NVIDIA DCGM. Free counts use Kubernetes requests.",
    );
  $("alert").textContent = alerts.join(" ");
}
function render() {
  $("loading").hidden = true;
  for (const el of document.querySelectorAll("main section,footer"))
    el.hidden = false;
  $("cluster").innerHTML =
    icon("cluster", 16) + "<span>" + esc(data.cluster) + "</span>";
  $("cluster").title = data.cluster;
  const nodes = data.nodes,
    total = sum("total"),
    free = sum("free"),
    used = sum("allocated"),
    ready = nodes.filter((n) => n.ready).length,
    empty = nodes.filter(fullyFree).length;
  const models = [
    ...new Set(nodes.filter((r) => r.total).map((r) => r.model)),
  ].join(", ");
  $("specs").textContent =
    (models || "No GPU nodes") +
    (total && nodes.every((n) => n.total === nodes[0].total)
      ? " · " + nodes[0].total + " GPUs per node"
      : "");
  const segments = Math.min(total, 32);
  const bar = Array.from({ length: segments }, (_, index) => {
    const i = ((index + 0.5) * total) / segments;
    return (
      '<i class="' +
      (i < free ? "free" : i < free + used ? "allocated" : "held") +
      '"></i>'
    );
  }).join("");
  $("summary").innerHTML = `
 <div class="stat"><div class="statlabel">${icon("chip")} Free GPUs</div><div class="kpi">${free} <small>/ ${total}</small> ${total ? '<span class="percent">' + Math.round((100 * free) / total) + "% free</span>" : ""}</div>
 <div class="bar" aria-label="${free} free, ${used} allocated, ${Math.max(0, total - free - used)} unavailable" title="${free} free · ${used} allocated">${bar}</div></div>
 <div class="stat"><div class="statlabel">${icon("server")} Total nodes</div><div class="kpi">${nodes.length}</div><div class="sub"><b>${ready} ready</b> · ${nodes.length - ready} not ready</div></div>
 <div class="stat"><div class="statlabel">${icon("circle")} Fully free nodes</div><div class="kpi">${empty}<small>/ ${nodes.length}</small></div><div class="sub">${nodes.filter(full).length} fully allocated</div></div>`;
  $("copy").disabled = !empty;
  $("freeCount").textContent = free + " free";
  $("busyCount").textContent = used + " allocated";
  $("other").hidden = !nodes.some((n) => n.total && (!n.verified || n.reason));
  const n = nodes.filter((n) => n.verified).length;
  $("source").textContent =
    "Kubernetes · DCGM verified on " +
    n +
    "/" +
    nodes.filter((n) => n.total).length +
    " GPU nodes";
  workloads();
  drawRows();
  status();
}
const gib = (v) => (v == null ? "—" : (v / 2 ** 30).toFixed(1));
const mem = (v) =>
  v == null
    ? "—"
    : v === 0
      ? "0 GiB"
      : v < 2 ** 20
        ? "<1 MiB"
        : v < 2 ** 30
          ? Math.round(v / 2 ** 20) + " MiB"
          : gib(v) + " GiB";
function userCell(j) {
  if (!j) return "—";
  return (
    '<span class="usercell">' +
    esc(j.user || "Unknown") +
    "<small>" +
    esc(j.source || "No submitter data") +
    "</small></span>"
  );
}
function podCell(j) {
  if (!j) return "—";
  const [namespace, name] = j.pod.split("/");
  return (
    '<span class="podname">' +
    esc(name) +
    "</span><small>" +
    esc(namespace) +
    "</small>"
  );
}
function memoryPercent(d) {
  return d.used != null && d.capacity
    ? Math.min(100, (d.used * 100) / d.capacity)
    : null;
}
function meter(d) {
  const pct = memoryPercent(d);
  const title =
    "GPU " +
    d.id +
    " · " +
    mem(d.used) +
    " / " +
    mem(d.capacity) +
    (pct == null ? "" : " · " + pct.toFixed(1) + "%");
  return `<div class="meter ${d.idle ? "idling" : ""}" title="${esc(title)}"><small>GPU ${d.id}${d.idle ? '<span class="idle">Idle</span>' : ""}</small><b>${esc(mem(d.used))}</b><i><span style="width:${pct || 0}%"></span></i></div>`;
}
function workloads() {
  const all = data.nodes.flatMap((n) =>
    n.jobs.map((j) => ({ node: n, job: j })),
  );
  const caps = [
    ...new Set(
      data.nodes
        .flatMap((n) => n.devices.map((d) => d.capacity))
        .filter(Boolean),
    ),
  ];
  $("jobTotal").textContent =
    all.length + " pod" + (all.length === 1 ? "" : "s");
  $("capacity").textContent =
    caps.length === 1 ? mem(caps[0]) + " per GPU" : "Device memory in GiB";
  $("jobHeader").hidden = !all.length;
  $("jobRows").innerHTML =
    all
      .map(({ node: n, job: j }) => {
        const ds = n.verified ? n.devices.filter((d) => d.pod === j.pod) : [];
        return `<div class="workgrid workrow"><div><code>${esc(n.name)}</code></div><div>${userCell(j)}</div><div>${podCell(j)}</div><div>${ds.length ? '<div class="memlist">' + ds.map(meter).join("") + "</div>" : '<span class="sub">' + j.count + " requested · GPU IDs unverified</span>"}</div></div>`;
      })
      .join("") || '<p class="empty">No pods currently reserve GPUs.</p>';
  $("jobNote").hidden = !all.length;
  const idle = data.nodes
    .flatMap((n) => n.devices)
    .filter((d) => d.idle).length;
  $("jobNote").textContent =
    (idle
      ? idle +
        " allocated GPU" +
        (idle === 1 ? " shows" : "s show") +
        " 0% utilization in this sample. "
      : "") + "Memory shows total VRAM used on each assigned GPU.";
}
function detail(r) {
  const fmt = (v, fn) => (v == null ? "—" : fn(v));
  const cols = [
    "Device",
    "Allocation",
    "Submitted by",
    "Pod / namespace",
    "GPU memory used",
    "Utilization",
    "Temp.",
    "Power",
    "NVLink",
    "Container UID",
  ];
  const rows = r.devices
    .map((d) => {
      const j = r.verified ? r.jobs.find((j) => j.pod === d.pod) : null;
      const uid = j?.runtime?.[d.container];
      const pct = memoryPercent(d);
      const cells = [
        "GPU " + d.id,
        names[d.state] + (d.idle ? '<small class="idle">Idle</small>' : ""),
        userCell(j),
        j
          ? podCell(j) +
            "<small>Service account · " +
            esc(j.account || "Unknown") +
            "</small>"
          : d.state === "unknown"
            ? "Unverified"
            : "—",
        esc(mem(d.used)) +
          ' <span class="muted">/ ' +
          esc(mem(d.capacity)) +
          "</span>" +
          (pct == null
            ? ""
            : "<small>" + pct.toFixed(1) + "% of capacity</small>"),
        fmt(d.util, (x) => Math.round(x * 100) + "%"),
        fmt(d.temperature, (x) => x + " °C"),
        fmt(d.watts, (x) => Math.round(x) + " W"),
        fmt(d.nvlink, (x) => (x / 1e9).toFixed(1) + " GB/s"),
        uid == null ? "—" : esc(uid),
      ];
      return (
        "<tr>" +
        cells
          .map(
            (v, i) =>
              '<td data-label="' +
              cols[i] +
              '" class="' +
              ([2, 3].includes(i) ? "wraptext" : "") +
              '">' +
              v +
              "</td>",
          )
          .join("") +
        "</tr>"
      );
    })
    .join("");
  return (
    '<div class="detail">' +
    (!r.verified
      ? "<p>" +
        esc(r.model) +
        " · " +
        (r.jobs.map((j) => esc(j.pod) + " (" + j.count + " GPUs)").join(", ") ||
          "No GPU requests") +
        "</p>"
      : "") +
    (r.taints?.length
      ? "<p>Pods need a toleration for " +
        r.taints.map(esc).join(", ") +
        " to run on this node.</p>"
      : "") +
    (rows
      ? "<table><thead><tr>" +
        cols.map((c) => "<th>" + c + "</th>").join("") +
        "</tr></thead><tbody>" +
        rows +
        "</tbody></table>"
      : "<p>Device telemetry unavailable.</p>") +
    "</div>"
  );
}
function gpuTitle(n, d) {
  const j = n.jobs.find((j) => j.pod === d.pod);
  return esc(
    [
      "GPU " + d.id,
      names[d.state],
      j ? (j.user || "Unknown user") + " · " + j.pod : "",
      mem(d.used) + " / " + mem(d.capacity),
    ]
      .filter(Boolean)
      .join(" · "),
  );
}
function drawRows() {
  const visible = data.nodes.filter(
    (n) => filter === "all" || (filter === "free" ? n.free > 0 : full(n)),
  );
  $("nodes").innerHTML =
    visible
      .map((n) => {
        const open = opened.has(n.name);
        const chips = n.verified
          ? n.devices
              .map(
                (d) =>
                  `<span class="gpu ${d.state}" aria-label="GPU ${d.id} ${names[d.state]}" title="${gpuTitle(n, d)}">${icon(d.state === "free" ? "check" : d.state === "allocated" ? "lock" : "info", 14)}GPU ${d.id}</span>`,
              )
              .join("")
          : '<span class="sub">' +
            (n.total ? "IDs unverified" : "No devices") +
            "</span>";
        return `<div class="item"><button class="grid row" data-node="${esc(n.name)}" aria-expanded="${open}"><span class="flex node">${icon("server", 18)}${esc(n.name)}</span><span class="health ${n.reason ? "bad" : ""}"><i></i>${esc(n.reason || "Ready")}</span><span class="devices">${chips}</span><span class="count align"><strong class="${n.free ? "yes" : ""}">${n.free}</strong> / ${n.total}</span><span class="arrow">${icon("arrow")}</span></button>${open ? detail(n) : ""}</div>`;
      })
      .join("") || '<p class="empty">No nodes match this filter.</p>';
}
$("nodes").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const name = b.dataset.node;
  if (opened.has(name)) opened.delete(name);
  else opened.add(name);
  drawRows();
  document
    .querySelector('[data-node="' + CSS.escape(name) + '"]')
    .focus({ preventScroll: true });
};
document.querySelectorAll("[data-filter]").forEach(
  (b) =>
    (b.onclick = () => {
      filter = b.dataset.filter;
      document
        .querySelectorAll("[data-filter]")
        .forEach((x) => x.setAttribute("aria-pressed", x === b));
      drawRows();
    }),
);
$("copy").onclick = async () => {
  const txt = data.nodes
    .filter(fullyFree)
    .map((n) => n.name)
    .join("\n");
  try {
    await navigator.clipboard.writeText(txt);
    $("copy").innerHTML = icon("check") + "Copied";
    setTimeout(
      () => ($("copy").innerHTML = icon("copy", 15) + "Copy fully free nodes"),
      1800,
    );
  } catch {
    window.prompt("Fully free nodes", txt);
  }
};
function schedule() {
  clearTimeout(timer);
  const secs = Number($("interval").value);
  if (secs && !document.hidden)
    timer = setTimeout(
      refresh,
      Math.max(10000, started + secs * 1000 - Date.now()),
    );
}
async function refresh() {
  if (pending) return;
  clearTimeout(timer);
  started = Date.now();
  pending = true;
  $("reload").disabled = true;
  $("reload").innerHTML = icon("reload", 16) + "Checking";
  status();
  try {
    const res = await fetch("/status", {
      cache: "no-store",
      signal: AbortSignal.timeout(180000),
    });
    if (!res.ok) throw Error();
    const next = await res.json();
    if (!Array.isArray(next.nodes)) throw Error();
    data = next;
    error = false;
    render();
  } catch {
    error = true;
  } finally {
    pending = false;
    $("reload").disabled = false;
    $("reload").innerHTML = icon("reload", 16) + "Refresh";
    status();
    schedule();
  }
}
$("reload").onclick = refresh;
$("interval").onchange = schedule;
setInterval(status, 15000);
document.addEventListener("visibilitychange", () => {
  if (
    !document.hidden &&
    Number($("interval").value) &&
    (!data ||
      Date.now() - Date.parse(data.time) >= Number($("interval").value) * 1000)
  )
    refresh();
  else schedule();
});
refresh();
