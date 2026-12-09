import {
  $, act, ago, allSetups, api, badge, bytes, dash, download, duration, el, inTime, modelNote, now, percent, poll,
  progress, table, toast, when,
} from "/static/common.js";

const id = location.pathname.split("/").pop();
const TABS = ["Invoice", "Compare", "Tables", "Fields", "Markdown", "Text", "Timeline"];
let options = null;
let job = null;
let ocr = null;
let page = 0;
let tab = "Invoice";
let selected = null;
let editing = false;
let draft = null;
let signature = "";
let refreshNow = () => {};

// --- Values ---------------------------------------------------------------------------------

const human = (key) => key.replaceAll("_", " ").replace(/^./, (c) => c.toUpperCase());
const show = (value) => (value === null || value === undefined || value === "" ? dash : String(value));
const doneExtractions = () => job.tasks.filter((t) => t.kind === "extract" && t.status === "done");

// "financial_summary.total_ttc" style pairs for every value that is filled in.
function flatten(value, path = "") {
  if (value === null || value === undefined || (Array.isArray(value) && !value.length)) return [];
  if (typeof value !== "object") return [[path, String(value)]];
  return Object.entries(value).flatMap(([key, item]) =>
    flatten(item, Array.isArray(value) ? `${path} ${Number(key) + 1}` : path ? `${path}.${key}` : key));
}

function getAt(object, path) {
  return path.reduce((node, key) => (node === null || node === undefined ? undefined : node[key]), object);
}

function setAt(object, path, value) {
  let node = object;
  path.slice(0, -1).forEach((key, index) => {
    if (node[key] === null || node[key] === undefined) node[key] = typeof path[index + 1] === "number" ? [] : {};
    node = node[key];
  });
  node[path.at(-1)] = value;
}

// Numbers as typed by people: "1 234,50", "1,234.50" and "1234.5" all mean 1234.5.
function parseValue(leaf, text) {
  const value = text.trim();
  if (!value) return { value: null };
  if (!leaf.startsWith("Number")) return { value };
  let digits = value.replace(/[\s  ]/g, "");
  if (digits.includes(",") && digits.includes(".")) {
    digits = digits.lastIndexOf(",") > digits.lastIndexOf(".")
      ? digits.replaceAll(".", "").replace(",", ".") : digits.replaceAll(",", "");
  } else if (digits.includes(",")) {
    digits = digits.replace(",", ".");
  }
  const number = Number(digits);
  return Number.isFinite(number) ? { value: number } : { error: "Not a number" };
}

function blank(template) {
  if (Array.isArray(template)) return [];
  if (typeof template === "object") return Object.fromEntries(Object.entries(template).map(([k, v]) => [k, blank(v)]));
  return null;
}

// --- Header and processing ----------------------------------------------------------------

function drawHeader() {
  document.title = `${job.filename} · Invoice OCR`;
  $("#title").replaceChildren(job.filename, " ", badge(job.status));
  $("#facts").textContent = [
    `Uploaded ${when(job.created)}`, bytes(job.size),
    job.pages !== null ? `${job.pages} of ${job.total_pages} page(s) read` : null,
    job.confidence !== null ? `OCR confidence ${percent(job.confidence)}` : null,
    job.file_kept ? null : "original file removed by the retention policy",
  ].filter(Boolean).join(" · ");
  $("#paused").hidden = !job.paused;

  const retryable = job.tasks.some((t) => t.status === "failed" || t.status === "cancelled");
  $("#actions").replaceChildren(...[
    job.file_kept ? el("a", { class: "button", href: `/api/jobs/${id}/file` }, "Download original") : null,
    retryable ? el("button", { onclick: (e) => act(e.target, () => api(`/api/jobs/${id}/retry`, { method: "POST" }),
      (r) => { toast(`${r.retried} task(s) back in the queue`); refreshNow(); }) }, "Retry what failed") : null,
    el("button", { class: "danger", onclick: async (e) => {
      if (!confirm(`Delete “${job.filename}”, its reading and its extractions? This cannot be undone.`)) return;
      await act(e.target, () => api(`/api/jobs/${id}`, { method: "DELETE" }), () => { location.href = "/"; });
    } }, "Delete")].filter(Boolean));

  const notices = [];
  if (job.same_file.length) {
    notices.push(el("div", { class: "notice info" }, "The same file was also uploaded as: ",
      ...job.same_file.flatMap((other, i) => [i ? ", " : "", el("a", { href: `/jobs/${other.id}` }, other.filename),
        ` (${when(other.created)})`])));
  }
  if (job.ocr_warnings.length) {
    notices.push(el("div", { class: "notice warn" }, el("strong", {}, "Reading"),
      el("ul", {}, ...job.ocr_warnings.map((w) => el("li", {}, w)))));
  }
  $("#notices").replaceChildren(...notices);
}

function taskButton(label, url, message, extra = {}) {
  return el("button", { class: `small ${extra.class || ""}`, onclick: (e) => act(e.target,
    () => api(url, { method: "POST" }), () => { if (message) toast(message); refreshNow(); }) }, label);
}

function taskCard(task) {
  const q = task.queue;
  const lines = [];
  const buttons = [];
  const cancelling = task.status === "running" && task.cancel_requested;
  if (task.status === "queued") {
    const lane = task.kind === "ocr" ? "reading" : "extraction";
    lines.push(`Number ${q ? q.position : "?"} in the ${lane} queue, waiting for ${duration(now() - task.created)}.`);
    if (q && q.block_reason) {
      lines.push(el("span", { class: /^(Waiting for the document|The queue is paused)/.test(q.block_reason) ? null : "error" }, q.block_reason));
    }
    else if (q && q.eta_start) lines.push(`Expected to start ${inTime(q.eta_start)} and finish ${inTime(q.eta_done)}.`);
    buttons.push(taskButton("Move to front", `/api/tasks/${task.id}/front`, "Moved to the front of the queue"),
      taskButton("Cancel", `/api/tasks/${task.id}/cancel`, "Cancelled", { class: "danger" }));
  } else if (task.status === "running") {
    const elapsed = now() - task.started;
    lines.push(progress(q ? q.progress : 0, task.label));
    let text = `Running for ${duration(elapsed)}; usually takes ${q ? duration(q.expected) : dash}.`;
    if (task.kind === "extract" && q) text += ` ${q.tokens} of about ${q.expected_tokens} tokens written.`;
    lines.push(text);
    if (cancelling) {
      lines.push(task.kind === "ocr" ? "Cancel requested: it stops when the current read ends." : "Stopping…");
    } else {
      buttons.push(taskButton("Cancel", `/api/tasks/${task.id}/cancel`, "Cancel requested", { class: "danger" }));
    }
  } else if (task.status === "done") {
    lines.push(`Took ${duration(task.finished - task.started)}, finished ${when(task.finished)}.`);
    if (task.kind === "extract") {
      const speed = task.generation_seconds ? ` at ${(task.output_tokens / task.generation_seconds).toFixed(1)} tokens/s` : "";
      lines.push(`${task.prompt_tokens ?? dash} tokens read, ${task.output_tokens ?? dash} written${speed}. `
        + `${task.output.warnings.length} warning(s)`
        + (task.output.fixes.length ? `, ${task.output.fixes.length} value(s) corrected from the document text.` : "."));
      buttons.push(el("button", { class: "small", onclick: () => { selected = task.id; tab = "Invoice"; editing = false; drawPanel(); } }, "Show"));
      if (task.reviewed) buttons.push(badge("reviewed"));
      if (task.corrected) buttons.push(badge("warn", "Corrected by hand"));
      if (task.id === job.preferred_task) buttons.push(el("span", { class: "muted" }, "used for export"));
    }
  } else {
    if (task.error) lines.push(el("span", { class: task.status === "failed" ? "error" : "muted" }, task.error));
    if (task.finished) lines.push(`${task.status === "failed" ? "Failed" : "Stopped"} ${when(task.finished)}.`);
    buttons.push(taskButton("Retry", `/api/tasks/${task.id}/retry`, "Back in the queue"));
  }
  if (task.attempts && task.status !== "done") lines.push(el("span", { class: "muted" }, `Attempt ${task.attempts + 1} of ${options.limits.max_attempts || 3}.`));
  if (task.wait_reason && task.status === "queued") lines.push(el("span", { class: "muted" }, task.wait_reason));
  return el("div", { class: "task" },
    el("div", { class: "spread" }, el("strong", {}, task.label), badge(cancelling ? "cancelling" : task.status)),
    ...lines.map((line) => el("div", { class: line instanceof Node && line.className === "progress" ? null : "muted" }, line)),
    buttons.length ? el("div", { class: "row" }, ...buttons) : null);
}

function drawTasks() {
  $("#tasks").replaceChildren(...job.tasks.map(taskCard));
}

// --- Page viewer ----------------------------------------------------------------------------

function drawPage() {
  if (!ocr || !ocr.pages.length) return;
  const data = ocr.pages[page];
  const boxes = data.lines.map((line) => {
    const [x, y, w, h] = line.bbox;
    return el("div", {
      class: line.confidence !== null && line.confidence < 0.8 ? "low" : null,
      title: `${line.text} (${percent(line.confidence)})`,
      style: { left: `${(x / data.width) * 100}%`, top: `${(y / data.height) * 100}%`,
        width: `${(w / data.width) * 100}%`, height: `${(h / data.height) * 100}%` },
    });
  });
  $("#viewer").replaceChildren(el("img", { src: `/api/jobs/${id}/pages/${data.page}.jpg`, alt: `Page ${data.page}` }), ...boxes);
  $("#page-label").textContent = `Page ${page + 1} of ${ocr.pages.length}`;
  $("#prev").disabled = page === 0;
  $("#next").disabled = page === ocr.pages.length - 1;
}

// --- Invoice tab ----------------------------------------------------------------------------

const KEY_FIELDS = [
  ["Supplier", "vendor.name"], ["Supplier ICE", "vendor.registrations.ice"], ["Customer", "customer.name"],
  ["Customer ICE", "customer.ice"], ["Order number", "customer.order_number"],
  ["Invoice number", "invoice_metadata.invoice_number"], ["Invoice date", "invoice_metadata.invoice_date"],
  ["Due date", "invoice_metadata.due_date"], ["Type", "invoice_metadata.invoice_type"],
  ["Transport", "shipment.transport_mode"], ["B/L", "shipment.bl_number"], ["MAWB", "shipment.mawb"],
  ["Vessel", "shipment.vessel"], ["Voyage", "shipment.voyage"], ["Loading", "shipment.port_of_loading"],
  ["Discharge", "shipment.port_of_discharge"], ["Currency", "financial_summary.currency"],
  ["Subtotal HT", "financial_summary.subtotal_ht"], ["Tax", "financial_summary.total_tax"],
  ["Total TTC", "financial_summary.total_ttc"], ["Foreign total", "financial_summary.total_foreign_currency"],
  ["Foreign currency", "financial_summary.foreign_currency_code"],
];
const LINE_COLUMNS = [["Code", "code"], ["Description", "description"], ["Type", "item_type"], ["Qty", "quantity"],
  ["Unit", "unit"], ["Unit price", "unit_price"], ["Currency", "currency"], ["Rate", "exchange_rate"],
  ["Amount", "amount_original"], ["Amount MAD", "amount_local"], ["Tax rate", "tax_rate"]];

function invoiceView(data) {
  const key = KEY_FIELDS.map(([label, path]) => [label, show(getAt(data, path.split(".")))]);
  const lines = (data.line_items || []).map((item) => LINE_COLUMNS.map(([, k]) => show(item[k])));
  const containers = (data.containers || []).map((c) => [show(c.container_number), show(c.container_type), show(c.quantity), show(c.seal_number)]);
  const { line_items: _, ...rest } = data;
  return [
    table(["Field", "Value"], key),
    el("h3", {}, `Charges (${lines.length})`),
    lines.length ? el("div", { class: "scroll-x" }, table(LINE_COLUMNS.map(([label]) => label), lines, { numeric: [3, 5, 7, 8, 9] }))
      : el("p", { class: "muted" }, "No charge line found."),
    containers.length ? [el("h3", {}, `Containers (${containers.length})`), table(["Number", "Type", "Qty", "Seal"], containers)] : null,
    el("h3", {}, "Every field filled in"),
    table(["Field", "Value"], flatten(rest)),
  ];
}

function leafInput(leaf, path) {
  const value = getAt(draft, path);
  return el("input", { type: "text", value: value === null || value === undefined ? "" : String(value), title: leaf,
    "aria-label": path.join("."), oninput: (event) => {
      const parsed = parseValue(leaf, event.target.value);
      event.target.setCustomValidity(parsed.error || "");
      if (!parsed.error) setAt(draft, path, parsed.value);
    } });
}

function arrayEditor(item, path) {
  if (!Array.isArray(getAt(draft, path))) setAt(draft, path, []);
  const rows = getAt(draft, path);
  const remove = (index) => el("button", { class: "small danger", title: "Remove this row",
    onclick: () => { rows.splice(index, 1); drawPanel(); } }, "✕");
  const add = el("button", { class: "small", onclick: () => { rows.push(blank(item)); drawPanel(); } }, "Add a row");
  if (typeof item === "string") {
    return [table(["", ""], rows.map((_, i) => [leafInput(item, [...path, i]), remove(i)])), add];
  }
  const keys = Object.keys(item).filter((k) => typeof item[k] === "string");
  return [el("div", { class: "scroll-x lines" }, table([...keys.map(human), ""],
    rows.map((_, i) => [...keys.map((k) => leafInput(item[k], [...path, i, k])), remove(i)]))), add];
}

function objectEditor(template, path) {
  const rows = [];
  const nested = [];
  for (const [key, leaf] of Object.entries(template)) {
    if (Array.isArray(leaf)) nested.push(el("h3", {}, human(key)), ...arrayEditor(leaf[0], [...path, key]));
    else if (typeof leaf === "object") nested.push(el("h3", {}, human(key)), ...objectEditor(leaf, [...path, key]));
    else rows.push([el("span", { title: leaf }, human(key)), leafInput(leaf, [...path, key])]);
  }
  return [rows.length ? table(["Field", "Value"], rows) : null, ...nested];
}

function invoiceEditor(task) {
  const template = options.fields.find((f) => f.key === task.fields).template;
  draft ??= structuredClone(task.output.data);
  return el("div", { class: "editor" }, el("p", { class: "muted" },
    "Empty means “not on the invoice”. Numbers can be typed as 1 234,50 or 1234.50."),
  ...Object.entries(template).flatMap(([key, sub]) => [el("h2", {}, human(key)),
    ...(Array.isArray(sub) ? arrayEditor(sub[0], [key]) : objectEditor(sub, [key]))]));
}

function invoicePanel() {
  const done = doneExtractions();
  if (!done.length) {
    const pending = job.tasks.some((t) => t.kind === "extract" && (t.status === "queued" || t.status === "running"));
    return [el("p", { class: "muted" }, pending
      ? "The extraction has not finished yet. This page updates by itself."
      : "No extraction yet. Choose a model setup under Processing and add it to the queue.")];
  }
  if (!done.some((t) => t.id === selected)) selected = job.preferred_task ?? done.at(-1).id;
  const task = done.find((t) => t.id === selected);
  const output = task.output;
  const picker = done.length > 1
    ? el("select", { "aria-label": "Extraction", onchange: (e) => { selected = Number(e.target.value); editing = false; draft = null; drawPanel(); } },
      ...done.map((t) => el("option", { value: String(t.id), selected: t.id === selected },
        `${t.label}${t.reviewed ? " · reviewed" : ""}${t.id === job.preferred_task ? " · used for export" : ""}`)))
    : el("strong", {}, task.label);
  const toolbar = editing
    ? [el("button", { class: "primary", onclick: (e) => save(e.target, task) }, "Save and mark reviewed"),
      el("button", { onclick: () => { editing = false; draft = null; drawPanel(); } }, "Discard changes")]
    : [el("button", { onclick: () => { editing = true; draft = null; drawPanel(); } }, "Correct values"),
      el("button", { onclick: (e) => act(e.target, () => api(`/api/tasks/${task.id}/review`, { body: { reviewed: !task.reviewed } }),
        () => refreshNow()) }, task.reviewed ? "Mark as not reviewed" : "Mark as reviewed"),
      task.corrected ? el("button", { class: "danger", onclick: (e) => {
        if (!confirm("Drop your corrections and go back to the model's values?")) return;
        act(e.target, () => api(`/api/tasks/${task.id}/data`, { method: "PUT", body: { data: null, reviewed: false } }), () => refreshNow());
      } }, "Drop corrections") : null,
      el("button", { onclick: () => download(`${job.filename.replace(/\.[^.]+$/, "")}.json`,
        JSON.stringify(output.data, null, 2), "application/json") }, "Download JSON")];
  const warnings = output.warnings.length
    ? el("div", { class: "notice warn" }, el("strong", {}, `Check these (${output.warnings.length})`),
      el("ul", {}, ...output.warnings.map((w) => el("li", { dir: "auto" }, w))))
    : el("div", { class: "notice info" }, "The automatic checks found nothing to flag. Still verify the values before using them.");
  const fixes = output.fixes.length
    ? el("div", { class: "notice info" },
      el("strong", {}, `Corrected from the document text (${output.fixes.length})`),
      el("ul", {}, ...output.fixes.map((f) => el("li", { dir: "auto" }, f))))
    : null;
  return [el("div", { class: "row" }, picker, ...toolbar), fixes, warnings,
    editing ? invoiceEditor(task) : invoiceView(output.data)];
}

async function save(button, task) {
  if ($("#panel input:invalid")) {
    toast("Some values are not valid numbers: fix the fields marked in red.", "bad");
    $("#panel input:invalid").focus();
    return;
  }
  await act(button, () => api(`/api/tasks/${task.id}/data`, { method: "PUT", body: { data: draft, reviewed: true } }),
    (result) => {
      editing = false;
      draft = null;
      toast(result.warnings.length ? `Saved. ${result.warnings.length} check(s) still flag something.` : "Saved and marked reviewed.");
      signature = "";
      refreshNow();
    });
}

// --- Other tabs -----------------------------------------------------------------------------

function comparePanel() {
  const done = doneExtractions();
  if (done.length < 2) {
    return [el("p", { class: "muted" }, "Run at least two extractions to compare them: choose another model setup under Processing.")];
  }
  const values = done.map((t) => new Map(flatten(t.output.data)));
  const paths = [...new Set(values.flatMap((map) => [...map.keys()]))];
  const rows = paths.map((path) => ({ path, cells: values.map((map) => map.get(path) ?? dash) }));
  const differing = rows.filter((row) => new Set(row.cells).size > 1);
  const only = el("input", { type: "checkbox", checked: true });
  const body = el("div", { class: "scroll-x" });
  const render = () => {
    const shown = only.checked ? differing : rows;
    const header = ["Field", ...done.map((t) => `${t.label}${t.corrected ? " (corrected)" : ""}`)];
    const tableNode = table(header, shown.map((row) => [row.path, ...row.cells]));
    [...tableNode.tBodies[0].rows].forEach((tr, i) => { if (new Set(shown[i].cells).size > 1) tr.className = "diff"; });
    body.replaceChildren(tableNode);
  };
  only.addEventListener("change", render);
  render();
  return [el("p", { class: "muted" }, `${differing.length} of ${rows.length} filled-in values differ between the extractions.`),
    el("label", { class: "row" }, only, "Only show differences"), body];
}

function ocrMissing() {
  return [el("p", { class: "muted" }, "The document has not been read yet.")];
}

function panelContent() {
  if (tab === "Invoice") return invoicePanel();
  if (tab === "Compare") return comparePanel();
  if (tab === "Timeline") {
    return [table(["When", "", "What happened"], job.events.map((event) => [
      el("span", { title: new Date(event.time * 1000).toLocaleString() }, when(event.time)),
      event.level === "info" ? "" : badge(event.level === "error" ? "failed" : "warn", event.level),
      el("span", { dir: "auto" }, event.message)]))];
  }
  if (!ocr) return ocrMissing();
  if (tab === "Fields") {
    if (!ocr.fields.length) return [el("p", { class: "muted" }, "No “Label: value” line found by the reader.")];
    return [el("p", { class: "muted" }, "Lines shaped like “Label: value”, as read by OCR (no language model)."),
      table(["Page", "Label", "Value", "OCR confidence"], ocr.fields.map((f) => [String(f.page), f.label, f.value, percent(f.confidence)]))];
  }
  if (tab === "Tables") {
    if (!ocr.tables.length) return [el("p", { class: "muted" }, "No table found by the reader.")];
    const csv = (rows) => rows.map((row) => row.map((cell) => {
      const safe = /^[=+\-@\t\r]/.test(cell) ? `'${cell}` : cell;
      return `"${String(safe).replaceAll('"', '""')}"`;
    }).join(",")).join("\n");
    return ocr.tables.flatMap((t, i) => [
      el("div", { class: "row" }, el("h3", {}, `Table ${i + 1}, page ${t.page}`),
        el("button", { class: "small", onclick: () => download(`table-${i + 1}.csv`, `﻿${csv([t.header, ...t.rows])}`, "text/csv") }, "CSV")),
      el("div", { class: "scroll-x" }, table(t.header, t.rows)),
    ]);
  }
  const content = tab === "Markdown" ? ocr.markdown : ocr.pages.map((p) => `--- Page ${p.page} ---\n${p.text}`).join("\n\n");
  const [extension, type] = tab === "Markdown" ? ["md", "text/markdown"] : ["txt", "text/plain"];
  return [el("div", { class: "row" }, el("button", { class: "small", onclick: () => download(`${job.filename}.${extension}`, content, type) }, "Download")),
    el("div", { class: "scroll" }, el("pre", { dir: "auto" }, content))];
}

function drawPanel() {
  $("#tabs").replaceChildren(...TABS.map((name) => el("button", { role: "tab", "aria-selected": String(name === tab),
    onclick: () => { if (editing && name !== tab && !confirm("Leave without saving your corrections?")) return;
      if (name !== tab) { editing = false; draft = null; } tab = name; drawPanel(); } }, name)));
  $("#panel").replaceChildren(...[panelContent()].flat(Infinity).filter(Boolean));
}

// --- Loading --------------------------------------------------------------------------------

async function load() {
  try {
    job = await api(`/api/jobs/${id}`);
  } catch (error) {
    if (error.status === 404) {
      $("#title").textContent = "This document was deleted.";
      document.querySelector(".two").hidden = true;
      return false;
    }
    throw error;
  }
  if (!ocr && job.pages !== null) {
    ocr = await api(`/api/jobs/${id}/ocr`).catch(() => null);
    drawPage();
  }
  drawHeader();
  drawTasks();
  const next = JSON.stringify([job.preferred_task, ocr ? 1 : 0, job.events.length,
    job.tasks.map((t) => [t.id, t.status, t.reviewed, t.corrected])]);
  if (next !== signature && !editing) {
    signature = next;
    drawPanel();
  }
  return job.tasks.some((t) => t.status === "queued" || t.status === "running");
}

$("#prev").addEventListener("click", () => { page -= 1; drawPage(); });
$("#next").addEventListener("click", () => { page += 1; drawPage(); });
$("#boxes").addEventListener("change", (event) => $("#viewer").classList.toggle("hide", !event.target.checked));
$("#run").addEventListener("click", (event) => act(event.target,
  () => api(`/api/jobs/${id}/extract`, { body: { runs: [$("#new-run").value], urgent: $("#new-urgent").checked } }),
  () => { toast("Added to the queue"); refreshNow(); }));

options = await api("/api/options");
$("#new-run").replaceChildren(...allSetups(options).map((setup) => {
  const note = modelNote(setup.model);
  return el("option", { value: setup.key }, `${setup.model.label}, ${setup.fields.label}${note ? ` (${note})` : ""}`);
}));
let busy = true;
refreshNow = poll(async () => { busy = await load(); }, () => (busy ? 2000 : 15000));
