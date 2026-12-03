"""Each page's timing is stored and copied into the job's status.json, which the public status leaves out."""

import sys
from dataclasses import replace
from pathlib import Path

from helpers import make_pdf, run_worker, upload

from omr_service import jobs
from omr_service.pipeline import Homr
from omr_service.worker import process_next

FAKE_SERVER = [sys.executable, str(Path(__file__).with_name("fake_homr_server.py"))]


def submit(client, pages):
    res = upload(client, make_pdf(pages))
    assert res.status_code == 202, res.json()
    return res.json()["id"]


def test_each_page_records_its_timing(client, store, settings):
    job_id = submit(client, 2)
    settings = replace(settings, homr_server_cmd=FAKE_SERVER)
    homr = Homr(settings, slots=1)  # one worker with one homr process, as in Azure
    try:
        while process_next(store, settings, homr):
            pass
    finally:
        homr.close()
    status = jobs.load(store, job_id)
    assert status["status"] == "done"
    first, second = status["page_timings"]
    assert (first["page"], second["page"]) == (1, 2)
    assert first["homr_process_new"] and first["homr_page_in_process"] == 1  # homr loads its models here
    assert not second["homr_process_new"] and second["homr_page_in_process"] == 2
    for timing in (first, second):
        assert timing["ok"] and timing["attempt"] == 1 and timing["worker"]
        for key in ("worker_up_s", "get_s", "render_s", "homr_s", "after_upload_s"):
            assert timing[key] >= 0, key
        assert timing["started"] <= timing["finished"]
    assert first["worker"] == second["worker"]
    assert status["join_s"] >= 0
    body = client.get(f"/omr/{job_id}").json()
    assert "page_timings" not in body and "join_s" not in body


def test_a_skipped_page_has_its_timing_too(client, store, settings, monkeypatch):
    monkeypatch.setenv("FAKE_HOMR_FAIL", "p01")
    job_id = submit(client, 2)
    run_worker(store, replace(settings, homr_server_cmd=FAKE_SERVER))
    timings = {timing["page"]: timing for timing in jobs.load(store, job_id)["page_timings"]}
    assert timings[1]["ok"] is False and timings[2]["ok"] is True


def test_a_timing_that_cannot_be_saved_does_not_stop_the_page(client, store, settings, monkeypatch):
    put = store.put

    def put_failing_timings(name, data, content_type=None):
        if name.endswith(".timing"):
            raise OSError("storage unavailable")
        return put(name, data, content_type)

    monkeypatch.setattr(store, "put", put_failing_timings)
    job_id = submit(client, 1)
    run_worker(store, settings)
    status = jobs.load(store, job_id)
    assert status["status"] == "done" and status["page_timings"] == []
