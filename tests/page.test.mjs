// Run the real app.js on a stand-in page. No packages and no build step.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const root = new URL("..", import.meta.url);
const asset = (name) =>
  readFileSync(new URL("gpupeek/static/" + name, root), "utf8");
const python =
  process.env.PYTHON ?? (process.platform === "win32" ? "python" : "python3");
const demo = JSON.parse(
  execFileSync(python, ["-m", "gpupeek", "--demo", "--once"], { cwd: root }),
);
const NEVER = Symbol("a request that gets no answer");

/** The demo, changed and read some seconds later. */
function reading(change, seconds = 0) {
  const next = structuredClone(demo);
  next.time = new Date(Date.parse(demo.time) + seconds * 1000).toISOString();
  change?.(next, (name) => next.nodes.find((n) => n.name === name));
  return next;
}
/** A reading in which the exporters of these nodes, or of all nodes, have not answered. */
const partial = (number, names, seconds, change) =>
  reading((data, node) => {
    data.partial = number;
    for (const n of data.nodes)
      if (names?.includes(n.name) ?? true)
        Object.assign(n, { devices: [], verified: false, pending: true });
    change?.(data, node);
  }, seconds);

const count = (html, text) => html.split(text).length - 1;
const text = (html) =>
  html
    .replace(/<[^>]*>/g, " ")
    .replace(/\s+/g, " ")
    .trim();
const cells = (row) =>
  [...row.matchAll(/<td.*?<\/td>/g)].map(([cell]) => text(cell));

/** Enough of an element for app.js. A focused row loses the focus when it is replaced. */
function element(page, id) {
  let html = "",
    controls;
  const lose = (old) => {
    if (page.focused && old.includes(`data-node="${page.focused}"`))
      page.focused = undefined;
  };
  return {
    value: id === "fleetSearch" ? "" : id === "fleetFilter" ? "all" : "60",
    attrs: new Map(),
    setAttribute(name, value) { this.attrs.set(name, value); },
    removeAttribute(name) { this.attrs.delete(name); },
    get innerHTML() {
      return html;
    },
    set innerHTML(next) {
      lose(html);
      html = next;
      if (next.includes("aria-controls="))
        controls = [element(page), element(page), element(page)];
      if (id === "fleetOverview")
        for (const [, child] of next.matchAll(/\bid="(\w+)"/g))
          page[child] = element(page, child);
      if (id === "sampleHealthBody" || id === "fleetHealth") {
        delete page.devicePerformance;
        delete page.devicePerformanceSummary;
        if (next.includes('id="devicePerformance"')) {
          page.devicePerformance = { open: false };
          page.devicePerformanceSummary = {
            focus: () => (page.activeElement = page.devicePerformanceSummary),
          };
        }
      }
      this.textContent = text(next);
    },
    get children() {
      if (controls) return controls;
      if (!html) return [];
      const rows = html.split(
        /(?=<div class="(?:item|workgrid workrow)"|<li>)/,
      );
      return rows.map((_, i) => ({
        set outerHTML(row) {
          lose(rows[i]);
          rows[i] = row;
          html = rows.join("");
          page.replaced++;
        },
      }));
    },
  };
}

/** Load the page. Each reply answers one request, and without one the request fails. */
async function dashboard(...replies) {
  return dashboardAt("", ...replies);
}
async function dashboardAt(address, ...replies) {
  const { hash = "", pathname = "/", mode } =
    typeof address === "string" ? { hash: address } : address;
  const page = {
    asked: [],
    headers: [],
    now: Date.parse(demo.time),
    replaced: 0,
  };
  // Only ids present in index.html resolve, so a renamed id fails here as in a browser.
  for (const [, id] of asset("index.html").matchAll(/\bid="(\w+)"/g))
    page[id] = element(page, id);
  page.interval.innerHTML = asset("index.html").match(/<select id="interval"[^>]*>([\s\S]*?)<\/select>/)[1];
  page.minGpus.value = page.nodeCount.value = "1";
  page.gpuModel.value = "";
  page.evidence.value = "verified";
  page.historyRequests = [];
  page.filters = ["all", "free", "full"].map((filter) => ({
    dataset: { filter },
    setAttribute() {},
  }));
  // Every request and its answer take a few turns of the event loop.
  const settle = async (turns = 9) => {
    while (turns--) await new Promise(setImmediate);
  };
  const row = (node) => ({
    dataset: { node },
    focus: () => (page.focused = node),
  });
  page.toggle = (node) =>
    page.nodes.onclick({ target: { closest: () => row(node) } });
  page.answer = (...more) => (replies.push(...more), settle());
  page.refresh = (...more) => (page.reload.onclick({}), page.answer(...more));
  page.row = (node) =>
    text(
      page.nodes.innerHTML
        .split('<div class="item">')
        .find((html) => html.includes(`data-node="${node}"`)),
    );
  const document = {
    hidden: false,
    documentElement: { dataset: mode ? { [mode]: "true" } : {} },
    addEventListener: (_, listener) => (page.visibility = listener),
    getElementById: (id) => page[id] ?? null,
    get activeElement() {
      return page.activeElement ?? { dataset: { node: page.focused } };
    },
    querySelector(selector) {
      const node = selector.match(/^\[data-node="(.*)"\]$/)[1];
      return page.nodes.innerHTML.includes(selector.slice(1, -1))
        ? row(node)
        : null;
    },
    querySelectorAll: (selector) =>
      selector === "[data-filter]" ? page.filters : [],
  };
  page.document = document;
  const details = { open: false };
  page.diagnostics.contains = () => false;
  page.diagnostics.querySelector = (selector) =>
    selector === "details" ? details : null;
  page.diagBody = element(page);
  page.diagBody.replaceChildren = () => (page.diagBody.innerHTML = "");
  page.toggleDiagnostics = () => {
    details.open = !details.open;
    details.ontoggle();
  };
  const context = vm.createContext({
    AbortSignal: { timeout() {} },
    CSS: { escape: String },
    Date: class extends Date {
      static now = () => page.now;
    },
    clearTimeout: () => (page.timer = undefined),
    document,
    fetch: async (path, options) => {
      page.asked.push(path);
      page.headers.push(options.headers);
      await settle(1);
      if (replies[0] === NEVER) return new Promise(() => {});
      if (replies[0]?.status) {
        const { body, ...response } = replies.shift();
        return { ok: false, ...response, json: async () => body };
      }
      return {
        ok: replies.length > 0,
        headers: new Map(Object.entries(replies[0]?.headers || {})),
        json: async () => replies.shift(),
      };
    },
    navigator: {
      clipboard: { writeText: async (names) => (page.copied = names) },
    },
    setInterval: (tick) => (page.tick = tick),
    setTimeout: (run, wait) => (page.timer = { run, wait }),
    window: {
      renderHistory: (cluster) => page.historyRequests.push(cluster),
      history: { replaceState: (_, __, url) => (page.address = url) },
    },
    location: (page.location = { hash, pathname }),
    sessionStorage: {
      getItem: (name) => page.stored?.[name] ?? null,
      setItem: (name, value) => (page.stored = { [name]: value }),
    },
    addEventListener: (_, listener) => (page.hashchange = listener),
  });
  vm.runInContext(asset("diagnostics.js"), context);
  vm.runInContext(asset("fleet.js"), context);
  vm.runInContext(asset("app.js"), context);
  await settle();
  return page;
}

test("GPU comparisons load on expansion and lose a gap when one sample expires", async () => {
  const page = await dashboard(
    reading((data, node) => {
      node("worker-03").devices[1].sampleAt = Date.parse(data.time) / 1000 - 65;
    }),
  );
  assert.equal(page.diagnostics.hidden, false);
  assert.match(page.diagnostics.textContent, /1 persistent gap/);
  assert.equal(page.diagBody.innerHTML, "");
  page.toggleDiagnostics();
  assert.match(page.diagBody.textContent, /GPU 2 is 67 percentage points/);
  assert.match(page.diagBody.textContent, /24% vs. 91% median/);
  assert.match(page.diagBody.textContent, /3 consecutive readings/);
  assert.equal(count(page.diagBody.innerHTML, 'class="low"'), 1);
  page.now += 26000;
  page.tick();
  assert.doesNotMatch(page.diagnostics.textContent, /persistent gap/);
  assert.match(
    page.diagnostics.textContent,
    /3 multi-GPU pods compared · 1 skipped/,
  );
  assert.doesNotMatch(page.diagBody.textContent, /train-iris-0/);
  page.toggleDiagnostics();
  assert.equal(page.diagBody.innerHTML, "");
});

test("GPU comparisons disappear during collection and after a failed refresh", async () => {
  const page = await dashboard(reading());
  await page.refresh(partial(1, ["worker-03"], 60), NEVER);
  assert.equal(page.diagnostics.hidden, true);
  const second = await dashboard(reading());
  await second.refresh();
  assert.equal(second.diagnostics.hidden, true);
});

test("demo totals, filters and copied node names", async () => {
  const page = await dashboard(reading());
  assert.equal(page.alert.textContent + page.notice.textContent, "");
  assert.match(
    text(page.summary.innerHTML),
    /^Free GPUs 11 \/ 24 46% free Total nodes 6 6 ready .* 2 \/ 6 2 fully allocated$/,
  );
  assert.equal(count(page.summary.innerHTML, '<i class="free">'), 11);
  assert.equal(count(page.summary.innerHTML, '<i class="allocated">'), 13);
  assert.equal(page.specs.textContent, "NVIDIA GB300 · 4 GPUs per node");
  assert.equal(page.jobTotal.textContent, "5 pods");
  assert.equal(count(page.jobRows.innerHTML, 'class="meter'), 13);
  assert.match(page.jobNote.textContent, /^1 allocated GPU shows 0%/);
  await page.copy.onclick();
  assert.equal(page.copied, "worker-01\nworker-02");
  const shown = page.filters.map((filter) => {
    filter.onclick();
    return count(page.nodes.innerHTML, "data-node=");
  });
  assert.deepEqual(shown, [6, 4, 2]);
});

test("each device row names the pod that holds it", async () => {
  const page = await dashboard(reading());
  page.toggle("worker-05");
  const rows = page.nodes.innerHTML.match(/<tr><td.*?<\/tr>/g).map(cells);
  const pod = "notebook lab Service account · runner";
  const memory = "19.0 GiB / 277.5 GiB 6.8% of capacity";
  assert.deepEqual(rows[2], [
    ...["GPU 2", "Allocated Idle", "Unknown No submitter data", pod, memory],
    ...["0%", "32 °C", "145 W", "0.0 GB/s", "1000"],
  ]);
  assert.deepEqual(rows[3].slice(0, 4), ["GPU 3", "Free", "—", "—"]);
  page.toggle("worker-05");
  assert.equal(count(page.nodes.innerHTML, "<table>"), 0);
});

test("text from the cluster is escaped", async () => {
  const markup = '"><img src=x onerror="alert(1)">';
  const page = await dashboard(
    reading((data, node) => {
      data.cluster = markup;
      for (const n of data.nodes) {
        n.model = n.telemetry = markup;
        n.taints = [markup];
        n.verified = n.name === "worker-06";
        for (const job of n.jobs)
          Object.assign(job, { user: markup, source: markup, account: markup });
      }
      node("worker-01").reason = markup;
      node("worker-02").name = markup;
      node("worker-05").jobs[0].pod = markup + "/" + markup;
    }),
  );
  for (const n of demo.nodes) page.toggle(n.name);
  for (const id of ["cluster", "summary", "jobRows", "nodes"]) {
    assert.equal(count(page[id].innerHTML, "<img"), 0, id);
    assert.equal(count(page[id].innerHTML, '"&gt;&lt;img'), 0, id);
  }
  assert.ok(count(page.nodes.innerHTML, "&quot;&gt;&lt;img") > 20);
});

test("a failed refresh keeps the last reading and says so", async () => {
  const page = await dashboard(reading());
  await page.refresh();
  assert.match(page.alert.textContent, /^Refresh failed/);
  assert.match(page.sync.innerHTML, /Last read/);
  assert.equal(count(page.nodes.innerHTML, "data-node="), 6);
  assert.equal(page.finder.hidden, true);
  assert.equal(page.copyScheduler.disabled, true);
  await page.copyScheduler.onclick();
  assert.equal(page.copied, undefined);
  await page.refresh(reading());
  assert.equal(page.alert.textContent, "");
  assert.equal(page.finder.hidden, false);
  assert.equal(page.copyScheduler.disabled, false);
});

test("a reading is as old as the refresh that brought it", async () => {
  const page = await dashboard(reading(null, -86_400)); // Another clock
  assert.match(page.sync.innerHTML, /Updated/);
  page.now += 110_000;
  page.tick();
  assert.match(page.sync.innerHTML, /Updated/);
  page.now += 20_000;
  page.tick();
  assert.match(page.sync.innerHTML, /Last read/);
  assert.match(page.alert.textContent, /^This reading is out of date/);
  const asleep = await dashboard(reading());
  asleep.reload.onclick({});
  asleep.now += 8 * 3600_000; // The computer sleeps in the middle of a refresh.
  await asleep.answer(reading(null, 1));
  assert.match(asleep.sync.innerHTML, /Last read/);
});

test("slow inventory and a different browser clock do not age exporter telemetry early", async () => {
  const serverNow = Date.parse(demo.time) - 3600_000;
  for (const mode of [undefined, "fleetDetail"]) {
    const snapshot = reading((data, node) => {
      data.time = new Date(serverNow - 10000).toISOString();
      data.headers = {
        "Date": new Date(serverNow).toUTCString(),
        "X-GPUpeek-Age": "35",
      };
      node("worker-01").devices[0].sampleAt = serverNow / 1000 - 75;
      node("worker-01").readAt = serverNow / 1000 - 5;
      const health = {
        interval: 30,
        gpuCount: 4,
        deviceCount: 4,
        maxTempC: 65,
        temperatureCount: 4,
        telemetryExpiresAt: serverNow / 1000 + 15,
        collection: { inventoryMs: 25000 },
      };
      if (mode)
        data.fleet = fleetRow(0, data.cluster, {
          ...health,
          lastSuccessAt: serverNow / 1000,
          ageSeconds: 35,
        });
      else data.health = health;
    });
    const page = await dashboardAt({ mode, pathname: mode ? "/cluster/0/" : "/" }, snapshot);
    const panel = mode ? page.fleetHealth : page.sampleHealthBody;
    page.toggle("worker-01");
    assert.match(page.row("worker-01"), /Exporter read 5 s ago/);
    assert.match(panel.textContent, /Peak temperature 65 °C/);
    assert.doesNotMatch(panel.textContent, /Telemetry expired/);
    page.now += 16000;
    page.tick();
    assert.match(panel.textContent, /Telemetry expired/);
    assert.match(page.sync.textContent, /Sampled|Updated/);
  }
});

test("refresh by timer and on return to the tab, one at a time", async () => {
  const page = await dashboard(reading());
  assert.equal(page.timer.wait, 60_000);
  page.document.hidden = true;
  page.visibility();
  assert.equal(page.timer, undefined);
  page.now += 5_000;
  page.document.hidden = false;
  page.visibility();
  assert.equal(page.asked.length, 1);
  page.now += 60_000;
  page.visibility();
  assert.equal(page.asked.length, 2);
  page.reload.onclick({});
  await page.answer(reading(null, 65));
  assert.equal(page.asked.length, 2);
  page.timer.run();
  await page.answer(reading(null, 125));
  assert.equal(page.asked.length, 3);
});

test("counts appear before slow exporters have answered", async () => {
  const some = partial(2, ["worker-06"]);
  const page = await dashboard(partial(1), some, NEVER);
  assert.deepEqual(
    page.asked,
    [0, 1, 2].map((n) => "/status?seen=" + n),
  );
  assert.match(text(page.summary.innerHTML), /^Free GPUs 11 \/ 24/);
  assert.match(page.sync.innerHTML, /reading devices/);
  assert.match(page.row("worker-01"), /GPU 3/);
  assert.match(page.row("worker-06"), /Reading devices/);
  assert.match(
    text(page.jobRows.innerHTML),
    /serving Service account · runner 2 requested · reading/,
  );
  assert.equal(page.notice.textContent, "");
  assert.match(page.source.textContent, /5\/6 GPU nodes$/);
  assert.deepEqual(page.historyRequests, []);
});

test("devices stay in place while they are read again", async () => {
  const other = (change) =>
    partial(1, undefined, 60, (_, node) => change(node("worker-06").jobs[0]));
  for (const [change, kept] of [
    [() => {}, true],
    [(job) => (job.pod = "serving/inference-green"), false],
    [(job) => (job.uid = "different-pod"), false],
    [(job) => (job.started = "2026-01-01T00:00:00Z"), false], // Replaced under the same name
  ]) {
    const page = await dashboard(reading());
    page.now += 60_000;
    await page.refresh(other(change), NEVER);
    assert.match(page.row("worker-05"), /Cached · 1 min ago/);
    assert.match(
      page.row("worker-06"),
      kept ? /Cached · 1 min ago/ : /Reading devices/,
    );
  }
  const ended = await dashboard(reading());
  const without = partial(1, undefined, 60, (_, node) =>
    Object.assign(node("worker-06"), { jobs: [], allocated: 0, free: 4 }),
  );
  await ended.refresh(without, NEVER);
  assert.match(ended.row("worker-06"), /Reading devices… 4 \/ 4$/);
  const page = await dashboard(reading());
  page.now += 200_000;
  await page.refresh(partial(1, undefined, 200), NEVER);
  assert.match(page.row("worker-06"), /Cached · 3 min ago/);
});

test("an exporter that fails shows dated metrics without verified capacity", async () => {
  const page = await dashboard(reading());
  page.now += 60_000;
  const failed = partial(2, ["worker-01"], 60, (_, node) =>
    Object.assign(node("worker-01"), { pending: false, telemetry: "Failed." }),
  );
  await page.refresh(partial(1, undefined, 60), failed, NEVER);
  assert.match(page.row("worker-01"), /Cached · 1 min ago/);
  page.toggle("worker-01");
  assert.match(page.row("worker-01"), /Failed\..*GPU 3 Unverified/);
  await page.copy.onclick();
  assert.equal(page.copied, "worker-02");
});

test("the tab names the cluster", async () => {
  const page = await dashboard(reading((data) => (data.cluster = "lab")));
  assert.equal(page.document.title, "GPUpeek · lab");
});

test("another cluster gets nothing from the last one", async () => {
  const page = await dashboard(reading());
  const other = partial(1, undefined, 60, (data) => (data.cluster = "other"));
  await page.refresh(other, NEVER);
  assert.match(page.row("worker-06"), /Reading devices/);
});

test("slices that only DCGM shows never count as free GPUs", async () => {
  const sliced = reading((_, node) =>
    Object.assign(node("worker-02"), {
      ...{ shared: true, free: 0, reason: "Shared / MIG", verified: false },
      jobs: [{ pod: "lab/old", count: 2, user: "old-user", source: "" }],
    }),
  );
  for (const later of [60, 600]) {
    const page = await dashboard(sliced);
    page.now += later * 1000;
    const counts = partial(1, undefined, later, (_, node) => {
      const job = { pod: "lab/new", count: 1, user: "new-user", source: "" };
      node("worker-02").jobs = [job];
    });
    page.toggle("worker-02");
    assert.equal(count(page.nodes.innerHTML, "<table>"), 1);
    await page.refresh(counts, NEVER);
    assert.equal(count(page.nodes.innerHTML, "<table>"), 0);
    page.toggle("worker-02");
    assert.match(page.row("worker-02"), /Shared \/ MIG .* —$/);
    assert.match(text(page.summary.innerHTML), /^Free GPUs 7 \/ 20/);
    assert.match(page.jobRows.innerHTML, /new-user/);
    assert.doesNotMatch(page.jobRows.innerHTML, /old-user/);
  }
  // Without slicing, 28 units become 4 GPUs again.
  const off = await dashboard(
    reading((_, node) =>
      Object.assign(node("worker-02"), { shared: true, free: 0, total: 28 }),
    ),
  );
  await off.refresh(partial(1, undefined, 60), NEVER);
  assert.match(off.row("worker-02"), /Ready Reading devices… 4 \/ 4$/);
});

test("a refresh that breaks off keeps its newer counts", async () => {
  const page = await dashboard(reading());
  page.now += 60_000;
  const counts = partial(1, undefined, 60, (_, node) =>
    Object.assign(node("worker-01"), { free: 0, reason: "Cordoned" }),
  );
  await page.refresh(counts);
  assert.match(page.alert.textContent, /^Refresh failed\. .*could read/);
  assert.match(page.row("worker-01"), /Cordoned .* 0 \/ 4$/);
  assert.doesNotMatch(page.sync.innerHTML, /reading devices/);
  // Without an earlier reading there are at least the counts.
  const first = await dashboard(partial(1));
  assert.match(text(first.summary.innerHTML), /^Free GPUs 11 \/ 24/);
  assert.match(first.row("worker-01"), /IDs unverified/);
  first.toggle("worker-01");
  assert.match(first.row("worker-01"), /refresh ended before/);
});

test("nodes that offer slices or no GPUs stay out of the figures", async () => {
  const page = await dashboard(
    reading((data, node) => {
      const extra = structuredClone(node("worker-01"));
      const other = { devices: [], jobs: [], free: 0, verified: false };
      const cpu = { name: "cpu", total: 0, reason: "No GPUs" };
      const mig = { name: "mig", total: 56, allocated: 56, shared: true };
      data.nodes.push(
        { ...extra, ...other, ...cpu },
        { ...extra, ...other, ...mig, reason: "Cordoned" },
      );
    }),
  );
  assert.match(
    text(page.summary.innerHTML),
    /^Free GPUs 11 \/ 24 46% free Total nodes 8 .* 2 \/ 6 2 fully allocated$/,
  );
  assert.match(page.specs.textContent, /4 GPUs per node$/);
  assert.match(page.row("mig"), /Slices not counted —$/);
  assert.match(page.row("cpu"), /No devices 0 \/ 0$/);
  assert.match(page.notice.textContent, /^1 node offers MIG slices[^\n]*$/);
  assert.match(page.source.textContent, /6\/6 GPU nodes$/);
  page.filters[2].onclick();
  assert.equal(count(page.nodes.innerHTML, "data-node="), 2);
});

const silent = { devices: [], verified: false, telemetry: "No answer." };
const lost = (seconds) =>
  reading((_, node) => Object.assign(node("worker-05"), silent), seconds);

test("a node says why its devices are missing", async () => {
  const page = await dashboard(lost());
  assert.match(page.notice.textContent, /could not be verified.*worker-05/);
  page.toggle("worker-05");
  assert.match(page.row("worker-05"), /No answer\./);
  // The notice must not come and go in every refresh. That moves the rows below it.
  for (const seconds of [60, 300]) {
    const page = await dashboard(lost());
    const notice = page.notice.textContent;
    page.now += seconds * 1000;
    await page.refresh(partial(1, undefined, seconds), NEVER);
    assert.equal(page.notice.textContent, notice);
  }
});

test("devices without a device plugin stay on the page during a refresh", async () => {
  const none = { total: 0, free: 0, jobs: [], verified: false };
  const change = (reason) => (_, node) => {
    const n = Object.assign(node("worker-02"), { ...none, reason });
    n.devices.forEach((d) => (d.state = "unknown"));
  };
  const page = await dashboard(reading(change("No allocatable GPUs")));
  page.toggle("worker-02");
  const before = page.row("worker-02");
  assert.match(before, /No allocatable GPUs IDs unverified .* GPU 3/);
  // Before DCGM answers, this node looks like one without GPUs.
  await page.refresh(partial(1, undefined, 60, change("No GPUs")), NEVER);
  assert.match(
    page.row("worker-02"),
    /Cached .*0 \/ 0.*Device readings are from an earlier sample.*GPU 3/,
  );
});

test("one mismatch while a job starts or ends is not news", async () => {
  const page = await dashboard(reading());
  await page.refresh(lost(60));
  assert.equal(page.notice.textContent, "");
  await page.refresh(lost(60)); // The server still had this reading.
  assert.equal(page.notice.textContent, "");
  await page.refresh(lost(120));
  assert.match(page.notice.textContent, /could not be verified/);
});

test("a failed GPU is not blamed on DCGM", async () => {
  const page = await dashboard(
    reading((_, node) => {
      const n = node("worker-01");
      n.free = 3;
      n.devices.forEach((d) => (d.state = "held"));
    }),
  );
  assert.match(page.row("worker-01"), /1 of 4 not allocatable/);
  assert.match(page.notice.textContent, /^Kubernetes cannot allocate[^\n]*$/);
});

test("a GPU in use without a pod is reported once it lasts", async () => {
  const busy = (seconds, number) =>
    reading((data, node) => {
      node("worker-01").devices[2].util = 0.9;
      if (number) data.partial = number;
    }, seconds);
  const page = await dashboard(busy(0, 1), busy(0, 2), busy(0));
  page.now += 60_000;
  await page.refresh(busy(0)); // Still the same sample
  assert.equal(page.notice.textContent, "");
  await page.refresh(busy(60));
  assert.match(
    page.notice.textContent,
    /^GPU 2 on worker-01 is flagged for activity/,
  );
  await page.copy.onclick();
  assert.equal(page.copied, "worker-02");
  await page.refresh(reading(null, 120));
  assert.equal(page.notice.textContent, "");
  await page.refresh(busy(180));
  await page.refresh(busy(11_000)); // Nobody looked for three hours.
  assert.equal(page.notice.textContent, "");
});

test("an outage and a partial refresh preserve warnings and exclude cached verifications", async () => {
  const active = (seconds) =>
    reading((_, node) => {
      node("worker-01").devices[2].util = 0.9;
    }, seconds);
  const page = await dashboard(active(0));
  page.now += 60_000;
  await page.refresh(active(60));
  assert.match(page.notice.textContent, /GPU 2 on worker-01/);
  page.now += 60_000;
  const failed = partial(2, ["worker-01", "worker-05"], 120, (_, node) => {
    Object.assign(node("worker-01"), {
      pending: false,
      telemetry: "Exporter unavailable.",
    });
  });
  await page.refresh(partial(1, undefined, 120), failed);
  assert.match(page.source.textContent, /4\/6 GPU nodes$/);
  assert.match(page.notice.textContent, /GPU 2 on worker-01/);
  await page.copy.onclick();
  assert.equal(page.copied, "worker-02");
  await page.copyScheduler.onclick();
  assert.equal(page.copied, "worker-02");
  await page.refresh(reading((data) => (data.cluster = "other"), 180));
  assert.doesNotMatch(page.notice.textContent, /GPU 2/);
  await page.copy.onclick();
  assert.equal(page.copied, "worker-01\nworker-02");
  await page.refresh(reading(null, 240));
  assert.doesNotMatch(page.notice.textContent, /GPU 2/);
  assert.equal(page.historyRequests.length, 4);
});

test("whole-GPU totals withhold uncertain node units through an exporter outage", async () => {
  const uncertain = (seconds, devices = true) =>
    reading((_, node) => {
      const n = node("worker-01");
      Object.assign(n, {
        uncertain: true,
        reason: "GPU unit count mismatch",
        total: 32,
        allocatable: 32,
        capacity: 32,
        physical: 4,
        free: 0,
        verified: false,
      });
      if (!devices) n.devices = [];
    }, seconds);
  const page = await dashboard(uncertain(0, false));
  page.toggle("worker-01");
  for (const [seconds, devices] of [
    [0, false],
    [60, true],
    [120, false],
    [180, true],
  ]) {
    if (seconds) await page.refresh(uncertain(seconds, devices));
    assert.match(text(page.summary.innerHTML), /^Free GPUs 7 \/ 20/);
    assert.match(
      page.row("worker-01"),
      /Whole GPUs not counted.*32 allocatable GPU units of 32 capacity units for 4 GPUs/,
    );
    await page.copyScheduler.onclick();
    assert.equal(page.copied, "worker-02");
  }
});

test("recent reservations and identity diagnostics are distinct from verification", async () => {
  const page = await dashboard(
    reading((data, node) => {
      data.identity = {
        audit: "Audit log not readable",
        keys: ["submitted-by", "<other>"],
      };
      const n = node("worker-06");
      Object.assign(n.jobs[0], {
        recent: true,
        identityReason: "No configured key had a submitter",
      });
    }),
  );
  assert.match(page.row("worker-06"), /Device mapping provisional 2 \/ 4/);
  assert.doesNotMatch(
    page.nodes.innerHTML
      .split('data-node="worker-06"')[1]
      .split('class="item"')[0],
    /class="gpu free"/,
  );
  assert.match(
    text(page.jobRows.innerHTML),
    /No configured key had a submitter.*Service account · runner 2 requested · device mapping provisional/,
  );
  assert.equal(
    page.identityCounts.textContent,
    "2 audited · 1 declared · 2 unknown",
  );
  assert.equal(page.identityAudit.textContent, "Audit log not readable");
  assert.match(page.identityKeys.textContent, /submitted-by, <other>$/);
  assert.match(page.source.textContent, /5\/6 GPU nodes$/);
});

test("the job finder checks GPUs on each node and copies only eligible hosts", async () => {
  const page = await dashboard(
    reading((data, node) => {
      const template = node("worker-01");
      data.nodes = Array.from({ length: 7 }, (_, index) => {
        const current = structuredClone(template);
        current.name = "node-" + (index + 1);
        current.free = index < 5 ? 4 : 2;
        current.allocated = 4 - current.free;
        for (const d of current.devices.slice(current.free))
          d.state = "allocated";
        if (index === 0) current.taints = ["dedicated=gpu:NoSchedule"];
        if (index === 4) {
          current.model = "NVIDIA B200";
          current.verified = false;
          current.devices = [];
        }
        return current;
      });
    }),
  );
  assert.match(text(page.summary.innerHTML), /^Free GPUs 24 \/ 28/);
  page.minGpus.value = "4";
  page.nodeCount.value = "6";
  page.minGpus.oninput();
  assert.equal(
    page.matchSummary.textContent,
    "4 matching nodes · 2 nodes short",
  );
  assert.match(
    text(page.matches.innerHTML),
    /DCGM verified Toleration required for dedicated=gpu:NoSchedule/,
  );
  page.evidence.value = "scheduler";
  page.evidence.oninput();
  assert.equal(
    page.matchSummary.textContent,
    "5 matching nodes · 1 node short",
  );
  assert.match(
    text(page.matches.innerHTML),
    /node-5 4 GPUs free · NVIDIA B200 · Scheduler only/,
  );
  assert.doesNotMatch(page.matches.innerHTML, /node-[67]/);
  await page.copyMatches.onclick();
  assert.equal(page.copied, "node-1\nnode-2\nnode-3\nnode-4\nnode-5");
  page.gpuModel.value = "NVIDIA B200";
  page.gpuModel.oninput();
  await page.copyMatches.onclick();
  assert.equal(page.copied, "node-5");
  await page.refresh(reading(null, 60)); // The B200 label disappears on the next read.
  assert.equal(page.gpuModel.value, "NVIDIA B200");
  assert.equal(page.copyMatches.disabled, true);
  page.gpuModel.value = "";
  page.minGpus.value = "0";
  page.minGpus.oninput();
  assert.equal(page.copyMatches.disabled, true);
});

test("a reading that was not saved says so, also during the next one", async () => {
  const page = await dashboard(reading((data) => (data.unsaved = true)));
  assert.match(page.notice.textContent, /not saved to the history file/);
  await page.refresh(partial(1, undefined, 60), NEVER);
  assert.match(page.notice.textContent, /not saved to the history file/);
});

test("only changed rows are replaced, and focus stays", async () => {
  const page = await dashboard(reading());
  page.toggle("worker-05");
  assert.equal(page.focused, "worker-05");
  assert.equal(page.replaced, 1);
  await page.refresh(reading(null, 60));
  assert.equal(page.replaced, 1);
  const change = (_, node) => (node("worker-05").devices[0].used /= 2);
  await page.refresh(reading(change, 120));
  assert.equal(page.focused, "worker-05");
  assert.equal(page.replaced, 3); // The node and its pod
  await page.refresh(reading((data) => data.nodes.reverse(), 180));
  assert.equal(page.focused, "worker-05");
});

test("a screen reader hears the result of a refresh it asked for", async () => {
  const page = await dashboard(reading());
  assert.ok(!page.said.textContent);
  await page.refresh(reading(null, 60));
  assert.match(page.said.textContent, /^Updated .*11 of 24 GPUs free\.$/);
  page.timer.run();
  await page.answer(reading(null, 120));
  assert.equal(page.said.textContent, "");
});

test("every page searches, counts and copies across the full dataset", async () => {
  const many = reading((data, node) => {
    const free = node("worker-01");
    const mixed = node("worker-05");
    data.nodes = Array.from({ length: 105 }, (_, i) => {
      const row = structuredClone(i < 51 ? free : mixed);
      row.name = "node-" + i;
      for (const job of row.jobs) job.user = "person-" + i;
      return row;
    });
  });
  const page = await dashboard(many);
  assert.match(page.matchSummary.textContent, /105 matching nodes/);
  assert.equal(page.jobTotal.textContent, "108 pods");
  assert.equal(count(page.nodes.innerHTML, "data-node="), 50);
  assert.equal(count(page.jobRows.innerHTML, 'class="workgrid workrow"'), 50);
  assert.equal(count(page.matches.innerHTML, "<li>"), 50);
  assert.equal(page.nodesPager.children[1].textContent, "1–50 of 105");
  page.nodesPager.children[2].onclick();
  page.matchesPager.children[2].onclick();
  page.jobRowsPager.children[2].onclick();
  assert.match(page.nodes.innerHTML, /node-99/);
  assert.match(page.matches.innerHTML, /node-99/);
  assert.match(page.jobRows.innerHTML, /person-99/);
  await page.copyMatches.onclick();
  assert.equal(page.copied.split("\n").length, 105);
  await page.copy.onclick();
  assert.equal(page.copied.split("\n").length, 51);
  page.nodeSearch.value = "NoDe-104";
  page.nodeSearch.oninput();
  assert.equal(count(page.nodes.innerHTML, "data-node="), 1);
  assert.match(page.nodes.innerHTML, /node-104/);
  assert.ok(page.nodesPager.hidden);
  page.jobSearch.value = "PERSON-104";
  page.jobSearch.oninput();
  assert.equal(count(page.jobRows.innerHTML, 'class="workgrid workrow"'), 2);
  assert.ok(page.jobRowsPager.hidden);
  page.minGpus.value = "4";
  page.minGpus.oninput();
  assert.equal(page.matchesPager.children[1].textContent, "1–50 of 51");
  page.matchesPager.children[2].onclick();
  assert.equal(count(page.matches.innerHTML, "<li>"), 1);
  page.matchesPager.children[2].onclick();
  assert.equal(count(page.matches.innerHTML, "<li>"), 1);
});

test("focus and expanded details follow a node across page boundaries on refresh", async () => {
  const initial = reading((data, node) => {
    const base = node("worker-01");
    data.nodes = Array.from({ length: 51 }, (_, i) => ({
      ...base,
      name: "node-" + i,
    }));
  });
  const page = await dashboard(initial);
  page.toggle("node-0");
  const reversed = structuredClone(initial);
  reversed.nodes.reverse();
  await page.refresh(reversed);
  assert.equal(page.focused, "node-0");
  assert.equal(page.nodesPager.children[1].textContent, "51–51 of 51");
  assert.match(page.nodes.innerHTML, /<table>/);
  page.focused = undefined;
  page.nodesPager.children[0].onclick();
  assert.doesNotMatch(page.nodes.innerHTML, /<table>/);
  page.nodesPager.children[2].onclick();
  assert.match(page.nodes.innerHTML, /<table>/);
});

test("manual and automatic requests share cache age without extending freshness", async () => {
  const initial = reading((data) => {
    data.health = { ...data.health, interval: 60 };
    data.headers = { "X-GPUpeek-Age": "44" };
  });
  const page = await dashboard(initial);
  assert.equal(page.interval.value, "60");
  assert.doesNotMatch(page.interval.innerHTML, /Follow sampler/);
  assert.equal(page.timer.wait, 16000);
  assert.equal(page.headers[0]["X-GPUpeek-Interval"], "60");
  page.now += 77000;
  page.document.hidden = true;
  page.tick();
  assert.match(page.sync.innerHTML, /Updated/);
  page.document.hidden = false;
  page.tick();
  assert.match(page.sync.innerHTML, /Last read/);
  await page.copy.onclick();
  await page.copyScheduler.onclick();
  assert.equal(page.copied, undefined);
  await page.refresh(reading(null, 80));
  assert.equal(page.headers[1]["X-GPUpeek-Interval"], "manual");
  assert.match(page.sync.innerHTML, /Updated/);
});

test("successive revisions apply only changed rows in the server's new order", async () => {
  const initial = partial(1, undefined, 60, (data) => {
    data.headers = { "X-GPUpeek-Revision": "first" };
  });
  const delta = partial(2, [], 60, (data, node) => {
    data.delta = true;
    data.order = data.nodes.map((n) => n.name).reverse();
    data.nodes = [node("worker-01")];
    data.headers = { "X-GPUpeek-Revision": "second" };
  });
  const page = await dashboard(reading());
  page.now += 60000;
  await page.refresh(initial, delta, NEVER);
  assert.equal(page.headers[2]["X-GPUpeek-Revision"], "first");
  assert.equal(page.headers[3]["X-GPUpeek-Revision"], "second");
  assert.equal(page.headers[3]["X-GPUpeek-Interval"], undefined);
  assert.equal(count(page.nodes.innerHTML, "data-node="), 6);
  assert.match(
    page.nodes.innerHTML,
    /data-node="worker-06".*data-node="worker-01"/,
  );
  assert.match(page.row("worker-02"), /Cached · 1 min ago/);
  await page.copy.onclick();
  assert.equal(page.copied, "worker-01");
});

test("an explicit timestamp expires between polls, including before a copy", async () => {
  const page = await dashboard(
    reading((data, node) => {
      node("worker-01").devices[0].sampleAt = Date.parse(data.time) / 1000 - 65;
    }),
  );
  page.now += 24000;
  await page.copy.onclick();
  assert.equal(page.copied, "worker-01\nworker-02");
  page.now += 2000;
  await page.copy.onclick();
  assert.equal(page.copied, "worker-02");
  page.tick();
  assert.match(page.row("worker-01"), /Sample expired/);
  assert.match(page.source.textContent, /5\/6 GPU nodes/);
});

test("activity evidence follows GPU identity through index reuse", async () => {
  const busy = (uuid, seconds, age = 0) =>
    reading((data, node) => {
      const d = node("worker-01").devices[2];
      Object.assign(d, {
        uuid,
        util: 0.9,
        sampleAt: Date.parse(data.time) / 1000 - age,
      });
    }, seconds);
  const page = await dashboard(busy("GPU-x", 0));
  await page.refresh(busy("GPU-y", 60));
  assert.equal(page.notice.textContent, "");
  await page.refresh(busy("GPU-y", 120, 60));
  assert.equal(page.notice.textContent, "");
  await page.refresh(busy("GPU-y", 180));
  assert.match(page.notice.textContent, /GPU 2 on worker-01/);
});

test("direct exporters show only activity, device labels and ages", async () => {
  const initial = reading((data, node) => {
    data.cluster = "direct:abc";
    data.standalone = true;
    const r = node("worker-01");
    r.free = r.allocated = 0;
    r.verified = false;
    r.readAt = Date.parse(data.time) / 1000 - 4;
    Object.assign(r.devices[0], {
      state: "active",
      util: 0.6,
      pod: "team/test-job",
      sampleAt: r.readAt - 20,
    });
    Object.assign(r.devices[1], { state: "quiet", util: 0 });
    Object.assign(r.devices[2], { state: "active", util: 0.8, stale: true });
    Object.assign(r.devices[3], { state: "unknown" });
    data.nodes = [r];
  });
  const page = await dashboard(initial);
  assert.ok(page.finder.hidden && page.workloads.hidden && page.copies.hidden);
  assert.equal(page.notice.textContent, "");
  assert.match(
    text(page.summary.innerHTML),
    /Active GPUs 1 \/ 4 1 quiet.*Reporting nodes 1 \/ 1.*Mean utilization 30%/,
  );
  page.toggle("worker-01");
  assert.match(
    page.row("worker-01"),
    /Exporter read 4 s ago.*Sampled 24 s ago Active test-job team/,
  );
  assert.doesNotMatch(
    page.nodes.innerHTML,
    /Free|Allocated|Submitted by|Service account|Container UID/i,
  );
  assert.match(page.row("worker-01"), /GPU 2 Unknown/);
  page.now += 15000;
  page.tick();
  assert.match(page.row("worker-01"), /Sampled 39 s ago/);
  const outage = structuredClone(initial);
  outage.time = new Date(page.now).toISOString();
  Object.assign(outage.nodes[0], {
    ready: false,
    devices: [],
    total: 0,
    telemetry: "No readings",
  });
  await page.refresh(outage);
  assert.match(page.notice.textContent, /No current readings/);
  assert.match(page.row("worker-01"), /Cached.*GPU 1 Unknown/);
  assert.doesNotMatch(page.said.textContent, /free/);
  await page.refresh(reading(null, 60));
  assert.equal(page.finder.hidden, false);
  assert.equal(page.workloads.hidden, false);
  assert.equal(page.copies.hidden, false);
});

test("a private dashboard moves its key from the address to a header", async () => {
  const page = await dashboardAt("#key=abc_-1", reading());
  assert.equal(page.headers[0]["X-GPUpeek-Key"], "abc_-1");
  assert.equal(page.address, "/");
  const open = await dashboard(reading());
  assert.equal("X-GPUpeek-Key" in open.headers[0], false);
});

test("a private dashboard explains a missing key and recovers with a new address", async () => {
  const page = await dashboard({ status: 401 });
  assert.match(page.loading.textContent, /dashboard is private/);
  page.location.hash = "#key=new";
  page.hashchange();
  await page.answer(reading());
  assert.equal(page.headers.at(-1)["X-GPUpeek-Key"], "new");
  assert.equal(page.loading.hidden, true);
  await page.refresh({ status: 401 });
  assert.match(page.alert.textContent, /restarted with a new key/);
});

test("a saved reading is labelled, never offered for copying and not polled early", async () => {
  const saved = reading((data) => (data.recorded = true), -86400);
  saved.headers = { "X-GPUpeek-Age": "86400" };
  const page = await dashboard(saved);
  assert.match(page.sync.textContent, /^Last read/);
  assert.match(page.notice.textContent, /last saved reading/);
  assert.doesNotMatch(page.notice.textContent, /could not be verified/);
  assert.equal(page.alert.textContent, "");
  assert.equal(page.finder.hidden, true);
  page.copy.onclick();
  page.copyScheduler.onclick();
  assert.equal(page.copied, undefined);
  assert.equal(page.timer.wait, 60000);
  // Another GPUpeek is still recording to the file.
  const live = await dashboard(reading((data) => (data.recorded = true)));
  assert.equal(live.finder.hidden, false);
});

test("a saved reading ages out independently of the refresh interval", async () => {
  const saved = reading((data) => (data.recorded = true), -90);
  saved.headers = { "X-GPUpeek-Age": "90" };
  const page = await dashboard(saved);
  assert.equal(page.finder.hidden, false);
  assert.equal(page.copyScheduler.disabled, false);
  page.now += 1000;
  page.tick();
  assert.equal(page.finder.hidden, true);
  assert.equal(page.copyScheduler.disabled, true);
  page.interval.value = "300";
  page.interval.onchange();
  assert.equal(page.finder.hidden, true);
  assert.equal(page.copyScheduler.disabled, true);
  await page.copyScheduler.onclick();
  assert.equal(page.copied, undefined);
});

function fleetRow(index, name, changed = {}) {
  const now = Date.parse(demo.time) / 1000;
  return {
    index, name, pool: 0, state: "fresh", ageSeconds: 30,
    lastSuccessAt: now - 20, lastTelemetryAt: now - 30,
    gpuCount: 4, free: 2, allocated: 2, deviceCount: 4, verifiedGpus: 3,
    utilCount: 4, memoryCount: 4, powerCount: 4, durationMs: 2000,
    ...changed,
  };
}

function fleetReading(rows, distinct = true) {
  const current = rows.filter((row) => row.state === "fresh");
  return {
    version: 1, interval: 60, now: Date.parse(demo.time) / 1000, rows,
    totals: {
      distinct, contexts: rows.length, fresh: current.length, reporting: current.length,
      gpuCount: 4 * current.length, free: 2 * current.length, allocated: 2 * current.length,
      utilPct: 20, utilCount: 4 * current.length,
    },
  };
}

test("fleet reads only summaries and sorts and filters by scheduler capacity and attention", async () => {
  const dangerous = '<unsafe "name">';
  const rows = [
    fleetRow(0, "Training", { free: 3 }),
    fleetRow(1, dangerous, { free: 1, utilCount: 2, xidGpus: 1, unsaved: true }),
    fleetRow(2, "Preview", { free: 4, metricsDisabled: true, deviceCount: 0 }),
    fleetRow(3, "Legacy", { state: "failed", error: "<example error>", failed: true }),
  ];
  const page = await dashboardAt({ mode: "fleet", hash: "#key=sample-key" }, fleetReading(rows, false));
  assert.deepEqual(page.asked, ["/fleet"]);
  assert.equal(page.headers[0]["X-GPUpeek-Key"], "sample-key");
  assert.equal(page.address, "/");
  assert.equal(page.fleetPoolNote.hidden, false);
  assert.doesNotMatch(page.fleetTotals.textContent, /Free scheduler GPUs/);
  assert.match(page.fleetRows.innerHTML, /href="\/cluster\/1\/">/);
  assert.match(page.fleetRows.innerHTML, /&lt;unsafe &quot;name&quot;&gt;/);
  assert.match(page.fleetRows.innerHTML, /&lt;example error&gt;/);
  assert.match(page.fleetRows.textContent, /Last known capacity/);
  assert.match(page.fleetRows.textContent, /Last known coverage/);
  assert.match(page.fleetRows.textContent, /2 util · 4 VRAM · 4 power/);
  assert.match(page.fleetRows.textContent, /Partial DCGM · Xid recorded/);
  assert.match(page.fleetRows.textContent, /History unsaved/);
  assert.match(page.fleetCount.textContent, /2 need attention/);
  assert.doesNotMatch(page.fleetRows.innerHTML, /sample-key/);
  page.fleetSortscheduler.onclick();
  assert.equal(page.fleetHeadscheduler.attrs.get("aria-sort"), "descending");
  assert.deepEqual([...page.fleetRows.innerHTML.matchAll(/data-index="(\d+)"/g)].map((m) => m[1]), ["2", "0", "3", "1"]);
  page.fleetFilter.value = "attention";
  page.fleetFilter.onchange();
  assert.match(page.fleetCount.textContent, /2 of 4 contexts/);
  page.fleetSearch.value = "unsafe";
  page.fleetSearch.oninput();
  assert.match(page.fleetCount.textContent, /1 of 4 contexts/);
  assert.doesNotMatch(page.fleetRows.textContent, /Legacy/);
});

test("the fleet checks the cache more often only during the first staggered round", async () => {
  const pending = { index: 0, name: "warm-up", state: "pending" };
  const page = await dashboardAt({ mode: "fleet" }, fleetReading([pending]));
  assert.equal(page.timer.wait, 5000);
  await page.refresh(fleetReading([fleetRow(0, "warm-up")]));
  assert.deepEqual(page.asked, ["/fleet", "/fleet"]);
  assert.equal(page.timer.wait, 60000);
});

test("a cached fleet summary ages out between page refreshes", async () => {
  const report = fleetReading([fleetRow(0, "example", { ageSeconds: 110 })]);
  const page = await dashboardAt({ mode: "fleet" }, report);
  assert.match(page.fleetTotals.textContent, /Free scheduler GPUs/);
  assert.match(page.fleetRows.innerHTML, /fleetBadge fresh/);
  page.now += 15000;
  page.tick();
  assert.doesNotMatch(page.fleetTotals.textContent, /Free scheduler GPUs/);
  assert.match(page.fleetRows.innerHTML, /fleetBadge stale/);
  assert.match(page.fleetRows.textContent, /Last known coverage/);
  assert.equal(page.asked.length, 1);
});

test("private context details keep their route and treat failed samples as cached", async () => {
  const detail = reading((data) => {
    data.fleet = fleetRow(1, data.cluster, {
      state: "failed", stale: true, failed: true, ageSeconds: 190,
      error: "Collection timed out", missingRounds: 2, telemetryGap: true,
      maxTempC: 69, temperatureCount: 3, xidCount: 4, xidGpus: 1,
      collection: { inventoryMs: 11, exporters: { targets: 3, withDevices: 2,
        failed: 0, expired: 1, skipped: 0, meanReadMs: 38, p95ReadMs: 47, maxStartDelayMs: 4 } },
    });
  });
  const page = await dashboardAt({
    mode: "fleetDetail", hash: "#key=detail-key", pathname: "/cluster/1/",
  }, detail);
  assert.deepEqual(page.asked, ["status?seen=0"]);
  assert.equal(page.address, "/cluster/1/");
  assert.equal(page.headers[0]["X-GPUpeek-Key"], "detail-key");
  assert.equal(page.fleetNav.hidden, false);
  assert.equal(page.finder.hidden, true);
  assert.equal(page.copy.disabled, true);
  assert.match(page.alert.textContent, /previous cluster snapshot/);
  assert.match(page.sync.textContent, /Last read/);
  assert.match(page.fleetHealth.textContent, /No telemetry for 2 rounds/);
  assert.match(page.fleetHealth.textContent, /Peak temperature 69 °C 3 \/ 4 GPUs/);
  assert.match(page.fleetHealth.textContent, /Kubernetes inventory 11 ms/);
  assert.match(page.fleetHealth.textContent, /2 of 3 returned devices · 1 timed out/);
  assert.match(page.fleetHealth.textContent, /Device health in the last sample/);
  assert.match(page.fleetHealth.textContent, /GPUs with recorded Xid 1 4 \/ 4 GPUs/);
});

test("a context waiting for its first snapshot shows health and recovers in place", async () => {
  const first = {
    status: 503,
    body: { fleet: { index: 0, name: "warm-up", state: "pending", inFlight: true } },
  };
  const page = await dashboardAt({ mode: "fleetDetail", pathname: "/cluster/0/" }, first);
  assert.match(page.loading.textContent, /Waiting for a cluster snapshot/);
  assert.match(page.fleetHealth.textContent, /Collection is running/);
  assert.equal(page.timer.wait, 5000);
  assert.match(page.cluster.textContent, /warm-up/);
  await page.refresh(reading((data) => (data.fleet = fleetRow(0, data.cluster))));
  assert.equal(page.loading.hidden, true);
  assert.match(page.sync.textContent, /Sampled/);
  assert.equal(page.fleetHealth.hidden, false);
});

test("single-context collection health is an optional disclosure and keeps its open state", async () => {
  const hasHealth = (data) => {
    data.health = {
      gpuCount: 6, deviceCount: 4, verifiedGpus: 3, utilCount: 4,
      utilPct: 20, maxTempC: 65, temperatureCount: 4, xidCount: 4, xidGpus: 1,
      collection: { inventoryMs: 15 },
      oldestSampleAt: Date.parse(data.time) / 1000 - 20,
      lastReadAt: Date.parse(data.time) / 1000 - 5,
    };
  };
  const page = await dashboard(reading(hasHealth));
  assert.deepEqual(page.asked, ["/status?seen=0"]);
  assert.match(asset("index.html"), /<details class="panel" id="sampleHealth" hidden>/);
  assert.equal(page.sampleHealth.hidden, false);
  assert.match(page.sampleHealthState.textContent, /4 \/ 6 GPUs reporting/);
  assert.match(page.sampleHealthBody.textContent, /Peak temperature 65 °C 4 \/ 6 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Placement verified 3/);
  assert.match(page.sampleHealthBody.textContent, /Kubernetes inventory 15 ms/);
  assert.match(page.sampleHealthBody.textContent, /Oldest source timestamp/);
  assert.match(page.sampleHealthBody.textContent, /Last exporter receipt/);
  assert.doesNotMatch(page.sampleHealthBody.textContent, /Scheduled to complete|Consecutive failures/);
  page.sampleHealth.open = true;
  await page.refresh(reading(hasHealth, 60));
  assert.equal(page.sampleHealth.open, true);
  await page.refresh(reading((data) => delete data.health, 120));
  assert.equal(page.sampleHealth.hidden, true);
  assert.equal(page.inventory.hidden, false);
});

test("saved direct health keeps recorded values and omits scheduler evidence", async () => {
  const page = await dashboard(reading((data) => {
    data.recorded = true;
    data.standalone = true;
    data.health = {
      gpuCount: 4, deviceCount: 4, powerThrottleCount: 2, powerThrottleSeconds: 0,
      thermalThrottleCount: 0, thermalThrottleSeconds: null,
      telemetryExpiresAt: Date.parse(data.time) / 1000 - 1,
      collection: { inventoryMs: 15 },
    };
  }));
  assert.match(page.sync.textContent, /Last read/);
  assert.equal(page.sampleHealth.hidden, false);
  assert.equal(page.sampleHealthState.textContent, "Saved sample");
  assert.doesNotMatch(page.sampleHealthBody.textContent, /Kubernetes|Placement verified|Current|Telemetry expired/);
  assert.match(page.sampleHealthBody.textContent, /Power throttling 0 s 2 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Thermal throttling — 0 \/ 4 GPUs/);
});

test("timestamped health stops reporting between polls on both dashboards", async () => {
  const when = Date.parse(demo.time) / 1000 + 5;
  const fleet = await dashboardAt({ mode: "fleet" }, fleetReading([
    fleetRow(0, "Timestamped", { telemetryExpiresAt: when }),
  ]));
  assert.doesNotMatch(fleet.fleetRows.textContent, /Telemetry expired/);
  fleet.now += 15000;
  fleet.tick();
  assert.match(fleet.fleetRows.textContent, /Telemetry expired/);
  assert.match(fleet.fleetCount.textContent, /1 need attention/);
  assert.match(fleet.fleetTotals.textContent, /Free scheduler GPUs 2 \/ 4/);
  assert.match(fleet.fleetTotals.textContent, /Mean GPU utilization —/);
  assert.match(fleet.fleetRows.innerHTML, /fleetBadge fresh/);
  assert.equal(fleet.asked.length, 1);

  const single = await dashboard(reading((data) => {
    data.health = { gpuCount: 4, deviceCount: 4, utilCount: 4, utilPct: 25, telemetryExpiresAt: when };
  }));
  assert.match(single.sampleHealthBody.textContent, /25\.0%/);
  single.now += 15000;
  single.tick();
  assert.match(single.sampleHealthState.textContent, /Telemetry expired/);
  assert.doesNotMatch(single.sampleHealthBody.textContent, /25\.0%/);
  assert.equal(single.asked.length, 1);
});

test("renewal reasons show only recognized resources, labels and positive counts", async () => {
  const page = await dashboard(reading((data) => {
    data.health = {
      metricsDisabled: true,
      collection: { backgroundWatch: {
        lists: 7, renewals: 1, failures: 4,
        failureReasons: {
          nodes: { conflict: 3, earlyExit: 0, privateKey: 10 },
          pods: { listError: 1, slotBusy: "<private>" },
          privateResource: { listError: 1 },
        },
      } },
    };
  }));
  assert.match(page.sampleHealthBody.textContent, /Nodes · conflicting updates · 3/);
  assert.match(page.sampleHealthBody.textContent, /Pods · list failed · 1/);
  assert.doesNotMatch(page.sampleHealthBody.innerHTML, /private|closed early|workers busy/);
});

test("the single dashboard follows a fast sampler and preserves explicit refresh choices", async () => {
  const sampled = (seconds = 0) => reading((data) => {
    data.health = {
      interval: 20,
      metricsDisabled: true,
      collection: { backgroundWatch: { lists: 2, renewals: 1, failures: 0 } },
    };
  }, seconds);
  const page = await dashboard(sampled());
  assert.equal(page.interval.value, "sampler");
  assert.match(page.interval.innerHTML, /Follow sampler \(20 s\)/);
  assert.match(page.interval.innerHTML, /Every minute/);
  assert.equal(page.timer.wait, 20000);
  assert.match(page.sampleHealthBody.textContent, /Collection cadence every 20 seconds/);
  assert.match(page.sampleHealthBody.textContent, /Background watch totals · 2 lists · 1 renewal · 0 failures/);
  page.now += 20000;
  page.timer.run();
  await page.answer(sampled(20));
  assert.equal(page.headers.at(-1)["X-GPUpeek-Interval"], "60");
  page.interval.value = "60";
  page.interval.onchange();
  assert.equal(page.timer.wait, 60000);
  await page.refresh(sampled(40));
  assert.equal(page.interval.value, "60");
  assert.equal(page.headers.at(-1)["X-GPUpeek-Interval"], "manual");
  page.interval.value = "0";
  page.interval.onchange();
  await page.refresh(sampled(60));
  assert.equal(page.interval.value, "0");
  assert.equal(page.timer, undefined);
});

test("fleet cadence adjusts cached refreshes and respects a choice made during startup", async () => {
  const waiting = fleetRow(0, "warming", { state: "pending" });
  const first = { ...fleetReading([waiting]), interval: 25 };
  const page = await dashboardAt({ mode: "fleet" }, first);
  assert.equal(page.interval.value, "sampler");
  assert.match(page.specs.textContent, /Samples every 25 seconds/);
  assert.equal(page.timer.wait, 5000);
  page.interval.value = "120";
  page.interval.onchange();
  assert.equal(page.timer.wait, 120000);
  await page.refresh({
    ...fleetReading([fleetRow(0, "ready", { ageSeconds: 10 })]),
    interval: 25,
  });
  assert.equal(page.interval.value, "120");
  assert.equal(page.timer.wait, 120000);
  page.interval.value = "sampler";
  page.interval.onchange();
  assert.equal(page.timer.wait, 25000);
  page.interval.value = "0";
  page.interval.onchange();
  page.now += 30000;
  page.visibility();
  assert.equal(page.timer, undefined);
  assert.deepEqual(page.asked, ["/fleet", "/fleet"]);
});

test("detail freshness uses two collection intervals regardless of dashboard refresh selection", async () => {
  const detail = reading((data) => {
    data.fleet = fleetRow(0, data.cluster, {
      interval: 17,
      ageSeconds: 22,
      attempts: 73, missedSlots: 2, overruns: 1,
      collection: { backgroundWatch: { lists: 1, renewals: 0, failures: 1 } },
    });
  });
  const page = await dashboardAt({ mode: "fleetDetail", pathname: "/cluster/0/" }, detail);
  assert.equal(page.timer.wait, 17000);
  assert.match(page.sync.textContent, /Sampled/);
  assert.match(page.fleetHealth.textContent, /Collection cadence every 17 seconds/);
  assert.match(page.fleetHealth.textContent, /Completed attempts 73/);
  assert.match(page.fleetHealth.textContent, /Missed starts 2/);
  assert.match(page.fleetHealth.textContent, /Collection overruns 1/);
  assert.match(page.fleetHealth.textContent, /Background watch totals · 1 list · 0 renewals · 1 failure/);
  page.interval.value = "300";
  page.interval.onchange();
  page.now += 12000;
  page.tick();
  assert.match(page.sync.textContent, /Last read/);
  assert.equal(page.finder.hidden, true);
  assert.equal(page.asked.length, 1);
});

test("additional device metrics show only supported values and keep the disclosure open", async () => {
  const performance = {
    tensorUtil: { count: 3, value: 0.45 },
    dramUtil: { count: 4, value: 0 },
    encoderUtil: { count: 0, value: 0 },
    decoderUtil: { count: 2, value: 0.25 },
    smClockHz: { count: 4, value: 975000000 },
    memoryClockHz: { count: 2, value: 1860000000 },
    memoryTempC: { count: 3, value: 74 },
    pcieRx: { count: 2, value: 182500000 },
    pcieTx: { count: 3, value: 25000000 },
    energyJoules: { count: 2, value: 2500 },
    pcieReplays: { count: 4, value: 30 },
    correctableRows: { count: 1, value: 7 },
    uncorrectableRows: { count: 1, value: 0 },
    remapFailed: { count: 2, value: 0 },
  };
  const makeReading = (seconds, tensor) => reading((data) => {
    data.health = {
      gpuCount: 4,
      performance: { ...performance, tensorUtil: { count: 3, value: tensor } },
    };
  }, seconds);
  const page = await dashboard(makeReading(0, 0.45));
  assert.equal(page.devicePerformance.open, false);
  assert.match(page.sampleHealthBody.textContent, /Mean tensor activity 45\.0% 3 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Mean DRAM activity 0\.0% 4 \/ 4 GPUs/);
  assert.doesNotMatch(page.sampleHealthBody.textContent, /Mean encoder utilization|Mean graphics engine activity/);
  assert.match(page.sampleHealthBody.textContent, /Mean decoder utilization 25\.0% 2 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Mean SM clock 975\.0 MHz 4 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Mean memory clock 1,860\.0 MHz 2 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Peak memory temperature 74\.0 °C 3 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /PCIe receive throughput 182\.5 MB\/s 2 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /PCIe transmit throughput 25\.0 MB\/s 3 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Cumulative energy 2,500\.0 J 2 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Cumulative PCIe replays 30 4 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Correctable row remaps 7 1 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /Uncorrectable row remaps 0 1 \/ 4 GPUs/);
  assert.match(page.sampleHealthBody.textContent, /GPUs with a failed row remap 0 2 \/ 4 GPUs/);
  const previous = page.devicePerformanceSummary;
  previous.focus();
  page.devicePerformance.open = true;
  await page.refresh(makeReading(60, 0.55));
  assert.equal(page.devicePerformance.open, true);
  assert.notEqual(page.devicePerformanceSummary, previous);
  assert.equal(page.activeElement, page.devicePerformanceSummary);
  assert.match(page.sampleHealthBody.textContent, /Mean tensor activity 55\.0%/);
});

test("fleet detail withholds expired additional metrics and restores the disclosure on recovery", async () => {
  const snapshot = (seconds, performance) => reading((data) => {
    data.fleet = fleetRow(0, data.cluster, {
      ageSeconds: 0,
      telemetryExpiresAt: Date.parse(data.time) / 1000 + 5,
      performance,
    });
  }, seconds);
  const performance = { engineUtil: { count: 2, value: 0.5 } };
  const page = await dashboardAt({ mode: "fleetDetail", pathname: "/cluster/0/" },
    snapshot(0, performance),
  );
  assert.match(page.fleetHealth.textContent, /Mean graphics engine activity 50\.0% 2 \/ 4 GPUs/);
  page.devicePerformance.open = true;
  page.now += 15000;
  page.tick();
  assert.match(page.fleetHealth.textContent, /Telemetry expired/);
  assert.doesNotMatch(page.fleetHealth.textContent, /Additional device metrics/);
  assert.equal(page.devicePerformance, undefined);
  await page.refresh(snapshot(15, performance));
  assert.match(page.fleetHealth.textContent, /Additional device metrics/);
  assert.equal(page.devicePerformance.open, true);
  await page.refresh(snapshot(16, {}));
  assert.equal(page.devicePerformance, undefined);
});

test("cached health metrics expire separately from one another and from utilization", async () => {
  const now = Date.parse(demo.time) / 1000;
  const row = fleetRow(0, "Training", {
    ageSeconds: 0, utilPct: 25, utilCount: 3, xidGpus: 1, xidCount: 3,
    eccDbeTotal: 2, eccDbeCount: 1, powerThrottleSeconds: 12, powerThrottleCount: 1,
    performance: { tensorUtil: { count: 1, value: 0.75 }, dramUtil: { count: 2, value: 0.2 } },
    supplementalExpiresAt: {
      xid: now + 5, tensorUtil: now + 5, eccDbe: now + 25, powerThrottleSeconds: now + 25,
    },
    deviceExpiries: [now + 5],
  });
  const overview = await dashboardAt({ mode: "fleet" }, fleetReading([row]));
  assert.match(overview.fleetRows.textContent, /Xid recorded/);
  overview.now += 15000;
  overview.tick();
  assert.doesNotMatch(overview.fleetRows.textContent, /Xid recorded/);
  assert.match(overview.fleetRows.textContent, /Double-bit ECC errors/);
  overview.now += 15000;
  overview.tick();
  assert.doesNotMatch(overview.fleetRows.textContent, /Double-bit ECC errors|Telemetry expired/);
  assert.match(overview.fleetTotals.textContent, /Mean GPU utilization 20\.0%/);

  const single = await dashboard(reading((data) => (data.health = row)));
  const detail = await dashboardAt({ mode: "fleetDetail", pathname: "/cluster/0/" },
    reading((data) => (data.fleet = row)));
  for (const [page, panel] of [[single, single.sampleHealthBody], [detail, detail.fleetHealth]]) {
    assert.match(panel.textContent, /Mean tensor activity 75\.0%/);
    page.now += 15000;
    page.tick();
    assert.doesNotMatch(panel.textContent, /Mean tensor activity|Telemetry expired/);
    assert.match(panel.textContent, /GPUs with recorded Xid — 0 \/ 4 GPUs/);
    assert.match(panel.textContent, /Power throttling 12 s 1 \/ 4 GPUs/);
    assert.match(panel.textContent, /Devices reporting 3 3 \/ 4 GPUs/);
    page.now += 15000;
    page.tick();
    assert.match(panel.textContent, /Power throttling — 0 \/ 4 GPUs/);
    assert.match(panel.textContent, /Devices reporting 3 3 \/ 4 GPUs/);
    assert.match(panel.textContent, /Mean DRAM activity 20\.0%/);
    assert.match(panel.textContent, /Mean utilization 25\.0%/);
    assert.equal(page.asked.length, 1);
  }
  const saved = await dashboard(reading((data) => {
    data.recorded = true;
    data.health = row;
  }));
  saved.now += 30000;
  saved.tick();
  assert.match(saved.sampleHealthBody.textContent, /Mean tensor activity 75\.0%/);
  assert.match(saved.sampleHealthBody.textContent, /Devices reporting 4 4 \/ 4 GPUs/);
});
