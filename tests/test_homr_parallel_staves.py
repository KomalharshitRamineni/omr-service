"""Staves read at the same time (omr_service.homr_parallel_staves). That the MusicXML stays the same is checked on
real pages outside the tests (27 pages, 2026-12-03); here: what install() changes, and the reader threads' sessions."""

import onnxruntime as ort
import pytest
from homr import main as homr_main
from homr import staff_parsing as sp
from homr import staff_parsing_tromr as tromr
from homr.transformer.configs import default_config

from omr_service import homr_parallel_staves as hps
from omr_service import homr_runner


@pytest.fixture
def installed(monkeypatch):
    """install(2) for one test; monkeypatch puts homr and ONNX Runtime back afterwards."""
    for module, name in ((ort, "InferenceSession"), (tromr, "predict_best"), (sp, "parse_staffs"),
                         (homr_main, "parse_staffs"), (hps, "_pool")):
        monkeypatch.setattr(module, name, getattr(module, name))
    hps.install(2, homr_runner._Session)
    yield
    hps._pool.shutdown()


def threads_of(session):
    return session.get_session_options().intra_op_num_threads


def test_install_replaces_homrs_staff_loop_and_reader(installed):
    assert homr_main.parse_staffs is hps.parse_staffs and sp.parse_staffs is hps.parse_staffs
    assert tromr.predict_best is hps.predict_best
    assert hps._pool._max_workers == 2


def test_staff_readers_get_one_thread_each_other_sessions_are_unchanged(installed):
    model = default_config.filepaths.decoder_path
    in_reader = hps._pool.submit(lambda: threads_of(ort.InferenceSession(model))).result()
    assert in_reader == 1
    options = ort.SessionOptions()
    options.intra_op_num_threads = 3
    assert threads_of(ort.InferenceSession(model, options)) == 3  # e.g. segmentation, on the calling thread


def test_each_reader_thread_keeps_its_own_staff_reader(installed, monkeypatch):
    import threading

    monkeypatch.setattr(hps, "Staff2Score", lambda config: object())
    both = threading.Barrier(2)

    def reader_twice():
        both.wait(timeout=5)  # both pool threads busy at once
        return threading.get_ident(), id(hps._reader(None)), id(hps._reader(None))

    results = [future.result() for future in [hps._pool.submit(reader_twice) for _ in range(2)]]
    (thread_a, a1, a2), (thread_b, b1, b2) = results
    assert thread_a != thread_b
    assert a1 == a2 and b1 == b2  # kept between staves
    assert a1 != b1  # not shared between threads
