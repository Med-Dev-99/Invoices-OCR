"""HTTP API and web pages. There is no login: the app is reached through an SSH tunnel only."""
import csv
import hashlib
import io
import json
import logging
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import start_http_server
from pydantic import BaseModel

from . import config, invoice, llm, metrics, schemas, stats
from .engine import Engine, UnsupportedFile, check_file
from .store import Store, task_output
from .workers import Workers, describe

logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ocr")
STATIC = Path(__file__).parent / "static"
SAMPLE = config.ROOT / "samples" / "invoice_fr.png"
JOB_ID = re.compile(r"[0-9a-f]{32}")
MEDIA_TYPES = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".tif": "image/tiff",
               ".bmp": "image/bmp", ".webp": "image/webp"}
_metrics_server = {"started": False}


@asynccontextmanager
async def lifespan(app: FastAPI):
    store = Store(config.DATA_DIR)
    recovered = store.recover(config.MAX_ATTEMPTS)
    engine = Engine()
    # Fail at startup, not on the first upload, if the OCR model is missing.
    engine.parse(SAMPLE.read_bytes())
    ollama = getattr(app.state, "ollama", None) or llm.Ollama(config.LLM_URL, config.LLM_READ_TIMEOUT_S)
    workers = Workers(store, engine, ollama)
    collector = metrics.StateCollector(store, workers)
    metrics.register(collector)
    if config.METRICS_PORT and not _metrics_server["started"]:
        start_http_server(config.METRICS_PORT)
        _metrics_server["started"] = True
    app.state.store, app.state.engine, app.state.workers = store, engine, workers
    app.state.estimates = stats.Estimates(store)
    store.event(f"App started: {engine.backend}, {config.OCR_WORKERS} reader(s), model server {config.LLM_URL}"
                + (f"; {recovered} interrupted task(s) went back to the queue" if recovered else ""))
    workers.start()
    try:
        yield
    finally:
        workers.stop()
        engine.close()
        metrics.unregister(collector)
        if not any(workers.threads().values()):
            store.close()


app = FastAPI(title="Invoice OCR (OCRia-nano-1)", lifespan=lifespan)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=config.ALLOWED_HOSTS)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.middleware("http")
async def guard(request: Request, call_next):
    # Another website open in the same browser must not be able to post to this app.
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if (request.headers.get("sec-fetch-site") == "cross-site"
                or origin and urlsplit(origin).hostname not in config.ALLOWED_HOSTS):
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    # API answers are never stored; pages and their scripts are checked again on each visit
    # (a quick 304 when unchanged), so a deploy shows at once instead of mixing old and new files.
    response.headers.setdefault("Cache-Control", "no-store" if request.url.path.startswith("/api/") else "no-cache")
    if request.url.path not in ("/docs", "/redoc"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data: blob:; object-src 'none'; frame-ancestors 'none'")
    return response


# --- Helpers ----------------------------------------------------------------------------

def store() -> Store:
    return app.state.store


def job_or_404(job_id: str) -> dict:
    job = store().get_job(job_id) if JOB_ID.fullmatch(job_id) else None
    if job is None:
        raise HTTPException(404, "Document not found")
    return job


def task_or_404(task_id: int) -> dict:
    task = store().get_task(task_id)
    if task is None:
        raise HTTPException(404, "Task not found")
    return task


def parse_runs(value) -> list[tuple[str, str]]:
    """'nuextract3:full,qwen3.5-4b:essential' -> [(model, fields), ...], checked. 'none': read only."""
    items = value.split(",") if isinstance(value, str) else (value or [])
    items = [item for item in items if item.strip().lower() != "none"]
    runs = []
    for item in (i.strip() for i in items):
        if not item:
            continue
        model, _, fields = item.partition(":")
        fields = fields or "full"
        if model not in schemas.MODELS or fields not in schemas.FIELD_SETS:
            raise HTTPException(400, f"Unknown model setup “{item}”. Use model:fields with model in "
                                     f"{', '.join(schemas.MODELS)} and fields in {', '.join(schemas.FIELD_SETS)}.")
        if (model, fields) not in runs:
            runs.append((model, fields))
    return runs


def default_runs() -> str:
    return store().settings().get("default_runs", f"{config.DEFAULT_MODEL}:{config.DEFAULT_FIELDS}")


def check_room(new_tasks: int) -> None:
    waiting = store().waiting_count()
    if waiting + new_tasks > config.MAX_WAITING:
        raise HTTPException(429, f"The queue is full ({waiting} tasks waiting, limit {config.MAX_WAITING}). "
                                 "Try again later.")


def reading_state(job_id: str) -> str:
    """'done', 'pending', 'empty' (no text) or 'failed' for the document's reading."""
    ocr = [t for t in store().tasks(job_id) if t["kind"] == "ocr"]
    status = ocr[-1]["status"] if ocr else "failed"
    if status in ("failed", "cancelled"):
        return "failed"
    if status != "done":
        return "pending"
    result = store().ocr_result(job_id)
    return "done" if result and any(p["text"].strip() for p in result["pages"]) else "empty"


def add_runs(job_id: str, runs, urgent: bool) -> list[int]:
    priority = store().front_priority() if urgent else 0
    ids = [store().add_task(job_id, "extract", model=model, fields=fields, priority=priority)
           for model, fields in runs]
    return ids


# --- Upload and options -----------------------------------------------------------------

@app.get("/api/options")
def options():
    workers = app.state.workers
    return {
        "models": stats.model_states(workers),
        "fields": [{"key": key, "label": value["label"], "count": schemas.count_fields(value["template"]),
                    "template": value["template"]} for key, value in schemas.FIELD_SETS.items()],
        "schema": schemas.FULL,
        "default_runs": [f"{m}:{f}" for m, f in parse_runs(default_runs())],
        "ocr_backend": app.state.engine.backend,
        "paused": store().paused(),
        "limits": {"max_upload_mb": config.MAX_UPLOAD_BYTES // 2**20, "max_files": config.MAX_FILES_PER_UPLOAD,
                   "max_pages": config.MAX_PAGES, "max_waiting": config.MAX_WAITING,
                   "max_attempts": config.MAX_ATTEMPTS},
    }


@app.post("/api/jobs")
def upload(files: list[UploadFile] = File(...), runs: str | None = Form(None),
           urgent: bool = Form(False), force: bool = Form(False)):
    if len(files) > config.MAX_FILES_PER_UPLOAD:
        raise HTTPException(413, f"At most {config.MAX_FILES_PER_UPLOAD} files per upload.")
    setups = parse_runs(default_runs() if runs is None else runs)
    if shutil.disk_usage(config.DATA_DIR).free < config.MIN_FREE_DISK_MB * 2**20:
        raise HTTPException(507, "The server is low on disk space, so uploads are refused. "
                                 "Delete old documents or free some space.")
    check_room(1 + len(setups))
    priority = store().front_priority() if urgent else 0
    results = []
    for item in files:
        name = Path(item.filename or "").name[:200] or "document"
        data = item.file.read(config.MAX_UPLOAD_BYTES + 1)

        def reject(message, name=name):
            results.append({"filename": name, "outcome": "rejected", "error": message})
            metrics.UPLOADS.labels("rejected").inc()

        if not data:
            reject("The file is empty.")
            continue
        if len(data) > config.MAX_UPLOAD_BYTES:
            reject(f"The file is larger than {config.MAX_UPLOAD_BYTES // 2**20} MB.")
            continue
        try:
            extension = check_file(data)
        except UnsupportedFile as error:
            reject(str(error))
            continue
        if store().waiting_count() + 1 + len(setups) > config.MAX_WAITING:
            reject("The queue is full. Try again later.")
            continue
        sha256 = hashlib.sha256(data).hexdigest()
        existing = store().find_file(sha256)
        if existing and not force:
            results.append({"filename": name, "outcome": "duplicate", "existing": existing})
            metrics.UPLOADS.labels("duplicate").inc()
            continue
        job_id = uuid.uuid4().hex
        store().create_job(job_id, name, sha256, data, extension)
        store().add_task(job_id, "ocr", priority=priority)
        for model, fields in setups:
            store().add_task(job_id, "extract", model=model, fields=fields, priority=priority)
        plan = ", ".join(["reading"] + [describe({"kind": "extract", "model": m, "fields": f}).lower()
                                        for m, f in setups])
        store().event(f"Uploaded ({len(data) / 1024:.0f} KB)" + (", urgent" if urgent else "")
                      + (f", kept although it is the same file as “{existing['filename']}”" if existing else "")
                      + f". Queued: {plan}", job_id=job_id)
        metrics.UPLOADS.labels("accepted").inc()
        metrics.UPLOAD_BYTES.inc(len(data))
        results.append({"filename": name, "outcome": "accepted", "job_id": job_id,
                        "same_file_as": existing})
    app.state.workers.wake()
    return {"results": results}


class SettingsBody(BaseModel):
    default_runs: list[str]


@app.get("/api/settings")
def get_settings():
    return {"default_runs": [f"{m}:{f}" for m, f in parse_runs(default_runs())], "paused": store().paused()}


@app.put("/api/settings")
def put_settings(body: SettingsBody):
    runs = parse_runs(body.default_runs)
    store().set_setting("default_runs", ",".join(f"{m}:{f}" for m, f in runs))
    label = ", ".join(describe({"kind": "extract", "model": m, "fields": f}) for m, f in runs) or "reading only"
    store().event(f"Default for new uploads set to: {label}")
    return get_settings()


# --- Documents --------------------------------------------------------------------------

@app.get("/api/jobs")
def list_jobs(status: str | None = None, q: str | None = None, limit: int = 50, offset: int = 0):
    jobs, total = store().list_jobs(status or None, (q or "").strip()[:100] or None,
                                    max(1, min(limit, 200)), max(0, offset))
    for job in jobs:
        if job.get("task"):
            job["task"]["label"] = describe(job["task"])
    return {"jobs": jobs, "total": total, "paused": store().paused(), "summary": store().summary()}


@app.get("/api/jobs/{job_id}")
def job_detail(job_id: str):
    job = job_or_404(job_id)
    view = stats.queue_view(store(), app.state.workers, app.state.estimates)
    positions = stats.task_positions(view)
    tasks = store().tasks(job_id)
    for task in tasks:
        task["label"] = describe(task)
        task["queue"] = positions.get(task["id"])
        task["output"] = task_output(task)
        task["original"] = ({"data": task["result"]["data"], "warnings": task["result"]["warnings"]}
                            if task["corrected"] and task["result"] else None)
        task["corrected"] = bool(task["corrected"])
        del task["result"]
    job["ocr_warnings"] = json.loads(job["ocr_warnings"]) if job["ocr_warnings"] else []
    job["tasks"] = tasks
    job["events"] = store().events(job_id)
    job["same_file"] = store().rows("SELECT id, filename, created FROM jobs WHERE sha256 = ? AND id != ? "
                                    "ORDER BY created", (job["sha256"], job_id))
    job["paused"] = view["paused"]
    return job


@app.get("/api/jobs/{job_id}/ocr")
def job_ocr(job_id: str):
    job_or_404(job_id)
    result = store().ocr_result(job_id)
    if result is None:
        raise HTTPException(409, "The document has not been read yet")
    return result


@app.get("/api/jobs/{job_id}/file")
def job_file(job_id: str):
    job = job_or_404(job_id)
    path = store().original(job_id)
    if path is None:
        raise HTTPException(410, "The original file was removed by the retention policy")
    return FileResponse(path, media_type=MEDIA_TYPES.get(job["extension"], "application/octet-stream"),
                        filename=job["filename"])


@app.get("/api/jobs/{job_id}/pages/{page}.jpg")
def job_page(job_id: str, page: int):
    job_or_404(job_id)
    path = store().preview(job_id, page)
    if not path.is_file():
        raise HTTPException(404, "Page not found")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


class ExtractBody(BaseModel):
    runs: list[str]
    urgent: bool = False


@app.post("/api/jobs/{job_id}/extract", status_code=202)
def job_extract(job_id: str, body: ExtractBody):
    job_or_404(job_id)
    runs = parse_runs(body.runs)
    if not runs:
        raise HTTPException(400, "Choose at least one model setup")
    state = reading_state(job_id)
    if state == "failed":
        raise HTTPException(409, "The document could not be read. Retry the reading first.")
    if state == "empty":
        raise HTTPException(409, "No text was found in the document, so there is nothing to extract.")
    check_room(len(runs))
    ids = add_runs(job_id, runs, body.urgent)
    store().event("Queued: " + ", ".join(describe({"kind": "extract", "model": m, "fields": f}).lower()
                                         for m, f in runs) + (" (urgent)" if body.urgent else ""), job_id=job_id)
    app.state.workers.wake()
    return {"tasks": ids}


@app.post("/api/jobs/{job_id}/retry")
def job_retry(job_id: str):
    job_or_404(job_id)
    count = store().retry_job(job_id)
    if not count:
        raise HTTPException(409, "Nothing to retry: no failed or cancelled task")
    store().event(f"Retry requested: {count} task(s) back in the queue", job_id=job_id)
    app.state.workers.wake()
    return {"retried": count}


@app.delete("/api/jobs/{job_id}", status_code=204)
def job_delete(job_id: str):
    job = job_or_404(job_id)
    for task in store().tasks(job_id):
        if task["status"] in ("queued", "running"):
            app.state.workers.cancel(task["id"])
    store().delete_job(job_id)
    store().event(f"Deleted document “{job['filename']}”")


# --- Tasks ------------------------------------------------------------------------------

@app.post("/api/tasks/{task_id}/cancel")
def task_cancel(task_id: int):
    task_or_404(task_id)
    outcome = app.state.workers.cancel(task_id)
    if outcome is None:
        raise HTTPException(409, "Only waiting or running tasks can be cancelled")
    return {"status": outcome}


@app.post("/api/tasks/{task_id}/retry")
def task_retry(task_id: int):
    task = task_or_404(task_id)
    if task["status"] not in ("failed", "cancelled"):
        raise HTTPException(409, "Only failed or cancelled tasks can be retried")
    if task["kind"] == "extract":
        state = reading_state(task["job_id"])
        if state == "failed":
            raise HTTPException(409, "The document could not be read. Retry the reading first.")
        if state == "empty":
            raise HTTPException(409, "No text was found in the document, so there is nothing to extract.")
    check_room(1)
    store().retry(task_id)
    store().event(f"{describe(task)}: retry requested", job_id=task["job_id"], task_id=task_id)
    app.state.workers.wake()
    return {"status": "queued"}


@app.post("/api/tasks/{task_id}/front")
def task_front(task_id: int):
    task = task_or_404(task_id)
    if not store().set_priority(task_id, store().front_priority()):
        raise HTTPException(409, "Only waiting tasks can be moved")
    store().event(f"{describe(task)} moved to the front of the queue", job_id=task["job_id"], task_id=task_id)
    app.state.workers.wake()
    return {"status": "queued"}


class DataBody(BaseModel):
    data: dict | None
    reviewed: bool = True


@app.put("/api/tasks/{task_id}/data")
def task_data(task_id: int, body: DataBody):
    task = task_or_404(task_id)
    if task["kind"] != "extract" or task["status"] != "done":
        raise HTTPException(409, "Only finished extractions can be corrected")
    if body.data is None:
        store().revert(task_id)
        store().save_review(task_id, None, body.reviewed)
        store().event(f"{describe(task)}: corrections dropped", job_id=task["job_id"], task_id=task_id)
        return {"status": "reverted"}
    data = invoice.complete(invoice.TEMPLATE, body.data)
    text, _ = invoice.document_text(store().ocr_result(task["job_id"]) or {"pages": []})
    warnings = invoice.check(data, text)
    store().save_review(task_id, {"data": data, "warnings": warnings}, body.reviewed)
    store().event(f"{describe(task)}: corrections saved" + (", marked reviewed" if body.reviewed else ""),
                  job_id=task["job_id"], task_id=task_id)
    return {"status": "saved", "warnings": warnings}


class ReviewBody(BaseModel):
    reviewed: bool


@app.post("/api/tasks/{task_id}/review")
def task_review(task_id: int, body: ReviewBody):
    task = task_or_404(task_id)
    if task["kind"] != "extract" or task["status"] != "done":
        raise HTTPException(409, "Only finished extractions can be reviewed")
    store().save_review(task_id, None, body.reviewed)
    store().event(f"{describe(task)} marked {'reviewed' if body.reviewed else 'not reviewed'}",
                  job_id=task["job_id"], task_id=task_id)
    return {"reviewed": body.reviewed}


# --- Queue ------------------------------------------------------------------------------

@app.get("/api/queue")
def queue():
    return stats.queue_view(store(), app.state.workers, app.state.estimates)


@app.post("/api/queue/pause")
def queue_pause():
    store().set_setting("paused", "1")
    store().event("Queue paused: running tasks finish, nothing new starts", level="warning")
    return {"paused": True}


@app.post("/api/queue/resume")
def queue_resume():
    store().set_setting("paused", "0")
    store().event("Queue resumed")
    app.state.workers.wake()
    return {"paused": False}


@app.post("/api/queue/retry-failed")
def queue_retry_failed():
    count = 0
    for task_id in store().failed_task_ids():
        task = store().get_task(task_id)
        if task["kind"] == "extract" and reading_state(task["job_id"]) == "empty":
            continue
        count += store().retry(task_id)
    store().close_orphans()
    store().event(f"Retry of every failed task requested: {count} back in the queue")
    app.state.workers.wake()
    return {"retried": count}


@app.post("/api/queue/cancel-waiting")
def queue_cancel_waiting():
    count = store().cancel_all_waiting()
    store().event(f"Every waiting task cancelled: {count}", level="warning")
    return {"cancelled": count}


# --- Monitoring -------------------------------------------------------------------------

@app.get("/api/stats")
def get_stats():
    return stats.monitor_stats(store(), app.state.workers, app.state.estimates, app.state.engine)


@app.get("/api/health")
def health():
    """Liveness for Docker: the database answers and no background thread died."""
    try:
        store().row("SELECT 1")
    except Exception as error:
        return JSONResponse({"status": "fail", "detail": str(error)}, status_code=503)
    dead = [name for name, alive in app.state.workers.threads().items() if not alive]
    if dead:
        return JSONResponse({"status": "fail", "detail": f"Stopped threads: {', '.join(dead)}"}, status_code=503)
    return {"status": "ok", "revision": config.REVISION}


@app.get("/api/ready")
def ready():
    """Every check, including the model server. 503 when one of them fails."""
    result = stats.health_checks(store(), app.state.workers, app.state.engine)
    return JSONResponse(result, status_code=503 if result["status"] == "fail" else 200)


# --- Export -----------------------------------------------------------------------------

INVOICE_COLUMNS = [
    ("vendor", ("vendor", "name")), ("vendor_ice", ("vendor", "registrations", "ice")),
    ("customer", ("customer", "name")), ("customer_ice", ("customer", "ice")),
    ("order_number", ("customer", "order_number")),
    ("invoice_number", ("invoice_metadata", "invoice_number")),
    ("invoice_date", ("invoice_metadata", "invoice_date")), ("due_date", ("invoice_metadata", "due_date")),
    ("invoice_type", ("invoice_metadata", "invoice_type")),
    ("transport_mode", ("shipment", "transport_mode")), ("bl_number", ("shipment", "bl_number")),
    ("mawb", ("shipment", "mawb")), ("vessel", ("shipment", "vessel")), ("voyage", ("shipment", "voyage")),
    ("port_of_loading", ("shipment", "port_of_loading")),
    ("port_of_discharge", ("shipment", "port_of_discharge")),
    ("currency", ("financial_summary", "currency")), ("subtotal_ht", ("financial_summary", "subtotal_ht")),
    ("total_tax", ("financial_summary", "total_tax")), ("total_ttc", ("financial_summary", "total_ttc")),
    ("total_foreign_currency", ("financial_summary", "total_foreign_currency")),
    ("foreign_currency_code", ("financial_summary", "foreign_currency_code")),
]
LINE_COLUMNS = ["code", "description", "item_type", "charge_category", "quantity", "unit", "unit_price",
                "currency", "exchange_rate", "amount_original", "amount_local", "tax_rate", "tax_amount"]


def _get(data, path):
    for key in path:
        data = data.get(key) if isinstance(data, dict) else None
    return data


def _cell(value):
    # A spreadsheet must not run a cell as a formula.
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


@app.get("/api/export")
def export(format: str = "csv", rows: str = "lines", status: str | None = None, q: str | None = None):
    if format not in ("csv", "json") or rows not in ("lines", "invoices"):
        raise HTTPException(400, "format is csv or json; rows is lines or invoices")
    jobs, _ = store().list_jobs(status or None, (q or "").strip() or None, limit=100000)
    records = []
    for job in reversed(jobs):
        output = store().preferred_output(job["id"])
        if output is not None:
            records.append((job, output))
    if format == "json":
        payload = [{"document": job["filename"], "job_id": job["id"], "uploaded": job["created"],
                    "model": output["model"], "fields": output["fields"], "reviewed": bool(output["reviewed"]),
                    "warnings": output["warnings"], "data": output["data"]} for job, output in records]
        return Response(json.dumps(payload, ensure_ascii=False, indent=1), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="invoices.json"'})
    out = io.StringIO()
    writer = csv.writer(out)
    header = ["document", "job_id", "model", "reviewed", "warnings"] + [name for name, _ in INVOICE_COLUMNS]
    if rows == "lines":
        header += ["line"] + [f"line_{name}" for name in LINE_COLUMNS]
    writer.writerow(header)
    for job, output in records:
        data = output["data"]
        base = [job["filename"], job["id"], f"{output['model']}:{output['fields']}",
                "yes" if output["reviewed"] else "no", len(output["warnings"])]
        base += [_get(data, path) for _, path in INVOICE_COLUMNS]
        if rows == "invoices":
            writer.writerow([_cell(v) for v in base])
            continue
        for number, item in enumerate(data["line_items"] or [{}], 1):
            writer.writerow([_cell(v) for v in base + [number] + [item.get(name) for name in LINE_COLUMNS]])
    return Response("﻿" + out.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="invoices-{rows}.csv"'})


# --- Pages ------------------------------------------------------------------------------

@app.get("/api/sample")
def sample():
    return FileResponse(SAMPLE, media_type="image/png")


@app.get("/")
def page_documents():
    return FileResponse(STATIC / "index.html")


@app.get("/queue")
def page_queue():
    return FileResponse(STATIC / "queue.html")


@app.get("/monitor")
def page_monitor():
    return FileResponse(STATIC / "monitor.html")


@app.get("/jobs/{job_id}")
def page_job(job_id: str):
    job_or_404(job_id)
    return FileResponse(STATIC / "job.html")
