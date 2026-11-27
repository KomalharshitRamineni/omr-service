import pytest

from omr_service import precision

SEGNET = "/m/homr/segmentation/segnet_308-3296ccd_fp16.onnx"
ENCODER = "/m/homr/transformer/encoder_pytorch_model_509-2293bba_fp16.onnx"
DECODER = "/m/homr/transformer/decoder_pytorch_model_509-2293bba_fp16.onnx"


def test_fp16_keeps_homrs_files():
    assert [precision.model_file(p, "fp16") for p in (SEGNET, ENCODER, DECODER)] == [SEGNET, ENCODER, DECODER]


def test_fp32_segmentation_swaps_only_the_segmentation_model():
    assert precision.model_file(SEGNET, "fp32-segmentation") == "/m/homr/segmentation/segnet_308-3296ccd.onnx"
    assert precision.model_file(ENCODER, "fp32-segmentation") == ENCODER
    assert precision.model_file(DECODER, "fp32-segmentation") == DECODER


def test_fp32_swaps_every_model():
    assert precision.model_file(ENCODER, "fp32") == "/m/homr/transformer/encoder_pytorch_model_509-2293bba.onnx"
    assert precision.model_file(DECODER, "fp32") == "/m/homr/transformer/decoder_pytorch_model_509-2293bba.onnx"


def test_fp32_files_and_models_given_as_bytes_are_left_alone():
    fp32 = "/m/homr/segmentation/segnet_308-3296ccd.onnx"
    assert precision.model_file(fp32, "fp32") == fp32
    assert precision.model_file(b"\x08\x07", "fp32") == b"\x08\x07"


def test_an_unknown_choice_is_refused(monkeypatch):
    monkeypatch.setenv("HOMR_GPU_PRECISION", "fp8")
    with pytest.raises(ValueError, match="HOMR_GPU_PRECISION"):
        precision.choice()


def test_the_default_is_homr_as_shipped(monkeypatch):
    monkeypatch.delenv("HOMR_GPU_PRECISION", raising=False)
    assert precision.choice() == "fp16"
