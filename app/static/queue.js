import {
  $, act, allSetups, api, badge, dash, duration, el, inTime, modelNote, now, percent, poll, progress, setupLabel,
  table, toast, when,
} from "/static/common.js";

let options = null;
let view = null;
let refreshNow = () => {};

// Waiting for the reading or a paused queue is normal; anything else needs attention.
const problem = (reason) => !/^(Waiting for the document|The queue is paused)/.test(reason);
const fileLink = (item) => el("a", { href: `/jobs/${item.job_id}` }, item.filename);

function post(button, url, message) {
  return act(button, () => api(url, { method: "POST" }), (result) => { toast(message(result)); refreshNow(); });
}

function drawState() {
  const server = view.server;
  $("#state").replaceChildren(...[
    view.paused ? badge("paused", "Queue paused") : badge("ok", "Queue running"), " ",
    server.up ? badge("ok", `Model server ${server.version || ""}`)
      : server.up === false ? badge("fail", "Model server not answering") : badge("warn", "Model server not checked yet"),
    server.up === false && server.error ? el("span", { class: "error" }, ` ${server.error}`) : null].filter(Boolean));
  $("#pause").textContent = view.paused ? "Resume" : "Pause";
  $("#pause").className = view.paused ? "primary" : "";
  $("#models").replaceChildren(...view.models.map((model) => {
    const note = modelNote(model);
    const status = model.pulling !== null ? "warn" : model.available ? "ok" : model.available === false ? "fail" : "warn";
    return el("span", { title: model.error || model.tag }, badge(status, `${model.label}${note ? `: ${note}` : ": ready"}`),
      model.pulling !== null ? progress(model.pulling, `Downloading ${model.label}`) : null);
  }));
  const drain = view.drain_seconds;
  $("#explain").textContent = `Reading runs ${view.ocr_workers} document(s) at a time; extractions run one at a time, `
    + "because the model already uses every CPU core it is given. Times are estimates from the last runs. "
    + (drain ? `At this pace the reading queue is empty ${inTime(now() + drain.ocr)}, the extraction queue ${inTime(now() + drain.extract)}.`
      : "Paused: nothing new starts until you resume.");
}

function runningCard(item) {
  const extra = item.kind === "extract" ? ` · ${item.tokens} of about ${item.expected_tokens} tokens` : "";
  return el("div", { class: "task" },
    el("div", { class: "spread" }, el("span", {}, el("strong", {}, item.label), " · ", fileLink(item)),
      item.cancel_requested ? badge("cancelling") : el("button", { class: "small danger",
        onclick: (e) => post(e.target, `/api/tasks/${item.id}/cancel`, () => "Cancel requested") }, "Cancel")),
    progress(item.progress, item.label),
    el("div", { class: "muted" }, `Running for ${duration(item.elapsed)}, usually ${duration(item.expected)}${extra}. `
      + `Should finish ${inTime(item.eta_done)}.` + (item.attempts ? ` Attempt ${item.attempts + 1}.` : "")
      + (item.cancel_requested && item.kind === "ocr" ? " Stops when the current read ends." : "")));
}

function waitingTable(items, kind) {
  if (!items.length) return el("p", { class: "muted" }, "Nothing waiting.");
  const header = ["#", "Document", kind === "extract" ? "Model setup" : null, "Waiting", "Starts", "Done", "Note", ""].filter((h) => h !== null);
  const rows = items.map((item) => [
    String(item.position),
    el("div", {}, fileLink(item), item.priority > 0 ? el("div", {}, badge("warn", "urgent")) : null),
    kind === "extract" ? `${setupLabel(options, `${item.model}:${item.fields}`)}` : null,
    duration(now() - item.created),
    item.eta_start ? inTime(item.eta_start) : dash,
    item.eta_done ? inTime(item.eta_done) : dash,
    el("div", {}, item.block_reason ? el("div", { class: problem(item.block_reason) ? "error" : "muted" }, item.block_reason) : null,
      item.wait_reason ? el("div", { class: "muted" }, item.wait_reason) : null,
      item.grouped ? el("div", { class: "muted" }, "Moved up: its model is already loaded") : null),
    el("div", { class: "row" },
      item.position > 1 ? el("button", { class: "small", onclick: (e) => post(e.target, `/api/tasks/${item.id}/front`, () => "Moved to the front") }, "To front") : null,
      el("button", { class: "small danger", onclick: (e) => post(e.target, `/api/tasks/${item.id}/cancel`, () => "Cancelled") }, "Cancel")),
  ].filter((cell) => cell !== null));
  return table(header, rows);
}

function failedTable() {
  if (!view.failed.length) return el("p", { class: "muted" }, "No failure.");
  return table(["When", "Document", "Task", "Error", "Attempts", ""], view.failed.map((item) => [
    when(item.finished), fileLink(item), item.label, el("span", { class: "error", dir: "auto" }, item.error),
    String(item.attempts + 1),
    el("button", { class: "small", onclick: (e) => post(e.target, `/api/tasks/${item.id}/retry`, () => "Back in the queue") }, "Retry"),
  ]));
}

async function refresh() {
  view = await api("/api/queue");
  drawState();
  $("#running-count").textContent = `(${view.running.length})`;
  $("#running").replaceChildren(...(view.running.length ? view.running.map(runningCard)
    : [el("p", { class: "muted" }, view.paused ? "Nothing running: the queue is paused." : "Nothing running.")]));
  $("#ocr-count").textContent = `(${view.waiting.ocr.length})`;
  $("#extract-count").textContent = `(${view.waiting.extract.length})`;
  $("#waiting-ocr").replaceChildren(waitingTable(view.waiting.ocr, "ocr"));
  $("#waiting-extract").replaceChildren(waitingTable(view.waiting.extract, "extract"));
  $("#failed").replaceChildren(failedTable());
  $("#updated").textContent = `Updated ${new Date().toLocaleTimeString()}`;
}

$("#pause").addEventListener("click", (e) => post(e.target, view.paused ? "/api/queue/resume" : "/api/queue/pause",
  (r) => (r.paused ? "Paused: running tasks finish, nothing new starts" : "Resumed")));
$("#retry-failed").addEventListener("click", (e) => post(e.target, "/api/queue/retry-failed", (r) => `${r.retried} task(s) back in the queue`));
$("#cancel-waiting").addEventListener("click", (e) => {
  const count = view.waiting.ocr.length + view.waiting.extract.length;
  if (!count) return toast("Nothing is waiting.");
  if (!confirm(`Cancel all ${count} waiting task(s)? Running tasks continue. You can retry them later.`)) return undefined;
  return post(e.target, "/api/queue/cancel-waiting", (r) => `${r.cancelled} task(s) cancelled`);
});
$("#save-defaults").addEventListener("click", (e) => act(e.target, () => api("/api/settings", { method: "PUT",
  body: { default_runs: [...document.querySelectorAll("#defaults input:checked")].map((i) => i.value) } }),
() => toast("Saved")));

options = await api("/api/options");
const chosen = new Set(options.default_runs);
$("#defaults").replaceChildren(...allSetups(options).map((setup) => el("label", {},
  el("input", { type: "checkbox", value: setup.key, checked: chosen.has(setup.key) }), `${setup.model.label}, ${setup.fields.label}`)));
refreshNow = poll(refresh, 2000);
