"""Which number format homr's models use on a GPU: HOMR_GPU_PRECISION.

homr 0.7.1 loads its fp16 model files (numbers stored in 16 bits: half the memory, and faster on a GPU) whenever
CUDA is available, and its fp32 files (32 bits, about 7 significant digits instead of 3) on the CPU. fp16 rounds
more: on homr 0.7.0 its segmentation model dropped a whole system on one page (ADR 0041); on 0.7.1, 2026-11-27,
it matched the CPU on 9 of 11 test pages and differed by 2-3 notes on the others. This setting picks the files
used on a GPU, so the three can be compared:
  fp16               homr as shipped (the default)
  fp32-segmentation  the segmentation model (staff lines, note heads, stems) in fp32, the transformer in fp16
  fp32               every model in fp32, as on the CPU
homr itself is not changed: homr_runner swaps the file an ONNX Runtime session is created from, and tells the code
that feeds each model which format the loaded file expects. Nothing changes on the CPU, where homr asks for the
fp32 files already.
"""

import os

CHOICES = ("fp16", "fp32-segmentation", "fp32")
_FP16 = "_fp16.onnx"


def choice():
    value = os.environ.get("HOMR_GPU_PRECISION", "fp16")
    if value not in CHOICES:
        raise ValueError(f"HOMR_GPU_PRECISION must be one of {', '.join(CHOICES)}, not {value!r}")
    return value


def model_file(path, precision):
    """The file to load in place of `path`: the fp32 twin of one of homr's fp16 files if `precision` asks for it."""
    if not isinstance(path, (str, os.PathLike)):
        return path  # a model given as bytes
    text = os.fspath(path)
    if not text.endswith(_FP16):
        return path
    segmentation = os.path.basename(text).startswith("segnet_")
    if precision == "fp32" or (precision == "fp32-segmentation" and segmentation):
        return text[: -len(_FP16)] + ".onnx"
    return path


def takes_fp16(session):
    """Does this ONNX Runtime session's model take fp16 numbers?"""
    return any(i.type == "tensor(float16)" for i in session.get_inputs())
