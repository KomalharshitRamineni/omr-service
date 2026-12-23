"""What happens when something fails part-way: the page or the join is tried again soon, and no job stays "running"."""

import time
from dataclasses import replace

import pytest
from helpers import make_pdf, run_worker, upload

from omr_service import jobs, worker
from omr_service.worker import process_next


def submit(client, pages=1):
    res = upload(client, make_pdf(pages))
    assert res.status_code == 202, res.json()
    return res.json()["id"]


def fail_first(monkeypatch, target, name, times):
    """target.name raises for its first calls, then works. Returns the list of calls made."""
    real, calls = getattr(target, name), []

    def flaky(*args, **kwargs):
        calls.append(args)
        if len(calls) <= times:
            raise OSError("storage unavailable")
        return real(*args, **kwargs)

    monkeypatch.setattr(target, name, flaky)
    return calls


def work_through(store, settings):
    """Takes messages until none is left, as drain does, going on after an error."""
    for _ in range(20):
        try:
            if not process_next(store, settings):
                return
        except OSError:
            pass
    raise AssertionError("the queue never emptied")


@pytest.fixture
def at_once(settings):
    return replace(settings, retry_delay_s=0)


def test_an_error_before_the_join_is_retried(client, store, at_once, monkeypatch):
    job_id = submit(client, 2)
    fail_first(monkeypatch, worker, "join_if_complete", times=2)
    work_through(store, at_once)
    assert client.get(f"/omr/{job_id}").json()["status"] == "done"
    assert store.queue_length() == 0


@pytest.mark.parametrize("name", ["page_timings", "join_pages"])
def test_an_error_after_the_lock_is_retried_by_the_same_message(client, store, at_once, monkeypatch, name):
    job_id = submit(client, 2)
    calls = fail_first(monkeypatch, worker, name, times=1)
    work_through(store, at_once)
    assert len(calls) == 2
    assert client.get(f"/omr/{job_id}").json()["status"] == "done"
    assert client.get(f"/omr/{job_id}/musicxml").status_code == 200


def test_a_join_whose_worker_stopped_is_taken_over(client, store, at_once):
    job_id = submit(client)
    message = store.receive(0)  # its lease runs out at once
    store.put(jobs.page_blob(job_id, 1, "error"), b"no staffs found")
    assert store.create(jobs.blob(job_id, "join.lock"), message.id.encode())  # it stopped while joining
    run_worker(store, at_once)
    assert client.get(f"/omr/{job_id}").json()["status"] == "failed"  # joined: no page could be read


@pytest.mark.parametrize("name", ["join_if_complete", "join_pages"])
def test_a_join_that_never_works_fails_the_job(client, store, at_once, monkeypatch, name):
    job_id = submit(client)
    calls = fail_first(monkeypatch, worker, name, times=99)
    work_through(store, at_once)
    body = client.get(f"/omr/{job_id}").json()
    assert body["status"] == "failed" and body["error"] == "internal error"
    assert len(calls) == at_once.max_attempts + worker.JOIN_RETRIES
    assert store.queue_length() == 0


def test_a_page_is_retried_after_seconds(client, store, settings, monkeypatch):
    settings = replace(settings, retry_delay_s=1)
    job_id = submit(client)
    fail_first(monkeypatch, worker, "convert_page", times=1)
    assert process_next(store, settings)  # fails; the message is hidden for a second
    assert store.receive(60) is None
    time.sleep(1.1)
    run_worker(store, settings)
    assert client.get(f"/omr/{job_id}").json()["status"] == "done"
