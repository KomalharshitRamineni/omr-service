"""The decoder's cross-attention fix (omr_service.homr_decoder_fix). That it reads pages as well as homr's own loop
is checked on real pages outside the tests (27 pages and the 112-page Polish benchmark, 2026-12-04); here: when it is
installed and where it looks for the edited decoder."""

import pytest
from homr.transformer import decoder_inference as di

from omr_service import homr_decoder_fix as fix


@pytest.fixture
def homr_loop(monkeypatch):
    monkeypatch.setattr(di.ScoreDecoder, "__init__", fix._homr_init)
    monkeypatch.setattr(di.ScoreDecoder, "generate", fix._homr_generate)


def test_off_with_the_setting(homr_loop, monkeypatch, tmp_path):
    monkeypatch.setenv("HOMR_DECODER_FIX", "0")
    assert fix.install() is False
    assert di.ScoreDecoder.generate is fix._homr_generate


def test_homrs_loop_kept_without_the_edited_decoder(homr_loop, monkeypatch, tmp_path):
    monkeypatch.delenv("HOMR_DECODER_FIX", raising=False)
    monkeypatch.setenv("HOMR_DECODER_STEP_MODEL", str(tmp_path / "missing.onnx"))
    assert fix.install() is False
    assert di.ScoreDecoder.generate is fix._homr_generate


def test_installed_when_the_edited_decoder_exists(homr_loop, monkeypatch, tmp_path):
    model = tmp_path / "step.onnx"
    model.write_bytes(b"")
    monkeypatch.delenv("HOMR_DECODER_FIX", raising=False)
    monkeypatch.setenv("HOMR_DECODER_STEP_MODEL", str(model))
    assert fix.install() is True
    assert di.ScoreDecoder.generate is fix.generate and di.ScoreDecoder.__init__ is fix._init


def test_default_place_is_next_to_homrs_decoder(monkeypatch):
    monkeypatch.delenv("HOMR_DECODER_STEP_MODEL", raising=False)
    path = fix.step_model_path("/models/decoder_pytorch_model_509-abc.onnx")
    assert str(path) == "/models/decoder_pytorch_model_509-abc-xattn-step.onnx"
