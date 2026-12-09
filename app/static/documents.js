import {
  $, act, ago, allSetups, api, badge, bytes, dash, el, modelNote, money, number, poll, setupLabel, table, toast, when,
} from "/static/common.js";

const LIMIT = 50;
const ACTIVE = new Set(["queued", "reading", "waiting", "extracting"]);
let options = null;
let filters = { status: "", q: "", offset: 0 };
let busy = false;
let refreshNow = () => {};

// --- Upload -------------------------------------------------------------------------------

function chosenRuns() {
  return [...document.querySelectorAll("#setups input:checked")].map((input) => input.value);
}

function describeChoice() {
  const runs = chosenRuns();
  $("#setups-note").textContent = runs.length
    ? `Each document is read, then extracted ${runs.length > 1 ? `${runs.length} times, once per model setup` : "once"}. `
      + "An extraction takes one to three minutes; they run one at a time."
    : "No model chosen: documents are only read (OCR). You can extract them later from their page.";
}

function drawSetups() {
  const chosen = new Set(options.default_runs);
  $("#setups").replaceChildren(...allSetups(options).map((setup) => {
    const note = modelNote(setup.model);
    return el("label", { class: "setup", title: setup.model.tag },
      el("input", { type: "checkbox", value: setup.key, checked: chosen.has(setup.key), onchange: describeChoice }),
      el("strong", {}, setup.model.label),
      el("span", { class: "meta" }, `${setup.fields.label} · ${setup.fields.count} fields`),
      note ? el("span", { class: "note" }, note) : null);
  }));
  describeChoice();
  const { max_upload_mb: size, max_files: files } = options.limits;
  $("#limits").textContent = `Up to ${size} MB each, ${files} files at a time.`;
}

function setStatus(message, isError = false) {
  $("#upload-status").textContent = message;
  $("#upload-status").className = isError ? "error" : "muted";
}

function resultRow(result, file) {
  if (result.outcome === "accepted") {
    return el("li", {}, badge("queued", "Queued"), " ",
      el("a", { href: `/jobs/${result.job_id}` }, result.filename),
      result.same_file_as ? el("span", { class: "muted" }, ` (same file as “${result.same_file_as.filename}”, kept on purpose)`) : null);
  }
  if (result.outcome === "duplicate") {
    const existing = result.existing;
    return el("li", {}, badge("warn", "Already uploaded"), " ", result.filename,
      el("span", { class: "muted" }, ` is the same file as “${existing.filename}”, uploaded ${when(existing.created)}. `),
      el("a", { class: "button small", href: `/jobs/${existing.id}` }, "Open it"), " ",
      el("button", { class: "small", onclick: (event) => { event.target.closest("li").remove(); send([file], true); } },
        "Upload it anyway"));
  }
  return el("li", {}, badge("failed", "Refused"), ` ${result.filename}: `, el("span", { class: "error" }, result.error));
}

async function send(files, force = false) {
  if (!files.length || busy) return;
  if (files.length > options.limits.max_files) {
    setStatus(`At most ${options.limits.max_files} files at once.`, true);
    return;
  }
  const form = new FormData();
  for (const file of files) form.append("files", file, file.name);
  const runs = chosenRuns();
  form.append("runs", runs.length ? runs.join(",") : "none");
  form.append("urgent", $("#urgent").checked);
  form.append("force", force);
  busy = true;
  setStatus(`Uploading ${files.length} file(s), ${bytes(files.reduce((sum, f) => sum + f.size, 0))}…`);
  try {
    const { results } = await api("/api/jobs", { form });
    const accepted = results.filter((r) => r.outcome === "accepted").length;
    setStatus(`${accepted} of ${results.length} file(s) queued.`);
    const list = $("#upload-results ul") || $("#upload-results").appendChild(el("ul"));
    results.forEach((result, index) => list.prepend(resultRow(result, files[index])));
  } catch (error) {
    setStatus(error.message, true);
  } finally {
    busy = false;
  }
  refreshNow();
}

// --- Document list ------------------------------------------------------------------------

function exportLink(format, rows) {
  const params = new URLSearchParams({ format, rows });
  if (filters.status) params.set("status", filters.status);
  if (filters.q) params.set("q", filters.q);
  return `/api/export?${params}`;
}

function statusCell(job) {
  const parts = [badge(job.status)];
  const task = job.task;
  if (task) {
    if (task.status === "running" && task.kind === "extract") {
      parts.push(el("div", { class: "muted" }, `${task.label}: ${task.progress || 0} tokens written`));
    } else if (task.status === "running") {
      parts.push(el("div", { class: "muted" }, `Reading for ${ago(task.started).replace(" ago", "")}`));
    } else {
      parts.push(el("div", { class: "muted" }, `Next: ${task.label.toLowerCase()}`));
    }
    if (task.cancel_requested) parts.push(badge("cancelling"));
  }
  return el("div", {}, ...parts);
}

function fileCell(job) {
  const extension = (job.filename.split(".").pop() || "").toLowerCase();
  const kind = extension === "pdf" ? "pdf" : "img";
  return el("div", { class: "file" },
    el("span", { class: `ftype ${kind}`, "aria-hidden": "true" }, kind === "pdf" ? "PDF" : extension.slice(0, 4).toUpperCase()),
    el("div", {}, el("a", { href: `/jobs/${job.id}` }, job.filename),
      el("div", { class: "muted" }, [job.pages ? `${job.pages} page(s)` : null, bytes(job.size),
        job.confidence !== null ? `OCR ${(job.confidence * 100).toFixed(0)}%` : null].filter(Boolean).join(" · "))));
}

function emptyList() {
  if (filters.status || filters.q) {
    return el("div", { class: "empty" }, el("strong", {}, "No document matches"),
      el("span", { class: "muted" }, "Try another filter or search."));
  }
  return el("div", { class: "empty" },
    el("div", { class: "upload-icon", "aria-hidden": "true" }, "＋"),
    el("strong", {}, "No document yet"),
    el("span", { class: "muted" }, "Drop an invoice above, or see how it works with the sample."),
    el("button", { class: "primary", onclick: () => $("#sample").click() }, "Try the sample invoice"));
}

let counted = false;

// The figures at the top count up the first time, then just change.
function showNumber(node, value) {
  if (counted || !value || matchMedia("(prefers-reduced-motion: reduce)").matches) {
    node.textContent = number(value);
    return;
  }
  const start = performance.now();
  const step = (time) => {
    const t = Math.min(1, (time - start) / 700);
    node.textContent = number(Math.round(value * (1 - (1 - t) ** 3)));
    if (t < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

function drawSummary(summary, paused) {
  showNumber($("#sum-documents"), summary.documents);
  showNumber($("#sum-extracted"), summary.extracted);
  showNumber($("#sum-review"), summary.to_review);
  showNumber($("#sum-active"), summary.active);
  counted = true;
  $("#sum-pages").textContent = `${number(summary.pages)} page(s) read`;
  $("#sum-rate").textContent = summary.documents
    ? `${Math.round((summary.extracted / summary.documents) * 100)}% of the documents` : "None yet";
  $("#sum-queue").textContent = paused ? "Queue paused" : summary.active ? "Being read or extracted" : "Queue idle";
  document.querySelectorAll(".stat").forEach((button) => {
    button.setAttribute("aria-pressed", String(button.dataset.status === filters.status));
  });
}

function checksCell(job) {
  if (job.warnings === null || job.warnings === undefined) return dash;
  return job.warnings ? badge("warn", `${job.warnings} to check`) : badge("ok", "No warning");
}

async function remove(job, button) {
  const running = ACTIVE.has(job.status) ? " Its running work is stopped." : "";
  if (!confirm(`Delete “${job.filename}”, its reading and its extractions?${running} This cannot be undone.`)) return;
  await act(button, () => api(`/api/jobs/${job.id}`, { method: "DELETE" }), () => {
    toast(`Deleted ${job.filename}`);
    refreshNow();
  });
}

async function refresh() {
  const params = new URLSearchParams({ limit: LIMIT, offset: filters.offset });
  if (filters.status) params.set("status", filters.status);
  if (filters.q) params.set("q", filters.q);
  const data = await api(`/api/jobs?${params}`);
  $("#paused").hidden = !data.paused;
  const active = data.jobs.filter((job) => ACTIVE.has(job.status)).length;
  $("#queue-state").textContent = data.paused ? "Queue paused" : active ? `${active} in progress on this page` : "";
  $("#count").textContent = number(data.total);
  drawSummary(data.summary, data.paused);
  if (!data.jobs.length) {
    $("#documents").replaceChildren(emptyList());
  } else {
    const rows = data.jobs.map((job) => [
      el("span", { class: "muted", title: new Date(job.created * 1000).toLocaleString() }, when(job.created)),
      fileCell(job),
      statusCell(job),
      job.vendor || dash,
      job.invoice_number || dash,
      job.invoice_date || dash,
      job.total === null || job.total === undefined ? dash : el("span", { class: "amount" }, money(job.total, job.currency)),
      checksCell(job),
      job.reviewed ? badge("reviewed") : job.status === "done" ? el("span", { class: "muted" }, "Not yet") : dash,
      el("button", { class: "small danger", onclick: (event) => remove(job, event.target) }, "Delete"),
    ]);
    $("#documents").replaceChildren(table(
      ["Uploaded", "File", "Status", "Supplier", "Invoice no.", "Date", "Total", "Checks", "Reviewed", ""], rows,
      { numeric: [6] }));
  }
  const last = Math.min(filters.offset + LIMIT, data.total);
  $("#range").textContent = data.total ? `${filters.offset + 1}–${last} of ${data.total}` : "";
  $("#prev").disabled = filters.offset === 0;
  $("#next").disabled = last >= data.total;
  $("#export-lines").href = exportLink("csv", "lines");
  $("#export-invoices").href = exportLink("csv", "invoices");
  $("#export-json").href = exportLink("json", "lines");
  return active;
}

// --- Wiring -------------------------------------------------------------------------------

let activeCount = 0;
let searchTimer = null;

$("#file").addEventListener("change", (event) => {
  send([...event.target.files]);
  event.target.value = "";
});
$("#sample").addEventListener("click", async () => {
  const blob = await (await fetch("/api/sample")).blob();
  send([new File([blob], "sample-invoice.png", { type: "image/png" })]);
});
$("#drop").addEventListener("dragover", (event) => { event.preventDefault(); $("#drop").classList.add("over"); });
$("#drop").addEventListener("dragleave", () => $("#drop").classList.remove("over"));
$("#drop").addEventListener("drop", (event) => {
  event.preventDefault();
  $("#drop").classList.remove("over");
  send([...event.dataTransfer.files]);
});
$("#save-default").addEventListener("click", (event) => act(event.target,
  () => api("/api/settings", { method: "PUT", body: { default_runs: chosenRuns() } }),
  (saved) => {
    options.default_runs = saved.default_runs;
    toast(saved.default_runs.length
      ? `New uploads default to: ${saved.default_runs.map((key) => setupLabel(options, key)).join("; ")}`
      : "New uploads default to reading only");
  }));
$("#status").addEventListener("change", (event) => { filters = { ...filters, status: event.target.value, offset: 0 }; refreshNow(); });
document.querySelectorAll(".stat").forEach((button) => button.addEventListener("click", () => {
  filters = { ...filters, status: button.dataset.status, offset: 0 };
  $("#status").value = filters.status;
  refreshNow();
  $("#list").scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}));
$("#search").addEventListener("input", (event) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => { filters = { ...filters, q: event.target.value.trim(), offset: 0 }; refreshNow(); }, 300);
});
$("#prev").addEventListener("click", () => { filters.offset = Math.max(0, filters.offset - LIMIT); refreshNow(); });
$("#next").addEventListener("click", () => { filters.offset += LIMIT; refreshNow(); });

const params = new URLSearchParams(location.search);
if (params.get("status")) {
  filters.status = params.get("status");
  $("#status").value = filters.status;
}

options = await api("/api/options");
drawSetups();
refreshNow = poll(async () => { activeCount = await refresh(); }, () => (activeCount ? 2500 : 10000));
