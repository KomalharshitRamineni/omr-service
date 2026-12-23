"""POST /warm: the upload page starts a worker ahead of an upload; the worker waits for pages, then exits."""

import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

from helpers import make_pdf, upload

from omr_service import jobs
from omr_service.pipeline import Homr
from omr_service.worker import Stay, process_next, run

FAKE_SERVER = [sys.executable, str(Path(__file__).with_name("fake_homr_server.py"))]


def queued(store):
    texts = []
    while (message := store.receive(60)):
        texts.append(message.text)
    return texts


def test_warm_queues_one_message_per_window(client, store):
    first = client.post("/warm")
    assert first.status_code == 202 and first.json() == {"warming": True}
    assert queued(store) == [jobs.WARM_MESSAGE]
    assert client.post("/warm").json() == {"warming": False}  # same window: no second worker
    assert queued(store) == []


def test_no_warm_while_pages_are_queued(client, store):
    assert upload(client, make_pdf(1)).status_code == 202
    assert client.post("/warm").json() == {"warming": False}
    assert not any(jobs.is_warm(text) for text in queued(store))


def test_warm_message_keeps_the_worker_waiting(store, settings):
    store.send(jobs.WARM_MESSAGE)
    stay = Stay()
    assert process_next(store, settings, stay=stay)  # taken, not dropped as "not a page"
    assert stay.active()
    assert store.receive(60) is None  # deleted from the queue
    assert not Stay().active()


def test_page_messages_are_not_warm():
    assert not jobs.is_warm(jobs.page_message("a" * 32, 1))
    assert not jobs.is_warm("a" * 32)
    assert not jobs.is_warm("not json")


def test_warm_worker_reads_a_pdf_uploaded_while_it_waits(client, store, settings):
    settings = replace(settings, warm_wait_s=3)
    assert client.post("/warm").json() == {"warming": True}
    homr = Homr(settings)
    started = time.time()
    worker = threading.Thread(target=run, args=(store, settings, homr))
    worker.start()
    time.sleep(1)  # the queue is empty now; without the warm-up the worker would have exited
    assert worker.is_alive()
    job_id = upload(client, make_pdf(2)).json()["id"]
    worker.join(timeout=30)
    homr.close()
    assert not worker.is_alive()
    assert client.get(f"/omr/{job_id}").json()["status"] == "done"
    assert time.time() - started >= 3  # it stayed for the whole wait


def test_worker_without_warm_up_exits_on_an_empty_queue(store, settings):
    started = time.time()
    run(store, settings, Homr(settings))
    assert time.time() - started < 1


def test_warm_up_starts_homr_processes_before_the_first_page(store, settings, tmp_path):
    settings = replace(settings, homr_server_cmd=FAKE_SERVER, page_workers=2)
    homr = Homr(settings)
    try:
        store.send(jobs.WARM_MESSAGE)
        assert process_next(store, settings, homr, Stay())
        servers = list(homr._idle.queue)
        assert len(servers) == 2 and all(s.proc is not None and s.proc.poll() is None for s in servers)
    finally:
        homr.close()


def test_with_a_warm_up_queue_one_warm_up_sends_warm_workers_messages_there(settings, store):
    from fastapi.testclient import TestClient

    from omr_service.app import create_app

    settings = replace(settings, warm_queue_name="omr-warm", warm_workers=3)
    with TestClient(create_app(settings, store)) as client:
        assert client.post("/warm").json() == {"warming": True}
    assert queued(store) == []  # nothing on the page queue
    assert [store.take_warm() for _ in range(4)] == [True, True, True, False]


def test_each_worker_a_warm_up_starts_keeps_one_message(store, settings):
    settings = replace(settings, warm_queue_name="omr-warm", warm_wait_s=2)
    store.send_warm(jobs.WARM_MESSAGE, 120)
    store.send_warm(jobs.WARM_MESSAGE, 120)
    started = time.time()
    workers = [threading.Thread(target=run, args=(store, settings, Homr(settings))) for _ in range(2)]
    for worker in workers:
        worker.start()
    time.sleep(0.5)
    store.send_warm(jobs.WARM_MESSAGE, 120)  # a later warm-up: left for a worker that starts after it
    for worker in workers:
        worker.join(timeout=10)
    assert time.time() - started >= 2  # both waited for pages
    assert store.take_warm() and not store.take_warm()  # the waiting workers did not take the later message


def test_a_worker_with_no_warm_up_message_left_exits_on_an_empty_queue(store, settings):
    settings = replace(settings, warm_queue_name="omr-warm")
    started = time.time()
    run(store, settings, Homr(settings))
    assert time.time() - started < 1


def test_another_stack_on_the_same_storage_warms_on_its_own(store, settings):
    live, test = replace(settings, queue_name="omr-pages"), replace(settings, queue_name="omr-pages-next")
    assert jobs.warm(store, test)
    store.delete(store.receive(60))  # taken by a worker; in Azure the stacks have a queue each
    assert jobs.warm(store, live)  # not stopped by the test stack's warm-up in the same window
