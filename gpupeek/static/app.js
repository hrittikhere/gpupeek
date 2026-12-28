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
  received = 0,
  complete = null,
  completed = 0,
  settled = new Set(),
  timer;
const opened = new Set(),
  strays = new Map();
$("logo").innerHTML = icon("chip", 22);

$("copy").innerHTML = icon("copy", 15) + "Copy fully free nodes";
$("reload").innerHTML = icon("reload", 16) + "Refresh";
$("definition").innerHTML =
  icon("info", 15) +
  "Free GPUs are unreserved on schedulable nodes. Select a node for device details.";
const copyable = () =>
  data.nodes.filter((r) => fullyFree(r) && !r.devices.some((d) => d.stray));
const fullyFree = (r) => r.free > 0 && r.free === r.total;
const full = (r) => r.total > 0 && !r.shared && r.allocated >= r.total;
const missing = (r) => (r.reason ? 0 : r.total - r.free - r.allocated);
// A slice is not a GPU, so nodes that offer slices stay out of the totals.
const gpuNodes = () => data.nodes.filter((r) => r.total && !r.shared);
const sum = (field) => gpuNodes().reduce((v, r) => v + r[field], 0);
const gpus = (n) => n + " GPU" + (n === 1 ? "" : "s");
const list = (nodes) =>
  nodes
    .slice(0, 3)
    .map((r) => r.name)
    .join(", ") +
  (nodes.length > 3 ? " and " + (nodes.length - 3) + " more" : "");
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
      ? "GPUpeek could not read the cluster. The terminal it runs in shows why. Select Refresh to try again."
      : "Reading cluster inventory…";
    return;
  }
  const t = new Date(data.time),
    stale =
      error ||
      Date.now() - received >
        Math.max(120, Number($("interval").value) * 2) * 1000;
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
    "<i></i>" +
    (stale ? "Last read · " + stamp : "Updated " + tm) +
    (data.partial ? " · reading devices…" : "");
  const alerts = [],
    notes = [];
  if (error)
    alerts.push(
      "Refresh failed. Showing the last data that GPUpeek could read. The terminal GPUpeek runs in shows why.",
    );
  else if (stale)
    alerts.push(
      "This reading is out of date." +
        (pending
          ? " Checking the cluster…"
          : " Refresh to check current capacity."),
    );
  if (data.unsaved)
    notes.push(
      "This reading was not saved to the history file. The terminal GPUpeek runs in shows why.",
    );
  if (data.waiting)
    notes.push(
      "Unscheduled pods are requesting " +
        gpus(data.waiting) +
        ". These requests are excluded from allocations.",
    );
  const slices = data.nodes.filter((r) => r.shared).length;
  if (slices)
    notes.push(
      slices +
        (slices === 1 ? " node offers" : " nodes offer") +
        " MIG slices or time-sliced GPUs, which the totals leave out.",
    );
  const broken = data.nodes.filter((n) => missing(n) > 0);
  if (broken.length)
    notes.push(
      "Kubernetes cannot allocate every GPU on " +
        list(broken) +
        ". Check the GPUs and the device plugin there.",
    );
  const used = data.nodes.flatMap((n) =>
    n.devices
      .filter((d) => d.stray)
      .map((d) => ({ name: "GPU " + d.id + " on " + n.name })),
  );
  if (used.length)
    notes.push(
      list(used) +
        (used.length === 1 ? " is" : " are") +
        " in use although no pod holds " +
        (used.length === 1 ? "it." : "them."),
    );
  // One reading can fall between the start of a pod and its appearance in DCGM.
  const unclear = gpuNodes().filter(
    (n) => !n.verified && (!n.pending || n.telemetry) && !settled.has(n.name),
  );
  if (unclear.length)
    notes.push(
      "Some device IDs could not be verified against NVIDIA DCGM. Free counts use Kubernetes requests. Expand " +
        list(unclear) +
        " to see why.",
    );
  $("alert").textContent = alerts.join(" ");
  $("notice").textContent = notes.join("\n");
}
function render() {
  $("loading").hidden = true;
  for (const el of document.querySelectorAll("main section,footer"))
    el.hidden = false;
  $("cluster").innerHTML =
    icon("cluster", 16) + "<span>" + esc(data.cluster) + "</span>";
  $("cluster").title = data.cluster;
  document.title = data.cluster + " · GPUpeek";
  const nodes = data.nodes,
    total = sum("total"),
    free = sum("free"),
    used = sum("allocated"),
    whole = gpuNodes(),
    ready = nodes.filter((n) => n.ready).length,
    empty = whole.filter(fullyFree).length;
  const models = [
    ...new Set(nodes.filter((r) => r.total || r.shared).map((r) => r.model)),
  ].join(", ");
  $("specs").textContent =
    (models || "No GPU nodes") +
    (whole.length && whole.every((n) => n.total === whole[0].total)
      ? " · " + gpus(whole[0].total) + " per node"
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
 <div class="bar" role="img" aria-label="${free} free, ${used} allocated, ${Math.max(0, total - free - used)} unavailable" title="${free} free · ${used} allocated">${bar}</div></div>
 <div class="stat"><div class="statlabel">${icon("server")} Total nodes</div><div class="kpi">${nodes.length}</div><div class="sub"><b>${ready} ready</b> · ${nodes.length - ready} not ready</div></div>
 <div class="stat"><div class="statlabel">${icon("circle")} Fully free GPU nodes</div><div class="kpi">${empty}<small>/ ${whole.length}</small></div><div class="sub">${whole.filter(full).length} fully allocated</div></div>`;
  $("copy").disabled = !copyable().length;
  $("freeCount").textContent = free + " free";
  $("busyCount").textContent = used + " allocated";
  $("other").hidden = !nodes.some(
    (n) => n.total && (!n.verified || n.reason || missing(n) > 0),
  );
  $("source").textContent =
    "Kubernetes · DCGM verified on " +
    whole.filter((n) => n.verified).length +
    "/" +
    whole.length +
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
function badge(j, d, tag) {
  const text = d.idle
    ? "Idle"
    : j?.recent
      ? "Just started"
      : d.stray
        ? "In use without a pod"
        : "";
  return text && "<" + tag + ' class="idle">' + text + "</" + tag + ">";
}
function meter(j, d) {
  const pct = memoryPercent(d);
  const title =
    "GPU " +
    d.id +
    " · " +
    mem(d.used) +
    " / " +
    mem(d.capacity) +
    (pct == null ? "" : " · " + pct.toFixed(1) + "%");
  return `<div class="meter ${d.idle ? "idling" : ""}" title="${esc(title)}"><small>GPU ${d.id}${badge(j, d, "span")}</small><b>${esc(mem(d.used))}</b><i><span style="width:${pct || 0}%"></span></i></div>`;
}
const drawn = {};
// Replace only the rows that changed. Selected text, focus and half a click survive in the others.
function fill(id, rows, nothing) {
  if (!rows.length) rows = ['<p class="empty">' + nothing + "</p>"];
  const old = drawn[id] ?? [];
  if (old.length !== rows.length) $(id).innerHTML = rows.join("");
  else {
    const items = [...$(id).children];
    rows.forEach((row, i) => {
      if (row !== old[i]) items[i].outerHTML = row;
    });
  }
  drawn[id] = rows;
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
  if (all.length) $("jobTable").setAttribute("role", "table");
  else $("jobTable").removeAttribute("role");
  fill(
    "jobRows",
    all.map(({ node: n, job: j }) => {
      const ds = n.devices.filter((d) => d.pod === j.pod);
      return `<div class="workgrid workrow" role="row"><div role="cell"><code>${esc(n.name)}</code></div><div role="cell">${userCell(j)}</div><div role="cell">${podCell(j)}</div><div role="cell">${ds.length ? '<div class="memlist">' + ds.map((d) => meter(j, d)).join("") + "</div>" : '<span class="sub">' + j.count + " requested · " + (n.shared ? "MIG or time-sliced GPU" : n.pending ? "reading devices…" : "GPU IDs unverified") + "</span>"}</div></div>`;
    }),
    data.nodes.some((r) => r.shared)
      ? "No pods currently reserve whole GPUs. MIG and time-sliced units in use are not counted."
      : "No pods currently reserve GPUs.",
  );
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
      const j = r.jobs.find((j) => j.pod === d.pod);
      const uid = j?.runtime?.[d.container];
      const pct = memoryPercent(d);
      const cells = [
        "GPU " + d.id,
        names[d.state] + badge(j, d, "small"),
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
        (r.jobs
          .map((j) => esc(j.pod) + " (" + gpus(j.count) + ")")
          .join(", ") ||
          (r.shared ? "Slices not counted" : "No GPU requests")) +
        "</p>"
      : "") +
    (r.telemetry ? "<p>" + esc(r.telemetry) + "</p>" : "") +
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
      : "") +
    "</div>"
  );
}
function gpuTitle(n, d) {
  const j = n.jobs.find((j) => j.pod === d.pod);
  return esc(
    [
      "GPU " + d.id,
      names[d.state],
      d.stray ? "In use without a pod" : "",
      j ? (j.user || "Unknown user") + " · " + j.pod : "",
      mem(d.used) + " / " + mem(d.capacity),
    ]
      .filter(Boolean)
      .join(" · "),
  );
}
function drawRows() {
  const focused = document.activeElement?.dataset.node;
  const visible = data.nodes.filter(
    (n) => filter === "all" || (filter === "free" ? n.free > 0 : full(n)),
  );
  fill(
    "nodes",
    visible.map((n) => {
      const open = opened.has(n.name);
      const chips = n.devices.some((d) => d.state !== "unknown")
        ? n.devices
            .map(
              (d) =>
                `<span class="gpu ${d.state}" aria-label="GPU ${d.id} ${names[d.state]}" title="${gpuTitle(n, d)}">${icon(d.stray ? "info" : d.state === "free" ? "check" : d.state === "allocated" ? "lock" : "info", 14)}GPU ${d.id}</span>`,
            )
            .join("")
        : '<span class="sub">' +
          (n.shared
            ? "Slices not counted"
            : !n.total && !n.devices.length
              ? "No devices"
              : n.pending
                ? "Reading devices…"
                : "IDs unverified") +
          "</span>";
      const lost =
        missing(n) > 0
          ? '<span class="sub">' +
            missing(n) +
            " of " +
            n.total +
            " not allocatable</span>"
          : "";
      return `<div class="item"><button class="grid row" data-node="${esc(n.name)}" aria-expanded="${open}"><span class="flex node">${icon("server", 18)}${esc(n.name)}</span><span class="health ${n.reason ? "bad" : ""}"><i></i>${esc(n.reason || "Ready")}</span><span class="devices">${chips}${lost}</span><span class="count align" aria-label="${n.shared ? "Not counted" : n.free + " of " + gpus(n.total) + " free"}">${n.shared ? "—" : `<strong class="${n.free ? "yes" : ""}">${n.free}</strong> / ${n.total}`}</span><span class="arrow">${icon("arrow")}</span></button>${open ? detail(n) : ""}</div>`;
    }),
    "No nodes match this filter.",
  );
  if (focused && document.activeElement?.dataset.node !== focused)
    document
      .querySelector('[data-node="' + CSS.escape(focused) + '"]')
      ?.focus({ preventScroll: true });
}
$("nodes").onclick = (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const name = b.dataset.node;
  if (opened.has(name)) opened.delete(name);
  else opened.add(name);
  b.focus({ preventScroll: true });
  drawRows();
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
  const txt = copyable()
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
// A process can use a GPU that no pod holds. One that was just released looks the same for up to a
// minute, so it takes two readings. After a long pause the first one says nothing any more.
function findStrays(next) {
  const now = Date.parse(next.time);
  for (const n of next.nodes)
    for (const d of n.devices) {
      const key = n.name + " " + d.id;
      if (d.state === "free" && (d.util >= 0.05 || d.used > 2 ** 30)) {
        const old = strays.get(key);
        const since = old && now - old.seen < 900000 ? old.since : now;
        strays.set(key, { since, seen: now });
        d.stray = now - since >= 55000;
      } else strays.delete(key);
    }
}
// While its exporter is read, a node keeps what the last complete reading knows from DCGM.
function keepDevices(next) {
  if (complete?.cluster !== next.cluster) return;
  next.unsaved = complete.unsaved;
  const recent = Date.now() - completed < 180000;
  const before = new Map(complete.nodes.map((n) => [n.name, n]));
  // Where Kubernetes counts no GPUs, DCGM decides between two reasons.
  const held = (n) =>
    JSON.stringify([n.total, n.allocated, n.free, n.total && n.reason, n.jobs]);
  next.nodes = next.nodes.map((n) => {
    const old = before.get(n.name);
    if (!n.pending || !old) return n;
    const { devices, verified, telemetry, model, reason } = old;
    // Without labels only DCGM shows slices, and their number is no number of free GPUs.
    if (old.shared && !n.shared && old.total === n.total)
      return {
        ...n,
        devices: recent ? devices : [],
        telemetry,
        model,
        shared: true,
        free: 0,
        reason: n.reason || "Shared / MIG",
      };
    if (!recent || held(old) !== held(n)) return { ...n, telemetry };
    return { ...n, devices, verified, telemetry, model, reason };
  });
}
// A refresh can break off between two readings. Its counts are still newer than those before.
function dropPartial() {
  if (!data?.partial) return;
  const telemetry = "The refresh ended before the exporter answered.";
  const ended = (n) => (n.pending ? { ...n, pending: false, telemetry } : n);
  data = { ...data, partial: 0, nodes: data.nodes.map(ended) };
  render();
}
async function refresh(byUser) {
  if (pending) return;
  clearTimeout(timer);
  started = Date.now();
  pending = true;
  const verified = new Set(
    data?.nodes.filter((n) => n.verified).map((n) => n.name),
  );
  $("said").textContent = "";
  $("reload").setAttribute("aria-disabled", "true");
  $("reload").innerHTML = icon("reload", 16) + "Checking";
  status();
  try {
    // The first reading has at least the counts. Others follow until every exporter has answered.
    let seen = 0;
    do {
      const res = await fetch("/status?seen=" + seen, {
        cache: "no-store",
        signal: AbortSignal.timeout(180000),
      });
      if (!res.ok) throw Error();
      const next = await res.json();
      if (!Array.isArray(next.nodes)) throw Error();
      findStrays(next);
      if (next.partial) keepDevices(next);
      else {
        complete = next;
        completed = Date.now();
      }
      if (next.time !== data?.time) settled = verified;
      data = next;
      received = started; // The counts are from the start of a refresh, which can take minutes.
      error = false;
      render();
      seen = next.partial;
    } while (seen);
    if (byUser)
      $("said").textContent =
        $("sync").textContent +
        ". " +
        sum("free") +
        " of " +
        gpus(sum("total")) +
        " free.";
  } catch {
    error = true;
    dropPartial();
  } finally {
    pending = false;
    $("reload").removeAttribute("aria-disabled");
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
    (!data || Date.now() - received >= Number($("interval").value) * 1000)
  )
    refresh();
  else schedule();
});
refresh();
