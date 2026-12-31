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
  active: '<path d="M2 12h5l4-9 4 18 3-9h4"/>',
  quiet: '<path d="M5 12h14"/>',
  search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4 4"/>',
  sort: '<path d="M12 5v14m-5-5 5 5 5-5"/>',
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
const fleetDetail = document.documentElement?.dataset?.fleetDetail === "true";
const dashboardPath = (path) => (fleetDetail ? path : "/" + path);
// With --private the key arrives in the fragment, which never leaves the browser. Session storage
// is separate for each port. A cookie would also go to other servers on this computer.
function takeKey() {
  const key = /^#key=([\w-]+)$/.exec(globalThis.location?.hash)?.[1];
  if (!key) return false;
  sessionStorage.setItem("gpupeek-key", key);
  const { pathname = "/", search = "" } = globalThis.location;
  window.history.replaceState(null, "", pathname + search);
  return true;
}
function withKey(headers = {}) {
  const key = globalThis.sessionStorage?.getItem("gpupeek-key");
  return key ? { ...headers, "X-GPUpeek-Key": key } : headers;
}
const pageSize = 50;
const pages = new Map();
function pageRows(id, rows, repaint, focus = -1) {
  const nav = $(id + "Pager");
  const last = Math.max(0, Math.ceil(rows.length / pageSize) - 1);
  const page =
    focus < 0
      ? Math.min(last, pages.get(id) || 0)
      : Math.floor(focus / pageSize);
  pages.set(id, page);
  nav.hidden = !last;
  if (!last) return rows;
  if (!nav.children.length) {
    nav.innerHTML = `<button aria-controls="${id}">Previous</button>
      <span role="status"></span><button aria-controls="${id}">Next</button>`;
  }
  const [back, label, next] = nav.children;
  const start = page * pageSize;
  const stop = Math.min(rows.length, start + pageSize);
  const range = `${start + 1}–${stop} of ${rows.length}`;
  if (label.textContent !== range) label.textContent = range;
  for (const [button, target] of [
    [back, page - 1],
    [next, page + 1],
  ]) {
    const disabled = target < 0 || target > last;
    // Keep focus at the end of the range for keyboard navigation.
    if (disabled) button.setAttribute("aria-disabled", "true");
    else button.removeAttribute("aria-disabled");
    button.onclick = () => {
      if (disabled) return;
      button.focus?.({ preventScroll: true });
      pages.set(id, target);
      $(id).scrollTop = 0;
      repaint();
    };
  }
  return rows.slice(start, stop);
}
const markup = new WeakMap();
function update(id, html) {
  const el = $(id);
  if (markup.get(el) === html) return;
  el.innerHTML = html;
  markup.set(el, html);
}
const validCollectionCadence = (seconds) => Number.isInteger(seconds) && seconds >= 15 && seconds <= 300;
const collectionCadence = (seconds) => validCollectionCadence(seconds) ? seconds : 60;
const cadenceText = (seconds) =>
  seconds % 60 === 0
    ? `every ${seconds / 60 === 1 ? "minute" : seconds / 60 + " minutes"}`
    : `every ${seconds} seconds`;
let followedCadence = 60,
  refreshChosen = false,
  defaultRefreshOptions;
function followCollectionCadence(seconds) {
  const cadence = Math.min(60, collectionCadence(seconds));
  if (cadence === followedCadence) return;
  const select = $("interval");
  defaultRefreshOptions ??= select.innerHTML;
  const choice = select.value;
  const follows = choice === "sampler" || (choice === "60" && !refreshChosen);
  followedCadence = cadence;
  update("interval",
    (cadence < 60 ? `<option value="sampler">Follow sampler (${cadence} s)</option>` : "") +
      defaultRefreshOptions,
  );
  select.value = follows ? (cadence < 60 ? "sampler" : "60") : choice;
}
function dashboardInterval() {
  const choice = $("interval").value;
  return choice === "sampler" ? followedCadence : Number(choice);
}
function rememberRefreshChoice() {
  refreshChosen = $("interval").value !== "sampler";
}
let data = null,
  filter = "all",
  started = 0,
  pending = false,
  error = false,
  locked = false,
  waitingFleet = null,
  received = 0,
  complete = null,
  settled = new Set(),
  renderedCluster,
  renderedDirect,
  renderedStale = false,
  nextAge = Infinity,
  sampleDeadline = Infinity,
  clockOffset = 0,
  timer;
const opened = new Set(),
  strays = new Map(),
  deviceCache = new Map(),
  nodeMessages = new Map(),
  copyLabels = {
    copy: "Copy fully free nodes (DCGM verified)",
    copyScheduler: "Copy fully free nodes (scheduler only)",
    copyMatches: "Copy matching nodes",
  };
$("logo").innerHTML = icon("chip", 22);

for (const [id, label] of Object.entries(copyLabels))
  $(id).innerHTML = icon("copy", 15) + label;
$("reload").innerHTML = icon("reload", 16) + "Refresh";
const excluded = (r) => r.shared || r.uncertain;
const fullyFree = (r) => r.free > 0 && r.free === r.total;
const full = (r) => r.total > 0 && !excluded(r) && r.allocated >= r.total;
const missing = (r) =>
  r.reason || excluded(r) ? 0 : r.total - r.free - r.allocated;
const provisional = (r) => r.provisional || r.jobs?.some((j) => j.recent);
const gpuNodes = () => data.nodes.filter((r) => r.total && !excluded(r));
const outOfDate = () => {
  const age = Date.now() - received;
  // Saved history uses a 90-second gap regardless of the browser's refresh preference.
  if (data?.recorded) return age > 90000;
  if (fleetDetail)
    return error || data?.fleet?.stale || data?.fleet?.failed ||
      age >= collectionCadence(data?.fleet?.interval) * 2000;
  return age > Math.max(120, dashboardInterval() * 2) * 1000;
};
// Explicit DCGM timestamps use a tighter limit than the dashboard refresh
// interval. Recheck on copy as well as on the next visible timer tick.
function sampleExpired(d) {
  if (d.stale) return true;
  if (d.sampleAt == null) return false;
  const expires = d.sampleAt * 1000 + clockOffset + 90000;
  if (!Number.isFinite(expires) || Date.now() > expires) return true;
  sampleDeadline = Math.min(sampleDeadline, expires);
  return false;
}
const verified = (n) =>
  n.verified &&
  !n.stale &&
  !n.pending &&
  n.cachedAt == null &&
  !provisional(n) &&
  !n.devices.some(sampleExpired) &&
  !outOfDate();
const warningKey = (cluster, node) => JSON.stringify([cluster, node]);
const warnings = (n) => strays.get(warningKey(data.cluster, n.name));
const warned = (n, d) => warnings(n)?.get(d.id)?.active;
const hasWarning = (n) =>
  [...(warnings(n)?.values() ?? [])].some((d) => d.active);
const safeCapacity = () =>
  data.standalone || data.inventoryFailed || outOfDate()
    ? []
    : gpuNodes().filter((n) => n.free > 0 && !n.stale && !hasWarning(n));
const verifiedFree = (n) =>
  verified(n) ? n.devices.filter((d) => d.state === "free").length : 0;
const copyable = (scheduler) =>
  safeCapacity().filter(
    (n) => fullyFree(n) && (scheduler || verifiedFree(n) >= n.free),
  );
const countLabel = (n, one, many = one + "s") =>
  n + " " + (n === 1 ? one : many);
const sum = (field) => gpuNodes().reduce((v, r) => v + r[field], 0);
const gpus = (n) => countLabel(n, "GPU");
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
  active: "Active",
  quiet: "Quiet",
};
function status() {
  if (!data) {
    $("sync").textContent = error ? "Unavailable" : waitingFleet ? "Awaiting sample" : "Connecting…";
    $("loading").textContent = locked
      ? "This dashboard is private. Open the full address that GPUpeek printed in its terminal."
      : error
        ? "GPUpeek could not read the inventory. Check the terminal, then select Refresh to try again."
        : fleetDetail
          ? "Waiting for a cluster snapshot…"
          : "Reading GPU inventory…";
    return;
  }
  const t = new Date(data.time),
    stale = error || outOfDate();
  const tm = t.toLocaleTimeString("en-GB", {
    hour12: false,
    timeZoneName: "short",
  });
  $("sync").className = "status " + (stale ? "stale" : data.recorded ? "static" : "");
  $("sync").title = t.toString();
  const stamp =
    t.toLocaleDateString("en-GB", {
      day: "numeric",
      month: "short",
      year: "numeric",
    }) +
    " · " +
    tm;
  update(
    "sync",
    "<i></i>" +
      (stale || data.recorded
        ? "Last read · " + stamp
        : (fleetDetail ? "Sampled " : "Updated ") + tm) +
      (data.partial ? " · reading devices…" : ""),
  );
  const alerts = [],
    notes = [];
  if (locked)
    alerts.push(
      "GPUpeek restarted with a new key. Open the full address that it printed in its terminal.",
    );
  else if (error)
    alerts.push(
      "Refresh failed. Showing the last data that GPUpeek could read. The terminal GPUpeek runs in shows why.",
    );
  else if (data.recorded)
    notes.push(
      "Showing the last saved reading from a history file. No cluster is connected.",
    );
  else if (fleetDetail && stale)
    alerts.push("Showing a previous cluster snapshot. Check collection health below for the latest status.");
  else if (stale)
    alerts.push(
      "This reading is out of date." +
        (pending
          ? " Checking for new readings…"
          : " Refresh to get the latest readings."),
    );
  if (data.unsaved)
    notes.push(
      "This reading was not saved to the history file. The terminal GPUpeek runs in shows why.",
    );
  $("alert").textContent = alerts.join(" ");
  if (data.standalone) {
    const failed = data.nodes.filter((n) => !n.pending && !n.ready);
    if (failed.length)
      notes.push(
        "No current readings from " +
          list(failed) +
          ". Expand the node for details.",
      );
    $("notice").textContent = notes.join("\n");
    return;
  }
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
  const uncertain = data.nodes.filter((n) => n.uncertain && !n.shared);
  if (uncertain.length)
    notes.push(
      "Whole-GPU capacity is uncertain on " +
        list(uncertain) +
        ". These nodes are excluded from the totals.",
    );
  const broken = data.nodes.filter((n) => missing(n) > 0);
  if (broken.length)
    notes.push(
      "Kubernetes cannot allocate every GPU on " +
        list(broken) +
        ". Check the GPUs and the device plugin there.",
    );
  const used = data.nodes.flatMap((n) =>
    [...(warnings(n)?.entries() ?? [])]
      .filter(([, d]) => d.active)
      .map(([id]) => ({ name: "GPU " + id + " on " + n.name })),
  );
  if (used.length)
    notes.push(
      list(used) +
        (used.length === 1 ? " is" : " are") +
        " flagged for activity without a pod. A fresh device reading is needed to clear the warning.",
    );
  // One reading can fall between the start of a pod and its appearance in DCGM.
  const unclear = gpuNodes().filter(
    (n) => !verified(n) && (!n.pending || n.telemetry) && !settled.has(n.name),
  );
  if (unclear.length && !((data.recorded || fleetDetail) && stale))
    notes.push(
      "Some device IDs could not be verified against NVIDIA DCGM. Free counts use Kubernetes requests. Expand " +
        list(unclear) +
        " to see why.",
    );
  $("notice").textContent = notes.join("\n");
}
function configureView() {
  const direct = !!data.standalone;
  if (renderedCluster === data.cluster && renderedDirect === direct) return;
  renderedCluster = data.cluster;
  renderedDirect = direct;
  pages.clear();
  filter = "all";
  $("jobSearch").value = $("nodeSearch").value = "";
  const cluster = direct ? "Direct DCGM" : data.cluster;
  update("cluster", icon("cluster", 16) + "<span>" + esc(cluster) + "</span>");
  $("cluster").title = cluster;
  document.title = "GPUpeek · " + cluster;
  $("pageTitle").textContent = direct ? "GPU activity" : "GPU availability";
  $("finder").hidden = $("workloads").hidden = $("copies").hidden = direct;
  $("statusLabel").textContent = direct ? "Exporter" : "Status";
  $("deviceLabel").textContent = direct ? "GPU activity" : "GPU allocation";
  $("countLabel").textContent = direct ? "Active / total" : "Free / total";
  $("firstKey").className = direct ? "active" : "";
  $("secondKey").className = direct ? "quiet" : "allocated";
  $("otherCount").textContent = direct ? "Unknown" : "Unavailable / unknown";
  const labels = direct
    ? ["All nodes", "Has active GPUs", "Has quiet GPUs"]
    : ["All nodes", "Has free GPUs", "Fully allocated"];
  document.querySelectorAll("[data-filter]").forEach((b, i) => {
    b.textContent = labels[i];
    b.setAttribute("aria-pressed", i === 0);
  });
  update(
    "definition",
    icon("info", 15) +
      (direct
        ? "Quiet means 0% utilization. DCGM alone cannot confirm availability."
        : "Free GPUs are unreserved on schedulable nodes. Select a node for device details."),
  );
}
function render() {
  $("loading").hidden = true;
  $("summary").hidden = $("inventory").hidden = $("footer").hidden = false;
  configureView();
  renderedStale = outOfDate();
  nextAge = Infinity;
  sampleDeadline = Infinity;
  if (data.standalone) renderTelemetry();
  else {
    renderSummary();
    renderCapacity();
    workloads();
  }
  drawRows();
  status();
  window.renderDiagnostics?.(data);
  if (fleetDetail) window.renderFleetHealth?.(data.fleet, renderedStale || error);
  else window.renderSampleHealth?.(data, renderedStale || error);
}
function renderTelemetry() {
  let total = 0,
    reporting = 0,
    active = 0,
    quiet = 0,
    utilization = 0;
  const models = new Set();
  for (const node of data.nodes) {
    if (node.ready && !node.pending && node.cachedAt == null && !renderedStale)
      reporting++;
    if (node.model && node.devices.length) models.add(node.model);
    for (const d of node.devices) {
      total++;
      const state = deviceState(node, d);
      if (state === "active") active++;
      if (state === "quiet") quiet++;
      if (state !== "unknown") utilization += d.util;
    }
  }
  const known = active + quiet;
  const unknown = total - known;
  $("specs").textContent = [
    ...models,
    "Activity only · quiet GPUs may still be reserved",
  ].join(" · ");
  const segments = Math.min(total, 32);
  const bar = Array.from({ length: segments }, (_, index) => {
    const i = ((index + 0.5) * total) / segments;
    return `<i class="${i < active ? "active" : i < known ? "quiet" : "held"}"></i>`;
  }).join("");
  update(
    "summary",
    `
    <div class="stat"><div class="statlabel">${icon("chip")} Active GPUs</div>
    <div class="kpi">${known ? active : "—"} <small>/ ${total}</small>${known ? `<span class="percent quiet">${quiet} quiet</span>` : ""}</div>
    <div class="bar" role="img" aria-label="${active} active, ${quiet} quiet, ${unknown} unknown">${bar}</div></div>
    <div class="stat"><div class="statlabel">${icon("server")} Reporting nodes</div>
    <div class="kpi">${reporting} <small>/ ${data.nodes.length}</small></div>
    <div class="sub">${countLabel(data.nodes.length, "exporter")} configured</div></div>
    <div class="stat"><div class="statlabel">${icon("active")} Mean utilization</div>
    <div class="kpi">${known ? Math.round((utilization * 100) / known) + "%" : "—"}</div>
    <div class="sub">Across ${known} of ${gpus(total)}</div></div>`,
  );
  $("freeCount").textContent = active + " active";
  $("busyCount").textContent = quiet + " quiet";
  $("other").hidden = !unknown;
  $("otherCount").textContent = unknown + " unknown";
  $("source").textContent = "NVIDIA DCGM Exporter";
}
function renderSummary() {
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
  update(
    "summary",
    `
 <div class="stat"><div class="statlabel">${icon("chip")} Free GPUs</div><div class="kpi">${free} <small>/ ${total}</small> ${total ? '<span class="percent">' + Math.round((100 * free) / total) + "% free</span>" : ""}</div>
 <div class="bar" role="img" aria-label="${free} free, ${used} allocated, ${Math.max(0, total - free - used)} unavailable" title="${free} free · ${used} allocated">${bar}</div></div>
 <div class="stat"><div class="statlabel">${icon("server")} Total nodes</div><div class="kpi">${nodes.length}</div><div class="sub"><b>${ready} ready</b> · ${nodes.length - ready} not ready</div></div>
 <div class="stat"><div class="statlabel">${icon("circle")} Fully free GPU nodes</div><div class="kpi">${empty}<small>/ ${whole.length}</small></div><div class="sub">${whole.filter(full).length} fully allocated</div></div>`,
  );
  $("freeCount").textContent = free + " free";
  $("busyCount").textContent = used + " allocated";
  $("other").hidden = !nodes.some(
    (n) => n.total && (!verified(n) || n.reason || missing(n) > 0),
  );
}
function renderCapacity() {
  const whole = gpuNodes();
  $("copy").disabled = !copyable(false).length;
  $("copyScheduler").disabled = !copyable(true).length;
  $("source").textContent =
    "Kubernetes · DCGM verified on " +
    whole.filter(verified).length +
    "/" +
    whole.length +
    " GPU nodes";
  // An old recording cannot say where a job fits now.
  $("finder").hidden = !!data.inventoryFailed || (!!(data.recorded || fleetDetail) && renderedStale);
  drawFinder();
}
let listedModels;
function jobMatch() {
  const min = Number($("minGpus").value);
  const needed = Number($("nodeCount").value);
  const model = $("gpuModel").value;
  const scheduler = $("evidence").value === "scheduler";
  const valid = [min, needed].every((n) => Number.isSafeInteger(n) && n > 0);
  const nodes =
    !data || !valid
      ? []
      : safeCapacity().filter(
          (n) =>
            (!model || n.model === model) &&
            (scheduler ? n.free : verifiedFree(n)) >= min,
        );
  return { nodes, needed, scheduler, valid };
}
function drawFinder() {
  if (!data) return;
  const models = [...new Set(gpuNodes().map((n) => n.model))].sort();
  // A temporary loss of model labels must never expand a request to all GPU models.
  const selected = $("gpuModel").value;
  if (selected && !models.includes(selected)) models.push(selected);
  const options =
    '<option value="">All models</option>' +
    models
      .map((model) => `<option value="${esc(model)}">${esc(model)}</option>`)
      .join("");
  if (options !== listedModels) {
    $("gpuModel").innerHTML = listedModels = options;
    $("gpuModel").value = selected;
  }
  const { nodes, needed, scheduler, valid } = jobMatch();
  const shortfall = needed - nodes.length;
  const message = !valid
    ? "Enter a whole number of at least 1 for GPUs per node and nodes needed."
    : countLabel(nodes.length, "matching node") +
      (shortfall > 0
        ? " · " + countLabel(shortfall, "node") + " short"
        : " · " + needed + " needed");
  if ($("matchSummary").textContent !== message)
    $("matchSummary").textContent = message;
  $("matchNote").textContent = scheduler
    ? "Uses Kubernetes reservations. Device indices and activity may be unverified."
    : "Requires a current, confirmed device mapping. Choose Scheduler only to use Kubernetes counts.";
  $("matches").hidden = !nodes.length;
  const rows = pageRows("matches", nodes, drawFinder).map((n) => {
    const checked = verifiedFree(n);
    const source =
      checked >= n.free
        ? "DCGM verified"
        : provisional(n)
          ? "Provisional device mapping"
          : "Scheduler only";
    const available = scheduler ? n.free : checked;
    return `<li><code>${esc(n.name)}</code><span>${gpus(available)} free · ${esc(n.model)} · ${source}</span>${n.taints?.length ? "<small>Toleration required for " + n.taints.map(esc).join(", ") + "</small>" : ""}</li>`;
  });
  fill("matches", rows);
  $("copyMatches").disabled = !nodes.length;
}
for (const id of ["minGpus", "nodeCount", "gpuModel", "evidence"])
  $(id).oninput = () => {
    pages.delete("matches");
    $("matches").scrollTop = 0;
    drawFinder();
  };

function elapsed(when, detailed = false) {
  const now = Date.now();
  const ms = Math.max(0, now - when);
  const unit = ms < 60000 && detailed ? 1000 : ms < 3600000 ? 60000 : 3600000;
  nextAge = Math.min(nextAge, now + unit - (ms % unit));
  if (!detailed && ms < 60000) return "less than 1 min ago";
  return (
    Math.floor(ms / unit) +
    (unit === 1000 ? " s" : unit === 60000 ? " min" : " hr") +
    " ago"
  );
}
// Translate server timestamps to the browser clock before calculating age.
function ageAt(ts) {
  return elapsed(clockOffset + ts * 1000, true);
}
function cachedAge(n) {
  const reading = n.cachedAt ?? (outOfDate() ? received : null);
  if (reading == null && !data.standalone && n.devices.some(sampleExpired))
    return "Sample expired";
  if (reading == null || !n.devices.length) return "";
  return "Cached · " + elapsed(reading);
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
    esc(
      j.user
        ? j.source || "Source unavailable"
        : j.identityReason || j.source || "No submitter data",
    ) +
    "</small></span>"
  );
}
function podCell(j) {
  if (!j) return "—";
  const [namespace, name] = j.pod.includes("/")
    ? j.pod.split("/")
    : ["", j.pod];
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
function badge(n, j, d, tag) {
  const text = warned(n, d)
    ? "Activity without a pod"
    : d.idle && verified(n)
      ? "Idle"
      : j?.recent
        ? "Just started"
        : "";
  return text && "<" + tag + ' class="idle">' + text + "</" + tag + ">";
}
function meter(n, j, d) {
  const pct = memoryPercent(d);
  const title =
    "GPU " +
    d.id +
    " · " +
    mem(d.used) +
    " / " +
    mem(d.capacity) +
    (pct == null ? "" : " · " + pct.toFixed(1) + "%");
  return `<div class="meter ${d.idle && verified(n) ? "idling" : ""}" title="${esc(title)}"><small>GPU ${d.id}${badge(n, j, d, "span")}</small><b>${esc(mem(d.used))}</b><i><span style="width:${pct || 0}%"></span></i></div>`;
}
const drawn = {};
// Replace only the rows that changed. Selected text, focus and half a click survive in the others.
function fill(id, rows, nothing) {
  if (!rows.length && nothing) rows = ['<p class="empty">' + nothing + "</p>"];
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
  const query = $("jobSearch").value.trim().toLowerCase();
  $("jobTools").hidden = all.length <= pageSize && !query;
  const matching = query
    ? all.filter(({ node, job }) =>
        [node.name, job.pod, job.user].some((value) =>
          value?.toLowerCase().includes(query),
        ),
      )
    : all;
  $("capacity").textContent =
    caps.length === 1 ? mem(caps[0]) + " per GPU" : "Device memory in GiB";
  $("jobHeader").hidden = !matching.length;
  if (matching.length) $("jobTable").setAttribute("role", "table");
  else $("jobTable").removeAttribute("role");
  fill(
    "jobRows",
    pageRows("jobRows", matching, workloads).map(({ node: n, job: j }) => {
      const ds = n.devices.filter((d) => d.pod === j.pod);
      const age = cachedAge(n);
      return `<div class="workgrid workrow" role="row"><div role="cell"><code>${esc(n.name)}</code></div><div role="cell">${userCell(j)}</div><div role="cell">${podCell(j)}<small>Service account · ${esc(j.account || "Unknown")}</small></div><div role="cell">${ds.length && !provisional(n) ? '<div class="memlist">' + ds.map((d) => meter(n, j, d)).join("") + "</div>" + (age ? '<small class="metricAge">' + age + "</small>" : "") : '<span class="sub">' + j.count + " requested · " + (n.shared ? "MIG or time-sliced GPU" : n.uncertain ? "whole-GPU capacity uncertain" : provisional(n) ? "device mapping provisional" : n.pending ? "reading devices…" : "GPU IDs unverified") + "</span>"}</div></div>`;
    }),
    query
      ? "No workloads match your search."
      : data.nodes.some((r) => r.shared)
        ? "No pods currently reserve whole GPUs. MIG and time-sliced units in use are not counted."
        : "No pods currently reserve GPUs.",
  );
  $("jobNote").hidden = !all.length;
  const idle = data.nodes
    .filter(verified)
    .flatMap((n) => n.devices)
    .filter((d) => d.idle).length;
  $("jobNote").textContent =
    (idle
      ? idle +
        " allocated GPU" +
        (idle === 1 ? " shows" : "s show") +
        " 0% utilization in this sample. "
      : "") + "Memory shows total VRAM used on each assigned GPU.";
  const audited = all.filter(
    ({ job }) => job.user && /^(Pod|Workload) audit\b/.test(job.source),
  ).length;
  const unknown = all.filter(({ job }) => !job.user).length;
  $("identity").hidden = false;
  $("identityCounts").textContent =
    audited +
    " audited · " +
    (all.length - audited - unknown) +
    " declared · " +
    unknown +
    " unknown";
  $("identityAudit").textContent =
    data.identity?.audit || "Audit status unavailable.";
  $("identityKeys").textContent = data.identity?.keys?.length
    ? "Pod annotation and label keys checked in order: " +
      data.identity.keys.join(", ")
    : "No pod annotation or label keys reported.";
}
$("jobSearch").oninput = () => {
  pages.delete("jobRows");
  workloads();
};
function detail(r) {
  const direct = data.standalone;
  const age = cachedAge(r);
  const fmt = (v, fn) => (v == null ? "—" : fn(v));
  const cols = [
    "Device",
    direct ? "Activity" : "Allocation",
    ...(direct ? [] : ["Submitted by"]),
    "Pod / namespace",
    "GPU memory used",
    "Utilization",
    "Temp.",
    "Power",
    "NVLink",
    ...(direct ? [] : ["Container UID"]),
  ];
  const rows = r.devices
    .map((d) => {
      const j = r.jobs?.find((j) => j.pod === d.pod);
      const uid = j?.runtime?.[d.container];
      const pct = memoryPercent(d);
      const cells = [
        "GPU " +
          esc(d.id) +
          (d.sampleAt == null
            ? ""
            : "<small>Sampled " + ageAt(d.sampleAt) + "</small>"),
        (!direct && age ? "Unverified" : deviceLabel(r, d)) +
          badge(r, j, d, "small"),
        ...(direct ? [] : [userCell(j)]),
        direct
          ? d.pod
            ? podCell(d)
            : "—"
          : j
            ? podCell(j) +
              "<small>Service account · " +
              esc(j.account || "Unknown") +
              "</small>"
            : deviceState(r, d) === "unknown"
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
        ...(direct ? [] : [uid == null ? "—" : esc(uid)]),
      ];
      return (
        "<tr>" +
        cells
          .map(
            (v, i) =>
              '<td data-label="' +
              cols[i] +
              '" class="' +
              (cols[i] === "Submitted by" || cols[i] === "Pod / namespace"
                ? "wraptext"
                : "") +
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
    (direct ? '<div class="detail telemetry">' : '<div class="detail">') +
    (r.readAt == null
      ? ""
      : "<p>Exporter read " +
        ageAt(r.readAt) +
        (direct && r.model ? " · " + esc(r.model) : "") +
        "</p>") +
    (!direct && !verified(r)
      ? "<p>" +
        esc(r.model) +
        " · " +
        (r.jobs
          .map((j) => esc(j.pod) + " (" + gpus(j.count) + ")")
          .join(", ") ||
          (r.shared ? "Slices not counted" : "No GPU requests")) +
        "</p>"
      : "") +
    (!direct && r.uncertain
      ? "<p>Kubernetes reports " +
        esc(r.allocatable ?? r.total) +
        " allocatable GPU units" +
        (r.capacity == null
          ? ""
          : " of " + esc(r.capacity) + " capacity units") +
        (r.physical == null
          ? ""
          : " for " + gpus(r.physical) + " reported by the node") +
        ".</p>"
      : "") +
    (age
      ? "<p>" + age + ". Device readings are from an earlier sample.</p>"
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
function deviceState(n, d) {
  return excluded(n) ||
    provisional(n) ||
    n.pending ||
    n.stale ||
    sampleExpired(d) ||
    d.conflict ||
    d.mig ||
    n.cachedAt != null ||
    outOfDate() ||
    (data.standalone
      ? !["active", "quiet"].includes(d.state)
      : !Object.hasOwn(names, d.state))
    ? "unknown"
    : d.state;
}
function deviceLabel(n, d) {
  const state = deviceState(n, d);
  return data.standalone && state === "unknown"
    ? "Unknown"
    : provisional(n)
      ? "Provisional"
      : names[state];
}
function gpuTitle(n, d) {
  const j = n.jobs?.find((j) => j.pod === d.pod);
  return esc(
    [
      "GPU " + d.id,
      deviceLabel(n, d),
      warned(n, d) ? "Activity without a pod" : "",
      data.standalone
        ? d.pod
        : j
          ? (j.user || "Unknown user") + " · " + j.pod
          : "",
      mem(d.used) + " / " + mem(d.capacity),
    ]
      .filter(Boolean)
      .join(" · "),
  );
}
function drawRows() {
  const direct = data.standalone;
  const focused = document.activeElement?.dataset?.node;
  const query = $("nodeSearch").value.trim().toLowerCase();
  $("nodeTools").hidden = data.nodes.length <= pageSize && !query;
  const visible = data.nodes.filter((n) => {
    if (
      query &&
      ![n.name, n.model].some((value) =>
        value?.toLowerCase().includes(query),
      ) &&
      !n.jobs?.some((j) => j.pod.toLowerCase().includes(query)) &&
      !n.devices.some((d) => d.pod?.toLowerCase().includes(query))
    )
      return false;
    if (filter === "all") return true;
    if (direct)
      return n.devices.some(
        (d) => deviceState(n, d) === (filter === "free" ? "active" : "quiet"),
      );
    return filter === "free" ? !excluded(n) && n.free > 0 : full(n);
  });
  const focus = focused ? visible.findIndex((n) => n.name === focused) : -1;
  fill(
    "nodes",
    pageRows("nodes", visible, drawRows, focus).map((n) => {
      const open = opened.has(n.name);
      const age = cachedAge(n);
      const state = direct
        ? age || (n.pending ? "Reading devices…" : "No readings")
        : n.shared
          ? "Slices not counted"
          : n.uncertain
            ? "Whole GPUs not counted"
            : provisional(n)
              ? "Device mapping provisional"
              : age
                ? age
                : !n.total && !n.devices.length
                  ? "No devices"
                  : n.pending
                    ? "Reading devices…"
                    : "IDs unverified";
      const chips = (
        direct
          ? n.devices.length && !age
          : !age && n.devices.some((d) => deviceState(n, d) !== "unknown")
      )
        ? n.devices
            .map((d) => {
              const style = deviceState(n, d);
              const label = deviceLabel(n, d);
              const symbol =
                direct && style !== "unknown"
                  ? style
                  : warned(n, d)
                    ? "info"
                    : style === "free"
                      ? "check"
                      : style === "allocated"
                        ? "lock"
                        : "info";
              return `<span class="gpu ${style}" aria-label="GPU ${esc(d.id)} ${label}" title="${gpuTitle(n, d)}">${icon(symbol, 14)}GPU ${esc(d.id)}</span>`;
            })
            .join("")
        : '<span class="sub">' + state + "</span>";
      const lost =
        !direct && missing(n) > 0
          ? '<span class="sub">' +
            missing(n) +
            " of " +
            n.total +
            " not allocatable</span>"
          : "";
      const problem = direct
        ? n.pending
          ? "Reading"
          : age
            ? "Cached"
            : !n.ready
              ? "Offline"
              : ""
        : n.reason;
      const total = direct ? n.devices.length : n.total;
      const value = direct
        ? n.devices.filter((d) => deviceState(n, d) === "active").length
        : n.free;
      const unknown = direct
        ? !n.devices.some((d) => deviceState(n, d) !== "unknown")
        : excluded(n);
      const count = unknown
        ? "—"
        : `<strong class="${!direct && value ? "yes" : ""}">${value}</strong> / ${total}`;
      const label = unknown
        ? direct
          ? "Activity unknown"
          : "Not counted"
        : `${value} of ${gpus(total)} ${direct ? "active" : "free"}`;
      return `<div class="item"><button class="grid row" data-node="${esc(n.name)}" aria-expanded="${open}"><span class="flex node">${icon("server", 18)}${esc(n.name)}</span><span class="health ${problem ? "bad" : ""}"><i></i>${esc(problem || (direct ? "Reporting" : "Ready"))}</span><span class="devices">${chips}${lost}</span><span class="count align" aria-label="${label}">${count}</span><span class="arrow">${icon("arrow")}</span></button>${open ? detail(n) : ""}</div>`;
    }),
    query
      ? "No nodes match this search and filter."
      : "No nodes match this filter.",
  );
  if (focused && document.activeElement?.dataset.node !== focused)
    document
      .querySelector('[data-node="' + CSS.escape(focused) + '"]')
      ?.focus({ preventScroll: true });
}
$("nodeSearch").oninput = () => {
  pages.delete("nodes");
  drawRows();
};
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
      pages.delete("nodes");
      filter = b.dataset.filter;
      document
        .querySelectorAll("[data-filter]")
        .forEach((x) => x.setAttribute("aria-pressed", x === b));
      drawRows();
    }),
);
async function copyNodes(id, nodes) {
  if (!nodes.length) return;
  const txt = nodes.map((n) => n.name).join("\n");
  try {
    await navigator.clipboard.writeText(txt);
    $(id).innerHTML = icon("check") + "Copied";
    setTimeout(
      () => ($(id).innerHTML = icon("copy", 15) + copyLabels[id]),
      1800,
    );
  } catch {
    window.prompt(copyLabels[id], txt);
  }
}
$("copy").onclick = () => copyNodes("copy", copyable(false));
$("copyScheduler").onclick = () => copyNodes("copyScheduler", copyable(true));
$("copyMatches").onclick = () => copyNodes("copyMatches", jobMatch().nodes);
const refreshAnchor = () =>
  fleetDetail || error || data?.recorded || collectionCadence(data?.health?.interval) < 60
    ? started : received;
function schedule() {
  clearTimeout(timer);
  const secs = dashboardInterval();
  if (secs && !refreshChosen && !document.hidden && !error && !data && waitingFleet?.state === "pending") {
    timer = setTimeout(refresh, 5000);
    return;
  }
  if (secs && !document.hidden)
    timer = setTimeout(
      refresh,
      Math.max(10000, refreshAnchor() + secs * 1000 - Date.now()),
    );
}
// Wait for sustained activity so a recently released GPU does not cause a warning.
function findStrays(next) {
  if (next.standalone) return;
  for (const n of next.nodes) {
    if (n.pending || !n.verified || provisional(n) || excluded(n)) continue;
    const key = warningKey(next.cluster, n.name);
    const readings = strays.get(key) ?? new Map();
    for (const d of n.devices) {
      if (sampleExpired(d) || d.conflict || d.mig) continue;
      const observed = d.sampleAt ?? n.readAt;
      const now = observed == null ? Date.parse(next.time) : observed * 1000;
      if (readings.get(d.id)?.uuid !== d.uuid) readings.delete(d.id);
      const old = readings.get(d.id);
      if (old && now <= old.seen) continue;
      const active = d.util >= 0.05 || d.used > 2 ** 30;
      if (d.state === "free" && active) {
        const since =
          old?.since != null && now - old.seen < 900000 ? old.since : now;
        readings.set(d.id, {
          uuid: d.uuid,
          since,
          seen: now,
          active: old?.active || now - since >= 55000,
        });
      } else if (
        d.state === "allocated" ||
        (!active && d.util != null && d.used != null)
      ) {
        if (old) readings.set(d.id, { uuid: d.uuid, seen: now, active: false });
      }
    }
    if (readings.size) strays.set(key, readings);
  }
}
// A pod's identity and reservation determine whether old metrics can be displayed beside it.
const reservations = (n) =>
  JSON.stringify(
    n.jobs
      .map((j) => JSON.stringify([j.pod, j.uid, j.started, j.count]))
      .sort(),
  );
function keepDevices(next, observedAt) {
  if (next.cluster !== data?.cluster) {
    opened.clear();
    deviceCache.clear();
    nodeMessages.clear();
  }
  if (next.partial && complete?.cluster === next.cluster)
    next.unsaved = complete.unsaved;
  if (fleetDetail) return;
  next.nodes = next.nodes.map((n) => {
    const old = deviceCache.get(n.name);
    if (!n.pending) nodeMessages.set(n.name, n.telemetry);
    else if (!n.telemetry && nodeMessages.has(n.name))
      n = { ...n, telemetry: nodeMessages.get(n.name) };
    if (!n.pending && n.devices.length) {
      if (old?.time !== next.time)
        deviceCache.set(n.name, { node: n, time: next.time, observedAt });
      return n;
    }
    if (!old) return n;
    const previous = old.node;
    const sameUnits =
      next.standalone ||
      (previous.total === n.total && previous.allocatable === n.allocatable);
    if (sameUnits && (previous.shared || previous.uncertain)) {
      n = {
        ...n,
        free: 0,
        shared: n.shared || previous.shared,
        uncertain: n.uncertain || previous.uncertain,
        reason: n.reason || previous.reason,
      };
    }
    if (
      !sameUnits ||
      provisional(n) ||
      (!next.standalone && reservations(previous) !== reservations(n))
    )
      return n;
    return {
      ...n,
      devices: previous.devices,
      cachedAt: old.observedAt,
      readAt: previous.readAt,
      verified: false,
      model:
        n.model === "CPU only" || n.model === "NVIDIA GPU"
          ? previous.model
          : n.model,
      reason:
        n.reason === "No GPUs" && previous.devices.length
          ? "No allocatable GPUs"
          : n.reason,
    };
  });
}
// A refresh can break off between two readings. Its counts are still newer than those before.
function dropPartial() {
  if (!data?.partial) return;
  const telemetry = "The refresh ended before the exporter answered.";
  const ended = (n) =>
    n.pending ? { ...n, pending: false, verified: false, telemetry } : n;
  data = { ...data, partial: 0, nodes: data.nodes.map(ended) };
  render();
}
async function refresh(byUser) {
  if (pending) return;
  clearTimeout(timer);
  started = Date.now();
  pending = true;
  const verified = new Set(
    data?.nodes
      .filter((n) => n.verified && n.cachedAt == null)
      .map((n) => n.name),
  );
  let answered = false;
  $("said").textContent = "";
  $("reload").setAttribute("aria-disabled", "true");
  $("reload").innerHTML = icon("reload", 16) + "Checking";
  status();
  try {
    // The first reading has at least the counts. Others follow until every exporter has answered.
    let seen = 0;
    let revision, raw;
    do {
      const headers = {};
      if (!seen) {
        const choice = $("interval").value;
        // The faster browser timer follows the server sampler. Keep the existing
        // request hint so another browser timer does not define collection cadence.
        headers["X-GPUpeek-Interval"] = byUser ? "manual" : choice === "sampler" ? "60" : choice || "60";
      } else if (revision) headers["X-GPUpeek-Revision"] = revision;
      const res = await fetch(dashboardPath("status?seen=" + seen), {
        headers: withKey(headers),
        cache: "no-store",
        signal: AbortSignal.timeout(180000),
      });
      const heardAt = Date.now();
      locked = res.status === 401;
      if (fleetDetail && res.status === 503) {
        const { fleet } = await res.json();
        if (fleet && !data) {
          waitingFleet = fleet;
          error = !!fleet.failed;
          followCollectionCadence(fleet.interval);
          window.renderFleetHealth?.(fleet);
          if (typeof fleet.name === "string")
            update("cluster", icon("cluster", 16) + "<span>" + esc(fleet.name) + "</span>");
          break;
        }
      }
      if (!res.ok) throw Error();
      const next = await res.json();
      if (!Array.isArray(next.nodes)) throw Error();
      // Deltas apply only to raw rows from this refresh. Display-only cached
      // devices must never become verified readings in a later frame.
      if (next.delta) {
        if (
          !raw ||
          !seen ||
          !next.partial ||
          next.time !== data.time ||
          next.cluster !== data.cluster ||
          !Array.isArray(next.order)
        )
          throw Error();
        for (const row of next.nodes) raw.set(row.name, row);
        next.nodes = next.order.map((name) => raw.get(name));
        if (next.nodes.some((n) => !n)) throw Error();
      } else if (next.partial) {
        raw = new Map(next.nodes.map((n) => [n.name, n]));
      }
      revision = res.headers?.get("X-GPUpeek-Revision");
      const sameReading =
        next.time === data?.time && next.cluster === data?.cluster;
      // A shared automatic reading may predate this tab. The request
      // duration also counts if this computer slept during the refresh.
      const age = Number(next.fleet?.ageSeconds ?? res.headers?.get("X-GPUpeek-Age"));
      const stamp =
        Number.isFinite(age) && age > 0
          ? Math.min(started, heardAt - age * 1000)
          : started;
      received = sameReading ? Math.min(received, stamp) : stamp;
      // Collection age begins before inventory, while the snapshot timestamp is
      // assigned after inventory. Only use the HTTP clock to align exporter times.
      const serverNow = Date.parse(res.headers?.get("Date") ?? "");
      clockOffset = Number.isFinite(serverNow)
        ? heardAt - serverNow
        : received - Date.parse(next.time);
      findStrays(next);
      keepDevices(next, received);
      if (!next.partial) {
        complete = next;
        followCollectionCadence(next.recorded ? null : next.fleet?.interval ?? next.health?.interval);
      }
      if (!sameReading)
        settled = next.cluster === data?.cluster ? verified : new Set();
      data = next;
      answered = true;
      error = false;
      render();
      seen = next.partial;
    } while (seen);
    if (!data) return;
    window.renderHistory?.(
      data.cluster,
      !!data.standalone,
      data.historyEnabled,
    );
    if (byUser)
      $("said").textContent =
        $("sync").textContent +
        ". " +
        (data.standalone
          ? $("summary").textContent
          : sum("free") + " of " + gpus(sum("total")) + " free.");
  } catch {
    error = true;
    if (data?.partial) dropPartial();
    else if (!answered && data) {
      // No new inventory arrived. Keep the last reading for inspection, but
      // do not suggest placement from it, even in scheduler-only mode.
      data = {
        ...data,
        inventoryFailed: true,
        nodes: data.nodes.map((n) => ({
          ...n,
          verified: false,
          cachedAt: n.cachedAt ?? received,
        })),
      };
      render();
    }
  } finally {
    pending = false;
    $("reload").removeAttribute("aria-disabled");
    $("reload").innerHTML = icon("reload", 16) + "Refresh";
    status();
    schedule();
  }
}
$("reload").onclick = refresh;
$("interval").onchange = () => {
  rememberRefreshChoice();
  if (data) render();
  schedule();
};
function checkAges() {
  if (!data || document.hidden) return;
  if (outOfDate() !== renderedStale || Date.now() >= sampleDeadline) render();
  else if (Date.now() >= nextAge) {
    nextAge = Infinity;
    drawRows();
    if (!data.standalone) workloads();
  }
}
takeKey();
if (document.documentElement?.dataset?.fleet === "true") {
  window.startFleet();
} else {
  if (fleetDetail) {
    $("fleetNav").hidden = false;
    $("fleetBack").innerHTML = icon("arrow", 16) + "Fleet overview";
  }
  setInterval(checkAges, 15000);
  document.addEventListener("visibilitychange", () => {
    checkAges();
    const secs = dashboardInterval();
    if (
      !document.hidden &&
      secs &&
      (!data || Date.now() - refreshAnchor() >= secs * 1000)
    )
      refresh();
    else if (!pending) schedule();
  });
  // A new address differs only in its fragment, so the browser does not load the page again.
  globalThis.addEventListener?.("hashchange", () => takeKey() && refresh());
  refresh();
}
