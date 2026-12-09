"""SQLite storage: documents (jobs), their processing tasks (the queue), events and settings.

A job is one uploaded file. Each job has one "ocr" task and any number of "extract" tasks
(one per model run). A task's status is queued, running, done, failed or cancelled. The queue
is simply the queued tasks, ordered by priority then age, so it survives restarts.
"""
import json
import logging
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

log = logging.getLogger("ocr")

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    created REAL NOT NULL,
    filename TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    extension TEXT NOT NULL,
    status TEXT NOT NULL,
    file_kept INTEGER NOT NULL DEFAULT 1,
    pages INTEGER,
    total_pages INTEGER,
    confidence REAL,
    ocr_result TEXT,
    ocr_warnings TEXT,
    preferred_task INTEGER,
    vendor TEXT,
    invoice_number TEXT,
    invoice_date TEXT,
    total REAL,
    currency TEXT,
    warnings INTEGER,
    reviewed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_sha ON jobs (sha256);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs (status);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    model TEXT,
    fields TEXT,
    status TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    created REAL NOT NULL,
    started REAL,
    finished REAL,
    wait_reason TEXT,
    error TEXT,
    progress INTEGER,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER,
    output_tokens INTEGER,
    prompt_seconds REAL,
    generation_seconds REAL,
    warnings INTEGER,
    duplicate_key TEXT,
    result TEXT,
    corrected TEXT,
    reviewed REAL
);
CREATE INDEX IF NOT EXISTS tasks_queue ON tasks (status, kind, priority, created);
CREATE INDEX IF NOT EXISTS tasks_job ON tasks (job_id);
CREATE INDEX IF NOT EXISTS tasks_duplicate ON tasks (duplicate_key);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    job_id TEXT,
    task_id INTEGER,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events (job_id);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

ACTIVE_JOB = ("queued", "reading", "waiting", "extracting")
TASK_COLUMNS = ("error", "prompt_tokens", "output_tokens", "prompt_seconds", "generation_seconds",
                "warnings", "duplicate_key", "result")
LIGHT_TASK = ("id, job_id, kind, model, fields, status, priority, attempts, created, started, "
              "finished, wait_reason, error, progress, cancel_requested, prompt_tokens, "
              "output_tokens, prompt_seconds, generation_seconds, warnings, reviewed")


def extract_order_key(task, prefer, at: float, group_wait: float) -> tuple:
    """Sort key of a waiting extraction; the smallest runs next.

    Higher priority first (urgent uploads, "move to front"). Then any task that has waited
    group_wait seconds or more. Then the model setup in memory (`prefer`, a (model, fields)
    pair whose fields may be None): the same model and field set, then the same model,
    because switching models reloads the model and loses the instructions it has already
    read. Then the oldest. group_wait 0 or no preference gives plain priority and age order.
    """
    priority, created = -(task["priority"] or 0), task["created"]
    if not group_wait or prefer is None or at - created >= group_wait:
        return (priority, 0, 0, 0, created, task["id"])
    same_model = task["model"] == prefer[0]
    same_setup = same_model and task["fields"] == prefer[1]
    return (priority, 1, not same_setup, not same_model, created, task["id"])


def job_status(tasks: list) -> str:
    """One status for a document, from its tasks."""
    ocr = [t for t in tasks if t["kind"] == "ocr"]
    extract = [t for t in tasks if t["kind"] == "extract"]
    reading = ocr[-1]["status"] if ocr else "done"
    if reading == "running":
        return "reading"
    if reading == "queued":
        return "queued"
    if reading in ("failed", "cancelled"):
        return reading
    if any(t["status"] == "running" for t in extract):
        return "extracting"
    if any(t["status"] == "queued" for t in extract):
        return "waiting"
    if not extract:
        return "read"
    if any(t["status"] == "done" for t in extract):
        return "done"
    return extract[-1]["status"]


def preferred(tasks: list):
    """The extraction to show and export: the latest reviewed one, else the latest done."""
    done = [t for t in tasks if t["kind"] == "extract" and t["status"] == "done"]
    pool = [t for t in done if t["reviewed"]] or done
    return max(pool, key=lambda t: (t["reviewed"] or 0, t["finished"] or 0, t["id"])) if pool else None


def task_output(task) -> dict | None:
    """{"data", "warnings", "fixes"} of a task: the reviewed correction when there is one.

    `fixes` lists what was corrected from the document text; a person's own corrections have none.
    """
    if task.get("corrected"):
        corrected = json.loads(task["corrected"]) if isinstance(task["corrected"], str) else task["corrected"]
        return {"fixes": [], **corrected}
    if task.get("result"):
        result = json.loads(task["result"]) if isinstance(task["result"], str) else task["result"]
        return {"data": result["data"], "warnings": result["warnings"], "fixes": result.get("fixes", [])}
    return None


class Store:
    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)
        self.files_dir = self.dir / "files"
        self.pages_dir = self.dir / "pages"
        for path in (self.files_dir, self.pages_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.db_path = self.dir / "ocr.db"
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.db_path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def _tx(self):
        with self._lock:
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def rows(self, sql: str, args=()) -> list:
        with self._lock:
            return [dict(row) for row in self._db.execute(sql, args).fetchall()]

    def row(self, sql: str, args=()):
        found = self.rows(sql, args)
        return found[0] if found else None

    # --- Events and settings ------------------------------------------------------------

    def event(self, message: str, *, job_id=None, task_id=None, level="info") -> None:
        getattr(log, {"warning": "warning", "error": "error"}.get(level, "info"))(
            "%s%s", f"[{job_id}] " if job_id else "", message)
        with self._tx() as db:
            if job_id and not db.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
                return  # the document was deleted meanwhile
            db.execute("INSERT INTO events (time, job_id, task_id, level, message) VALUES (?,?,?,?,?)",
                       (time.time(), job_id, task_id, level, message))

    def events(self, job_id=None, limit=200) -> list:
        if job_id:
            return self.rows("SELECT * FROM events WHERE job_id = ? ORDER BY id", (job_id,))
        return self.rows("SELECT e.*, j.filename FROM events e LEFT JOIN jobs j ON j.id = e.job_id "
                         "ORDER BY e.id DESC LIMIT ?", (limit,))

    def settings(self) -> dict:
        return {row["key"]: row["value"] for row in self.rows("SELECT key, value FROM settings")}

    def set_setting(self, key: str, value: str) -> None:
        with self._tx() as db:
            db.execute("INSERT INTO settings VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                       (key, value))

    def paused(self) -> bool:
        return self.settings().get("paused") == "1"

    # --- Jobs ---------------------------------------------------------------------------

    def find_file(self, sha256: str):
        return self.row("SELECT id, filename, created, status FROM jobs WHERE sha256 = ? "
                        "ORDER BY created LIMIT 1", (sha256,))

    def create_job(self, job_id, filename, sha256, data: bytes, extension) -> None:
        folder = self.files_dir / job_id
        folder.mkdir(parents=True)
        (folder / f"original{extension}").write_bytes(data)
        with self._tx() as db:
            db.execute("INSERT INTO jobs (id, created, filename, sha256, size, extension, status) "
                       "VALUES (?,?,?,?,?,?, 'queued')",
                       (job_id, time.time(), filename, sha256, len(data), extension))

    def get_job(self, job_id):
        return self.row("SELECT id, created, filename, sha256, size, extension, status, file_kept, "
                        "pages, total_pages, confidence, ocr_warnings, preferred_task, vendor, "
                        "invoice_number, invoice_date, total, currency, warnings, reviewed "
                        "FROM jobs WHERE id = ?", (job_id,))

    def original(self, job_id) -> Path | None:
        return next((self.files_dir / job_id).glob("original*"), None)

    def ocr_result(self, job_id):
        row = self.row("SELECT ocr_result FROM jobs WHERE id = ?", (job_id,))
        return json.loads(row["ocr_result"]) if row and row["ocr_result"] else None

    def save_ocr(self, job_id, result: dict, warnings: list, previews) -> bool:
        with self._tx() as db:
            if not db.execute("SELECT 1 FROM jobs WHERE id = ?", (job_id,)).fetchone():
                return False
            folder = self.pages_dir / job_id
            folder.mkdir(parents=True, exist_ok=True)
            for number, image in previews:
                (folder / f"{number}.jpg").write_bytes(image)
            db.execute("UPDATE jobs SET pages = ?, total_pages = ?, confidence = ?, ocr_result = ?, "
                       "ocr_warnings = ? WHERE id = ?",
                       (len(result["pages"]), result["total_pages"], result["mean_confidence"],
                        json.dumps(result, ensure_ascii=False), json.dumps(warnings), job_id))
        return True

    def preview(self, job_id, page) -> Path:
        return self.pages_dir / job_id / f"{page}.jpg"

    def delete_job(self, job_id) -> bool:
        with self._tx() as db:
            db.execute("DELETE FROM events WHERE job_id = ?", (job_id,))
            deleted = db.execute("DELETE FROM jobs WHERE id = ?", (job_id,)).rowcount
        shutil.rmtree(self.files_dir / job_id, ignore_errors=True)
        shutil.rmtree(self.pages_dir / job_id, ignore_errors=True)
        return bool(deleted)

    def list_jobs(self, status=None, query=None, limit=50, offset=0) -> tuple[list, int]:
        where, args = [], []
        if status == "active":
            where.append(f"status IN ({','.join('?' * len(ACTIVE_JOB))})")
            args += ACTIVE_JOB
        elif status == "review":
            where.append("status = 'done' AND reviewed = 0")
        elif status:
            where.append("status = ?")
            args.append(status)
        if query:
            where.append("(filename LIKE ? OR vendor LIKE ? OR invoice_number LIKE ?)")
            args += [f"%{query}%"] * 3
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        total = self.row(f"SELECT COUNT(*) AS n FROM jobs {clause}", args)["n"]
        jobs = self.rows(f"SELECT id, created, filename, size, status, file_kept, pages, confidence, "
                         f"vendor, invoice_number, invoice_date, total, currency, warnings, reviewed "
                         f"FROM jobs {clause} ORDER BY created DESC LIMIT ? OFFSET ?",
                         [*args, limit, offset])
        active = [job["id"] for job in jobs if job["status"] in ACTIVE_JOB]
        if active:
            tasks = self.rows(f"SELECT {LIGHT_TASK} FROM tasks WHERE status IN ('queued', 'running') "
                              f"AND job_id IN ({','.join('?' * len(active))}) ORDER BY status DESC, id",
                              active)
            current = {}
            for task in tasks:
                current.setdefault(task["job_id"], task)
            for job in jobs:
                job["task"] = current.get(job["id"])
        return jobs, total

    # --- Tasks --------------------------------------------------------------------------

    def _refresh(self, db, job_id) -> None:
        tasks = [dict(row) for row in db.execute(
            "SELECT id, kind, status, finished, reviewed, result, corrected FROM tasks "
            "WHERE job_id = ? ORDER BY id", (job_id,))]
        best = preferred(tasks)
        output = task_output(best) if best else None
        data = output["data"] if output else None
        db.execute(
            "UPDATE jobs SET status = ?, preferred_task = ?, vendor = ?, invoice_number = ?, "
            "invoice_date = ?, total = ?, currency = ?, warnings = ?, reviewed = ? WHERE id = ?",
            (job_status(tasks), best["id"] if best else None,
             data and data["vendor"]["name"], data and data["invoice_metadata"]["invoice_number"],
             data and data["invoice_metadata"]["invoice_date"],
             data and data["financial_summary"]["total_ttc"],
             data and data["financial_summary"]["currency"],
             len(output["warnings"]) if output else None,
             1 if best and best["reviewed"] else 0, job_id))

    def add_task(self, job_id, kind, *, model=None, fields=None, priority=0) -> int:
        with self._tx() as db:
            cursor = db.execute(
                "INSERT INTO tasks (job_id, kind, model, fields, status, priority, created) "
                "VALUES (?,?,?,?, 'queued', ?, ?)", (job_id, kind, model, fields, priority, time.time()))
            self._refresh(db, job_id)
            return cursor.lastrowid

    def get_task(self, task_id):
        return self.row("SELECT * FROM tasks WHERE id = ?", (task_id,))

    def tasks(self, job_id) -> list:
        tasks = self.rows("SELECT * FROM tasks WHERE job_id = ? ORDER BY id", (job_id,))
        for task in tasks:
            for key in ("result", "corrected"):
                task[key] = json.loads(task[key]) if task[key] else None
        return tasks

    def front_priority(self) -> int:
        row = self.row("SELECT MAX(priority) AS p FROM tasks WHERE status = 'queued'")
        return max(row["p"] or 0, 0) + 1

    def waiting_count(self) -> int:
        return self.row("SELECT COUNT(*) AS n FROM tasks WHERE status = 'queued'")["n"]

    def claim(self, kind: str, skip_models=(), prefer=None, group_wait=0.0):
        """Take the next queued task of this kind, or None. Paused queues hand out nothing.

        Extractions go in extract_order_key order, `prefer` being the model setup in memory.
        """
        with self._tx() as db:
            if db.execute("SELECT 1 FROM settings WHERE key = 'paused' AND value = '1'").fetchone():
                return None
            if kind == "ocr":
                row = db.execute("SELECT id FROM tasks WHERE kind = 'ocr' AND status = 'queued' "
                                 "ORDER BY priority DESC, created, id LIMIT 1").fetchone()
            else:
                skip = f"AND t.model NOT IN ({','.join('?' * len(skip_models))})" if skip_models else ""
                ready = db.execute(f"SELECT t.id, t.model, t.fields, t.priority, t.created FROM tasks t "
                                   f"JOIN jobs j ON j.id = t.job_id "
                                   f"WHERE t.kind = 'extract' AND t.status = 'queued' "
                                   f"AND j.ocr_result IS NOT NULL {skip}", tuple(skip_models)).fetchall()
                now = time.time()
                row = min(ready, default=None, key=lambda task: extract_order_key(task, prefer, now, group_wait))
            if row is None:
                return None
            db.execute("UPDATE tasks SET status = 'running', started = ?, wait_reason = NULL, "
                       "progress = NULL, cancel_requested = 0 WHERE id = ?", (time.time(), row["id"]))
            task = dict(db.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone())
            self._refresh(db, task["job_id"])
            return task

    def requeue(self, task_id, reason: str, *, count_attempt: bool) -> None:
        with self._tx() as db:
            row = db.execute("SELECT job_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return
            db.execute("UPDATE tasks SET status = 'queued', started = NULL, progress = NULL, "
                       "wait_reason = ?, attempts = attempts + ? WHERE id = ? AND status = 'running'",
                       (reason, 1 if count_attempt else 0, task_id))
            self._refresh(db, row["job_id"])

    def set_progress(self, task_id, tokens: int) -> None:
        with self._tx() as db:
            db.execute("UPDATE tasks SET progress = ? WHERE id = ?", (tokens, task_id))

    def finish(self, task_id, status: str, **values) -> None:
        unknown = set(values) - set(TASK_COLUMNS)
        if unknown:
            raise ValueError(f"Unknown task columns: {unknown}")
        if "result" in values and values["result"] is not None:
            values["result"] = json.dumps(values["result"], ensure_ascii=False)
        with self._tx() as db:
            row = db.execute("SELECT job_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return  # deleted meanwhile
            assignments = "".join(f", {key} = ?" for key in values)
            db.execute(f"UPDATE tasks SET status = ?, finished = ?, progress = NULL{assignments} "
                       f"WHERE id = ?", (status, time.time(), *values.values(), task_id))
            self._refresh(db, row["job_id"])

    def cancel_requested(self, task_id) -> bool:
        row = self.row("SELECT cancel_requested FROM tasks WHERE id = ?", (task_id,))
        return row is None or bool(row["cancel_requested"])

    def cancel(self, task_id) -> str | None:
        """'cancelled' when it was waiting, 'cancelling' when it is running, else None."""
        with self._tx() as db:
            row = db.execute("SELECT job_id, status FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None or row["status"] not in ("queued", "running"):
                return None
            if row["status"] == "running":
                db.execute("UPDATE tasks SET cancel_requested = 1 WHERE id = ?", (task_id,))
                return "cancelling"
            db.execute("UPDATE tasks SET status = 'cancelled', finished = ?, error = 'Cancelled' "
                       "WHERE id = ?", (time.time(), task_id))
            self._refresh(db, row["job_id"])
            return "cancelled"

    def close_pending(self, job_id, status: str, message: str) -> int:
        """End the waiting extractions of a document that cannot be extracted."""
        with self._tx() as db:
            count = db.execute("UPDATE tasks SET status = ?, finished = ?, error = ? WHERE job_id = ? "
                               "AND kind = 'extract' AND status = 'queued'",
                               (status, time.time(), message, job_id)).rowcount
            self._refresh(db, job_id)
            return count

    def close_orphans(self) -> int:
        """Waiting extractions of documents whose reading failed or was cancelled can never run."""
        with self._tx() as db:
            rows = db.execute(
                "SELECT t.id, t.job_id FROM tasks t WHERE t.kind = 'extract' AND t.status = 'queued' "
                "AND (SELECT o.status FROM tasks o WHERE o.job_id = t.job_id AND o.kind = 'ocr' "
                "ORDER BY o.id DESC LIMIT 1) IN ('failed', 'cancelled')").fetchall()
            for row in rows:
                db.execute("UPDATE tasks SET status = 'cancelled', finished = ?, "
                           "error = 'Not run: the document could not be read' WHERE id = ?",
                           (time.time(), row["id"]))
                self._refresh(db, row["job_id"])
            return len(rows)

    def retry_job(self, job_id) -> int:
        """Run again every task of the document that failed or was cancelled."""
        ids = [row["id"] for row in self.rows(
            "SELECT id FROM tasks WHERE job_id = ? AND status IN ('failed', 'cancelled') ORDER BY id", (job_id,))]
        return sum(self.retry(task_id) for task_id in ids)

    def set_priority(self, task_id, priority: int) -> bool:
        with self._tx() as db:
            return bool(db.execute("UPDATE tasks SET priority = ? WHERE id = ? AND status = 'queued'",
                                   (priority, task_id)).rowcount)

    def retry(self, task_id) -> bool:
        with self._tx() as db:
            row = db.execute("SELECT job_id, kind FROM tasks WHERE id = ? AND status IN ('failed', 'cancelled')",
                             (task_id,)).fetchone()
            if row is None:
                return False
            db.execute("UPDATE tasks SET status = 'queued', attempts = 0, error = NULL, wait_reason = NULL, "
                       "started = NULL, finished = NULL, progress = NULL, cancel_requested = 0, "
                       "result = NULL, created = ? WHERE id = ?", (time.time(), task_id))
            self._refresh(db, row["job_id"])
            return True

    def failed_task_ids(self) -> list:
        return [row["id"] for row in self.rows("SELECT id FROM tasks WHERE status = 'failed' ORDER BY id")]

    def cancel_all_waiting(self) -> int:
        with self._tx() as db:
            jobs = [row["job_id"] for row in db.execute("SELECT DISTINCT job_id FROM tasks WHERE status = 'queued'")]
            count = db.execute("UPDATE tasks SET status = 'cancelled', finished = ?, error = 'Cancelled' "
                               "WHERE status = 'queued'", (time.time(),)).rowcount
            for job_id in jobs:
                self._refresh(db, job_id)
            return count

    def recover(self, max_attempts: int) -> int:
        """After a restart, tasks that were running go back to the queue (or fail if it keeps happening)."""
        with self._tx() as db:
            rows = db.execute("SELECT id, job_id, attempts FROM tasks WHERE status = 'running'").fetchall()
            for row in rows:
                if row["attempts"] + 1 >= max_attempts:
                    db.execute("UPDATE tasks SET status = 'failed', finished = ?, attempts = attempts + 1, "
                               "error = 'Interrupted by restarts too many times' WHERE id = ?",
                               (time.time(), row["id"]))
                else:
                    db.execute("UPDATE tasks SET status = 'queued', started = NULL, progress = NULL, "
                               "attempts = attempts + 1, wait_reason = 'Interrupted by a restart, will run again' "
                               "WHERE id = ?", (row["id"],))
                self._refresh(db, row["job_id"])
            return len(rows)

    def save_review(self, task_id, output: dict | None, reviewed: bool) -> None:
        with self._tx() as db:
            row = db.execute("SELECT job_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return
            if output is not None:
                db.execute("UPDATE tasks SET corrected = ? WHERE id = ?",
                           (json.dumps(output, ensure_ascii=False), task_id))
            db.execute("UPDATE tasks SET reviewed = ? WHERE id = ?",
                       (time.time() if reviewed else None, task_id))
            self._refresh(db, row["job_id"])

    def revert(self, task_id) -> None:
        """Drop a person's corrections and go back to what the model returned."""
        with self._tx() as db:
            row = db.execute("SELECT job_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
            if row is None:
                return
            db.execute("UPDATE tasks SET corrected = NULL WHERE id = ?", (task_id,))
            self._refresh(db, row["job_id"])

    def same_invoice(self, key: str, job_id: str) -> list:
        return self.rows("SELECT DISTINCT j.id, j.filename FROM tasks t JOIN jobs j ON j.id = t.job_id "
                         "WHERE t.status = 'done' AND t.duplicate_key = ? AND t.job_id != ?", (key, job_id))

    # --- Views for the queue and monitoring pages ---------------------------------------

    def queue_tasks(self) -> list:
        return self.rows(f"SELECT {', '.join('t.' + c.strip() for c in LIGHT_TASK.split(','))}, "
                         f"j.filename, j.ocr_result IS NOT NULL AS ocr_done FROM tasks t "
                         f"JOIN jobs j ON j.id = t.job_id WHERE t.status IN ('queued', 'running') "
                         f"ORDER BY t.priority DESC, t.created, t.id")

    def queue_counts(self) -> dict:
        return {(row["kind"], row["status"]): row["n"] for row in self.rows(
            "SELECT kind, status, COUNT(*) AS n FROM tasks WHERE status IN ('queued', 'running') "
            "GROUP BY kind, status")}

    def oldest_waiting(self) -> dict:
        return {row["kind"]: row["created"] for row in self.rows(
            "SELECT kind, MIN(created) AS created FROM tasks WHERE status = 'queued' GROUP BY kind")}

    def summary(self) -> dict:
        """The figures at the top of the Documents page, over every document."""
        marks = ",".join("?" * len(ACTIVE_JOB))
        return dict(self.row(
            f"SELECT COUNT(*) AS documents, COALESCE(SUM(pages), 0) AS pages, "
            f"COALESCE(SUM(status = 'done'), 0) AS extracted, "
            f"COALESCE(SUM(status = 'done' AND reviewed = 0), 0) AS to_review, "
            f"COALESCE(SUM(status IN ({marks})), 0) AS active FROM jobs", ACTIVE_JOB))

    def job_counts(self) -> dict:
        return {row["status"]: row["n"] for row in self.rows("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")}

    def recent_failed(self, limit=20) -> list:
        return self.rows("SELECT t.id, t.job_id, t.kind, t.model, t.fields, t.finished, t.error, "
                         "t.attempts, j.filename FROM tasks t JOIN jobs j ON j.id = t.job_id "
                         "WHERE t.status = 'failed' ORDER BY t.finished DESC LIMIT ?", (limit,))

    def preferred_output(self, job_id):
        row = self.row("SELECT t.id, t.model, t.fields, t.reviewed, t.result, t.corrected FROM jobs j "
                       "JOIN tasks t ON t.id = j.preferred_task WHERE j.id = ?", (job_id,))
        if row is None:
            return None
        return {"task": row["id"], "model": row["model"], "fields": row["fields"],
                "reviewed": row["reviewed"], **task_output(row)}

    # --- Retention ----------------------------------------------------------------------

    def cleanup(self, file_days: float, job_days: float, now=None) -> tuple[int, int]:
        now = now or time.time()
        files = jobs = 0
        if file_days > 0:
            for row in self.rows("SELECT id FROM jobs WHERE file_kept = 1 AND created < ? "
                                 f"AND status NOT IN ({','.join('?' * len(ACTIVE_JOB))})",
                                 (now - file_days * 86400, *ACTIVE_JOB)):
                shutil.rmtree(self.files_dir / row["id"], ignore_errors=True)
                with self._tx() as db:
                    db.execute("UPDATE jobs SET file_kept = 0 WHERE id = ?", (row["id"],))
                files += 1
        if job_days > 0:
            for row in self.rows("SELECT id FROM jobs WHERE created < ? "
                                 f"AND status NOT IN ({','.join('?' * len(ACTIVE_JOB))})",
                                 (now - job_days * 86400, *ACTIVE_JOB)):
                self.delete_job(row["id"])
                jobs += 1
        return files, jobs

    def size_on_disk(self) -> int:
        total = 0
        for path in self.dir.rglob("*"):
            try:
                total += path.stat().st_size if path.is_file() else 0
            except OSError:
                pass
        return total
