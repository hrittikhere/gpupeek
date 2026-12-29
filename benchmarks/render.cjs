const fs = require("node:fs");
const { chromium } = require("playwright-core");
const root = process.argv[2] || ".";
const asset = (path) =>
  fs.readFileSync(root + "/gpupeek/static/" + path, "utf8");
const html = asset("index.html")
  .replace(/<link.*?>/g, "")
  .replace(/<script.*?<\/script>/g, "");
const app = asset("app.js").replace(/\nrefresh\(\);\s*$/, "");
const opts = process.env.CHROMIUM
  ? { executablePath: process.env.CHROMIUM }
  : {};
async function bench(context, n, steps) {
  const page = await context.newPage();
  page.on("pageerror", (e) => console.error(e));
  await page.setContent(html);
  await page.addStyleTag({
    content: asset("style.css") + "\n" + asset("history.css"),
  });
  await page.evaluate(() => {
    window.setInterval = (cb) => {
      window.tick = cb;
    };
    window.fetch = async (path) => {
      if (!path.startsWith("/status?seen=")) throw Error(path);
      let result = await new Promise((resolve) => {
        window.nextBody = resolve;
      });
      return {
        ok: true,
        json: async () => {
          const t = performance.now(),
            next = JSON.parse(result);
          window.parseMS = performance.now() - t;
          return next;
        },
      };
    };
  });
  await page.addScriptTag({ content: app });
  let result = await page.evaluate(
    async ({ n, steps }) => {
      const clusters = Array.from({ length: n }, (_, i) => {
        const name = "gpu-" + ("0000" + i).slice(-5);
        const jobs = Array.from({ length: 4 }, (_, j) => ({
          pod: "training/job-" + name + "-" + j,
          count: 1,
          user: "user-" + (i % 8),
          account: "runner",
          source: "Pod label",
          started: "2026-01-01T10:01:00Z",
          uid: "uid-" + name + "-" + j,
        }));
        return {
          name,
          model: "NVIDIA A100",
          ready: true,
          reason: "",
          shared: false,
          uncertain: false,
          provisional: false,
          taints: [],
          total: 8,
          capacity: 8,
          allocatable: 8,
          allocated: 4,
          free: 4,
          jobs,
          devices: Array.from({ length: 8 }, (_, d) => ({
            id: d,
            state: d < 4 ? "allocated" : "free",
            used: d < 4 ? 5 * 2 ** 30 : 0,
            capacity: 80 * 2 ** 30,
            util: d < 4 ? 0.68 : 0,
            idle: false,
            container: "gpu",
            temperature: 51,
            watts: 105,
            pod: jobs[d]?.pod || "",
          })),
          verified: true,
          telemetry: "",
        };
      });
      const output = [],
        stamp = Date.now();
      const snapshot = (k, s, partial) =>
        JSON.stringify({
          cluster: "synthetic",
          time: new Date(stamp + 1000 * s).toISOString(),
          waiting: 0,
          ...(partial ? { partial } : {}),
          nodes: clusters.map((c, i) =>
            i < k ? c : { ...c, pending: true, verified: false, devices: [] },
          ),
        });
      const frame = () =>
        new Promise((resolve) =>
          requestAnimationFrame(() => requestAnimationFrame(resolve)),
        );
      const time = () => performance.now();
      const measure = async (label, job, len = 0) => {
        await frame();
        window.parseMS = 0;
        const t = time();
        await job();
        const ms = time() - t;
        const height = document.body.offsetHeight;
        const total = time() - t;
        output.push({
          label,
          ms,
          total,
          parse: window.parseMS,
          elements: document.querySelectorAll("*").length,
          len,
        });
      };
      const step = async (label, k, s, partial = 0) => {
        const src = snapshot(k, s, partial);
        if (!window.nextBody) refresh();
        const go = window.nextBody;
        window.nextBody = null;
        await measure(
          label,
          async () => {
            go(src);
            for (let i = 0; i < 8; i++) await Promise.resolve();
          },
          src.length,
        );
        if (
          error ||
          !!partial !== !!window.nextBody ||
          !document.querySelector("#nodes .item")
        )
          throw Error("broken response " + label);
      };
      if (steps === "cold") await step("cold", n, 0);
      else {
        await step("inventory", 0, 0, 1);
        await step("half", n >> 1, 0, 2);
        await step("one", (n >> 1) + 1, 0, 3);
        await step("complete", n, 0);
      }
      for (let i = 0; i < 5; i++) await measure("tick", () => window.tick());
      await measure("expand", () =>
        document.querySelector("#nodes button").click(),
      );
      await measure("collapse", () =>
        document.querySelector("#nodes button").click(),
      );
      clusters[0].devices[0].used += 2 ** 30;
      await step("oneNew", n, 60);
      for (const c of clusters) c.devices[0].used += 2 ** 30;
      await step("allNew", n, 120);
      if (steps === "progress") {
        await step("cached", 0, 180, 1);
        await step("cachedOne", 1, 180, 2);
        await step("final", n, 180);
      }
      return output;
    },
    { n, steps },
  );
  await page.close();
  return result;
}
(async () => {
  const browser = await chromium.launch({ headless: true, ...opts });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 950 },
    offline: true,
    serviceWorkers: "block",
  });
  await context.route("**/*", (r) => r.abort());
  const results = { version: browser.version(), cases: [] };
  try {
    for (const [size, steps, reps] of [
      [20, "cold", 1],
      [500, "cold", 5],
      [500, "progress", 5],
      [1000, "cold", 3],
    ]) {
      const records = [];
      for (let run = 0; run < reps; run++)
        records.push(...(await bench(context, size, steps)));
      const observations = {};
      for (const row of records) {
        (observations[row.label] ??= []).push(+row.total.toFixed(2));
      }
      const median = (vs) =>
        [...vs].sort((a, b) => a - b)[Math.floor(vs.length / 2)];
      const times = Object.fromEntries(
        Object.entries(observations).map(([label, ms]) => [
          label,
          { ms, median_ms: median(ms) },
        ]),
      );
      results.cases.push({ size, steps, times, elements: records[0].elements });
    }
    console.log(JSON.stringify(results, null, 2));
  } finally {
    await browser.close();
  }
})();
