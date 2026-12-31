(() => {
  const states = {
    pending: "Awaiting sample",
    fresh: "Current",
    failed: "Failed",
    stale: "Stale",
  };
  const display = (value, unit = "", digits = 0) =>
    Number.isFinite(value)
      ? value.toLocaleString("en", {
          minimumFractionDigits: digits,
          maximumFractionDigits: digits,
        }) + unit
      : "—";
  const ago = (seconds) => {
    if (!Number.isFinite(seconds)) return "—";
    if (seconds < 60) return display(Math.floor(seconds)) + " s ago";
    if (seconds < 3600) return display(Math.floor(seconds / 60)) + " min ago";
    return display(Math.floor(seconds / 3600)) + " hr ago";
  };
  const stamp = (ts) =>
    Number.isFinite(ts)
      ? new Date(ts * 1000).toLocaleString([], {
          dateStyle: "medium",
          timeStyle: "medium",
        })
      : "";
  const time = (ts, text) =>
    Number.isFinite(ts)
      ? `<time datetime="${new Date(ts * 1000).toISOString()}" title="${esc(stamp(ts))}">${esc(text ?? stamp(ts))}</time>`
      : "—";
  const milliseconds = (value) =>
    value >= 1000 ? display(value / 1000, " s", 1) : display(value, " ms");
  const coverage = (count, total) =>
    `${display(count)} / ${display(total)} GPUs`;
  const ratio = (count, total) =>
    Number.isFinite(count) && total > 0
      ? Math.min(100, Math.max(0, (count * 100) / total))
      : 0;
  const stateOf = (row) =>
    row.failed
      ? "failed"
      : row.stale
        ? "stale"
        : Object.hasOwn(states, row.state)
          ? row.state
          : "pending";
  const badge = (row) => {
    const state = stateOf(row);
    return `<span class="fleetBadge ${state}"><i></i>${states[state]}</span>`;
  };
  const gap = (row) =>
    row.telemetryGap && !row.metricsDisabled
      ? `No telemetry for ${display(row.missingRounds)} rounds`
      : "";
  const metricCounts = [
    ["utilCount", "util"],
    ["memoryCount", "VRAM"],
    ["powerCount", "power"],
  ];
  function telemetryFlags(row) {
    if (row.metricsDisabled) return [];
    if (row.telemetryExpired) return ["Telemetry expired"];
    const flags = [];
    if (row.gpuCount > 0 && (Number.isFinite(row.deviceCount) && row.deviceCount < row.gpuCount ||
        metricCounts.some(([key]) => Number.isFinite(row[key]) && row[key] < row.gpuCount)))
      flags.push(row.deviceCount ? "Partial DCGM" : "No DCGM");
    if (row.provisionalGpus > 0) flags.push(display(row.provisionalGpus) + " provisional");
    if (row.xidGpus > 0) flags.push("Xid recorded");
    if (row.eccDbeTotal > 0) flags.push("Double-bit ECC errors");
    return flags;
  }
  const exporterIssues = (row) => {
    const scrape = row.collection?.exporters;
    if (!scrape) return "";
    if (scrape.gatewayFailed) return "Gateway unavailable";
    return [
      [scrape.failed, "failed"],
      [scrape.expired, "timed out"],
      [scrape.skipped, "skipped"],
    ].filter(([count]) => count > 0)
      .map(([count, label]) => display(count) + " " + label).join(" · ");
  };
  const power = (watts) =>
    watts >= 1000 ? display(watts / 1000, " kW", 1) : display(watts, " W");

  function stat(label, glyph, value, total, note, chart = "") {
    return `<div class="fleetStat">
      <div class="statlabel">${icon(glyph, 16)} ${label}</div>
      <div class="kpi">${value}${total ? `<small>/ ${total}</small>` : ""}</div>
      ${chart}<p class="sub">${note}</p>
    </div>`;
  }
  function bar(current, total, second) {
    const first = ratio(current, total);
    const next = Math.min(100 - first, ratio(second, total));
    return `<span class="fleetBar" aria-hidden="true"><i style="width:${first}%"></i>${
      next ? `<i class="allocated" style="width:${next}%"></i>` : ""
    }</span>`;
  }
  function totals(t, current, reportingCount, expired, metricsExpired) {
    const numerical = t.distinct && !expired;
    const clusters = stat(
      "Current contexts", "cluster", display(current),
      display(t.contexts), "Completed within the freshness window",
    );
    const reporting = stat(
      "DCGM reporting", "active", display(reportingCount),
      display(t.contexts), "Contexts with current device readings",
    );
    const details = numerical
      ? stat("Free scheduler GPUs", "chip", display(t.free), display(t.gpuCount),
          `${display(t.allocated)} allocated · current contexts`,
          bar(t.free, t.gpuCount, t.allocated),
        ) +
        stat(
          "Mean GPU utilization", "active", display(metricsExpired ? null : t.utilPct, "%", 1), "",
          metricsExpired ? "Telemetry expired between refreshes" :
            coverage(t.utilCount, t.gpuCount) + " reporting utilization",
        )
      : "";
    update("fleetTotals", clusters + reporting + details);
    $("fleetTotals").className = numerical ? "fleetTotals" : "fleetTotals compact";
    $("fleetPoolNote").hidden = t.distinct;
  }

  const columns = [
    { key: "context", label: "Context", value: (row) => row.name, direction: 1 },
    { key: "sample", label: "Last sample", value: (row) => row.ageSeconds, direction: -1 },
    { key: "scheduler", label: "Scheduler GPUs", value: (row) => row.free, direction: -1 },
    { key: "telemetry", label: "DCGM coverage", value: (row) => row.telemetryExpired ? null : row.deviceCount, direction: -1 },
    { key: "collection", label: "Collection", value: (row) => row.durationMs, direction: -1 },
  ];
  const attention = (row) =>
    stateOf(row) !== "fresh" || !!gap(row) || !!exporterIssues(row) ||
    !!row.unsaved || telemetryFlags(row).length > 0;

  function rowMarkup(row) {
    const state = stateOf(row);
    const hasSnapshot = Number.isFinite(row.lastSuccessAt);
    const available = Number.isFinite(row.free) && Number.isFinite(row.allocated);
    const pool = Number.isSafeInteger(row.pool) ? `Pool ${row.pool + 1}` : "";
    const cached = state !== "fresh" && hasSnapshot;
    const flags = telemetryFlags(row);
    const coverageBreakdown = metricCounts.some(([key]) =>
      Number.isFinite(row[key]) && row[key] !== row.deviceCount,
    ) ? metricCounts.map(([key, label]) => display(row[key]) + " " + label).join(" · ") : "";
    const scheduler = available
      ? `<strong>${display(row.free)} <small>free</small></strong>
         <span class="fleetMeta">${display(row.allocated)} allocated · ${display(row.gpuCount)} total</span>
         ${cached ? '<span class="fleetMeta">Last known capacity</span>' : ""}`
      : `<strong>—</strong><span class="fleetMeta">${hasSnapshot ? "Unavailable" : "No inventory"}</span>`;
    const telemetry = row.metricsDisabled
      ? '<strong>Disabled</strong>'
      : row.telemetryExpired
        ? '<strong class="fleetProblem">Telemetry expired</strong>'
      : hasSnapshot
        ? `<strong>${coverage(row.deviceCount, row.gpuCount)}</strong>
           ${bar(row.deviceCount, row.gpuCount)}
           ${coverageBreakdown ? `<span class="fleetMeta">${coverageBreakdown}</span>` : ""}
           <span class="fleetMeta">${display(row.verifiedGpus)} placement verified</span>
           ${cached ? '<span class="fleetMeta">Last known coverage</span>' : ""}
           ${flags.length ? `<span class="fleetProblem fleetMeta">${flags.join(" · ")}</span>` : ""}`
        : '<strong>—</strong><span class="fleetMeta">No telemetry</span>';
    const collection = row.error
      ? `<strong class="fleetProblem">${esc(row.error)}</strong>`
      : row.inFlight
        ? "<strong>Collecting…</strong>"
        : hasSnapshot
          ? `<strong>${milliseconds(row.durationMs)}</strong><span class="fleetMeta">Collection duration</span>`
          : "<strong>Awaiting collection</strong>";
    return `<tr role="row" class="${state === "fresh" ? "" : "fleetCached"}">
      <th role="rowheader" scope="row">
        <a class="fleetContext" data-index="${row.index}" href="/cluster/${row.index}/">
          <span class="fleetGlyph">${icon("cluster", 16)}</span>
          <span><strong>${esc(row.name)}</strong>${pool ? `<small>${pool}</small>` : ""}</span>
          <span class="fleetOpen" aria-hidden="true">${icon("arrow", 16)}</span>
        </a>
      </th>
      <td role="cell"><span class="fleetMobileLabel">Last sample</span>${badge(row)}<span class="fleetMeta">${time(row.sampledAt, ago(row.ageSeconds))}</span></td>
      <td role="cell"><span class="fleetMobileLabel">Scheduler GPUs</span>${scheduler}</td>
      <td role="cell"><span class="fleetMobileLabel">DCGM coverage</span>${telemetry}</td>
      <td role="cell"><span class="fleetMobileLabel">Collection</span>${collection}${
        [exporterIssues(row), gap(row), row.unsaved ? "History unsaved" : ""].filter(Boolean).map((text) =>
          `<span class="fleetProblem fleetMeta">${text}</span>`,
        ).join("")
      }</td>
    </tr>`;
  }

  window.startFleet = () => {
    let report, heardAt = 0, lastCheck = 0, timer, pending = false;
    let failed = false, locked = false;
    let sortKey = "context", direction = 1;
    const overview = $("fleetOverview");
    const reload = $("reload");
    const interval = $("interval");
    document.title = "GPUpeek · Fleet overview";
    $("pageTitle").textContent = "Fleet overview";
    $("specs").textContent = "Kubernetes inventory and device telemetry by context";
    $("loading").textContent = "Reading fleet status…";
    update("cluster", icon("cluster", 16) + "<span>Fleet</span>");
    overview.innerHTML = `
      <section id="fleetTotals" class="fleetTotals" aria-label="Fleet totals"></section>
      <p class="fleetPoolNote" id="fleetPoolNote" hidden>${icon("info", 17)}
        GPU totals are shown per context because some contexts may share devices.</p>
      <section class="panel fleetTablePanel" aria-labelledby="fleetTableTitle">
        <div class="fleetToolbar">
          <div><h2 id="fleetTableTitle">Cluster contexts</h2><p id="fleetCount" class="sub"></p></div>
          <div class="fleetFilters">
            <label class="fleetSearch">${icon("search", 16)}<span class="spoken">Search contexts</span>
              <input id="fleetSearch" type="search" placeholder="Search contexts" autocomplete="off"></label>
            <select id="fleetFilter" aria-label="Collection status">
              <option value="all">All statuses</option>
              <option value="attention">Needs attention</option>
              <option value="fresh">Current</option>
              <option value="pending">Awaiting sample</option>
              <option value="failed">Failed</option>
              <option value="stale">Stale</option>
            </select>
            <select id="fleetSort" aria-label="Sort contexts">
              ${columns.flatMap(({ key, label }) => [
                `<option value="${key}:1">${label} ↑</option>`,
                `<option value="${key}:-1">${label} ↓</option>`,
              ]).join("")}
            </select>
          </div>
        </div>
        <table class="fleetTable" role="table" aria-labelledby="fleetTableTitle">
          <thead role="rowgroup"><tr role="row">${columns.map(({ key, label }) =>
            `<th role="columnheader" scope="col" id="fleetHead${key}"><button type="button" id="fleetSort${key}">${label}${icon("sort", 14)}</button></th>`,
          ).join("")}</tr></thead>
          <tbody role="rowgroup" id="fleetRows"></tbody>
        </table>
        <p id="fleetEmpty" class="fleetEmpty" hidden></p>
        <div class="fleetTableFooter">
          <p>Scheduler counts use Kubernetes reservations. DCGM coverage is based on current device readings.</p>
          <nav id="fleetRowsPager" class="pager" aria-label="Cluster contexts" hidden></nav>
        </div>
      </section>`;
    const search = $("fleetSearch");
    const filter = $("fleetFilter");
    const sort = $("fleetSort");

    function draw() {
      if (!report) return;
      const elapsed = Math.floor(Math.max(0, Date.now() - heardAt) / 1000);
      const staleAt = collectionCadence(report.interval) * 2;
      const query = search.value.trim().toLowerCase();
      const last = document.activeElement?.dataset?.index;
      let metricsExpired = false;
      const rows = report.rows.flatMap((row) => {
        if (!Number.isSafeInteger(row.index) || row.index < 0 || typeof row.name !== "string") return [];
        const age = row.ageSeconds == null ? null : row.ageSeconds + elapsed;
        const stale = stateOf(row) === "fresh" && (failed || age >= staleAt);
        const sampledAt = row.ageSeconds == null ? null : report.now - row.ageSeconds;
        const telemetryExpired = row.telemetryExpired || expiresBy(row, report.now + elapsed);
        if (telemetryExpired && !row.telemetryExpired && !stale && stateOf(row) === "fresh")
          metricsExpired = true;
        const current = expireSupplemental(row, report.now + elapsed);
        return [{ ...current, ageSeconds: age, sampledAt, stale: row.stale || stale, telemetryExpired }];
      });
      // Once a cached row expires, its server-calculated sums are no longer current.
      const current = rows.filter((row) => stateOf(row) === "fresh");
      const reporting = current.filter((row) =>
        !row.telemetryExpired && (row.utilCount || row.memoryCount || row.powerCount),
      ).length;
      const expired = current.length !== report.totals.fresh || failed;
      totals(report.totals, current.length, reporting, expired, metricsExpired);
      const matching = rows.filter((row) =>
        row.name.toLowerCase().includes(query) &&
        (filter.value === "all" ||
          (filter.value === "attention" ? attention(row) : stateOf(row) === filter.value)),
      );
      const { value } = columns.find(({ key }) => key === sortKey);
      matching.sort((a, b) => {
        const first = value(a), second = value(b);
        if (first == null || second == null)
          return Number(first == null) - Number(second == null);
        const order = typeof first === "string" ? first.localeCompare(second) : first - second;
        return direction * order || a.name.localeCompare(b.name);
      });
      $("fleetCount").textContent =
        `${display(matching.length)} of ${display(rows.length)} contexts · ${display(rows.filter(attention).length)} need attention`;
      const visible = pageRows("fleetRows", matching, draw);
      update("fleetRows", visible.map(rowMarkup).join(""));
      if (last != null && Number.isSafeInteger(Number(last)))
        $("fleetRows").querySelector(`[data-index="${Number(last)}"]`)?.focus({ preventScroll: true });
      $("fleetEmpty").hidden = !!matching.length;
      $("fleetEmpty").textContent = rows.length ? "No contexts match these filters." : "No contexts configured.";
    }
    function selectSort(key, order) {
      sortKey = key;
      direction = order;
      sort.value = `${key}:${order}`;
      for (const column of columns) {
        const header = $("fleetHead" + column.key);
        if (column.key === key) header.setAttribute("aria-sort", order === 1 ? "ascending" : "descending");
        else header.removeAttribute("aria-sort");
      }
      pages.delete("fleetRows");
      draw();
    }
    for (const column of columns)
      $("fleetSort" + column.key).onclick = () => selectSort(
        column.key, sortKey === column.key ? -direction : column.direction,
      );
    selectSort(sortKey, direction);
    sort.onchange = () => {
      const [key, order] = sort.value.split(":");
      selectSort(key, Number(order));
    };
    search.oninput = filter.onchange = () => {
      pages.delete("fleetRows");
      draw();
    };

    function schedule() {
      clearTimeout(timer);
      const seconds = dashboardInterval();
      if (!seconds || document.hidden) return;
      // Staggering can leave the table empty for most of its first minute.
      // Poll only the summary cache until every context has had a first attempt.
      const warming = !refreshChosen && !failed && report?.rows.some((row) => row.state === "pending");
      const period = warming ? 5000 : seconds * 1000;
      timer = setTimeout(refresh, Math.max(1000, lastCheck + period - Date.now()));
    }

    async function refresh(byUser) {
      if (pending) return;
      pending = true;
      lastCheck = Date.now();
      clearTimeout(timer);
      reload.setAttribute("aria-disabled", "true");
      reload.innerHTML = icon("reload", 16) + "Checking";
      try {
        const response = await fetch("/fleet", {
          cache: "no-store",
          headers: withKey(),
          signal: AbortSignal.timeout(30000),
        });
        locked = response.status === 401;
        if (!response.ok) throw Error();
        const next = await response.json();
        if (next.version !== 1 || !Array.isArray(next.rows) || !next.totals) throw Error();
        report = next;
        heardAt = Date.now();
        failed = false;
        followCollectionCadence(next.interval);
        const description = next.demo
          ? "Demo fleet · Synthetic Kubernetes and NVIDIA DCGM readings"
          : "Kubernetes inventory and device telemetry by context";
        const cadence = collectionCadence(next.interval);
        $("specs").textContent = description + (cadence < 60 ? " · Samples " + cadenceText(cadence) : "");
        $("sync").className = "status";
        update("sync", "<i></i> Fleet checked " + esc(new Date(heardAt).toLocaleTimeString([], {
          hour: "2-digit",
          minute: "2-digit",
        })));
        $("alert").textContent = "";
        $("loading").hidden = true;
        overview.hidden = false;
        if (byUser) $("said").textContent = "Fleet status updated.";
      } catch {
        failed = true;
        $("sync").className = "status stale";
        update("sync", "<i></i> Fleet unavailable");
        const message = locked
          ? "This dashboard is private. Open the full address GPUpeek printed in its terminal."
          : "GPUpeek could not read fleet status. Select Refresh to try again.";
        $("alert").textContent = report && !locked
          ? "Fleet refresh failed. Showing the last cached context summaries."
          : message;
        $("loading").hidden = true;
      } finally {
        pending = false;
        reload.removeAttribute("aria-disabled");
        reload.innerHTML = icon("reload", 16) + "Refresh";
        draw();
        schedule();
      }
    }
    reload.onclick = refresh;
    interval.onchange = () => {
      rememberRefreshChoice();
      schedule();
    };
    document.addEventListener("visibilitychange", () => {
      if (document.hidden) clearTimeout(timer);
      else {
        draw();
        const seconds = dashboardInterval();
        if (seconds && Date.now() - lastCheck >= seconds * 1000) refresh();
        else schedule();
      }
    });
    setInterval(() => {
      if (!document.hidden) draw();
    }, 15000);
    globalThis.addEventListener?.("hashchange", () => takeKey() && refresh());
    $("sync").textContent = "Connecting…";
    refresh();
  };

  function metric(label, value, count, total) {
    return `<div><dt>${label}</dt><dd>${value}</dd><dd class="fleetMeta">${coverage(count, total)}</dd></div>`;
  }
  function collectionField(label, value) {
    return `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  }
  const performanceFields = [
    ["tensorUtil", "Mean tensor activity", 100, "%", 1],
    ["dramUtil", "Mean DRAM activity", 100, "%", 1],
    ["engineUtil", "Mean graphics engine activity", 100, "%", 1],
    ["memoryUtil", "Mean memory I/O utilization", 100, "%", 1],
    ["encoderUtil", "Mean encoder utilization", 100, "%", 1],
    ["decoderUtil", "Mean decoder utilization", 100, "%", 1],
    ["smClockHz", "Mean SM clock", 1e-6, " MHz", 1],
    ["memoryClockHz", "Mean memory clock", 1e-6, " MHz", 1],
    ["memoryTempC", "Peak memory temperature", 1, " °C", 1],
    ["pcieRx", "PCIe receive throughput", 1e-6, " MB/s", 1],
    ["pcieTx", "PCIe transmit throughput", 1e-6, " MB/s", 1],
    ["energyJoules", "Cumulative energy", 1, " J", 1],
    ["pcieReplays", "Cumulative PCIe replays"],
    ["correctableRows", "Correctable row remaps"],
    ["uncorrectableRows", "Uncorrectable row remaps"],
    ["remapFailed", "GPUs with a failed row remap"],
  ];
  function performanceHealth(row, readingScope) {
    if (!row.performance) return "";
    const metrics = performanceFields.flatMap(([key, label, factor = 1, unit = "", digits = 0]) => {
      const observed = row.performance[key];
      if (!Number.isFinite(observed?.count) || observed.count <= 0 ||
          !Number.isFinite(observed.value)) return [];
      return metric(label, display(observed.value * factor, unit, digits), observed.count, row.gpuCount);
    });
    if (!metrics.length) return "";
    return `<details class="fleetHealthGroup fleetPerformance" id="devicePerformance">
      <summary id="devicePerformanceSummary"><strong>Additional device metrics${readingScope}</strong>${icon("arrow", 17)}</summary>
      <dl class="fleetHealthMetrics">${metrics.join("")}</dl>
    </details>`;
  }
  let performanceOpen = false;
  function updateHealth(id, html) {
    const previous = $("devicePerformance");
    const summaryFocused = previous && $("devicePerformanceSummary") === document.activeElement;
    if (previous) performanceOpen = previous.open;
    update(id, html);
    const disclosure = $("devicePerformance");
    if (!disclosure) return;
    disclosure.open = performanceOpen;
    if (summaryFocused && previous !== disclosure)
      $("devicePerformanceSummary").focus({ preventScroll: true });
  }
  function cadenceField(row) {
    return validCollectionCadence(row.interval)
      ? collectionField("Collection cadence", cadenceText(row.interval))
      : "";
  }
  function backgroundWatch(row, recorded = false) {
    const watch = row.collection?.backgroundWatch;
    if (!watch) return "";
    const label = recorded ? "Background watch totals at capture" : "Background watch totals";
    const reasons = {
      slotBusy: "renewal workers busy", listError: "list failed", watchError: "watch failed",
      sourceInvalid: "old stream invalid", earlyExit: "replacement closed early",
      conflict: "conflicting updates", timerError: "timer failed",
    };
    const breakdown = ["nodes", "pods"].flatMap(resource =>
      Object.entries(reasons).flatMap(([code, title]) => {
        const n = watch.failureReasons?.[resource]?.[code];
        if (!Number.isSafeInteger(n) || n <= 0) return [];
        return [`<li>${resource === "nodes" ? "Nodes" : "Pods"} · ${title} · ${display(n)}</li>`];
      })
    );
    return `<p class="sub">${label} · ${countLabel(watch.lists, "list")} · ${countLabel(watch.renewals, "renewal")} · ${countLabel(watch.failures, "failure")}</p>
      ${breakdown.length ? `<ul class="sub" aria-label="Watch renewal failures">${breakdown.join("")}</ul>` : ""}`;
  }
  function expiresBy(row, now) {
    return Number.isFinite(row.telemetryExpiresAt) && now >= row.telemetryExpiresAt;
  }
  const supplementalFields = {
    xid: ["xidCount", "xidGpus"],
    eccSbe: ["eccSbeCount", "eccSbeTotal"],
    eccDbe: ["eccDbeCount", "eccDbeTotal"],
    powerThrottleSeconds: ["powerThrottleCount", "powerThrottleSeconds"],
    thermalThrottleSeconds: ["thermalThrottleCount", "thermalThrottleSeconds"],
  };
  // Always start from the last response. Repeated redraws must not reduce
  // coverage twice or change a saved reading.
  function expireSupplemental(row, now, track = false) {
    if (!row.supplementalExpiresAt) return row;
    function expired(end) {
      if (!Number.isFinite(end)) return false;
      if (end <= now) return true;
      if (track) sampleDeadline = Math.min(sampleDeadline, end * 1000 + clockOffset);
      return false;
    }
    const current = { ...row };
    for (const [field, end] of Object.entries(row.supplementalExpiresAt)) {
      if (!expired(end)) continue;
      if (Object.hasOwn(supplementalFields, field)) {
        const [count, value] = supplementalFields[field];
        current[count] = 0;
        current[value] = null;
      } else if (row.performance && Object.hasOwn(row.performance, field)) {
        if (current.performance === row.performance) current.performance = { ...row.performance };
        delete current.performance[field];
      }
    }
    if (row.deviceExpiries)
      current.deviceCount = Math.max(0, row.deviceCount - row.deviceExpiries.filter(expired).length);
    return current;
  }
  function timedHealth(row) {
    const now = Date.now() - clockOffset;
    if (row.telemetryExpired || expiresBy(row, now / 1000))
      return { ...row, telemetryExpired: true };
    if (Number.isFinite(row.telemetryExpiresAt))
      sampleDeadline = Math.min(sampleDeadline, row.telemetryExpiresAt * 1000 + clockOffset);
    return expireSupplemental(row, now / 1000, true);
  }
  function telemetryTiming(row) {
    return [
      ["Oldest source timestamp", row.oldestSampleAt],
      ["Last exporter receipt", row.lastReadAt],
    ].filter(([, ts]) => Number.isFinite(ts)).map(([label, ts]) =>
      collectionField(label, time(ts)),
    ).join("");
  }

  function exporterHealth(row, readingScope = "") {
    const scrape = row.collection?.exporters;
    return scrape ? `<section class="fleetHealthGroup">
      <h3>Exporter reads${readingScope}</h3>
      <p class="sub">${display(scrape.withDevices)} of ${display(scrape.targets)} returned devices${exporterIssues(row) ? " · " + exporterIssues(row) : ""}</p>
      <dl class="fleetHealthList">
        ${Number.isFinite(scrape.gatewayMs) ? collectionField("Gateway setup", milliseconds(scrape.gatewayMs)) : ""}
        ${collectionField("First device", milliseconds(scrape.firstDeviceMs))}
        ${collectionField("Scrape budget", milliseconds(scrape.budgetMs))}
        ${collectionField("Mean worker time", milliseconds(scrape.meanReadMs))}
        ${collectionField("P95 worker time", milliseconds(scrape.p95ReadMs))}
        ${collectionField("Latest worker start", milliseconds(scrape.maxStartDelayMs))}
      </dl>
    </section>` : "";
  }
  function telemetryHealth(row, { readingScope = "", standalone = false } = {}) {
    if (row.metricsDisabled)
      return '<p class="fleetHealthGroup sub">Device telemetry is disabled.</p>';
    if (row.telemetryExpired)
      return '<p class="fleetHealthGroup fleetProblem">Telemetry expired. Waiting for new device readings.</p>';
    const total = row.gpuCount;
    return `<section class="fleetHealthGroup">
      <h3>Device telemetry${readingScope}</h3>
      ${row.provisionalGpus > 0 ? `<p class="sub">Readings withheld during pod startup on ${display(row.provisionalGpus)} of ${display(total)} GPUs.</p>` : ""}
      <dl class="fleetHealthMetrics">
        ${metric("Devices reporting", display(row.deviceCount), row.deviceCount, total)}
        ${standalone ? "" : metric("Placement verified", display(row.verifiedGpus), row.verifiedGpus, total)}
        ${metric("Mean utilization", display(row.utilPct, "%", 1), row.utilCount, total)}
        ${metric("VRAM used", display(row.memoryPct, "%", 1), row.memoryCount, total)}
        ${metric("Board power", power(row.powerW), row.powerCount, total)}
        ${metric("Peak temperature", display(row.maxTempC, " °C"), row.temperatureCount, total)}
        ${metric("NVLink throughput", display(Number.isFinite(row.nvlinkBytesPerSecond) ? row.nvlinkBytesPerSecond / 1e9 : null, " GB/s", 1), row.nvlinkCount, total)}
        ${metric("Power per active GPU", display(row.wattsPerActiveGpu, " W", 1), row.activePowerCount, row.activeGpus)}
      </dl>
    </section>
    <section class="fleetHealthGroup">
      <h3>Device health${readingScope}</h3>
      <dl class="fleetHealthMetrics">
        ${metric("GPUs with recorded Xid", display(row.xidGpus), row.xidCount, total)}
        ${metric("Volatile ECC single-bit errors", display(row.eccSbeTotal), row.eccSbeCount, total)}
        ${metric("Volatile ECC double-bit errors", display(row.eccDbeTotal), row.eccDbeCount, total)}
        ${metric("Power throttling", display(row.powerThrottleSeconds, " s"), row.powerThrottleCount, total)}
        ${metric("Thermal throttling", display(row.thermalThrottleSeconds, " s"), row.thermalThrottleCount, total)}
      </dl>
      <p class="sub">Throttling totals are cumulative. A dash indicates a metric that supplied no reading.</p>
    </section>${performanceHealth(row, readingScope)}`;
  }

  window.renderFleetHealth = (row, cached) => {
    if (!row) return;
    row = timedHealth(row);
    const panel = $("fleetHealth");
    const current = cached && !row.failed ? { ...row, stale: true } : row;
    const readingScope = stateOf(current) === "fresh" ? "" : " in the last sample";
    const detail = `<section class="fleetHealthGroup">
      <h3>Collection</h3>
      <dl class="fleetHealthList">
        ${collectionField("Last completed", time(row.lastSuccessAt))}
        ${cadenceField(row)}
        ${collectionField("Scheduled to complete", milliseconds(row.scheduledToCompleteMs))}
        ${collectionField("Start delay", milliseconds(row.lagMs))}
        ${collectionField("Collection duration", milliseconds(row.durationMs))}
        ${Number.isFinite(row.attempts) ? collectionField("Completed attempts", display(row.attempts)) : ""}
        ${Number.isFinite(row.missedSlots) ? collectionField("Missed starts", display(row.missedSlots)) : ""}
        ${Number.isFinite(row.overruns) ? collectionField("Collection overruns", display(row.overruns)) : ""}
        ${Number.isFinite(row.collection?.commitMs) ? collectionField("History write", milliseconds(row.collection.commitMs)) : ""}
        ${Number.isFinite(row.collection?.inventoryMs)
          ? collectionField("Kubernetes inventory", milliseconds(row.collection.inventoryMs))
          : ""}
        ${collectionField("Consecutive failures", display(row.consecutiveFailures))}
        ${collectionField("Last telemetry round", time(row.lastTelemetryAt))}
        ${telemetryTiming(row)}
      </dl>
      ${backgroundWatch(row)}
      ${row.inFlight ? '<p class="sub">Collection is running.</p>' : ""}
      ${row.error ? `<p class="fleetProblem fleetHealthMessage">${esc(row.error)}</p>` : ""}
      ${gap(row) ? `<p class="fleetProblem fleetHealthMessage">${gap(row)}.</p>` : ""}
    </section>`;
    const telemetry = Number.isFinite(row.lastSuccessAt)
      ? telemetryHealth(row, { readingScope })
      : "";
    panel.className = "panel";
    panel.hidden = false;
    updateHealth("fleetHealth", `<div class="fleetHealthHeading"><h2 id="fleetHealthTitle">Collection health</h2>${badge(current)}</div>${detail}${exporterHealth(row, readingScope)}${telemetry}`);
  };

  window.renderSampleHealth = (snapshot, cached) => {
    const panel = $("sampleHealth");
    panel.hidden = !snapshot.health || !!snapshot.partial;
    if (panel.hidden) return;
    const { standalone, recorded } = snapshot;
    const row = recorded ? snapshot.health : timedHealth(snapshot.health);
    const label = recorded ? "Saved sample" : cached ? "Previous sample" : "Sample time";
    const caption = recorded || cached
      ? label
      : row.metricsDisabled
        ? "Telemetry disabled"
        : row.telemetryExpired
          ? "Telemetry expired"
          : coverage(row.deviceCount, row.gpuCount) + " reporting";
    const detail = `<section class="fleetHealthGroup">
      <h3>Collection</h3>
      <dl class="fleetHealthList">
        ${collectionField(label, time(Date.parse(snapshot.time) / 1000))}
        ${recorded ? "" : cadenceField(row)}
        ${Number.isFinite(row.collection?.commitMs) ? collectionField("History write", milliseconds(row.collection.commitMs)) : ""}
        ${!standalone && Number.isFinite(row.collection?.inventoryMs)
          ? collectionField("Kubernetes inventory", milliseconds(row.collection.inventoryMs))
          : ""}
        ${telemetryTiming(row)}
      </dl>
      ${standalone ? "" : backgroundWatch(row, recorded)}
    </section>`;
    update("sampleHealthState", caption + icon("arrow", 17));
    updateHealth("sampleHealthBody", detail + exporterHealth(row) + telemetryHealth(row, { standalone }));
  };
})();
