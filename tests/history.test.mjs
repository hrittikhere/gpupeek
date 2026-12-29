import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import vm from "node:vm";

const script = (name) =>
  readFileSync(new URL("../gpupeek/static/" + name, import.meta.url), "utf8");
const app = script("app.js");

function harness() {
  const elements = new Map();
  const requests = [];
  let buttons = [];

  function element(id) {
    let html = "";
    const node = {
      id,
      children: [],
      hidden: true,
      attributes: new Map(),
      setAttribute(name, value) {
        this.attributes.set(name, value);
      },
      removeAttribute(name) {
        this.attributes.delete(name);
      },
      get innerHTML() {
        return html;
      },
      set innerHTML(value) {
        html = value;
        if (value.includes("aria-controls="))
          this.children = [element(), element(), element()];
        if (id === "history" || id === "historyBody")
          for (const [, child] of value.matchAll(/\bid="(\w+)"/g))
            elements.set(child, element(child));

        if (id === "history")
          buttons = [...value.matchAll(/data-window="(\d+)"/g)].map(
            ([, range]) => ({
              ...element(),
              dataset: { window: range },
            }),
          );

        if (id === "trends")
          this.children = [
            ...value.matchAll(/class="trend" data-key="(\w+)"/g),
          ].map(([, key]) => {
            const parts = new Map(
              ["b", "small", "line", "svg"].map((tag) => [tag, element()]),
            );
            return { key, querySelector: (tag) => parts.get(tag) };
          });
      },
      querySelectorAll(selector) {
        if (id === "history" && selector === "[data-window]") return buttons;
        if (id === "trends" && selector === "svg")
          return this.children.map((trend) => trend.querySelector("svg"));
        throw Error("Unexpected selector " + selector);
      },
    };
    return node;
  }
  elements.set("history", element("history"));
  const get = (id) => elements.get(id);
  const window = {};
  const context = vm.createContext({
    window,
    document: { getElementById: get },
    $: get,
    icon: () => "",
    AbortController,
    setTimeout,
    clearTimeout,
    fetch: (path) =>
      new Promise((resolve) => {
        requests.push({
          path,
          respond: (result) => resolve({ ok: true, json: async () => result }),
        });
      }),
  });
  vm.runInContext(script("history.js"), context);
  // The actual escaping function is shared with the dashboard through the classic scripts.
  vm.runInContext(
    app.slice(app.indexOf("const esc ="), app.indexOf("let data =")),
    context,
  );

  return {
    get,
    requests,
    range: (value) => buttons.find((b) => Number(b.dataset.window) === value),
    render: (...args) => window.renderHistory(...args),
    toggle: (open) => {
      const details = get("historyView");
      details.open = open;
      return details.ontoggle();
    },
    open: (direct = false) => {
      window.renderHistory("demo", direct, true);
      const details = get("historyView");
      details.open = true;
      return details.ontoggle();
    },
  };
}

const report = (more = {}) => ({
  enabled: true,
  now: 900,
  series: [],
  users: [],
  idle: [],
  ...more,
});
const sample = (ts, utilPct, more = {}) => ({
  ts,
  free: 2,
  gpuCount: 4,
  utilPct,
  utilCount: utilPct == null ? 0 : 4,
  ...more,
});

test("disabled history hides the section and an empty report explains how samples appear", async () => {
  const page = harness();
  const pending = page.open();
  assert.equal(page.requests[0].path, "/history?minutes=15");
  assert.equal(page.get("historyBody").attributes.get("aria-busy"), "true");
  page.requests[0].respond({ enabled: false });
  await pending;
  assert.equal(page.get("history").hidden, true);

  const next = page.render("demo");
  page.requests[1].respond(report());
  await next;
  assert.equal(page.get("history").hidden, false);
  assert.match(page.get("historyBody").innerHTML, /No readings in this window/);
  assert.equal(page.get("historyBody").attributes.has("aria-busy"), false);
});

test("history plots break at missing telemetry and scrubbing shows unknown coverage", async () => {
  const page = harness();
  const pending = page.open();
  page.requests[0].respond(
    report({
      series: [
        sample(600, 0),
        sample(660, 10),
        sample(720, null),
        { ts: 780, free: null },
        sample(840, 20),
        sample(900, 30),
      ],
    }),
  );
  await pending;
  const charts = page.get("trends");
  const utilization = charts.innerHTML
    .split('data-key="utilPct"')[1]
    .split('data-key="memoryPct"')[0];
  assert.equal([...utilization.matchAll(/<polyline/g)].length, 2);
  const card = charts.children.find((c) => c.key === "utilPct");
  assert.equal(card.querySelector("b").textContent, "30.0%");
  const slider = page.get("sampleIndex");
  assert.equal(slider.max, 4);
  slider.value = 2;
  slider.oninput();
  assert.equal(card.querySelector("b").textContent, "—");
  assert.equal(card.querySelector("small").textContent, "0/4 GPUs");
});

test("history escapes submitters, sources, pod names and nodes", async () => {
  const page = harness();
  const pending = page.open();
  const unsafe = '<img src=x onerror="alert(1)">';
  page.requests[0].respond(
    report({
      series: [sample(900, 0)],
      users: [{ user: unsafe, source: unsafe, gpuHours: 1 }],
      idle: [
        { pod: unsafe, node: unsafe, user: unsafe, count: 1, sustained: true },
      ],
    }),
  );
  await pending;
  const html = page.get("hours").innerHTML + page.get("reservations").innerHTML;
  assert.doesNotMatch(html, /<img/);
  assert.equal(
    html.split("&lt;img src=x onerror=&quot;alert(1)&quot;&gt;").length - 1,
    5,
  );
  assert.match(page.get("historyState").innerHTML, /1 sustained idle pod/);
});

test("only the latest chosen time range can update the panel", async () => {
  const page = harness();
  const initial = page.open();
  page.range(60).onclick();
  page.range(1440).onclick();
  assert.deepEqual(
    page.requests.map(({ path }) => path),
    [15, 60, 1440].map((n) => "/history?minutes=" + n),
  );
  assert.equal(page.range(1440).attributes.get("aria-pressed"), true);

  page.requests[1].respond(report({ simulated: true }));
  await new Promise(setImmediate);
  assert.equal(page.get("historyBody").attributes.get("aria-busy"), "true");

  page.requests[2].respond(report());
  await new Promise(setImmediate);
  assert.match(page.get("historyState").innerHTML, /^24 hours/);

  page.requests[0].respond({ enabled: false });
  await initial;
  assert.match(page.get("historyState").innerHTML, /^24 hours/);
  assert.equal(page.get("history").hidden, false);
});

test("collapsed history does no work and discards late results", async () => {
  const page = harness();
  page.render("demo", false, false);
  assert.equal(page.get("history").hidden, true);
  page.render("demo", false, true);
  page.render("demo", false, true);
  assert.equal(page.requests.length, 0);
  const pending = page.toggle(true);
  assert.equal(page.requests.length, 1);
  page.toggle(false);
  page.requests[0].respond(report({ series: [sample(900, 20)] }));
  await pending;
  page.render("demo", false, true);
  assert.equal(page.requests.length, 1);
  assert.equal(page.get("historyBody").innerHTML, "");
});

test("history tables page separately, keeping all idle pods in the count", async () => {
  const page = harness();
  const pending = page.open();
  page.requests[0].respond(
    report({
      series: [sample(900, 10)],
      users: Array.from({ length: 52 }, (_, i) => ({ user: "person-" + i })),
      idle: Array.from({ length: 61 }, (_, i) => ({
        pod: "run-" + i,
        node: "node",
        sustained: i >= 10,
      })),
    }),
  );
  await pending;
  assert.equal(page.get("hoursPager").children[1].textContent, "1–50 of 52");
  assert.equal(
    page.get("reservationsPager").children[1].textContent,
    "1–50 of 61",
  );
  assert.match(page.get("historyState").innerHTML, /51 sustained idle pods/);
  assert.doesNotMatch(page.get("hours").innerHTML, /person-51/);
  assert.doesNotMatch(page.get("reservations").innerHTML, /run-0</);
  page.get("hoursPager").children[2].onclick();
  assert.match(page.get("hours").innerHTML, /person-51/);
  page.get("reservationsPager").children[2].onclick();
  assert.match(page.get("reservations").innerHTML, /run-0</);
  assert.equal(page.requests.length, 1);
});

test("direct history uses compact charts and leaves out reservations", async () => {
  const page = harness();
  const pending = page.open(true);
  assert.equal(page.requests[0].path, "/charts?minutes=15");
  page.requests[0].respond({
    enabled: true,
    now: 900,
    columns: ["ts", "free", "allocated", "utilPct", "gpuCount", "utilCount"],
    rows: [
      [780, null, null, 44, 4, 4],
      [840, null, null, null, null, null],
      [900, null, null, 12, 4, 3],
    ],
  });
  await pending;
  assert.equal(page.get("sampleIndex").max, 1);
  assert.equal(page.get("trends").children.length, 3);
  assert.doesNotMatch(
    page.get("historyBody").innerHTML,
    /reservations|submitter/,
  );
  assert.doesNotMatch(page.get("trends").innerHTML, /Free GPUs/);
  const card = page.get("trends").children[0];
  assert.equal(card.querySelector("b").textContent, "12.0%");
  assert.equal(card.querySelector("small").textContent, "3/4 GPUs");
});
