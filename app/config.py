"""Settings, all overridable with environment variables."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _flag(name: str, default: str) -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


DATA_DIR = Path(os.getenv("OCR_DATA_DIR", ROOT / "data"))
ALLOWED_HOSTS = os.getenv("OCR_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")
LOG_LEVEL = os.getenv("OCR_LOG_LEVEL", "INFO")
# Git commit of the running code, set by the Docker build. The deploy checks it.
REVISION = os.getenv("APP_REVISION", "dev")

# Reading (OCR)
OCR_BACKEND = os.getenv("OCR_BACKEND", "ocria-nano")  # or "tesseract"
OCR_LANGUAGES = os.getenv("OCR_LANGUAGES", "fra+eng")  # Tesseract only
OCR_TESSDATA_PATH = os.getenv("OCR_TESSDATA_PATH") or None
OCR_WORKERS = max(1, int(os.getenv("OCR_WORKERS", "2")))
OCR_TIMEOUT_S = float(os.getenv("OCR_TIMEOUT_S", "180"))
MAX_PAGES = int(os.getenv("OCR_MAX_PAGES", "30"))
MAX_IMAGE_PIXELS = 60_000_000

# Uploads and queue
MAX_UPLOAD_BYTES = int(os.getenv("OCR_MAX_UPLOAD_MB", "25")) * 1024 * 1024
MAX_FILES_PER_UPLOAD = int(os.getenv("OCR_MAX_FILES_PER_UPLOAD", "50"))
MAX_WAITING = int(os.getenv("OCR_MAX_WAITING", "500"))
MAX_ATTEMPTS = max(1, int(os.getenv("OCR_MAX_ATTEMPTS", "3")))
MIN_FREE_DISK_MB = int(os.getenv("OCR_MIN_FREE_DISK_MB", "1024"))
FILE_RETENTION_DAYS = float(os.getenv("OCR_FILE_RETENTION_DAYS", "30"))  # 0 keeps originals forever
JOB_RETENTION_DAYS = float(os.getenv("OCR_JOB_RETENTION_DAYS", "0"))  # 0 keeps results forever

# Monitoring
METRICS_PORT = int(os.getenv("OCR_METRICS_PORT", "9101"))  # 0 disables the metrics server
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "").rstrip("/")

# Language model (Ollama), CPU only
LLM_URL = os.getenv("LLM_URL", "http://127.0.0.1:11435").rstrip("/")
LLM_NUEXTRACT_MODEL = os.getenv("LLM_NUEXTRACT_MODEL", "numind/nuextract3:q4_k_m")
LLM_QWEN_MODEL = os.getenv("LLM_QWEN_MODEL", "qwen3.5:4b")
DEFAULT_MODEL = os.getenv("LLM_DEFAULT_MODEL", "nuextract3")
DEFAULT_FIELDS = os.getenv("LLM_DEFAULT_FIELDS", "full")
LLM_THREADS = int(os.getenv("LLM_THREADS", "4"))
# Fixed per model: changing it between requests would make Ollama reload the model.
LLM_CONTEXT = int(os.getenv("LLM_CONTEXT", "20480"))
LLM_MAX_OUTPUT = int(os.getenv("LLM_MAX_OUTPUT", "8000"))
LLM_READ_TIMEOUT_S = float(os.getenv("LLM_READ_TIMEOUT_S", "900"))
LLM_KEEP_ALIVE = os.getenv("LLM_KEEP_ALIVE", "15m")  # frees the model's memory when idle
LLM_PULL_MISSING = _flag("LLM_PULL_MISSING", "true")
# Extractions with the model setup already in memory run first: the model is not reloaded and
# reuses the instructions it has already read. A task is passed over for that only during its
# first LLM_GROUP_WAIT_S seconds in the queue; 0 turns grouping off.
LLM_GROUP_WAIT_S = float(os.getenv("LLM_GROUP_WAIT_S", "900"))
# Addresses of Grafana and Prometheus as the browser sees them (through the SSH tunnel), for links.
GRAFANA_PUBLIC_URL = os.getenv("GRAFANA_PUBLIC_URL", "")
PROMETHEUS_PUBLIC_URL = os.getenv("PROMETHEUS_PUBLIC_URL", "")
