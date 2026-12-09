"""Numbers for the queue and monitoring pages: estimates, queue positions, statistics and health."""
import json
import os
import shutil
import statistics
import threading
import time
import urllib.request
from pathlib import Path

import psutil

from . import config, schemas
from .store import extract_order_key
from .workers import describe

# Measured on the VPS (4 vCPU) with the full schema; the Word-doc fields write about half as much.
DEFAULT_SECONDS = {"nuextract3": 160.0, "qwen3.5-4b": 95.0}
DEFAULT_TOKENS = {"nuextract3": 2600, "qwen3.5-4b": 2300}
FIELDS_FACTOR = {"full": 1.0, "essential": 0.5}
DEFAULT_OCR_SECONDS = 5.0
LEVELS = {"ok": 0, "warn": 1, "fail": 2}


def _median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def _percentile(values, share):
    values = sorted(v for v in values if v is not None)
    return values[min(len(values) - 1, int(len(values) * share))] if values else None


class Estimates:
    """Typical durations and answer sizes from the last finished tasks, refreshed every 30 s."""

    def __init__(self, store) -> None:
        self.store = store
        self._lock = threading.Lock()
        self._at = 0.0
        self._seconds, self._tokens = {}, {}

    def _refresh(self) -> None:
        with self._lock:
            if time.monotonic() - self._at < 30:
                return
            groups = {}
            for row in self.store.rows(
                    "SELECT kind, model, fields, finished - started AS seconds, output_tokens FROM tasks "
                    "WHERE status = 'done' AND started IS NOT NULL ORDER BY finished DESC LIMIT 1000"):
                key = (row["kind"], row["model"], row["fields"])
                if len(groups.setdefault(key, [])) < 30:
                    groups[key].append(row)
            self._seconds = {key: _median(r["seconds"] for r in rows) for key, rows in groups.items()}
            self._tokens = {key: _median(r["output_tokens"] for r in rows) for key, rows in groups.items()}
            self._at = time.monotonic()

    def invalidate(self) -> None:
        self._at = 0.0

    def seconds(self, kind, model=None, fields=None) -> float:
        self._refresh()
        key = ("ocr", None, None) if kind == "ocr" else ("extract", model, fields)
        if self._seconds.get(key):
            return self._seconds[key]
        if kind == "ocr":
            return DEFAULT_OCR_SECONDS
        return DEFAULT_SECONDS.get(model, 150.0) * FIELDS_FACTOR.get(fields, 1.0)

    def tokens(self, model, fields) -> float:
        self._refresh()
        known = self._tokens.get(("extract", model, fields))
        return known or DEFAULT_TOKENS.get(model, 2500) * FIELDS_FACTOR.get(fields, 1.0)


# --- Queue ------------------------------------------------------------------------------

def model_states(workers) -> list:
    states = []
    for key, model in schemas.MODELS.items():
        state = workers.models[key]
        states.append({"key": key, "label": model["label"], "tag": model["tag"],
                       "available": state["available"], "pulling": state["pulling"],
                       "error": state["error"], "retry_at": state["retry_at"] or None})
    return states


def _item(task, now) -> dict:
    return {key: task[key] for key in ("id", "job_id", "filename", "kind", "model", "fields", "status",
                                       "priority", "attempts", "created", "started", "wait_reason",
                                       "cancel_requested")} | {"label": describe(task), "waited": now - task["created"]}


def queue_view(store, workers, estimates, now=None) -> dict:
    """Running and waiting tasks, with each one's position and estimated start and end."""
    now = now or time.time()
    paused = store.paused()
    tasks = store.queue_tasks()
    running, waiting = [], {"ocr": [], "extract": []}
    ocr_free, extract_free, read_by = [], 0.0, {}

    for task in (t for t in tasks if t["status"] == "running"):
        item = _item(task, now)
        expected = estimates.seconds(task["kind"], task["model"], task["fields"])
        elapsed = now - (task["started"] or now)
        remaining = max(expected - elapsed, 5.0)
        item.update(elapsed=elapsed, expected=expected, eta_done=now + remaining)
        if task["kind"] == "extract":
            expected_tokens = estimates.tokens(task["model"], task["fields"])
            item.update(tokens=task["progress"] or 0, expected_tokens=round(expected_tokens),
                        progress=min((task["progress"] or 0) / expected_tokens, 0.99))
            extract_free = remaining
        else:
            item["progress"] = min(elapsed / expected, 0.95)
            ocr_free.append(remaining)
            read_by[task["job_id"]] = remaining
        running.append(item)

    ocr_free = sorted(ocr_free) + [0.0] * max(0, config.OCR_WORKERS - len(ocr_free))
    for task in (t for t in tasks if t["status"] == "queued" and t["kind"] == "ocr"):
        item = _item(task, now)
        expected = estimates.seconds("ocr")
        lane = ocr_free.index(min(ocr_free))
        start = ocr_free[lane]
        ocr_free[lane] = start + expected
        read_by[task["job_id"]] = start + expected
        item.update(position=len(waiting["ocr"]) + 1, expected=expected,
                    block_reason="The queue is paused" if paused else None,
                    eta_start=None if paused else now + start,
                    eta_done=None if paused else now + start + expected)
        waiting["ocr"].append(item)

    pending, blocked = [], []
    for task in (t for t in tasks if t["status"] == "queued" and t["kind"] == "extract"):
        item = _item(task, now)
        reason = workers.block_reason(task)
        item.update(expected=estimates.seconds("extract", task["model"], task["fields"]), grouped=False,
                    block_reason=reason or ("The queue is paused" if paused else None))
        if paused or (reason is not None and task["ocr_done"]):
            item.update(eta_start=None, eta_done=None)
            blocked.append(item)
        else:
            pending.append(item)

    # The order the extraction thread will take them in (store.extract_order_key): among the
    # documents read by then, the model setup in memory first while no task has waited too long.
    prefer = next(((t["model"], t["fields"]) for t in tasks
                   if t["status"] == "running" and t["kind"] == "extract"), None) or workers.preferred_setup()
    while pending:
        ready = ([item for item in pending if read_by.get(item["job_id"], 0.0) <= extract_free]
                 or [min(pending, key=lambda item: read_by.get(item["job_id"], 0.0))])
        at = now + extract_free
        item = min(ready, key=lambda item: extract_order_key(item, prefer, at, config.LLM_GROUP_WAIT_S))
        item["grouped"] = item is not min(ready, key=lambda item: extract_order_key(item, None, at, 0))
        pending.remove(item)
        start = max(extract_free, read_by.get(item["job_id"], 0.0))
        extract_free = start + item["expected"]
        item.update(eta_start=now + start, eta_done=now + extract_free)
        waiting["extract"].append(item)
        prefer = (item["model"], item["fields"])
    waiting["extract"] += blocked
    for position, item in enumerate(waiting["extract"], 1):
        item["position"] = position

    failed = store.recent_failed(20)
    for task in failed:
        task["label"] = describe(task)
    return {
        "now": now, "paused": paused, "ocr_workers": config.OCR_WORKERS,
        "running": running, "waiting": waiting, "failed": failed,
        "drain_seconds": None if paused else {"ocr": max(ocr_free, default=0.0), "extract": extract_free},
        "server": workers.server, "models": model_states(workers),
        "max_waiting": config.MAX_WAITING,
    }


def task_positions(view) -> dict:
    """Queue entry of each waiting or running task, by task id."""
    found = {item["id"]: item for item in view["running"]}
    for items in view["waiting"].values():
        found.update({item["id"]: item for item in items})
    return found


# --- Resources --------------------------------------------------------------------------

_size_cache = {"at": 0.0, "bytes": None}


def _cgroup_memory():
    """Memory used and allowed for this container (cgroup v2), when it has a limit."""
    try:
        used = int(Path("/sys/fs/cgroup/memory.current").read_text())
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        return {"used": used, "limit": None if limit == "max" else int(limit)}
    except (OSError, ValueError):
        return None


def resources(store) -> dict:
    process = psutil.Process(os.getpid())
    app_memory = readers = 0
    for item in [process, *process.children(recursive=True)]:
        try:
            app_memory += item.memory_info().rss
            readers += item is not process
        except psutil.NoSuchProcess:
            pass
    if time.monotonic() - _size_cache["at"] > 300:
        _size_cache.update(at=time.monotonic(), bytes=store.size_on_disk())
    memory, disk = psutil.virtual_memory(), shutil.disk_usage(config.DATA_DIR)
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_count": psutil.cpu_count(),
        "load": os.getloadavg(),
        "memory_total": memory.total, "memory_available": memory.available,
        "app_memory": app_memory, "reader_processes": readers,
        "container_memory": _cgroup_memory(),
        "disk_total": disk.total, "disk_free": disk.free,
        "data_bytes": _size_cache["bytes"],
    }


_alerts_cache = {"at": 0.0, "value": None}


def prometheus_alerts():
    """Alerts firing or pending in Prometheus, or None when it is not configured."""
    if not config.PROMETHEUS_URL:
        return None
    if time.monotonic() - _alerts_cache["at"] < 10:
        return _alerts_cache["value"]
    try:
        with urllib.request.urlopen(f"{config.PROMETHEUS_URL}/api/v1/alerts", timeout=2) as response:
            alerts = json.load(response)["data"]["alerts"]
        value = {"ok": True, "alerts": [
            {"name": a["labels"].get("alertname"), "state": a["state"],
             "severity": a["labels"].get("severity", ""), "summary": a["annotations"].get("summary", ""),
             "since": a.get("activeAt")} for a in alerts]}
    except Exception as error:
        value = {"ok": False, "error": str(error)[:200], "alerts": []}
    _alerts_cache.update(at=time.monotonic(), value=value)
    return value


# --- Health -----------------------------------------------------------------------------

def health_checks(store, workers, engine, view=None) -> dict:
    checks = []

    def add(name, status, detail):
        checks.append({"name": name, "status": status, "detail": detail})

    try:
        store.row("SELECT 1")
        add("Database", "ok", "SQLite answers")
    except Exception as error:
        add("Database", "fail", str(error))

    threads = workers.threads()
    dead = [name for name, alive in threads.items() if not alive]
    add("Background workers", "fail" if dead else "ok",
        f"Stopped: {', '.join(dead)}" if dead else f"{len(threads)} threads running")

    hour = time.time() - 3600
    ocr = {row["status"]: row["n"] for row in store.rows(
        "SELECT status, COUNT(*) AS n FROM tasks WHERE kind = 'ocr' AND finished > ? GROUP BY status", (hour,))}
    failed, done = ocr.get("failed", 0), ocr.get("done", 0)
    add("Document reader", "warn" if failed and failed >= done else "ok",
        f"{engine.backend}, {config.OCR_WORKERS} worker(s); last hour: {done} read, {failed} failed")

    server = workers.server
    if server["up"]:
        add("Model server", "ok", f"Ollama {server['version']} at {config.LLM_URL}")
    elif server["up"] is None:
        add("Model server", "warn", "Not checked yet")
    else:
        add("Model server", "fail", f"Not answering: {server['error']}")

    for state in model_states(workers):
        name = f"Model {state['label']}"
        if state["pulling"] is not None:
            add(name, "warn", f"Downloading {state['tag']}: {state['pulling']:.0%}")
        elif state["available"]:
            add(name, "ok", f"{state['tag']} ready")
        elif state["available"] is None:
            add(name, "warn", "Not checked yet")
        elif state["error"]:
            add(name, "fail", f"Download failed: {state['error']}")
        else:
            add(name, "fail" if not config.LLM_PULL_MISSING else "warn", f"{state['tag']} is not installed")

    view = view or {"paused": store.paused(), "running": []}
    oldest = store.oldest_waiting()
    if view["paused"]:
        add("Queue", "warn", "Paused: nothing new starts until it is resumed")
    elif oldest and time.time() - min(oldest.values()) > 3600:
        add("Queue", "warn", f"A task has been waiting for {(time.time() - min(oldest.values())) / 3600:.1f} h")
    else:
        add("Queue", "ok", "Running")
    limits = {"extract": config.LLM_READ_TIMEOUT_S, "ocr": config.OCR_TIMEOUT_S}
    slow = [item for item in view["running"] if item["elapsed"] > limits[item["kind"]] + 120]
    if slow:
        add("Running tasks", "warn", f"{len(slow)} task(s) running much longer than their time limit")

    disk = shutil.disk_usage(config.DATA_DIR).free / 2**20
    if disk < config.MIN_FREE_DISK_MB:
        add("Disk", "fail", f"{disk:.0f} MB free: uploads are refused below {config.MIN_FREE_DISK_MB} MB")
    else:
        add("Disk", "warn" if disk < 3 * config.MIN_FREE_DISK_MB else "ok", f"{disk / 1024:.1f} GB free")

    available = psutil.virtual_memory().available / 2**20
    add("Memory", "warn" if available < 512 else "ok", f"{available / 1024:.1f} GB available on the host")

    if config.PROMETHEUS_URL:
        alerts = prometheus_alerts()
        if not alerts["ok"]:
            add("Prometheus", "warn", f"Not reachable: {alerts['error']}")
        else:
            firing = [a["name"] for a in alerts["alerts"] if a["state"] == "firing"]
            add("Prometheus", "warn" if firing else "ok",
                f"Firing: {', '.join(firing)}" if firing else "Scraping, no alert firing")

    worst = max((LEVELS[c["status"]] for c in checks), default=0)
    return {"status": {0: "ok", 1: "warn", 2: "fail"}[worst], "checks": checks}


# --- Monitoring page --------------------------------------------------------------------

def _buckets(store, size: int, count: int, now: float) -> list:
    """Activity per time bucket (hour or day), oldest first."""
    start = (now // size - count + 1) * size
    series = [{"start": start + i * size, "uploads": 0, "pages": 0, "done": 0, "failed": 0,
               "seconds": None} for i in range(count)]
    for row in store.rows("SELECT CAST((created - ?) / ? AS INTEGER) AS b, COUNT(*) AS n, "
                          "COALESCE(SUM(pages), 0) AS pages FROM jobs WHERE created >= ? GROUP BY b",
                          (start, size, start)):
        series[row["b"]].update(uploads=row["n"], pages=row["pages"])
    for row in store.rows("SELECT CAST((finished - ?) / ? AS INTEGER) AS b, "
                          "SUM(status = 'done') AS done, SUM(status = 'failed') AS failed, "
                          "AVG(CASE WHEN status = 'done' THEN finished - started END) AS seconds "
                          "FROM tasks WHERE kind = 'extract' AND finished >= ? GROUP BY b",
                          (start, size, start)):
        series[row["b"]].update(done=row["done"], failed=row["failed"], seconds=row["seconds"])
    return series


def _setups(store) -> list:
    rows = store.rows("SELECT model, fields, status, finished - started AS seconds, output_tokens, "
                      "generation_seconds, warnings, reviewed, corrected IS NOT NULL AS corrected "
                      "FROM tasks WHERE kind = 'extract' AND status IN ('done', 'failed', 'cancelled')")
    setups = []
    for model_key, model in schemas.MODELS.items():
        for fields_key, fields in schemas.FIELD_SETS.items():
            mine = [r for r in rows if r["model"] == model_key and r["fields"] == fields_key]
            done = [r for r in mine if r["status"] == "done"]
            generation = sum(r["generation_seconds"] or 0 for r in done)
            setups.append({
                "model": model_key, "fields": fields_key,
                "label": f"{model['label']}, {fields['label']}",
                "done": len(done),
                "failed": sum(r["status"] == "failed" for r in mine),
                "cancelled": sum(r["status"] == "cancelled" for r in mine),
                "median_seconds": _median(r["seconds"] for r in done),
                "p90_seconds": _percentile([r["seconds"] for r in done], 0.9),
                "output_tokens": _median(r["output_tokens"] for r in done),
                "tokens_per_second": (sum(r["output_tokens"] or 0 for r in done) / generation
                                      if generation else None),
                "warnings": (sum(r["warnings"] or 0 for r in done) / len(done)) if done else None,
                "reviewed": sum(bool(r["reviewed"]) for r in done),
                "corrected": sum(bool(r["corrected"]) for r in done),
            })
    return setups


def monitor_stats(store, workers, estimates, engine) -> dict:
    now = time.time()
    day = now - 86400
    view = queue_view(store, workers, estimates, now)
    totals = store.row("SELECT COUNT(*) AS documents, COALESCE(SUM(pages), 0) AS pages, "
                       "COALESCE(SUM(size), 0) AS bytes, AVG(confidence) AS confidence, "
                       "SUM(status = 'done' AND reviewed = 0) AS to_review, "
                       "SUM(status = 'done' AND warnings > 0) AS with_warnings, "
                       "SUM(status = 'failed') AS failed FROM jobs")
    last_day = store.row("SELECT COUNT(*) AS documents, COALESCE(SUM(pages), 0) AS pages, "
                         "AVG(confidence) AS confidence FROM jobs WHERE created > ?", (day,))
    finished = {(row["kind"], row["status"]): row["n"] for row in store.rows(
        "SELECT kind, status, COUNT(*) AS n FROM tasks WHERE finished > ? GROUP BY kind, status", (day,))}
    reading = store.row("SELECT SUM(t.finished - t.started) AS seconds, SUM(j.pages) AS pages "
                        "FROM tasks t JOIN jobs j ON j.id = t.job_id WHERE t.kind = 'ocr' "
                        "AND t.status = 'done' AND t.finished > ?", (now - 7 * 86400,))
    extracted = finished.get(("extract", "done"), 0)
    extract_failed = finished.get(("extract", "failed"), 0)
    waiting = sum(len(items) for items in view["waiting"].values())
    tiles = {
        "documents": totals["documents"], "pages": totals["pages"], "bytes": totals["bytes"],
        "documents_24h": last_day["documents"], "pages_24h": last_day["pages"],
        "confidence": totals["confidence"], "confidence_24h": last_day["confidence"],
        "read_24h": finished.get(("ocr", "done"), 0), "read_failed_24h": finished.get(("ocr", "failed"), 0),
        "extracted_24h": extracted, "extract_failed_24h": extract_failed,
        "success_24h": extracted / (extracted + extract_failed) if extracted + extract_failed else None,
        "seconds_per_page": (reading["seconds"] / reading["pages"]) if reading["pages"] else None,
        "waiting": waiting, "running": len(view["running"]),
        "oldest_wait": max((item["waited"] for items in view["waiting"].values() for item in items), default=None),
        "drain_seconds": view["drain_seconds"],
        "to_review": totals["to_review"] or 0, "with_warnings": totals["with_warnings"] or 0,
        "failed_documents": totals["failed"] or 0,
    }
    top_errors = store.rows("SELECT kind, error, COUNT(*) AS n, MAX(finished) AS last FROM tasks "
                            "WHERE status = 'failed' AND finished > ? GROUP BY kind, error "
                            "ORDER BY n DESC LIMIT 10", (now - 7 * 86400,))
    vendors = store.rows("SELECT vendor, currency, COUNT(*) AS n, SUM(total) AS total, "
                         "SUM(warnings > 0) AS with_warnings FROM jobs WHERE vendor IS NOT NULL "
                         "GROUP BY vendor, currency ORDER BY n DESC LIMIT 12")
    return {
        "now": now, "uptime": now - workers.started, "ocr_backend": engine.backend,
        "health": health_checks(store, workers, engine, view),
        "tiles": tiles,
        "queue": {"paused": view["paused"], "running": view["running"],
                  "waiting": {kind: len(items) for kind, items in view["waiting"].items()}},
        "setups": _setups(store),
        "hourly": _buckets(store, 3600, 24, now),
        "daily": _buckets(store, 86400, 14, now),
        "vendors": vendors,
        "top_errors": top_errors,
        "failed": view["failed"],
        "events": store.events(limit=80),
        "resources": resources(store),
        "server": workers.server, "models": view["models"],
        "alerts": prometheus_alerts(),
        "links": {"grafana": config.GRAFANA_PUBLIC_URL, "prometheus": config.PROMETHEUS_PUBLIC_URL},
        "limits": {"revision": config.REVISION, "ocr_workers": config.OCR_WORKERS, "max_pages": config.MAX_PAGES,
                   "max_upload_mb": config.MAX_UPLOAD_BYTES // 2**20, "max_waiting": config.MAX_WAITING,
                   "max_attempts": config.MAX_ATTEMPTS, "llm_threads": config.LLM_THREADS,
                   "llm_context": config.LLM_CONTEXT, "file_retention_days": config.FILE_RETENTION_DAYS,
                   "job_retention_days": config.JOB_RETENTION_DAYS},
    }
