"""Converts queued pages: `python -m omr_service.worker` takes pages off the queue until it is empty, then exits
(in Azure, a Container Apps job starts it when messages arrive, as many runs as the queue needs). `--watch`
keeps polling, for local runs.

Each page of a PDF is its own message, so the pages of one PDF are read at the same time by as many workers as
are running, PAGE_WORKERS pages per worker. homr stays loaded in each worker between pages (homr_server). The
worker that finishes a job's last page joins the pages into one score.

A page's message stays on the queue, hidden, while the page is read, and is deleted only once the page's result
(or the reason it was skipped) is stored and, if it was the job's last page, the pages are joined. If the worker
stops part-way, the message reappears and another run retries the page, up to MAX_ATTEMPTS deliveries; after that
the page is skipped. After an error (storage, network) the message is back within seconds (RETRY_DELAY_SECONDS).
A join is retried the same way, JOIN_RETRIES more times; then the job is marked failed, so none stays "running".

A warm-up message (POST /warm, sent when the upload page opens) starts a worker ahead of an upload: the worker
that takes it starts its homr processes and waits up to WARM_WAIT_SECONDS for pages before exiting. With a
warm-up queue (WARM_QUEUE_NAME), one warm-up sends WARM_WORKERS messages there, and each worker takes at most one
as it starts.

Each page's timing (which worker read it, how long that worker had been running, seconds spent fetching the PDF,
rendering and in homr, and whether the page started a homr process) is stored as pages/pNNN.timing, logged, and
copied into status.json by the joining worker with the join's own time. It is not in the public status."""

import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import jobs
from .config import Settings
from .corrector import Corrector
from .pipeline import ConversionError, Homr, convert_page, join_pages, seconds_since
from .storage import make_store

log = logging.getLogger("omr.worker")
WORKER = os.environ.get("CONTAINER_APP_REPLICA_NAME") or socket.gethostname()  # in Azure, the job execution's replica
STARTED = time.time()
JOIN_RETRIES = 2  # deliveries beyond MAX_ATTEMPTS, so a page read on its last attempt still gets three tries to join


class Stay:
    """Until when a worker waits for pages on an empty queue, after a warm-up message."""

    def __init__(self):
        self._until = 0.0
        self._lock = threading.Lock()

    def extend(self, seconds):
        with self._lock:
            self._until = max(self._until, time.time() + seconds)

    def active(self):
        return time.time() < self._until


def finish(store, status, error=None, warnings=(), check_bars=()):
    status.update(status="failed" if error else "done", error=error, warnings=list(warnings),
                  check_bars=list(check_bars), finished=time.time())
    jobs.save(store, status)


def _work_dir(settings):
    settings.work_dir.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(dir=settings.work_dir))


def save_timing(store, job_id, page, timings, ok):
    """Stores a page's timing before its result, so the worker that joins the pages finds it. Never fails the page."""
    timings.update(ok=ok, started=round(timings["started"], 2), finished=round(time.time(), 2))
    log.info("job %s page %d timing %s", job_id, page, json.dumps(timings))
    try:
        store.put(jobs.page_blob(job_id, page, "timing"), json.dumps(timings).encode(), "application/json")
    except Exception:
        log.exception("job %s page %d: timing not saved", job_id, page)


def page_timings(store, job_id, pages, created):
    """The stored timings of the given pages, each with its start counted from the upload (after_upload_s)."""
    found = []
    try:
        for page in sorted(pages):
            data = store.get(jobs.page_blob(job_id, page, "timing"))
            if data:
                timing = json.loads(data)
                if created:
                    timing["after_upload_s"] = round(timing["started"] - created, 2)
                found.append({"page": page, **timing})
    except Exception:
        log.exception("job %s: timings not read", job_id)
    return found


def retry_soon(store, settings, message):
    """Puts a message back on the queue for another try in a few seconds, not when its lease runs out (over 20
    minutes by default). If this fails too, the lease still brings it back."""
    try:
        store.extend(message, settings.retry_delay_s * message.dequeue_count)
    except Exception:
        log.exception("message %s not put back: it reappears when its lease runs out", message.id)


def last_try(settings, message):
    return message is None or message.dequeue_count >= settings.max_attempts + JOIN_RETRIES


def join_if_complete(store, settings, job_id, message=None):
    """Joins the job's pages if all are finished and no other worker has started joining them. The lock names the
    page message whose worker joins, so if that worker stops or fails, the same message's next delivery joins.
    An error is raised for the caller to retry; on the message's last try the job is marked failed instead."""
    status = jobs.load(store, job_id)
    if not status or status["status"] in ("done", "failed"):
        return
    files = jobs.page_files(store, job_id)
    finished = jobs.finished_pages(files)
    if len(finished) < status["pages_total"]:
        return
    lock, holder = jobs.blob(job_id, "join.lock"), message.id.encode() if message else b""
    if not store.create(lock, holder) and not (holder and store.get(lock) == holder):
        return  # another worker finished a page at the same moment and is joining
    work = None
    try:
        status["pages_done"] = len(finished)
        status["page_timings"] = page_timings(store, job_id, finished, status.get("created"))
        clock = time.perf_counter()
        work = _work_dir(settings)
        results, failures, corrected = {}, {}, {}
        for page in sorted(finished):
            if "musicxml" in files[page]:
                path = work / f"p{page:02d}" / f"p{page:02d}.musicxml"  # as the page was read
                path.parent.mkdir()
                path.write_bytes(store.get(jobs.page_blob(job_id, page, "musicxml")))
                results[page] = path
                if "corrected" in files[page]:
                    corrected[page] = json.loads(store.get(jobs.page_blob(job_id, page, "corrected")))
            else:
                failures[page] = store.get(jobs.page_blob(job_id, page, "error")).decode()
        try:
            result, warnings, check_bars = join_pages(results, failures, work / "result.musicxml", corrected)
            status["join_s"] = seconds_since(clock)
        except ConversionError as ex:
            skipped = [f"page {page} skipped: {failures[page]}" for page in sorted(failures)]
            finish(store, status, error=str(ex), warnings=skipped)
            return
        store.put(jobs.blob(job_id, "result.musicxml"), result, jobs.MUSICXML_TYPE)
        finish(store, status, warnings=warnings, check_bars=check_bars)
    except Exception:
        if not last_try(settings, message):
            raise
        log.exception("job %s: joining failed", job_id)
        finish(store, status, error="internal error")
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)


def convert_one_page(store, settings, homr, message, job_id, page, corrector=None):
    """Reads one page and stores its result, or the reason it was skipped. False if the page is to be tried again."""
    done = jobs.finished_pages(jobs.page_files(store, job_id))
    if page in done:  # delivered twice, or back because the join failed
        return True
    if message.dequeue_count > settings.max_attempts:
        store.put(jobs.page_blob(job_id, page, "error"), f"gave up after {settings.max_attempts} attempts".encode())
        return True
    store.put(jobs.page_blob(job_id, page, "start"), b"")
    timings = {"worker": WORKER, "worker_up_s": round(time.time() - STARTED, 2), "attempt": message.dequeue_count,
               "started": time.time()}
    work = _work_dir(settings)
    try:
        pdf = work / "input.pdf"
        clock = time.perf_counter()
        pdf.write_bytes(store.get(jobs.blob(job_id, "input.pdf")))
        timings["get_s"] = seconds_since(clock)
        try:
            xml = convert_page(pdf, page, work, settings, homr, timings, corrector)
        except ConversionError as ex:
            save_timing(store, job_id, page, timings, ok=False)
            store.put(jobs.page_blob(job_id, page, "error"), str(ex).encode())
        else:
            save_timing(store, job_id, page, timings, ok=True)
            done_by_model = {k: timings.get("corrector", {}).get(k) for k in ("changed", "syllables")}
            if any(done_by_model.values()):  # before the page itself, so the worker that joins finds it
                store.put(jobs.page_blob(job_id, page, "corrected"), json.dumps(done_by_model).encode(), "application/json")
            store.put(jobs.page_blob(job_id, page, "musicxml"), xml.read_bytes(), jobs.MUSICXML_TYPE)
    except Exception:
        log.exception("job %s page %d failed on attempt %d", job_id, page, message.dequeue_count)
        if message.dequeue_count < settings.max_attempts:
            return False
        save_timing(store, job_id, page, timings, ok=False)
        store.put(jobs.page_blob(job_id, page, "error"), b"internal error")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return True


def convert_message(store, settings, homr, message, job_id, page):
    """Reads a page message's page (or splits a whole-job message into pages) and joins the job if that was its last
    page. False if the page is to be tried again."""
    status = jobs.load(store, job_id)
    if not status or status["status"] in ("done", "failed"):
        return True
    if page is None:  # one message for the whole job: queue its pages instead
        jobs.send_pages(store, job_id, status["pages_total"])
        return True
    corrector = Corrector(settings, store)
    corrector = corrector if corrector.wants(status["pages_total"]) else None
    own = homr is None
    homr = homr or Homr(settings, slots=1)
    try:
        finished = convert_one_page(store, settings, homr, message, job_id, page, corrector)
    finally:
        if own:
            homr.close()
    if finished:
        join_if_complete(store, settings, job_id, message)
    return finished


def give_up(store, job_id):
    """Marks a job failed once one of its messages has had every try, so nobody waits for it."""
    status = jobs.load(store, job_id)
    if status and status["status"] not in ("done", "failed"):
        finish(store, status, error="internal error")


def process_next(store, settings, homr=None, stay=None):
    """Converts one queued page (or splits a whole-job message into pages, or takes a warm-up message).
    Returns False when the queue is empty."""
    # hidden long enough to render, read and correct one page, and to join the job
    message = store.receive(settings.render_timeout_s + settings.page_timeout_s + settings.corrector_timeout_s + 300)
    if not message:
        return False
    if jobs.is_warm(message.text):
        store.delete(message)
        if stay is not None:
            stay.extend(settings.warm_wait_s)
        if homr is not None:
            homr.start()
        return True
    try:
        job_id, page = jobs.read_message(message.text)
    except (ValueError, KeyError, TypeError):
        log.warning("dropping a message that is not a page: %.80r", message.text)
        store.delete(message)
        return True
    try:
        finished = convert_message(store, settings, homr, message, job_id, page)
    except Exception:
        if not last_try(settings, message):
            retry_soon(store, settings, message)
            raise
        log.exception("job %s: giving up", job_id)
        give_up(store, job_id)
        finished = True
    if finished:
        store.delete(message)
    else:
        retry_soon(store, settings, message)
    return True


def drain(store, settings, homr, stay=None, max_errors=3):
    """Converts pages until the queue is empty. An unexpected error (storage, network) is logged and the loop
    goes on, so one slot is not lost; the page's message is back within seconds. It stops after max_errors
    errors in a row."""
    errors = 0
    while errors < max_errors:
        try:
            if not process_next(store, settings, homr, stay):
                return
            errors = 0
        except Exception:
            errors += 1
            log.exception("error %d of %d in a row", errors, max_errors)
            time.sleep(2 * errors)


def run(store, settings, homr, watch=False):
    """Converts pages until the queue is empty and no warm-up wait is running (or forever with watch). With a
    warm-up queue, the worker first takes at most one warm-up message from it, and only now, as it starts: a
    worker that is already waiting never takes another, so each worker a warm-up starts keeps one."""
    stay = Stay()
    if settings.warm_queue_name and store.take_warm():
        stay.extend(settings.warm_wait_s)
        homr.start()
    while True:
        # PAGE_WORKERS pages at once, each with its own homr process from the pool
        threads = [threading.Thread(target=drain, args=(store, settings, homr, stay))
                   for _ in range(settings.page_workers)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        waiting = stay.active()
        if not watch and not waiting:
            return
        time.sleep(1 if waiting else 2)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("azure").setLevel(logging.WARNING)  # the SDK logs every request at INFO
    settings = Settings()
    store = make_store(settings)
    homr = Homr(settings)
    try:
        run(store, settings, homr, watch="--watch" in sys.argv[1:])
    finally:
        homr.close()


if __name__ == "__main__":
    main()
