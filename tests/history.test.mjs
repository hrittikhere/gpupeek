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
    AbortSignal: { timeout() {} },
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
    open: () => window.renderHistory("demo"),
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

  const next = page.open();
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
  const html = page.get("historyBody").innerHTML;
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
