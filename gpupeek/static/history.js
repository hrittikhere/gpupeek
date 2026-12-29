// History is optional. Fetch it independently so a slow local report never delays inventory.
(() => {
  const panel = document.getElementById("history");
  let cluster,
    request = 0,
    minutes = 15;
  const windows = { 15: "15 min", 60: "1 hour", 1440: "24 hours" };
  const charts = [
    ["free", "Free GPUs", "", null],
    ["utilPct", "Utilization", "%", "utilCount"],
    ["memoryPct", "VRAM used", "%", "memoryCount"],
    ["powerW", "Board power", " kW", "powerCount"],
  ];
  const number = (v, digits = 1, unit = "") =>
    v == null ? "—" : v.toFixed(digits) + unit;
  const time = (ts) =>
    new Date(ts * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      hour12: false,
    });
  function duration(seconds) {
    if (seconds == null) return "—";
    const m = Math.floor(seconds / 60);
    return m >= 60
      ? Math.floor(m / 60) + "h " + (m % 60) + "m"
      : m
        ? m + "m"
        : "<1m";
  }

  function chart([key, label, unit], rows, now) {
    const top =
      unit === "%" ? 100 : Math.max(1, ...rows.map((row) => row[key] || 0));
    // Draw each contiguous run separately. Neither gaps nor unavailable fields imply a zero.
    const runs = [];
    let run;
    for (const row of rows) {
      if (row[key] == null) {
        run = null;
        continue;
      }
      if (!run) {
        run = [];
        runs.push(run);
      }
      run.push(
        [position(row.ts, now) * 240, 68 - (64 * row[key]) / top].map((v) =>
          v.toFixed(2),
        ),
      );
    }
    const paths = runs
      .map((points) => {
        const start = points[0],
          end = points.at(-1);
        if (points.length === 1)
          return `<circle cx="${start[0]}" cy="${start[1]}" r="2"/>`;
        return `<path opacity=".10" d="M${start[0]} 68 L${points.join(" ")} L${end[0]} 68Z"/>
              <polyline vector-effect="non-scaling-stroke" fill="none" stroke="currentColor" stroke-width="2" points="${points.join(" ")}"/>`;
      })
      .join("");
    return `<div class="trend" data-key="${key}">
      <div>${label} <small></small></div><b></b>
      <svg viewBox="0 0 240 72" aria-hidden="true" preserveAspectRatio="none">
        <path stroke="var(--line)" stroke-dasharray="3 4" d="M0 4H240M0 36H240M0 68H240"/>
        ${paths}<line y1="0" y2="72" stroke="currentColor" stroke-dasharray="3 3"/>
      </svg><div class="ticks"><span>${time(now - minutes * 60)}</span><span>${time(now)}</span></div></div>`;
  }
  function position(ts, now) {
    return Math.max(0, Math.min(1, 1 - (now - ts) / (minutes * 60)));
  }

  function plot(rows, now) {
    const graphs = $("trends");
    graphs.innerHTML = charts.map((c) => chart(c, rows, now)).join("");
    const samples = rows.filter((p) => p.free != null);
    const slider = $("sampleIndex");
    slider.max = Math.max(0, samples.length - 1);
    slider.disabled = samples.length < 2;
    function inspect(index) {
      const row = samples[index];
      if (!row) return;
      slider.value = index;
      const stamp = time(row.ts);
      $("sampleTime").textContent = stamp;
      slider.setAttribute("aria-valuetext", stamp);
      charts.forEach(([key, , unit, coverage], i) => {
        const card = graphs.children[i];
        const value = row[key];
        card.querySelector("b").textContent =
          value == null
            ? "—"
            : number(
                key === "powerW" ? value / 1000 : value,
                key === "free" ? 0 : 1,
                unit,
              );
        card.querySelector("small").textContent = coverage
          ? (row[coverage] || 0) + "/" + row.gpuCount + " GPUs"
          : "Scheduler";
        const x = position(row.ts, now) * 240;
        const line = card.querySelector("line");
        line.setAttribute("x1", x);
        line.setAttribute("x2", x);
      });
    }
    slider.oninput = () => inspect(+slider.value);
    for (const svg of graphs.querySelectorAll("svg")) {
      svg.onpointermove = svg.onpointerdown = (e) => {
        const rect = svg.getBoundingClientRect();
        const ts = now - (1 - (e.clientX - rect.x) / rect.width) * minutes * 60;
        let nearest = 0;
        for (let i = 1; i < samples.length; i++)
          if (Math.abs(samples[i].ts - ts) < Math.abs(samples[nearest].ts - ts))
            nearest = i;
        inspect(nearest);
      };
    }
    inspect(samples.length - 1);
  }

  function table(labels, rows) {
    if (!rows.length)
      return '<p class="historyNote">No whole GPUs reserved in these readings.</p>';
    return `<table><thead><tr>${labels.map((s) => "<th>" + s + "</th>").join("")}</tr></thead>
      <tbody>${rows.map((cells) => "<tr>" + cells.map((c, i) => `<td data-label="${labels[i]}">${c}</td>`).join("") + "</tr>").join("")}</tbody></table>`;
  }
  function accounting(users) {
    const hours = (v) => number(v, 3);
    return table(
      [
        "Submitted by",
        "Source",
        "Reserved GPU-h",
        "Idle GPU-h",
        "Skipped GPU-h",
      ],
      users.map((u) => [
        esc(u.user || "Unknown"),
        esc(u.source || "—"),
        hours(u.gpuHours),
        hours(u.idleHours),
        hours(u.skippedHours),
      ]),
    );
  }
  function reservations(pods) {
    return table(
      [
        "Pod / node",
        "Submitted by",
        "GPUs",
        "Reserved",
        "Utilization",
        "VRAM / GPU",
        "Samples",
        "Idle check",
      ],
      [...pods]
        .sort((a, b) => Number(b.sustained) - Number(a.sustained))
        .map((p) => [
          `<code>${esc(p.pod)}</code><small>${esc(p.node)}</small>`,
          esc(p.user || "Unknown"),
          esc(p.count),
          duration(p.durationSec),
          number(p.utilPct, 1, "%"),
          number(p.memoryGiB, 1, " GiB"),
          p.validSamples + " / " + p.expectedSamples,
          p.sustained
            ? '<span class="idleFlag">Idle ≥15m</span>'
            : p.validSamples < p.expectedSamples
              ? "Incomplete"
              : "—",
        ]),
    );
  }
  function shell() {
    panel.innerHTML = `<details class="panel"><summary>
      <strong>Usage history</strong><span id="historyState"></span>${icon("arrow")}</summary>
      <div class="tools"><h2>Cluster activity</h2>
      <div class="filters" role="group" aria-label="History window">${Object.entries(
        windows,
      )
        .map(([v, label]) => `<button data-window="${v}">${label}</button>`)
        .join("")}</div></div>
      <div id="historyBody"></div></details>`;
    for (const b of panel.querySelectorAll("[data-window]"))
      b.onclick = () => {
        minutes = +b.dataset.window;
        load(cluster);
      };
  }
  async function load(context) {
    const token = ++request;
    if (cluster !== context) {
      cluster = context;
      panel.hidden = true;
      shell();
    }
    for (const b of panel.querySelectorAll("[data-window]"))
      b.setAttribute("aria-pressed", +b.dataset.window === minutes);
    const body = $("historyBody");
    body.setAttribute("aria-busy", "true");
    let visible = true;
    try {
      const response = await fetch("/history?minutes=" + minutes, {
        cache: "no-store",
        signal: AbortSignal.timeout(30000),
      });
      if (!response.ok) throw Error();
      const result = await response.json();
      if (token !== request) return;
      if (!result.enabled) {
        visible = false;
        return;
      }
      const { series, users, idle, now, simulated } = result;
      const count = idle.filter((p) => p.sustained).length;
      $("historyState").innerHTML =
        (simulated ? "Demo · " : "") +
        windows[minutes] +
        " · " +
        (count
          ? `<span class="idleFlag">${count} sustained idle ${count === 1 ? "pod" : "pods"}</span>`
          : "No confirmed idle pods");
      const readings = series.filter((p) => p.free != null);
      const samples = readings.length;
      const stale = samples && now - readings.at(-1).ts > 90;
      body.innerHTML = samples
        ? `
        <div id="trends"></div>
        <div class="scrub"><label for="sampleIndex">Reading at <b id="sampleTime"></b></label><input id="sampleIndex" type="range" min="0" step="1"><span>${samples} ${samples === 1 ? "sample" : "samples"}</span></div>
        <h3>GPU-hours by submitter <small>Last ${windows[minutes]}</small></h3>${accounting(users)}
        <h3>${stale ? "Last recorded" : "Current"} reservations <small>${stale ? "No recent sample" : "Last 15 min"}</small></h3>${reservations(idle)}
        <p class="historyNote">Sustained idle requires 15 minutes of verified 0% utilization across every reserved GPU. Missing data breaks the streak. Idle GPUs remain reserved.</p>`
        : '<p class="historyNote">No readings in this window. Leave GPUpeek running to collect samples.</p>';
      if (samples) plot(series, now);
    } catch {
      if (token !== request) return;
      $("historyState").textContent = "History unavailable";
      body.innerHTML =
        '<p class="historyNote">Could not read local history. Check the terminal and refresh to retry.</p>';
    } finally {
      if (token === request) {
        panel.hidden = !visible;
        body.removeAttribute("aria-busy");
      }
    }
  }
  window.renderHistory = load;
})();
