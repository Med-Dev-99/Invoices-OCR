"""Prometheus metrics, served on their own port (OCR_METRICS_PORT) for Prometheus inside Docker.

Counters and histograms are updated by the workers as things happen. Queue sizes, model state
and disk space are read fresh at every scrape by StateCollector.
"""
import shutil
import time

from prometheus_client import REGISTRY, Counter, Histogram
from prometheus_client.core import GaugeMetricFamily

from . import config, schemas

UPLOADS = Counter("ocr_uploads_total", "Files sent to the app", ["outcome"])
UPLOAD_BYTES = Counter("ocr_upload_bytes_total", "Bytes of accepted files")
TASKS = Counter("ocr_tasks_total", "Finished tasks", ["kind", "model", "fields", "status"])
RETRIES = Counter("ocr_task_retries_total", "Tasks sent back to the queue after a failure", ["kind"])
QUEUE_WAIT = Histogram("ocr_queue_wait_seconds", "Time a task waited in the queue", ["kind"],
                       buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400))
OCR_SECONDS = Histogram("ocr_read_seconds", "Time to read one document",
                        buckets=(0.5, 1, 2, 5, 10, 20, 40, 80, 180))
PAGES = Counter("ocr_pages_total", "Pages read")
CONFIDENCE = Histogram("ocr_confidence", "Mean OCR confidence of a document",
                       buckets=(0.5, 0.7, 0.8, 0.85, 0.9, 0.95, 0.98, 1.0))
EXTRACTION_SECONDS = Histogram("ocr_extraction_seconds", "Time to fill the invoice schema",
                               ["model", "fields"],
                               buckets=(15, 30, 60, 90, 120, 180, 240, 360, 600, 900))
TOKENS = Counter("ocr_llm_tokens_total", "Language model tokens", ["model", "direction"])
WARNINGS = Histogram("ocr_extraction_warnings", "Checks that failed on an extraction", ["model", "fields"],
                     buckets=(0, 1, 2, 3, 5, 8, 13, 20))
MODEL_DOWNLOADS = Counter("ocr_model_downloads_total", "Model downloads", ["model", "outcome"])

for outcome in ("accepted", "duplicate", "rejected"):
    UPLOADS.labels(outcome)
for status in ("done", "failed", "cancelled"):
    TASKS.labels("ocr", "", "", status)
    for model in schemas.MODELS:
        for fields in schemas.FIELD_SETS:
            TASKS.labels("extract", model, fields, status)
RETRIES.labels("ocr")
RETRIES.labels("extract")


class StateCollector:
    """Gauges computed at scrape time from the database and the workers."""

    def __init__(self, store, workers) -> None:
        self.store, self.workers = store, workers

    def collect(self):
        counts = self.store.queue_counts()
        queue = GaugeMetricFamily("ocr_queue_tasks", "Tasks waiting or running", labels=["kind", "status"])
        for kind in ("ocr", "extract"):
            for status in ("queued", "running"):
                queue.add_metric([kind, status], counts.get((kind, status), 0))
        yield queue

        now, oldest = time.time(), self.store.oldest_waiting()
        wait = GaugeMetricFamily("ocr_queue_oldest_wait_seconds", "Age of the oldest waiting task",
                                 labels=["kind"])
        for kind in ("ocr", "extract"):
            wait.add_metric([kind], now - oldest[kind] if kind in oldest else 0)
        yield wait

        jobs = GaugeMetricFamily("ocr_documents", "Documents by status", labels=["status"])
        for status, number in self.store.job_counts().items():
            jobs.add_metric([status], number)
        yield jobs

        yield GaugeMetricFamily("ocr_queue_paused", "1 when the queue is paused",
                                value=1 if self.store.paused() else 0)
        yield GaugeMetricFamily("ocr_model_server_up", "1 when the model server answers",
                                value=1 if self.workers.server["up"] else 0)
        available = GaugeMetricFamily("ocr_model_available", "1 when the model is downloaded",
                                      labels=["model"])
        downloading = GaugeMetricFamily("ocr_model_download_progress", "Download progress, 0 to 1",
                                        labels=["model"])
        for key, state in self.workers.models.items():
            available.add_metric([key], 1 if state["available"] else 0)
            downloading.add_metric([key], state["pulling"] if state["pulling"] is not None else 0)
        yield available
        yield downloading

        alive = GaugeMetricFamily("ocr_worker_threads_alive", "Background threads running",
                                  labels=["thread"])
        for name, is_alive in self.workers.threads().items():
            alive.add_metric([name], 1 if is_alive else 0)
        yield alive

        yield GaugeMetricFamily("ocr_disk_free_bytes", "Free space where documents are stored",
                                value=shutil.disk_usage(config.DATA_DIR).free)
        yield GaugeMetricFamily("ocr_start_time_seconds", "When the app started",
                                value=self.workers.started)
        build = GaugeMetricFamily("ocr_build_info", "The running version, as a label", labels=["revision"])
        build.add_metric([config.REVISION], 1)
        yield build


def register(collector) -> None:
    REGISTRY.register(collector)


def unregister(collector) -> None:
    try:
        REGISTRY.unregister(collector)
    except KeyError:
        pass
