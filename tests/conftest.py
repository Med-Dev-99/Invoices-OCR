"""Shared setup: a temporary data folder and a fake model server. OCR itself is real (OCRia-nano-1)."""
import io
import json
import os
import tempfile
import threading
import time

os.environ["OCR_DATA_DIR"] = tempfile.mkdtemp(prefix="ocr-test-")
os.environ["OCR_WORKERS"] = "1"
os.environ["OCR_METRICS_PORT"] = "0"
os.environ["PROMETHEUS_URL"] = ""

import pytest
from PIL import Image

from app import llm, schemas

ANSWER = {
    "vendor": {"name": "Exemple Transport SARL"},
    "customer": {"name": "Société Exemple SARL"},
    "invoice_metadata": {"invoice_number": "FA-2026-0042", "invoice_date": "2026-12-08"},
    "line_items": [{"description": "Transport", "item_type": "CHARGE", "amount_local": 3450.0}],
    "financial_summary": {"currency": "MAD", "subtotal_ht": 3450.0, "total_tax": 690.0, "total_ttc": 4140.0},
}


class FakeOllama:
    """Answers like Ollama. `gate` holds answers back until it is set; `fail_next` raises once."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.up = True
        self.installed = {model["tag"] for model in schemas.MODELS.values()}
        self.answer = ANSWER
        self.done_reason = "stop"
        self.gate = None
        self.fail_next = None
        self.calls = []
        self.pulls = []

    def _check(self):
        if not self.up:
            raise llm.ModelServerDown("connection refused")

    def version(self):
        self._check()
        return "fake-1"

    def models(self):
        self._check()
        return set(self.installed)

    def loaded(self):
        self._check()
        return []

    def pull(self, model, on_progress):
        self._check()
        self.pulls.append(model)
        on_progress(0.5)
        self.installed.add(model)

    def chat(self, body, call, on_progress):
        self._check()
        if body["model"] not in self.installed:
            raise llm.ModelMissing("model not found")
        self.calls.append(body)
        on_progress(12)
        if self.gate is not None:
            while not self.gate.wait(0.05):
                if call.cancelled.is_set():
                    raise llm.Cancelled()
        if call.cancelled.is_set():
            raise llm.Cancelled()
        if self.fail_next is not None:
            error, self.fail_next = self.fail_next, None
            raise error
        return {"content": json.dumps(self.answer), "done_reason": self.done_reason,
                "prompt_eval_count": 1500, "eval_count": 300,
                "prompt_eval_duration": 2e9, "eval_duration": 6e9}


@pytest.fixture(scope="session")
def fake():
    return FakeOllama()


def wait_for(check, timeout=60, every=0.1):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(every)
    raise AssertionError("timed out waiting")


def png(color="white", size=(600, 400)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def encrypted_pdf() -> bytes:
    from reportlab.pdfgen import canvas

    out = io.BytesIO()
    page = canvas.Canvas(out, encrypt="secret")
    page.drawString(100, 750, "FACTURE N 123")
    page.save()
    return out.getvalue()


__all__ = ["FakeOllama", "wait_for", "png", "encrypted_pdf", "threading"]
