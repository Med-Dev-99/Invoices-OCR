// Shared helpers. Text read from documents is untrusted: the DOM is built with textContent only.
export const $ = (selector, root = document) => root.querySelector(selector);

const PROPERTIES = new Set(["value", "checked", "disabled", "selected", "hidden"]);

export function el(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === null || value === undefined || value === false) continue;
    if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else if (key === "style") Object.assign(node.style, value);  // CSSOM: allowed by the CSP
    else if (PROPERTIES.has(key)) node[key] = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  node.append(...children.flat().filter((child) => child !== null && child !== undefined && child !== false)
    .map((child) => (child instanceof Node ? child : String(child))));
  return node;
}

export async function api(url, { method, body, form } = {}) {
  const options = { method: method || (body !== undefined || form ? "POST" : "GET"), headers: {} };
  if (form) options.body = form;
  else if (body !== undefined) {
    options.body = JSON.stringify(body);
    options.headers["Content-Type"] = "application/json";
  }
  const response = await fetch(url, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const detail = Array.isArray(data.detail) ? data.detail.map((d) => d.msg).join("; ") : data.detail;
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return response.status === 204 ? null : response.json();
}

// --- Formatting ---------------------------------------------------------------------------

export const dash = "–";
export const now = () => Date.now() / 1000;

export function duration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return dash;
  if (seconds < 10) return `${seconds.toFixed(1)} s`;
  if (seconds < 60) return `${Math.round(seconds)} s`;
  if (seconds < 3600) {
    const minutes = Math.floor(seconds / 60), rest = Math.round(seconds % 60);
    return rest && minutes < 10 ? `${minutes} min ${rest} s` : `${Math.round(seconds / 60)} min`;
  }
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ${Math.round((seconds % 3600) / 60)} min`;
  return `${Math.floor(seconds / 86400)} d ${Math.round((seconds % 86400) / 3600)} h`;
}

export const ago = (time) => (time ? `${duration(Math.max(0, now() - time))} ago` : dash);
export const inTime = (time) => (time ? (time - now() < 5 ? "any moment" : `in ${duration(time - now())}`) : dash);
export const when = (time) => (time ? new Date(time * 1000).toLocaleString([], {
  month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : dash);
export const clock = (time) => new Date(time * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
export const percent = (value, digits = 0) => (value === null || value === undefined ? dash : `${(value * 100).toFixed(digits)}%`);
export const number = (value) => (value === null || value === undefined ? dash : Number(value).toLocaleString());

export function bytes(value) {
  if (value === null || value === undefined) return dash;
  const units = ["B", "KB", "MB", "GB", "TB"];
  let index = 0;
  while (value >= 1024 && index < units.length - 1) { value /= 1024; index += 1; }
  return `${value.toFixed(index && value < 10 ? 1 : 0)} ${units[index]}`;
}

export function money(value, currency) {
  if (value === null || value === undefined) return dash;
  const text = Number(value).toLocaleString([], { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return currency ? `${text} ${currency}` : text;
}

// --- Status -------------------------------------------------------------------------------

const STATUS = {
  queued: ["Queued", "", "◷"], reading: ["Reading", "busy", "◌"], waiting: ["Waiting for extraction", "", "◷"],
  extracting: ["Extracting", "busy", "◌"], running: ["Running", "busy", "◌"], read: ["Read", "good", "✓"],
  done: ["Done", "good", "✓"], failed: ["Failed", "bad", "✕"], cancelled: ["Cancelled", "", "–"],
  cancelling: ["Cancelling", "warn", "…"], ok: ["OK", "good", "✓"], warn: ["Warning", "warn", "!"],
  fail: ["Failing", "bad", "✕"], reviewed: ["Reviewed", "good", "✓"], firing: ["Firing", "bad", "✕"],
  pending: ["Pending", "warn", "!"], paused: ["Paused", "warn", "‖"],
};

export function badge(status, text) {
  const [label, kind, symbol] = STATUS[status] || [status, "", "•"];
  return el("span", { class: `badge ${kind}` }, `${symbol} ${text || label}`);
}

export function progress(fraction, label) {
  const value = Math.max(0, Math.min(1, fraction || 0));
  return el("div", { class: "progress", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100",
    "aria-valuenow": String(Math.round(value * 100)), "aria-label": label || "Progress", title: label || percent(value) },
  el("div", { style: { width: `${(value * 100).toFixed(1)}%` } }));
}

export const table = (header, rows, { numeric = [] } = {}) =>
  el("table", {},
    el("thead", {}, el("tr", {}, ...header.map((cell, i) => el("th", { class: numeric.includes(i) ? "num" : null }, cell)))),
    el("tbody", {}, ...rows.map((row) => el("tr", {},
      ...row.map((cell, i) => el("td", { dir: "auto", class: numeric.includes(i) ? "num" : null }, cell ?? dash))))));

// --- Page plumbing ------------------------------------------------------------------------

export function toast(message, kind = "") {
  let box = $("#toast");
  if (!box) {
    box = el("div", { id: "toast", role: "status", "aria-live": "polite" });
    document.body.append(box);
  }
  const item = el("div", { class: kind }, message);
  box.append(item);
  setTimeout(() => item.remove(), kind === "bad" ? 8000 : 4000);
}

// Run an action from a button: disable it meanwhile, report errors, then refresh.
export async function act(button, action, done) {
  if (button) button.disabled = true;
  try {
    const result = await action();
    if (done) await done(result);
    return result;
  } catch (error) {
    toast(error.message, "bad");
    return undefined;
  } finally {
    if (button) button.disabled = false;
  }
}

// Refresh on a timer; slower while the tab is hidden. Returns a function to refresh now.
export function poll(refresh, every = 3000) {
  let timer = null;
  const run = async () => {
    clearTimeout(timer);
    try { await refresh(); } catch (error) { console.error(error); }
    const delay = typeof every === "function" ? every() : every;
    timer = setTimeout(run, document.hidden ? Math.max(delay, 15000) : delay);
  };
  document.addEventListener("visibilitychange", () => { if (!document.hidden) run(); });
  run();
  return run;
}

export function download(name, content, type) {
  const url = URL.createObjectURL(content instanceof Blob ? content : new Blob([content], { type }));
  const link = el("a", { href: url, download: name });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

// Model setups ("nuextract3:full") with readable names, from /api/options.
export function setupLabel(options, key) {
  const [model, fields] = key.split(":");
  const m = options.models.find((item) => item.key === model);
  const f = options.fields.find((item) => item.key === fields);
  return `${m ? m.label : model}, ${f ? f.label : fields}`;
}

export const allSetups = (options) =>
  options.models.flatMap((m) => options.fields.map((f) => ({ key: `${m.key}:${f.key}`, model: m, fields: f })));

export function modelNote(model) {
  if (model.pulling !== null && model.pulling !== undefined) return `downloading ${percent(model.pulling)}`;
  if (model.available === false) return model.error ? "download failed" : "not installed yet";
  if (model.available === null) return "checking";
  return "";
}
