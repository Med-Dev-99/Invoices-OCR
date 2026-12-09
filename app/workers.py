"""Background work: reading documents (OCR) and filling the invoice schema (language model).

Reading runs on OCR_WORKERS threads, one LiteParse worker process each. Extraction runs one at a
time: the model already uses every CPU core it is given, two at once would only be slower.
A watcher keeps track of the model server, downloads missing models, and a cleaner applies the
retention settings. Every task lives in the database, so nothing is lost on a restart.
"""
import logging
import threading
import time

from . import config, invoice, llm, metrics, schemas
from .engine import friendly_error, to_preview
from .extract import structure

log = logging.getLogger("ocr")
IDLE_WAIT_S = 2
WATCH_EVERY_S = 15
CLEANUP_EVERY_S = 3600
RESTART_REASON = "Interrupted by a restart, will run again"


def describe(task) -> str:
    if task["kind"] == "ocr":
        return "Reading"
    model = schemas.MODELS.get(task["model"], {}).get("label", task["model"])
    fields = schemas.FIELD_SETS.get(task["fields"], {}).get("label", task["fields"])
    return f"Extraction with {model}, {fields}"


class Workers:
    def __init__(self, store, engine, ollama) -> None:
        self.store, self.engine, self.ollama = store, engine, ollama
        self.started = time.time()
        self._stop = threading.Event()
        self._work = threading.Condition()
        self._check_now = threading.Event()
        self._calls: dict[int, llm.Call] = {}
        self._calls_lock = threading.Lock()
        self._pull_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self.server = {"up": None, "version": None, "error": None, "checked": None, "loaded": []}
        self._last_setup, self._last_at = None, 0.0  # the model setup of the last extraction
        self.models = {key: {"available": None, "pulling": None, "error": None, "failures": 0,
                             "retry_at": 0.0} for key in schemas.MODELS}

    # --- Life cycle ---------------------------------------------------------------------

    def start(self) -> None:
        loops = [(f"ocr-{n + 1}", self._ocr_step, self._idle) for n in range(config.OCR_WORKERS)]
        loops += [("extract", self._extract_step, self._idle),
                  ("models", self._watch_step, self._watch_wait),
                  ("cleanup", self._cleanup_step, lambda: self._stop.wait(CLEANUP_EVERY_S))]
        for name, step, wait in loops:
            thread = threading.Thread(target=self._loop, args=(step, wait), name=name, daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        self._check_now.set()
        with self._calls_lock:
            for call in self._calls.values():
                call.abort()
        self.wake()
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    def threads(self) -> dict:
        return {thread.name: thread.is_alive() for thread in self._threads}

    def wake(self) -> None:
        with self._work:
            self._work.notify_all()

    def _idle(self) -> None:
        with self._work:
            self._work.wait(IDLE_WAIT_S)

    def _watch_wait(self) -> None:
        self._check_now.wait(WATCH_EVERY_S)
        self._check_now.clear()

    def _loop(self, step, wait) -> None:
        while not self._stop.is_set():
            try:
                busy = step()
            except Exception:
                log.exception("Background step failed in thread %s", threading.current_thread().name)
                busy = False
                self._stop.wait(5)
            if not busy and not self._stop.is_set():
                wait()

    # --- Actions from the API -----------------------------------------------------------

    def cancel(self, task_id: int):
        outcome = self.store.cancel(task_id)
        task = self.store.get_task(task_id)
        if outcome == "cancelling":
            with self._calls_lock:
                call = self._calls.get(task_id)
            if call is not None:
                call.abort()
            note = "" if task["kind"] == "extract" else ": it stops when the current read ends"
            self.store.event(f"Cancel requested for {describe(task).lower()}{note}",
                             job_id=task["job_id"], task_id=task_id)
        elif outcome == "cancelled":
            self.store.event(f"{describe(task)} cancelled before it started",
                             job_id=task["job_id"], task_id=task_id)
            metrics.TASKS.labels(task["kind"], task["model"] or "", task["fields"] or "", "cancelled").inc()
            if task["kind"] == "ocr":
                self.store.close_orphans()
        return outcome

    def block_reason(self, task) -> str | None:
        """Why a waiting task cannot start yet, apart from the tasks ahead of it."""
        if task["kind"] != "extract":
            return None
        if not task.get("ocr_done"):
            return "Waiting for the document to be read"
        if self.server["up"] is False:
            return "The model server is not answering"
        state = self.models.get(task["model"])
        if state is None:
            return "Unknown model"
        if state["pulling"] is not None:
            return f"Downloading the model ({state['pulling']:.0%})"
        if state["available"] is None:
            return "Checking the model server"
        if not state["available"]:
            if state["error"]:
                minutes = max(0, state["retry_at"] - time.time()) / 60
                return f"Model download failed, next try in {minutes:.0f} min"
            return "The model is not installed on the model server"
        return None

    # --- Reading ------------------------------------------------------------------------

    def _ocr_step(self) -> bool:
        task = self.store.claim("ocr")
        if task is None:
            return False
        metrics.QUEUE_WAIT.labels("ocr").observe(time.time() - task["created"])
        self._read(task)
        return True

    def _read(self, task) -> None:
        task_id, job_id = task["id"], task["job_id"]
        path = self.store.original(job_id)
        if path is None:
            if self.store.get_job(job_id) is not None:
                self._fail(task, "The original file is no longer stored.", retryable=False)
            return
        self.store.event(f"Reading started with {self.engine.backend}"
                         + (f" (attempt {task['attempts'] + 1})" if task["attempts"] else ""),
                         job_id=job_id, task_id=task_id)
        started = time.monotonic()
        try:
            parsed = self.engine.parse(path.read_bytes())
            result = structure(parsed)
            previews = [(shot.page_num, to_preview(shot.image_bytes)) for shot in parsed.screenshots]
        except Exception as error:
            if self._stop.is_set():
                self.store.requeue(task_id, RESTART_REASON, count_attempt=False)
                return
            message, retryable = friendly_error(error)
            if retryable:
                log.exception("Reading failed for %s", job_id)
            self._fail(task, message, retryable=retryable)
            return
        seconds = time.monotonic() - started

        if self.store.cancel_requested(task_id):
            if self.store.get_job(job_id) is not None:
                self.store.finish(task_id, "cancelled", error="Cancelled")
                self.store.event("Reading cancelled; its result was dropped", job_id=job_id, task_id=task_id)
                metrics.TASKS.labels("ocr", "", "", "cancelled").inc()
                self.store.close_orphans()
            return

        warnings = []
        if result["total_pages"] > len(result["pages"]):
            warnings.append(f"Only the first {len(result['pages'])} of {result['total_pages']} pages "
                            "were read (OCR_MAX_PAGES).")
        has_text = any(page["text"].strip() for page in result["pages"])
        if not has_text:
            warnings.append("No text was found in the document.")
        if not self.store.save_ocr(job_id, result, warnings, previews):
            return  # deleted while it was being read
        self.store.finish(task_id, "done")
        confidence = result["mean_confidence"]
        self.store.event(f"Read {len(result['pages'])} page(s) in {seconds:.1f} s"
                         + (f", mean confidence {confidence:.0%}" if confidence is not None else ""),
                         job_id=job_id, task_id=task_id)
        for warning in warnings:
            self.store.event(warning, job_id=job_id, task_id=task_id, level="warning")
        if not has_text:
            self.store.close_pending(job_id, "failed", "No text was found in the document, "
                                     "so there is nothing to extract.")
        metrics.TASKS.labels("ocr", "", "", "done").inc()
        metrics.OCR_SECONDS.observe(seconds)
        metrics.PAGES.inc(len(result["pages"]))
        if confidence is not None:
            metrics.CONFIDENCE.observe(confidence)
        self.wake()  # its extractions can start now

    # --- Extraction ---------------------------------------------------------------------

    def _extract_step(self) -> bool:
        if not self.server["up"]:
            return False
        skip = [key for key, state in self.models.items()
                if not state["available"] or state["pulling"] is not None]
        if len(skip) == len(self.models):
            return False
        task = self.store.claim("extract", skip, self.preferred_setup(), config.LLM_GROUP_WAIT_S)
        if task is None:
            return False
        metrics.QUEUE_WAIT.labels("extract").observe(time.time() - task["created"])
        try:
            self._extract(task)
        finally:
            self._last_setup, self._last_at = (task["model"], task["fields"]), time.time()
        return True

    def preferred_setup(self):
        """The model setup in memory, as (model, fields), fields None when unknown; or None.

        The last extraction's setup while the model server has not been checked since or still
        holds that model; otherwise a model the server holds, as after a restart of the app.
        """
        tags = {model["name"] for model in self.server["loaded"]}
        last = self._last_setup
        if last is not None and last[0] in schemas.MODELS and (
                (self.server["checked"] or 0) <= self._last_at or schemas.MODELS[last[0]]["tag"] in tags):
            return last
        return next(((key, None) for key, model in schemas.MODELS.items() if model["tag"] in tags), None)

    def _extract(self, task) -> None:
        task_id, job_id = task["id"], task["job_id"]
        label = describe(task)
        if task["model"] not in schemas.MODELS or task["fields"] not in schemas.FIELD_SETS:
            self._fail(task, f"Unknown model setup “{task['model']}, {task['fields']}”.", retryable=False)
            return
        ocr = self.store.ocr_result(job_id)
        if ocr is None:
            if self.store.get_job(job_id) is not None:
                self._fail(task, "The document has not been read.", retryable=False)
            return
        body, text, notes = invoice.build_request(ocr, task["model"], task["fields"])
        if not text.strip():
            self._fail(task, "No text was found in the document, so there is nothing to extract.",
                       retryable=False)
            return

        call = llm.Call()
        with self._calls_lock:
            self._calls[task_id] = call
        try:
            if self._stop.is_set() or self.store.cancel_requested(task_id):
                call.abort()
            self.store.event(f"{label} started" + (f" (attempt {task['attempts'] + 1})" if task["attempts"] else ""),
                             job_id=job_id, task_id=task_id)
            started = time.monotonic()
            reply = self.ollama.chat(body, call, lambda tokens: self.store.set_progress(task_id, tokens))
            output = invoice.finish(reply, text, notes)
        except llm.Cancelled:
            if self._stop.is_set() and not self.store.cancel_requested(task_id):
                self.store.requeue(task_id, RESTART_REASON, count_attempt=False)
            elif self.store.get_job(job_id) is not None:
                self.store.finish(task_id, "cancelled", error="Cancelled")
                self.store.event(f"{label} cancelled", job_id=job_id, task_id=task_id)
                metrics.TASKS.labels("extract", task["model"], task["fields"], "cancelled").inc()
            return
        except llm.ModelServerDown as error:
            self._server_lost(str(error))
            self.store.requeue(task_id, None, count_attempt=False)
            return
        except llm.ModelMissing:
            self.models[task["model"]]["available"] = False
            self._check_now.set()
            self.store.requeue(task_id, None, count_attempt=False)
            self.store.event(f"Model {schemas.MODELS[task['model']]['tag']} is missing on the model "
                             "server; the extraction waits for it", job_id=job_id, task_id=task_id,
                             level="warning")
            return
        except (llm.ModelError, invoice.ExtractionFailed) as error:
            self._fail(task, str(error), retryable=error.retryable)
            return
        except Exception as error:
            log.exception("Extraction failed for %s", job_id)
            self._fail(task, f"Unexpected error: {type(error).__name__}: {error}", retryable=True)
            return
        finally:
            with self._calls_lock:
                self._calls.pop(task_id, None)
        seconds = time.monotonic() - started

        usage = output.pop("usage")
        key = invoice.duplicate_key(output["data"])
        same = self.store.same_invoice(key, job_id) if key else []
        if same:
            names = ", ".join(f"“{row['filename']}”" for row in same[:3])
            output["warnings"].append(f"Possible duplicate invoice: same supplier and invoice number as {names}")
        self.store.finish(task_id, "done", result=output, warnings=len(output["warnings"]),
                          duplicate_key=key, **usage)
        fixed = f", {len(output['fixes'])} value(s) corrected from the text" if output.get("fixes") else ""
        self.store.event(f"{label} done in {seconds:.0f} s, {len(output['warnings'])} warning(s){fixed}",
                         job_id=job_id, task_id=task_id)
        labels = (task["model"], task["fields"])
        metrics.TASKS.labels("extract", *labels, "done").inc()
        metrics.EXTRACTION_SECONDS.labels(*labels).observe(seconds)
        metrics.WARNINGS.labels(*labels).observe(len(output["warnings"]))
        metrics.TOKENS.labels(task["model"], "prompt").inc(usage["prompt_tokens"] or 0)
        metrics.TOKENS.labels(task["model"], "output").inc(usage["output_tokens"] or 0)

    # --- Shared failure handling --------------------------------------------------------

    def _fail(self, task, message: str, *, retryable: bool) -> None:
        task_id, job_id = task["id"], task["job_id"]
        attempts = task["attempts"] + 1
        if retryable and attempts < config.MAX_ATTEMPTS and not self.store.cancel_requested(task_id):
            self.store.requeue(task_id, f"Attempt {attempts} failed: {message}", count_attempt=True)
            self.store.event(f"{describe(task)} failed (attempt {attempts} of {config.MAX_ATTEMPTS}): "
                             f"{message} It will run again.", job_id=job_id, task_id=task_id, level="warning")
            metrics.RETRIES.labels(task["kind"]).inc()
            return
        self.store.finish(task_id, "failed", error=message)
        self.store.event(f"{describe(task)} failed: {message}", job_id=job_id, task_id=task_id, level="error")
        metrics.TASKS.labels(task["kind"], task["model"] or "", task["fields"] or "", "failed").inc()
        if task["kind"] == "ocr":
            self.store.close_orphans()

    # --- Model server -------------------------------------------------------------------

    def _watch_step(self) -> bool:
        self.check_models()
        self.store.close_orphans()
        return False

    def check_models(self) -> None:
        try:
            version = self.ollama.version()
            names = self.ollama.models()
            loaded = self.ollama.loaded()
        except Exception as error:
            self._server_lost(str(error))
            return
        was = self.server["up"]
        self.server.update(up=True, version=version, error=None, checked=time.time(), loaded=loaded)
        if was is False:
            self.store.event("The model server answers again; extractions resume")
        elif was is None:
            log.info("Model server %s reachable", version)
        for key, model in schemas.MODELS.items():
            state = self.models[key]
            state["available"] = model["tag"] in names
            if state["available"] or state["pulling"] is not None or not config.LLM_PULL_MISSING:
                continue
            if time.time() >= state["retry_at"] and self._pull_lock.acquire(blocking=False):
                state["pulling"] = 0.0
                threading.Thread(target=self._pull, args=(key,), name=f"pull-{key}", daemon=True).start()
        self.wake()

    def _server_lost(self, error: str) -> None:
        was = self.server["up"]
        self.server.update(up=False, error=error, checked=time.time(), loaded=[])
        if was is not False:
            self.store.event(f"The model server is not answering ({error}). "
                             "Extractions wait until it is back.", level="warning")

    def _pull(self, key: str) -> None:
        state, tag = self.models[key], schemas.MODELS[key]["tag"]
        try:
            self.store.event(f"Downloading model {tag}: a few GB, done once")
            self.ollama.pull(tag, lambda fraction: state.update(pulling=fraction))
        except Exception as error:
            state["failures"] += 1
            delay = min(60 * 2 ** (state["failures"] - 1), 3600)
            state.update(error=str(error), retry_at=time.time() + delay)
            self.store.event(f"Download of model {tag} failed: {error}. Next try in {delay // 60} min.",
                             level="error")
            metrics.MODEL_DOWNLOADS.labels(key, "failed").inc()
        else:
            state.update(failures=0, error=None, retry_at=0.0)
            self.store.event(f"Model {tag} downloaded")
            metrics.MODEL_DOWNLOADS.labels(key, "done").inc()
        finally:
            state["pulling"] = None
            self._pull_lock.release()
            self._check_now.set()

    # --- Retention ----------------------------------------------------------------------

    def _cleanup_step(self) -> bool:
        files, jobs = self.store.cleanup(config.FILE_RETENTION_DAYS, config.JOB_RETENTION_DAYS)
        if files or jobs:
            self.store.event(f"Retention: removed the files of {files} document(s) and "
                             f"{jobs} old document(s)")
        return False
