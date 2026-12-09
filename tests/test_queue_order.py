"""The order extractions are taken in: priority, then the model setup in memory, within limits."""
import time

import pytest

from app.store import Store, extract_order_key

SETUPS = [("qwen3.5-4b", "essential"), ("nuextract3", "full"), ("qwen3.5-4b", "full"), ("nuextract3", "essential")]


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path)
    yield store
    store.close()


def add(store, n, model, fields, *, age=0.0, priority=0):
    """A read document with one waiting extraction, created `age` seconds ago."""
    job_id = f"{n:032d}"
    store.create_job(job_id, f"{n}.png", str(n), b"x", ".png")
    task_id = store.add_task(job_id, "extract", model=model, fields=fields, priority=priority)
    store.rows("UPDATE jobs SET ocr_result = '{}' WHERE id = ?", (job_id,))
    store.rows("UPDATE tasks SET created = ? WHERE id = ?", (time.time() - age, task_id))
    store._db.commit()
    return task_id


def take_all(store, prefer, group_wait=900.0):
    order = []
    while (task := store.claim("extract", prefer=prefer, group_wait=group_wait)) is not None:
        order.append(task["id"])
        prefer = (task["model"], task["fields"])
    return order


def test_same_setup_then_same_model_then_the_rest(store):
    ids = [add(store, n, *setup, age=100 - n) for n, setup in enumerate(SETUPS)]
    # In memory: NuExtract, full fields. Its other task, then the other NuExtract field set.
    assert take_all(store, ("nuextract3", "full")) == [ids[1], ids[3], ids[0], ids[2]]


def test_model_known_but_not_its_fields(store):
    ids = [add(store, n, *setup, age=100 - n) for n, setup in enumerate(SETUPS)]
    assert take_all(store, ("nuextract3", None)) == [ids[1], ids[3], ids[0], ids[2]]


def test_without_a_model_in_memory_the_oldest_runs_first(store):
    ids = [add(store, n, *setup, age=100 - n) for n, setup in enumerate(SETUPS)]
    assert store.claim("extract", prefer=None, group_wait=900)["id"] == ids[0]


def test_grouping_turned_off(store):
    ids = [add(store, n, *setup, age=100 - n) for n, setup in enumerate(SETUPS)]
    assert take_all(store, ("nuextract3", "full"), group_wait=0) == ids


def test_a_task_waiting_too_long_is_not_passed_over(store):
    old = add(store, 1, "qwen3.5-4b", "essential", age=1000)
    loaded = add(store, 2, "nuextract3", "full", age=10)
    assert take_all(store, ("nuextract3", "full")) == [old, loaded]


def test_priority_comes_before_the_loaded_model(store):
    loaded = add(store, 1, "nuextract3", "full", age=50)
    urgent = add(store, 2, "qwen3.5-4b", "essential", age=10, priority=1)
    assert take_all(store, ("nuextract3", "full")) == [urgent, loaded]


def test_unread_documents_and_skipped_models_wait(store):
    unread = add(store, 1, "nuextract3", "full", age=50)
    store.rows("UPDATE jobs SET ocr_result = NULL WHERE id = ?", (f"{1:032d}",))
    store._db.commit()
    other = add(store, 2, "qwen3.5-4b", "essential", age=10)
    assert store.claim("extract", ["qwen3.5-4b"], ("nuextract3", "full"), 900) is None
    assert store.claim("extract", prefer=("nuextract3", "full"), group_wait=900)["id"] == other
    assert unread


def test_order_key():
    task = {"id": 7, "model": "nuextract3", "fields": "full", "priority": 0, "created": 1000.0}
    assert extract_order_key(task, None, 1010.0, 900) == (0, 0, 0, 0, 1000.0, 7)
    assert extract_order_key(task, ("nuextract3", "full"), 1010.0, 900) == (0, 1, False, False, 1000.0, 7)
    assert extract_order_key(task, ("qwen3.5-4b", "full"), 1010.0, 900) == (0, 1, True, True, 1000.0, 7)
    assert extract_order_key(task, ("qwen3.5-4b", "full"), 1900.0, 900)[1] == 0
