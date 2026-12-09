"""The app end to end: real OCR, fake model server. Every queue and failure case the app handles."""
import io
import threading

import pytest
from conftest import encrypted_pdf, png, wait_for
from fastapi.testclient import TestClient
from PIL import Image

from app import config, llm
from app.main import SAMPLE, app

SAMPLE_BYTES = SAMPLE.read_bytes()


@pytest.fixture(scope="module")
def client(fake):
    app.state.ollama = fake
    with TestClient(app, base_url="http://localhost") as test_client:
        wait_for(lambda: app.state.workers.server["up"])
        yield test_client


@pytest.fixture(autouse=True)
def clean(client, fake):
    fake.reset()
    client.post("/api/queue/resume")
    yield
    if fake.gate is not None:
        fake.gate.set()
    client.post("/api/queue/cancel-waiting")
    wait_for(lambda: not client.get("/api/queue").json()["running"], timeout=60)


def upload(client, files, **form):
    files = [("files", item) for item in files]
    data = {key: str(value).lower() if isinstance(value, bool) else value for key, value in form.items()}
    return client.post("/api/jobs", files=files, data=data)


def upload_one(client, data=SAMPLE_BYTES, name="invoice.png", **form):
    response = upload(client, [(name, data)], force=True, **form)
    assert response.status_code == 200, response.text
    result = response.json()["results"][0]
    assert result["outcome"] == "accepted", result
    return result["job_id"]


def job(client, job_id):
    return client.get(f"/api/jobs/{job_id}").json()


def wait_status(client, job_id, *statuses, timeout=60):
    return wait_for(lambda: (j := job(client, job_id))["status"] in statuses and j, timeout=timeout)


def variant(color=(255, 255, 254)) -> bytes:
    """The sample with one pixel changed: same text, different file."""
    image = Image.open(io.BytesIO(SAMPLE_BYTES)).convert("RGB")
    image.putpixel((0, 0), color)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


# --- Happy path -------------------------------------------------------------------------

def test_full_flow(client, fake):
    job_id = upload_one(client, runs="nuextract3:full")
    done = wait_status(client, job_id, "done", "failed")
    assert done["status"] == "done", done
    assert done["vendor"] == "Exemple Transport SARL" and done["total"] == 4140.0
    ocr_task, extract_task = done["tasks"]
    assert ocr_task["status"] == extract_task["status"] == "done"
    assert extract_task["output"]["data"]["invoice_metadata"]["invoice_number"] == "FA-2026-0042"
    assert extract_task["prompt_tokens"] == 1500 and extract_task["output_tokens"] == 300
    assert extract_task["output"]["fixes"] == []  # nothing in the sample for the strict formats to fix
    assert [m["role"] for m in fake.calls[-1]["messages"]] == ["template", "instructions", "user"]
    assert "FACTURE" in fake.calls[-1]["messages"][2]["content"]
    assert any("Read 1 page" in e["message"] for e in done["events"])

    ocr = client.get(f"/api/jobs/{job_id}/ocr").json()
    assert ocr["pages"][0]["lines"] and ocr["tables"]
    assert client.get(f"/api/jobs/{job_id}/pages/1.jpg").content.startswith(b"\xff\xd8")
    original = client.get(f"/api/jobs/{job_id}/file")
    assert original.content == SAMPLE_BYTES and "attachment" in original.headers["content-disposition"]
    assert client.get(f"/jobs/{job_id}").status_code == 200

    listed = client.get("/api/jobs", params={"q": "Exemple Transport"}).json()
    assert job_id in [j["id"] for j in listed["jobs"]]
    csv_text = client.get("/api/export", params={"format": "csv"}).text
    assert "FA-2026-0042" in csv_text and "Transport" in csv_text
    assert client.get("/api/export", params={"format": "json"}).json()[-1]["data"]["vendor"]["name"]

    stats = client.get("/api/stats").json()
    assert stats["tiles"]["documents"] >= 1 and stats["health"]["checks"]
    setup = next(s for s in stats["setups"] if s["model"] == "nuextract3" and s["fields"] == "full")
    assert setup["done"] >= 1 and setup["tokens_per_second"] == 50
    assert client.get("/api/health").json() == {"status": "ok", "revision": "dev"}
    assert client.get("/api/ready").status_code == 200


def test_each_model_setup_runs(client, fake):
    runs = "nuextract3:essential,qwen3.5-4b:full,qwen3.5-4b:essential"
    job_id = upload_one(client, runs=runs)
    done = wait_status(client, job_id, "done")
    wait_for(lambda: all(t["status"] == "done" for t in job(client, job_id)["tasks"]))
    qwen = [body for body in fake.calls if "format" in body]
    assert len(qwen) == 2 and len(fake.calls) == 3
    assert {(t["model"], t["fields"]) for t in done["tasks"] if t["kind"] == "extract"} == {
        ("nuextract3", "essential"), ("qwen3.5-4b", "full"), ("qwen3.5-4b", "essential")}


def test_ocr_only_then_extract_later(client, fake):
    job_id = upload_one(client, runs="none")
    assert wait_status(client, job_id, "read")["status"] == "read"
    response = client.post(f"/api/jobs/{job_id}/extract", json={"runs": ["qwen3.5-4b:essential"]})
    assert response.status_code == 202
    assert wait_status(client, job_id, "done")["vendor"]


# --- Uploads that are refused -----------------------------------------------------------

def test_duplicate_file_is_flagged_then_kept_on_request(client):
    first = upload_one(client, runs="none")
    response = upload(client, [("again.png", SAMPLE_BYTES)], runs="none")
    duplicate = response.json()["results"][0]
    assert duplicate["outcome"] == "duplicate" and duplicate["existing"]["id"]
    forced = upload(client, [("again.png", SAMPLE_BYTES)], runs="none", force=True).json()["results"][0]
    assert forced["outcome"] == "accepted" and forced["same_file_as"]
    assert job(client, first)["same_file"]


def test_rejected_files(client, monkeypatch):
    results = upload(client, [("empty.pdf", b""), ("notes.txt", b"hello"),
                              ("ok.png", variant((1, 2, 3)))], runs="none").json()["results"]
    assert [r["outcome"] for r in results] == ["rejected", "rejected", "accepted"]
    assert "empty" in results[0]["error"] and "supported" in results[1]["error"]

    monkeypatch.setattr(config, "MAX_UPLOAD_BYTES", 100)
    big = upload(client, [("big.png", SAMPLE_BYTES)], runs="none").json()["results"][0]
    assert big["outcome"] == "rejected" and "larger" in big["error"]

    monkeypatch.setattr(config, "MAX_FILES_PER_UPLOAD", 1)
    assert upload(client, [("a.png", b"1"), ("b.png", b"2")], runs="none").status_code == 413

    assert upload(client, [("a.png", b"1")], runs="nope:full").status_code == 400


def test_queue_full_and_low_disk(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_WAITING", 0)
    assert upload(client, [("a.png", variant((9, 9, 9)))], runs="none").status_code == 429
    monkeypatch.setattr(config, "MAX_WAITING", 500)
    monkeypatch.setattr(config, "MIN_FREE_DISK_MB", 10**9)
    assert upload(client, [("a.png", variant((9, 9, 9)))], runs="none").status_code == 507


def test_cross_site_post_is_refused(client):
    response = client.post("/api/queue/pause", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert not client.get("/api/settings").json()["paused"]


# --- Queue management -------------------------------------------------------------------

def test_pause_priority_and_cancel_waiting(client):
    client.post("/api/queue/pause")
    first = upload_one(client, data=variant((1, 1, 1)), runs="none")
    second = upload_one(client, data=variant((2, 2, 2)), runs="none")
    urgent = upload_one(client, data=variant((3, 3, 3)), runs="none", urgent=True)
    queue = client.get("/api/queue").json()
    order = [item["job_id"] for item in queue["waiting"]["ocr"]]
    assert order[:3] == [urgent, first, second] and queue["paused"]
    assert queue["waiting"]["ocr"][0]["block_reason"] == "The queue is paused"

    second_task = job(client, second)["tasks"][0]["id"]
    assert client.post(f"/api/tasks/{second_task}/front").json()["status"] == "queued"
    assert client.get("/api/queue").json()["waiting"]["ocr"][0]["job_id"] == second

    assert client.post(f"/api/tasks/{second_task}/cancel").json()["status"] == "cancelled"
    assert job(client, second)["status"] == "cancelled"
    assert client.post(f"/api/tasks/{second_task}/cancel").status_code == 409

    client.post("/api/queue/resume")
    for job_id in (first, urgent):
        assert wait_status(client, job_id, "read")["status"] == "read"
    started = {j: job(client, j)["tasks"][0]["started"] for j in (first, urgent)}
    assert started[urgent] < started[first]


def test_cancel_running_extraction(client, fake):
    fake.gate = threading.Event()
    job_id = upload_one(client, data=variant((4, 4, 4)), runs="nuextract3:full")
    wait_status(client, job_id, "extracting")
    task = job(client, job_id)["tasks"][1]
    running = wait_for(lambda: [i for i in client.get("/api/queue").json()["running"] if i["id"] == task["id"]])
    assert running[0]["tokens"] == 12 and 0 < running[0]["progress"] < 1
    assert client.post(f"/api/tasks/{task['id']}/cancel").json()["status"] == "cancelling"
    assert wait_status(client, job_id, "cancelled")["tasks"][1]["status"] == "cancelled"
    # And it can run again.
    fake.gate.set()
    assert client.post(f"/api/tasks/{task['id']}/retry").status_code == 200
    assert wait_status(client, job_id, "done")["status"] == "done"


def test_extractions_of_the_loaded_model_run_first(client, fake):
    fake.gate = threading.Event()
    first = upload_one(client, data=variant((8, 8, 1)), runs="nuextract3:full")
    wait_status(client, first, "extracting")
    other = upload_one(client, data=variant((8, 8, 2)), runs="qwen3.5-4b:essential")
    same = upload_one(client, data=variant((8, 8, 3)), runs="nuextract3:full")
    for job_id in (other, same):
        wait_status(client, job_id, "waiting")
    waiting = client.get("/api/queue").json()["waiting"]["extract"]
    assert [(i["job_id"], i["position"], i["grouped"]) for i in waiting] == [(same, 1, True), (other, 2, False)]
    assert waiting[0]["eta_done"] <= waiting[1]["eta_start"]

    fake.gate.set()
    started = {j: wait_status(client, j, "done")["tasks"][1]["started"] for j in (first, other, same)}
    assert started[first] < started[same] < started[other]


def test_cancel_all_waiting_and_retry_all_failed(client, fake):
    client.post("/api/queue/pause")
    ids = [upload_one(client, data=variant((5, 5, n)), runs="qwen3.5-4b:essential") for n in range(3)]
    assert client.post("/api/queue/cancel-waiting").json()["cancelled"] == 6
    assert all(job(client, j)["status"] == "cancelled" for j in ids)
    assert client.post(f"/api/jobs/{ids[0]}/retry").json()["retried"] == 2
    client.post("/api/queue/resume")
    assert wait_status(client, ids[0], "done")["status"] == "done"

    fake.done_reason = "length"
    job_id = upload_one(client, data=variant((6, 6, 6)), runs="qwen3.5-4b:full")
    failed = wait_status(client, job_id, "failed")
    assert "cut off" in failed["tasks"][1]["error"] and failed["tasks"][1]["attempts"] == 0
    fake.done_reason = "stop"
    assert client.post("/api/queue/retry-failed").json()["retried"] >= 1
    assert wait_status(client, job_id, "done")["status"] == "done"


# --- Model server problems --------------------------------------------------------------

def test_model_server_down_then_back(client, fake):
    fake.up = False
    app.state.workers.check_models()
    job_id = upload_one(client, data=variant((7, 7, 7)), runs="nuextract3:full")
    wait_status(client, job_id, "waiting")
    item = client.get("/api/queue").json()["waiting"]["extract"][0]
    assert item["block_reason"] == "The model server is not answering" and item["eta_start"] is None
    ready = client.get("/api/ready")
    assert ready.status_code == 503 and any(c["name"] == "Model server" and c["status"] == "fail"
                                            for c in ready.json()["checks"])
    assert client.get("/api/health").status_code == 200  # the app itself is fine
    fake.up = True
    app.state.workers.check_models()
    assert wait_status(client, job_id, "done")["status"] == "done"
    assert any("answers again" in e["message"] for e in client.get("/api/stats").json()["events"])


def test_lost_connection_is_retried(client, fake):
    fake.fail_next = llm.ModelError("Lost the connection to the model server")
    job_id = upload_one(client, data=variant((8, 8, 8)), runs="nuextract3:essential")
    done = wait_status(client, job_id, "done", "failed")
    assert done["status"] == "done" and done["tasks"][1]["attempts"] == 1
    assert any("attempt 1 of" in e["message"] for e in done["events"])


def test_timeout_is_not_retried(client, fake):
    fake.fail_next = llm.ModelError("No answer from the model for 900 s", retryable=False)
    job_id = upload_one(client, data=variant((8, 8, 9)), runs="nuextract3:essential")
    failed = wait_status(client, job_id, "failed")
    assert "No answer" in failed["tasks"][1]["error"]


def test_missing_model_is_downloaded(client, fake):
    fake.installed.discard(config.LLM_QWEN_MODEL)
    app.state.workers.check_models()
    wait_for(lambda: fake.pulls == [config.LLM_QWEN_MODEL])
    wait_for(lambda: app.state.workers.models["qwen3.5-4b"]["available"])
    job_id = upload_one(client, data=variant((9, 9, 1)), runs="qwen3.5-4b:full")
    assert wait_status(client, job_id, "done")["status"] == "done"


# --- Documents that cannot be processed -------------------------------------------------

def test_password_protected_pdf(client):
    job_id = upload_one(client, data=encrypted_pdf(), name="locked.pdf", runs="nuextract3:full")
    failed = wait_status(client, job_id, "failed")
    ocr_task, extract_task = failed["tasks"]
    assert "password" in ocr_task["error"] and extract_task["status"] == "cancelled"
    response = client.post(f"/api/jobs/{job_id}/extract", json={"runs": ["nuextract3:full"]})
    assert response.status_code == 409


def test_blank_document(client):
    job_id = upload_one(client, data=png(), name="blank.png", runs="nuextract3:full")
    done = wait_for(lambda: (j := job(client, job_id))["tasks"][1]["status"] == "failed" and j)
    assert "No text" in done["tasks"][1]["error"] and "No text was found" in done["ocr_warnings"][0]
    assert client.post(f"/api/jobs/{job_id}/extract", json={"runs": ["nuextract3:full"]}).status_code == 409


def test_delete_while_extracting(client, fake):
    fake.gate = threading.Event()
    job_id = upload_one(client, data=variant((10, 10, 10)), runs="nuextract3:full")
    wait_status(client, job_id, "extracting")
    assert client.delete(f"/api/jobs/{job_id}").status_code == 204
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
    wait_for(lambda: not client.get("/api/queue").json()["running"])
    assert client.get("/api/health").json()["status"] == "ok"


# --- Results ----------------------------------------------------------------------------

def test_same_invoice_twice_is_flagged(client):
    first = upload_one(client, data=variant((11, 11, 11)), runs="nuextract3:full")
    wait_status(client, first, "done")
    second = upload_one(client, data=variant((12, 12, 12)), runs="nuextract3:full")
    warnings = wait_status(client, second, "done")["tasks"][1]["output"]["warnings"]
    assert any("Possible duplicate invoice" in w for w in warnings)


def test_review_and_correct(client):
    job_id = upload_one(client, data=variant((13, 13, 13)), runs="nuextract3:full")
    task = wait_status(client, job_id, "done")["tasks"][1]
    data = task["output"]["data"]
    data["invoice_metadata"]["invoice_number"] = "WRONG-1"
    saved = client.put(f"/api/tasks/{task['id']}/data", json={"data": data}).json()
    assert any("WRONG-1" in w for w in saved["warnings"])
    after = job(client, job_id)
    assert after["reviewed"] and after["invoice_number"] == "WRONG-1"
    assert after["tasks"][1]["corrected"] and after["tasks"][1]["original"]["data"]
    assert job_id not in [j["id"] for j in client.get("/api/jobs", params={"status": "review"}).json()["jobs"]]

    client.put(f"/api/tasks/{task['id']}/data", json={"data": None, "reviewed": False})
    reverted = job(client, job_id)
    assert reverted["invoice_number"] == "FA-2026-0042" and not reverted["reviewed"]
    assert client.post(f"/api/tasks/{task['id']}/review", json={"reviewed": True}).json()["reviewed"]


def test_settings_default_runs(client):
    client.put("/api/settings", json={"default_runs": ["qwen3.5-4b:essential"]})
    assert client.get("/api/options").json()["default_runs"] == ["qwen3.5-4b:essential"]
    job_id = upload_one(client, data=variant((14, 14, 14)))
    assert job(client, job_id)["tasks"][1]["model"] == "qwen3.5-4b"
    assert client.put("/api/settings", json={"default_runs": ["bad"]}).status_code == 400
    client.put("/api/settings", json={"default_runs": ["nuextract3:full"]})


def test_pages_and_scripts_are_checked_again_on_each_visit(client):
    for path in ("/", "/static/style.css", "/static/documents.js"):
        assert client.get(path).headers["cache-control"] == "no-cache"
    assert client.get("/api/jobs").headers["cache-control"] == "no-store"


def test_documents_summary(client):
    before = client.get("/api/jobs").json()["summary"]
    job_id = upload_one(client, data=variant((15, 15, 15)), runs="nuextract3:full")
    wait_status(client, job_id, "done")
    after = client.get("/api/jobs", params={"status": "failed"}).json()["summary"]
    assert after["documents"] == before["documents"] + 1 and after["pages"] == before["pages"] + 1
    assert after["extracted"] == before["extracted"] + 1 and after["to_review"] == before["to_review"] + 1
    assert after["active"] == 0
