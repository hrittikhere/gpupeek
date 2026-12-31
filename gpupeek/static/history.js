// History is optional. Fetch it independently so a slow local report never delays inventory.
(() => {
  const panel = document.getElementById("history");
  let cluster,
    direct = false,
    controller,
    request = 0,
    minutes = 15;
  const windows = { 15: "15 min", 60: "1 hour", 1440: "24 hours" };
  const charts = [
    ["free", "Free GPUs", "", null],
    ["utilPct", "Utilization", "%", "utilCount"],
    ["memoryPct", "VRAM used", "%", "memoryCount"],
    ["powerW", "Board power", " kW", "powerCount"],
  ];
  const isSample = (p) => p.gpuCount != null || p.free != null;
  const number = (v, digits = 1, unit = "") =>
    v == null ? "—" : v.toFixed(digits) + unit;
  const time = (ts, showSeconds = false) =>
    new Date(ts * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: showSeconds ? "2-digit" : undefined,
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
      unit === "%"
        ? 100
        : rows.reduce((max, row) => Math.max(max, row[key] || 0), 1);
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
    const gaps = [];
    for (let i = 0; i < rows.length; i++) {
      if (rows[i][key] != null) continue;
      const start = rows[i - 1]?.ts ?? now - minutes * 60;
      while (i + 1 < rows.length && rows[i + 1][key] == null) i++;
      const end = rows[i + 1]?.ts ?? now;
      const x = position(start, now) * 240;
      const width = (position(end, now) - position(start, now)) * 240;
      if (width > 0) gaps.push(
        `<rect class="historyGap" x="${x.toFixed(2)}" y="4" width="${width.toFixed(2)}" height="64" fill="url(#gap-${key})"/>`,
      );
    }
    return `<div class="trend" data-key="${key}">
      <div>${label} <small></small></div><b></b>
      <svg viewBox="0 0 240 72" aria-hidden="true" preserveAspectRatio="none">
        <defs><pattern id="gap-${key}" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(32)">
        <line x1="0" x2="0" y1="0" y2="7" stroke="var(--line)" stroke-width="2"/></pattern></defs>
        <path stroke="var(--line)" stroke-dasharray="3 4" d="M0 4H240M0 36H240M0 68H240"/>
        ${gaps.join("")}${paths}<line class="historyCursor" y1="0" y2="72" stroke="currentColor" stroke-dasharray="3 3"/>
      </svg><div class="ticks"><span>${time(now - minutes * 60)}</span><span>${time(now)}</span></div></div>`;
  }
  function position(ts, now) {
    return Math.max(0, Math.min(1, 1 - (now - ts) / (minutes * 60)));
  }

  function plot(rows, now, samples, selectedTime) {
    const graphs = $("trends");
    const visible = direct ? charts.slice(1) : charts;
    graphs.innerHTML = visible.map((c) => chart(c, rows, now)).join("");
    const slider = $("sampleIndex");
    const sampleTime = $("sampleTime");
    const dense = samples.some((row, i) => i > 0 && row.ts - samples[i - 1].ts < 60);
    slider.max = Math.max(0, samples.length - 1);
    slider.disabled = samples.length < 2;
    function inspect(index) {
      const row = samples[index];
      if (!row) return;
      slider.value = index;
      slider.sampleTime = row.ts;
      const stamp = time(row.ts, dense);
      sampleTime.textContent = stamp;
      sampleTime.dateTime = new Date(row.ts * 1000).toISOString();
      slider.setAttribute("aria-valuetext", stamp);
      visible.forEach(([key, , unit, coverage], i) => {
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
          ? (row[coverage] || 0) + "/" + (row.gpuCount ?? "—") + " GPUs"
          : "Scheduler";
        const x = position(row.ts, now) * 240;
        const line = card.querySelector(".historyCursor");
        line.setAttribute("x1", x);
        line.setAttribute("x2", x);
      });
    }
    slider.oninput = () => inspect(+slider.value);
    for (const svg of graphs.querySelectorAll("svg")) {
      svg.onpointermove = svg.onpointerdown = (e) => {
        const rect = svg.getBoundingClientRect();
        const ts = now - (1 - (e.clientX - rect.x) / rect.width) * minutes * 60;
        // Search the sorted timestamps, including sparse windows with gaps.
        let lo = 0,
          hi = samples.length - 1;
        while (lo < hi) {
          const middle = Math.floor((lo + hi) / 2);
          if (samples[middle].ts < ts) lo = middle + 1;
          else hi = middle;
        }
        const nearest =
          lo && ts - samples[lo - 1].ts <= samples[lo].ts - ts ? lo - 1 : lo;
        if (samples[nearest].ts !== slider.sampleTime) inspect(nearest);
      };
    }
    const selected = samples.findIndex((r) => r.ts === selectedTime);
    inspect(selected < 0 ? samples.length - 1 : selected);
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
        "Minutes covered",
        "Idle check",
      ],
      pods.map((p) => [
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
  // Pod labels are not trusted. A spreadsheet would run a cell that starts like a formula.
  function csv(columns, rows) {
    const cell = (value) => {
      let s = String(value ?? "");
      if (typeof value === "string" && /^\s*[=+\-@]|^[\t\r]/.test(s)) s = "'" + s;
      return /[",\r\n]/.test(s) ? '"' + s.replaceAll('"', '""') + '"' : s;
    };
    return [columns, ...rows.map((row) => columns.map((key) => row[key]))]
      .map((cells) => cells.map(cell).join(",") + "\r\n")
      .join("");
  }
  function download(id, label, columns, rows, { now, simulated }) {
    const windowMinutes = minutes;
    $(id).onclick = () => {
      const stamp = new Date(now * 1000).toISOString().slice(0, 16);
      const link = document.createElement("a");
      const url = URL.createObjectURL(
        new Blob([csv(columns, rows)], { type: "text/csv" }),
      );
      link.href = url;
      link.download = `gpupeek-${simulated ? "demo-" : ""}${label}-${windowMinutes}m-${stamp.replace(":", "")}Z.csv`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    };
  }
  const csvButton = (id, name) =>
    `<button class="csv" id="${id}" aria-label="Download ${name} as CSV">CSV</button>`;
  const ranges = Object.values(windows).join(" · ");
  function close() {
    request++;
    controller?.abort();
    $("historyState").textContent = ranges;
    $("historyBody").innerHTML = "";
    $("historyBody").removeAttribute("aria-busy");
  }
  function shell() {
    panel.innerHTML = `<details class="panel" id="historyView"><summary>
      <strong>Usage history</strong><span id="historyState"></span>${icon("arrow")}</summary>
      <div class="tools"><h2>${direct ? "GPU telemetry" : "Cluster activity"}</h2>
      <div class="filters" role="group" aria-label="History window">${Object.entries(
        windows,
      )
        .map(([v, label]) => `<button data-window="${v}">${label}</button>`)
        .join("")}</div></div>
      <div id="historyBody"></div></details>`;
    $("historyState").textContent = ranges;
    $("historyView").ontoggle = () =>
      $("historyView").open ? load() : close();
    for (const b of panel.querySelectorAll("[data-window]"))
      b.onclick = () => {
        pages.delete("hours");
        pages.delete("reservations");
        minutes = +b.dataset.window;
        load();
      };
  }
  function pagedTable(id, all, format) {
    function repaint() {
      $(id).innerHTML = format(pageRows(id, all, repaint));
    }
    repaint();
  }
  async function load() {
    const token = ++request;
    controller?.abort();
    controller = new AbortController();
    for (const b of panel.querySelectorAll("[data-window]"))
      b.setAttribute("aria-pressed", +b.dataset.window === minutes);
    const body = $("historyBody");
    body.setAttribute("aria-busy", "true");
    let visible = true;
    const active = controller;
    const timeout = setTimeout(() => active.abort(), 30000);
    try {
      const response = await fetch(
        dashboardPath(direct ? "charts" : "history") + "?minutes=" + minutes,
        {
          cache: "no-store",
          signal: active.signal,
          headers: withKey(),
        },
      );
      if (!response.ok) throw Error();
      const result = await response.json();
      if (token !== request) return;
      if (!result.enabled) {
        visible = false;
        return;
      }
      const { users = [], idle = [], now, simulated, recorded } = result;
      const series = direct
        ? result.rows.map((row) =>
            Object.fromEntries(result.columns.map((key, i) => [key, row[i]])),
          )
        : result.series;
      const count = idle.filter((p) => p.sustained).length;
      $("historyState").innerHTML =
        (simulated ? "Demo · " : "") +
        windows[minutes] +
        (recorded
          ? " to " +
            new Date(now * 1000).toLocaleString([], {
              dateStyle: "medium",
              timeStyle: "short",
              hour12: false,
            })
          : "") +
        " · " +
        (direct
          ? "DCGM"
          : count
            ? `<span class="idleFlag">${count} sustained idle ${count === 1 ? "pod" : "pods"}</span>`
            : "No confirmed idle pods");
      const readings = series.filter(isSample);
      const samples = readings.length;
      const stale = samples && (recorded || now - readings.at(-1).ts > 90);
      const focus = document.activeElement;
      const selectedTime =
        focus?.id === "sampleIndex" ? focus.sampleTime : undefined;
      const pager = focus?.parentElement?.id;
      const pageControl =
        pager === "hoursPager" || pager === "reservationsPager"
          ? [...focus.parentElement.children].indexOf(focus)
          : -1;
      body.innerHTML = samples
        ? `
        <div id="trends" class="${direct ? "telemetry" : ""}"></div>
        <p class="historyNote"><span class="historyGapKey" aria-hidden="true"></span> Shaded bands indicate missing readings. Metric counts show GPUs with a reading.</p>
        <div class="scrub"><label for="sampleIndex">Reading at <b><time id="sampleTime"></time></b></label><input id="sampleIndex" type="range" min="0" step="1"><span>${samples} ${samples === 1 ? "sample" : "samples"}</span>${csvButton("readingsCsv", "readings")}</div>
        ${
          direct
            ? ""
            : `
        <div class="historyHeading"><h3>GPU-hours by submitter <small>Last ${windows[minutes]}</small></h3><nav id="hoursPager" class="pager" aria-label="GPU-hours by submitter" hidden></nav>${csvButton("hoursCsv", "GPU-hours")}</div><div id="hours"></div>
        <div class="historyHeading"><h3>${stale ? "Last recorded" : "Current"} reservations <small>${stale && !recorded ? "No recent sample" : "Last 15 min"}</small></h3><nav id="reservationsPager" class="pager" aria-label="Reservations" hidden></nav>${csvButton("reservationsCsv", "reservations")}</div><div id="reservations"></div>
        ${idle.length ? '<p class="historyNote">A minute is covered when a sample has verified utilization for every reserved GPU. Multiple samples in the same minute count once.</p>' : ""}
        <p class="historyNote">Sustained idle requires 15 minutes of verified 0% utilization across every reserved GPU. Missing data breaks the streak. Idle GPUs remain reserved.</p>`
        }`
        : '<p class="historyNote">No readings in this window. Leave GPUpeek running to collect samples.</p>';
      if (samples) {
        plot(series, now, readings, selectedTime);
        const timed = readings.map((row) => ({
          time: new Date(row.ts * 1000).toISOString(),
          ...row,
        }));
        const fields = Object.keys(timed[0]).filter(
          (key) => !direct || !["free", "allocated"].includes(key),
        );
        download("readingsCsv", "readings", fields, timed, result);
        if (!direct) {
          download(
            "hoursCsv",
            "gpu-hours",
            ["user", "source", "gpuHours", "idleHours", "skippedHours"],
            users,
            result,
          );
          download(
            "reservationsCsv",
            "reservations",
            [
              "node",
              "pod",
              "user",
              "source",
              "count",
              "durationSec",
              "utilPct",
              "memoryGiB",
              "validSamples",
              "expectedSamples",
              "sustained",
            ],
            idle,
            result,
          );
          pagedTable("hours", users, accounting);
          const sorted = [...idle].sort(
            (a, b) => Number(b.sustained) - Number(a.sustained),
          );
          pagedTable("reservations", sorted, reservations);
        }
        if (selectedTime != null)
          $("sampleIndex").focus({ preventScroll: true });
        if (pageControl >= 0)
          $(pager)?.children[pageControl]?.focus({ preventScroll: true });
      }
    } catch {
      if (token !== request) return;
      $("historyState").textContent = "History unavailable";
      body.innerHTML =
        '<p class="historyNote">Could not read local history. Check the terminal and refresh to retry.</p>';
    } finally {
      clearTimeout(timeout);
      if (token === request) {
        panel.hidden = !visible;
        body.removeAttribute("aria-busy");
      }
    }
  }
  // The inventory reports whether recording is enabled. Avoid even a
  // history request until the user actually opens the panel.
  window.renderHistory = (context, standalone = false, enabled = true) => {
    if (!enabled) {
      if (cluster != null) close();
      panel.hidden = true;
      cluster = undefined;
      return;
    }
    if (cluster !== context || direct !== standalone) {
      if (cluster != null) close();
      cluster = context;
      direct = standalone;
      pages.delete("hours");
      pages.delete("reservations");
      shell();
    }
    panel.hidden = false;
    if ($("historyView").open) return load();
  };
})();
