import {
  $, api, badge, bytes, dash, duration, el, inTime, now, number, percent, poll, progress, table, when,
} from "/static/common.js";

const NS = "http://www.w3.org/2000/svg";
const W = 800, H = 200, LEFT = 40, RIGHT = 792, TOP = 12, BASE = 172;
let stats = null;
let range = "hourly";
let showTable = false;

// --- Charts ---------------------------------------------------------------------------------

function svg(tag, attributes, text) {
  const node = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  if (text !== undefined) node.textContent = text;
  return node;
}

function niceMax(value) {
  if (value <= 4) return 4;
  const power = 10 ** Math.floor(Math.log10(value));
  return [1, 2, 2.5, 5, 10].map((step) => step * power).find((candidate) => candidate >= value);
}

// Bar with a 4px rounded top, anchored on its base.
function bar(x, width, y, height, className) {
  const r = Math.min(4, width / 2, height);
  const d = `M${x},${y + height}v${r - height}q0,${-r} ${r},${-r}h${width - 2 * r}q${r},0 ${r},${r}v${height - r}z`;
  return svg("path", { d, class: className });
}

const bucketName = (start) => (range === "hourly"
  ? `${new Date(start * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}–${new Date((start + 3600) * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`
  : new Date(start * 1000).toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" }));
const axisName = (start) => (range === "hourly"
  ? new Date(start * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
  : new Date(start * 1000).toLocaleDateString([], { month: "short", day: "numeric" }));

// Stacked columns, one per time bucket. series: [{key, label, className}].
function barChart(target, buckets, series, extra) {
  const max = niceMax(Math.max(0, ...buckets.map((b) => series.reduce((sum, s) => sum + b[s.key], 0))));
  const root = svg("svg", { viewBox: `0 0 ${W} ${H}`, role: "img",
    "aria-label": `${series.map((s) => s.label).join(" and ")}, ${range === "hourly" ? "per hour" : "per day"}` });
  for (const fraction of [0, 0.5, 1]) {
    const y = BASE - fraction * (BASE - TOP);
    root.append(svg("line", { x1: LEFT, x2: RIGHT, y1: y, y2: y, class: "grid" }),
      svg("text", { x: LEFT - 6, y: y + 4, "text-anchor": "end" }, String(max * fraction)));
  }
  const slot = (RIGHT - LEFT) / buckets.length;
  const width = Math.min(22, slot - 4);
  const tip = el("div", { class: "tooltip", hidden: true });
  buckets.forEach((bucket, index) => {
    const x = LEFT + index * slot + (slot - width) / 2;
    let y = BASE;
    for (const s of series) {
      const value = bucket[s.key];
      if (!value) continue;
      const height = Math.max(2, (value / max) * (BASE - TOP));
      y -= height;
      root.append(bar(x, width, y, height, s.className));
      y -= 2;  // surface gap between stacked segments
    }
    const hit = svg("rect", { x: LEFT + index * slot, y: TOP, width: slot, height: BASE - TOP, class: "hit", tabindex: "0" });
    const showTip = () => {
      tip.replaceChildren(el("div", { class: "muted" }, bucketName(bucket.start)),
        ...series.map((s) => el("div", {}, el("strong", {}, number(bucket[s.key])), ` ${s.label.toLowerCase()}`)),
        ...(extra ? extra(bucket) : []).map((line) => el("div", { class: "muted" }, line)));
      tip.hidden = false;
      const box = target.getBoundingClientRect();
      const center = ((LEFT + (index + 0.5) * slot) / W) * box.width;
      tip.style.left = `${Math.min(Math.max(center - 70, 0), box.width - 160)}px`;
      tip.style.top = "0px";
    };
    hit.addEventListener("pointerenter", showTip);
    hit.addEventListener("focus", showTip);
    hit.addEventListener("pointerleave", () => { tip.hidden = true; });
    hit.addEventListener("blur", () => { tip.hidden = true; });
    root.append(hit);
  });
  const ticks = [0, Math.floor(buckets.length / 2), buckets.length - 1];
  for (const index of ticks) {
    root.append(svg("text", { x: LEFT + (index + 0.5) * slot, y: 192, "text-anchor": "middle" }, axisName(buckets[index].start)));
  }
  target.replaceChildren(root, tip);
}

let drawnActivity = "";

function drawActivity() {
  const buckets = stats[range];
  const key = JSON.stringify([range, showTable, buckets]);
  if (key === drawnActivity) return;  // redrawing would close an open tooltip
  drawnActivity = key;
  barChart($("#chart-uploads"), buckets, [{ key: "uploads", label: "Documents", className: "s1" }],
    (b) => [`${number(b.pages)} page(s)`]);
  barChart($("#chart-extractions"), buckets, [
    { key: "done", label: "Done", className: "s1" }, { key: "failed", label: "Failed", className: "s2" }],
  (b) => (b.seconds ? [`average ${duration(b.seconds)} each`] : []));
  $("#activity-table").replaceChildren(table(
    [range === "hourly" ? "Hour" : "Day", "Documents", "Pages", "Extractions done", "Failed", "Average time"],
    [...buckets].reverse().map((b) => [bucketName(b.start), number(b.uploads), number(b.pages), number(b.done),
      number(b.failed), b.seconds ? duration(b.seconds) : dash]), { numeric: [1, 2, 3, 4, 5] }));
  $("#charts").hidden = showTable;
  $("#activity-table").hidden = !showTable;
  $("#as-table").textContent = showTable ? "Show as charts" : "Show as a table";
  $("#range-hourly").setAttribute("aria-selected", String(range === "hourly"));
  $("#range-daily").setAttribute("aria-selected", String(range === "daily"));
}

// --- Sections -------------------------------------------------------------------------------

function tile(name, value, note) {
  return el("div", { class: "card" }, el("span", { class: "muted" }, name), el("strong", {}, value),
    note ? el("span", { class: "muted" }, note) : null);
}

function drawTiles() {
  const t = stats.tiles;
  const drain = t.drain_seconds;
  $("#tiles").replaceChildren(
    tile("Documents", number(t.documents), `${number(t.documents_24h)} in the last 24 h`),
    tile("Pages read", number(t.pages), `${number(t.pages_24h)} in the last 24 h`),
    tile("Reading time per page", t.seconds_per_page ? duration(t.seconds_per_page) : dash, "last 7 days"),
    tile("OCR confidence", percent(t.confidence_24h ?? t.confidence, 1), t.confidence_24h !== null ? "last 24 h" : "all time"),
    tile("Extractions, 24 h", number(t.extracted_24h), `${number(t.extract_failed_24h)} failed`),
    tile("Extraction success, 24 h", percent(t.success_24h), "done ÷ (done + failed)"),
    tile("Waiting now", number(t.waiting), `${number(t.running)} running`),
    tile("Oldest wait", t.oldest_wait !== null ? duration(t.oldest_wait) : dash),
    tile("Queue empty", drain ? (Math.max(drain.ocr, drain.extract) ? inTime(now() + Math.max(drain.ocr, drain.extract)) : "now") : "paused"),
    tile("Needs review", number(t.to_review), `${number(t.with_warnings)} with warnings`),
    tile("Failed documents", number(t.failed_documents)),
    tile("Stored", bytes(t.bytes), "uploaded files"),
  );
}

function drawHealth() {
  const health = stats.health;
  $("#overall").replaceChildren(badge(health.status, { ok: "All good", warn: "Needs attention", fail: "Something is broken" }[health.status]));
  $("#health").replaceChildren(...health.checks.map((check) => el("div", {},
    el("div", { class: "spread" }, el("strong", {}, check.name), badge(check.status)),
    el("div", { class: "muted", dir: "auto" }, check.detail))));
  $("#uptime").textContent = `Up for ${duration(stats.uptime)} · reader: ${stats.ocr_backend}`;
  const alerts = stats.alerts;
  if (!alerts) {
    $("#alerts").replaceChildren(el("p", { class: "muted" }, "Prometheus alerts are not connected (PROMETHEUS_URL is not set)."));
  } else if (!alerts.ok) {
    $("#alerts").replaceChildren(el("p", { class: "error" }, `Prometheus is not reachable: ${alerts.error}`));
  } else if (!alerts.alerts.length) {
    $("#alerts").replaceChildren(el("p", { class: "muted" }, "Prometheus: no alert firing."));
  } else {
    $("#alerts").replaceChildren(el("h3", {}, "Prometheus alerts"), table(["Alert", "State", "Since", "What"],
      alerts.alerts.map((a) => [a.name, badge(a.state), a.since ? new Date(a.since).toLocaleString() : dash, a.summary])));
  }
  const links = [];
  if (stats.links.grafana) links.push(el("a", { href: stats.links.grafana, target: "_blank", rel: "noreferrer" }, "Grafana"));
  if (stats.links.prometheus) links.push(el("a", { href: stats.links.prometheus, target: "_blank", rel: "noreferrer" }, "Prometheus"));
  $("#links").replaceChildren(...links);
}

function drawLive() {
  const { running, waiting, paused } = stats.queue;
  const summary = el("p", { class: "muted" }, `${waiting.ocr} waiting to be read, ${waiting.extract} waiting for extraction`
    + (paused ? ". The queue is paused." : "."), " ", el("a", { href: "/queue" }, "Manage the queue"));
  if (!running.length) return $("#live").replaceChildren(el("p", { class: "muted" }, "Nothing running."), summary);
  return $("#live").replaceChildren(...running.map((item) => el("div", { class: "task" },
    el("div", { class: "spread" }, el("span", {}, el("strong", {}, item.label), " · ", el("a", { href: `/jobs/${item.job_id}` }, item.filename)),
      el("span", { class: "muted" }, `${duration(item.elapsed)} of about ${duration(item.expected)}`)),
    progress(item.progress, item.label))), summary);
}

function drawSetups() {
  $("#setups").replaceChildren(table(
    ["Setup", "Done", "Failed", "Cancelled", "Median time", "90% under", "Tokens written", "Tokens/s", "Warnings each", "Reviewed", "Corrected by hand"],
    stats.setups.map((s) => [s.label, number(s.done), number(s.failed), number(s.cancelled), duration(s.median_seconds),
      duration(s.p90_seconds), number(s.output_tokens && Math.round(s.output_tokens)),
      s.tokens_per_second ? s.tokens_per_second.toFixed(1) : dash, s.warnings !== null ? s.warnings.toFixed(1) : dash,
      number(s.reviewed), number(s.corrected)]), { numeric: [1, 2, 3, 4, 5, 6, 7, 8, 9, 10] }));
}

function drawTables() {
  $("#vendors").replaceChildren(stats.vendors.length ? table(["Supplier", "Invoices", "Total", "With warnings"],
    stats.vendors.map((v) => [v.vendor, number(v.n),
      v.total !== null ? `${Number(v.total).toLocaleString([], { maximumFractionDigits: 2 })} ${v.currency || ""}` : dash,
      number(v.with_warnings)]), { numeric: [1, 2, 3] }) : el("p", { class: "muted" }, "No extraction yet."));
  $("#errors").replaceChildren(stats.top_errors.length ? table(["Times", "Task", "Error", "Last"],
    stats.top_errors.map((e) => [number(e.n), e.kind === "ocr" ? "Reading" : "Extraction",
      el("span", { class: "error", dir: "auto" }, e.error || dash), when(e.last)]), { numeric: [0] })
    : el("p", { class: "muted" }, "No failure in the last 7 days."));
}

function drawResources() {
  const r = stats.resources;
  const container = r.container_memory;
  const rows = [
    ["CPU (whole server)", `${r.cpu_percent.toFixed(0)}% of ${r.cpu_count} cores`],
    ["Load average 1 / 5 / 15 min", r.load.map((v) => v.toFixed(2)).join(" / ")],
    ["Server memory", `${bytes(r.memory_total - r.memory_available)} used of ${bytes(r.memory_total)}`],
    ["App memory", `${bytes(r.app_memory)} (app and ${r.reader_processes} reader process(es))`],
    container ? ["Container memory", `${bytes(container.used)}${container.limit ? ` of ${bytes(container.limit)} allowed` : ""}`] : null,
    ["Disk", `${bytes(r.disk_free)} free of ${bytes(r.disk_total)}`],
    ["Data stored by the app", r.data_bytes !== null ? bytes(r.data_bytes) : dash],
  ].filter(Boolean);
  $("#resources").replaceChildren(table(["", ""], rows),
    el("div", { class: "row" }, el("span", { class: "muted" }, "Disk used"), progress(1 - r.disk_free / r.disk_total, "Disk used")));

  const server = stats.server;
  const models = stats.models.map((m) => [m.label, m.tag,
    m.pulling !== null ? badge("warn", `downloading ${percent(m.pulling)}`) : m.available ? badge("ok", "ready")
      : m.available === false ? badge("fail", m.error ? "download failed" : "missing") : badge("warn", "checking"),
    m.error || dash]);
  $("#server").replaceChildren(
    el("p", {}, server.up ? badge("ok", `Answering, Ollama ${server.version}`) : server.up === false
      ? badge("fail", "Not answering") : badge("warn", "Not checked yet"),
    server.error ? el("span", { class: "error" }, ` ${server.error}`) : null,
    el("span", { class: "muted" }, server.checked ? ` · checked ${when(server.checked)}` : "")),
    table(["Model", "Tag", "State", "Last error"], models),
    el("h3", {}, "Loaded in memory"),
    server.loaded.length ? table(["Model", "Size", "Unloads"], server.loaded.map((m) => [m.name, bytes(m.size),
      m.expires_at ? new Date(m.expires_at).toLocaleTimeString() : dash]))
      : el("p", { class: "muted" }, "None: the next extraction loads its model first (10–30 s)."));
}

function drawEvents() {
  const problems = $("#level").value === "problems";
  const events = stats.events.filter((e) => !problems || e.level !== "info");
  $("#events").replaceChildren(events.length ? table(["When", "", "Document", "What happened"], events.map((e) => [
    el("span", { title: new Date(e.time * 1000).toLocaleString() }, when(e.time)),
    e.level === "info" ? "" : badge(e.level === "error" ? "failed" : "warn", e.level),
    e.job_id && e.filename ? el("a", { href: `/jobs/${e.job_id}` }, e.filename) : "",
    el("span", { dir: "auto" }, e.message)])) : el("p", { class: "muted" }, "No event."));
}

function drawLimits() {
  const l = stats.limits;
  $("#limits").replaceChildren(table(["", ""], [
    ["Version (git commit)", l.revision === "dev" ? "dev" : l.revision.slice(0, 12)],
    ["Readers working at once", String(l.ocr_workers)],
    ["Pages read per document, at most", String(l.max_pages)],
    ["Upload size, at most", `${l.max_upload_mb} MB per file`],
    ["Tasks waiting, at most", String(l.max_waiting)],
    ["Attempts before a task fails", String(l.max_attempts)],
    ["Model threads / context", `${l.llm_threads} threads, ${number(l.llm_context)} tokens`],
    ["Original files kept", l.file_retention_days ? `${l.file_retention_days} days` : "forever"],
    ["Documents kept", l.job_retention_days ? `${l.job_retention_days} days` : "forever"],
  ]));
}

async function refresh() {
  try {
    stats = await api("/api/stats");
  } catch (error) {
    $("#updated").textContent = `Server unreachable: ${error.message}`;
    $("#updated").className = "error";
    return;
  }
  drawHealth();
  drawTiles();
  drawLive();
  drawActivity();
  drawSetups();
  drawTables();
  drawResources();
  drawEvents();
  drawLimits();
  $("#updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
  $("#updated").className = "muted";
}

$("#range-hourly").addEventListener("click", () => { range = "hourly"; if (stats) drawActivity(); });
$("#range-daily").addEventListener("click", () => { range = "daily"; if (stats) drawActivity(); });
$("#as-table").addEventListener("click", () => { showTable = !showTable; if (stats) drawActivity(); });
$("#level").addEventListener("change", () => { if (stats) drawEvents(); });
poll(refresh, 5000);
