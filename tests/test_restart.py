"""Restarts and retention. Each test starts the app itself, on its own data folder."""
import time

import pytest
from conftest import wait_for
from fastapi.testclient import TestClient

from app import config
from app.main import SAMPLE, app
from app.store import Store


@pytest.fixture
def data_dir(tmp_path, monkeypatch, fake):
    fake.reset()
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    app.state.ollama = fake
    return tmp_path


def start():
    return TestClient(app, base_url="http://localhost")


def test_tasks_running_at_a_crash_run_again(data_dir):
    with start() as client:
        client.post("/api/queue/pause")
        job_id = client.post("/api/jobs", files=[("files", ("a.png", SAMPLE.read_bytes()))],
                             data={"runs": "nuextract3:full"}).json()["results"][0]["job_id"]
    # Simulate a crash in the middle of the reading.
    store = Store(data_dir)
    store.set_setting("paused", "0")
    store.rows("UPDATE tasks SET status = 'running', started = ? WHERE kind = 'ocr'", (time.time(),))
    store._db.commit()
    store.close()

    with start() as client:
        detail = client.get(f"/api/jobs/{job_id}").json()
        assert any("went back to the queue" in e["message"]
                   for e in client.get("/api/stats").json()["events"])
        done = wait_for(lambda: (j := client.get(f"/api/jobs/{job_id}").json())["status"] == "done" and j)
        assert done["tasks"][0]["attempts"] == 1 and detail


def test_repeated_crashes_give_up(data_dir):
    store = Store(data_dir)
    store.create_job("a" * 32, "a.png", "x", SAMPLE.read_bytes(), ".png")
    task_id = store.add_task("a" * 32, "ocr")
    store.rows("UPDATE tasks SET status = 'running', attempts = ? WHERE id = ?", (config.MAX_ATTEMPTS - 1, task_id))
    store._db.commit()
    assert store.recover(config.MAX_ATTEMPTS) == 1
    assert store.get_task(task_id)["status"] == "failed"
    assert store.get_job("a" * 32)["status"] == "failed"
    store.close()


def test_retention_removes_files_then_documents(data_dir):
    with start() as client:
        job_id = client.post("/api/jobs", files=[("files", ("a.png", SAMPLE.read_bytes()))],
                             data={"runs": "none"}).json()["results"][0]["job_id"]
        wait_for(lambda: client.get(f"/api/jobs/{job_id}").json()["status"] == "read")
        store = app.state.store
        assert store.cleanup(30, 0, now=time.time() + 31 * 86400) == (1, 0)
        assert client.get(f"/api/jobs/{job_id}/file").status_code == 410
        assert client.get(f"/api/jobs/{job_id}/ocr").status_code == 200  # the reading is kept
        assert store.cleanup(30, 60, now=time.time() + 61 * 86400) == (0, 1)
        assert client.get(f"/api/jobs/{job_id}").status_code == 404
