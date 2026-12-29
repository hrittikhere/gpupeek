/* Compare devices within one pod. Render at most one comparison, even on large clusters. */
(() => {
  const panel = document.getElementById("diagnostics");
  let selected = "",
    previous;
  const key = (row) => JSON.stringify([row.node, row.pod]);
  const unit = (value, label, factor = 1, digits = 0) =>
    Number.isFinite(value) ? (value / factor).toFixed(digits) + label : "—";

  function deviceRow(d, highlight) {
    const pct = Math.round(d.util * 100);
    return `<tr${highlight ? ' class="low"' : ""}>
      <th scope="row">GPU ${Number(d.id)}</th>
      <td data-field="Utilization"><div class="diag-meter"><span><i style="width:${pct}%"></i></span>${pct}%</div></td>
      <td data-field="VRAM used">${unit(d.used, " GiB", 2 ** 30, 1)}</td>
      <td data-field="Power">${unit(d.watts, " W")}</td>
      <td data-field="Temp.">${unit(d.temperature, " °C")}</td>
      <td data-field="NVLink">${unit(d.nvlink, " GB/s", 1e9, 1)}</td>
    </tr>`;
  }

  window.renderDiagnostics = (data) => {
    const stats = data.diagnostics;
    if (!stats || data.partial || error || outOfDate()) {
      panel.hidden = true;
      previous = null;
      return;
    }
    if (previous?.stats === stats && Date.now() < previous.next) return;
    const expired = new Set();
    let next = Infinity;
    for (const n of data.nodes) {
      for (const d of n.devices) {
        if (!d.pod || d.sampleAt == null) continue;
        if (sampleExpired(d)) expired.add(JSON.stringify([n.name, d.pod]));
        else next = Math.min(next, clockOffset + d.sampleAt * 1000 + 90000);
      }
    }
    const groups = stats.groups.filter((g) => !expired.has(key(g)));
    const skipped = stats.skipped + stats.groups.length - groups.length;
    previous = { stats, next };
    const open = panel.querySelector("details")?.open;
    const oldFocus = panel.contains(document.activeElement)
      ? document.activeElement.id
      : "";
    const count = groups.filter((g) => g.persistent).length;
    const badge = count
      ? `<span class="diag-flag">${countLabel(count, "persistent gap")}</span>`
      : "";
    const caption =
      countLabel(groups.length, "multi-GPU pod") +
      " compared" +
      (skipped ? " · " + skipped + " skipped" : "");
    panel.innerHTML = `<details class="panel"${open ? " open" : ""}>
      <summary id="diagSummary"><strong>GPU performance</strong>${badge}<span class="diag-coverage">${caption}</span>${icon("arrow")}</summary>
      <div id="diagBody"></div></details>`;
    panel.hidden = !groups.length && !skipped && !data.standalone;
    if (panel.hidden) return;
    const details = panel.querySelector("details");
    const body = $("diagBody");
    let index = Math.max(
      0,
      groups.findIndex((g) => key(g) === selected),
    );

    function render() {
      if (!groups.length) {
        body.innerHTML =
          "<p>Comparisons need at least two GPUs on one node with fresh utilization readings and matching pod " +
          (data.standalone
            ? "labels from the exporter."
            : "assignments confirmed by Kubernetes and DCGM.") +
          "</p>";
        return;
      }
      const g = groups[index];
      selected = key(g);
      const n = data.nodes.find((n) => n.name === g.node);
      const devices = n?.devices.filter((d) => d.pod === g.pod) || [];
      if (devices.length < 2 || n.cachedAt != null) {
        body.textContent = "Waiting for a fresh device mapping.";
        return;
      }
      const low = devices.find((d) => d.id === g.low);
      const below = g.candidate
        ? `GPU ${Number(g.low)} is ${g.gapPct} percentage points below its peers`
        : g.gapPct
          ? `The lowest GPU is ${g.gapPct} percentage points below its peers`
          : "All GPUs have the same utilization";
      const outcome = g.persistent
        ? "Persistent gap"
        : g.candidate
          ? "Current gap"
          : "Current comparison";
      const observation =
        g.candidate && g.identified
          ? ` · ${countLabel(g.readings, "consecutive reading")}`
          : "";
      const note = data.standalone
        ? g.identified
          ? "Grouped by exporter pod UID. "
          : "Grouped by exporter labels. Without a pod UID only the current comparison is shown. "
        : "";
      body.innerHTML = `<div class="diag-title">
        <div><b>${esc(g.pod)}</b> <span>on ${esc(g.node)}</span></div>
        <div class="diag-controls">${
          groups.length > 1
            ? `<button id="diagPrev" aria-label="Previous pod" ${!index ? "disabled" : ""}>←</button>
        <span>${index + 1} of ${groups.length}</span>
        <button id="diagNext" aria-label="Next pod" ${index === groups.length - 1 ? "disabled" : ""}>→</button>`
            : ""
        }</div></div>
        <div class="diag-message${g.candidate ? " attention" : ""}" role="status"><strong>${outcome}</strong>
        <span>${below} · ${Math.round(low.util * 100)}% vs. ${g.peerPct}% median${observation}</span></div>
        <table aria-label="GPU comparison"><thead><tr><th>Device</th><th>Utilization</th>
        <th>VRAM used</th><th>Power</th><th>Temp.</th><th>NVLink</th></tr></thead>
        <tbody>${devices.map((d) => deviceRow(d, g.candidate && d.id === g.low)).join("")}</tbody></table>
        <p>${note}A persistent gap means the same GPU trails the median of its peers by at least 30 points for three readings, with peers at 50% utilization or higher. Work can be uneven by design.</p>`;
      for (const [id, delta] of [
        ["diagPrev", -1],
        ["diagNext", 1],
      ]) {
        const button = $(id);
        if (button)
          button.onclick = () => {
            index += delta;
            render();
            const target = $(id).disabled
              ? $(delta === 1 ? "diagPrev" : "diagNext")
              : $(id);
            target.focus({ preventScroll: true });
          };
      }
    }
    details.ontoggle = () => {
      if (details.open) render();
      else body.replaceChildren();
    };
    if (open) render();
    if (oldFocus) $(oldFocus)?.focus({ preventScroll: true });
  };
})();
