"""Runs homr on one image with a fixed number of ONNX Runtime threads: python -m omr_service.homr_runner <image>.

homr creates its ONNX Runtime sessions without a thread count, so ONNX Runtime starts one thread per core it
can see. In a container that may use fewer CPUs than the host has, those threads compete for the container's
share and every page takes longer (2026-11-13, with homr under a 2-CPU limit: 5 pages in 143 s with the default
threads, 87 s with 2 threads, the same MusicXML). This runner gives every session homr creates
intra_op_num_threads = HOMR_ORT_THREADS (and one inter-op thread). On a GPU it also loads the model files
HOMR_GPU_PRECISION asks for (precision.py). homr itself is not modified.
"""

import os
import sys

import onnxruntime as ort

from omr_service import precision

THREADS = int(os.environ.get("HOMR_ORT_THREADS", "0"))
PRECISION = precision.choice()
_Session = ort.InferenceSession


class _ThreadLimitedSession(_Session):
    def __init__(self, path_or_bytes, sess_options=None, providers=None, provider_options=None, **kwargs):
        if THREADS > 0:
            sess_options = sess_options or ort.SessionOptions()
            sess_options.intra_op_num_threads = THREADS
            sess_options.inter_op_num_threads = 1
        path_or_bytes = precision.model_file(path_or_bytes, PRECISION)
        super().__init__(path_or_bytes, sess_options, providers, provider_options, **kwargs)


ort.InferenceSession = _ThreadLimitedSession

from homr import main as homr_main  # noqa: E402  (imported after the patch, so homr's sessions use it)
from homr.segmentation import inference_segnet  # noqa: E402
from homr.transformer import decoder_inference, encoder_inference  # noqa: E402


def _feed_what_was_loaded(cls, session_attribute):
    """homr marks a model fp16 because it asked for the fp16 file; with the fp32 file swapped in, feed it fp32."""
    init = cls.__init__

    def __init__(self, *args, **kwargs):
        init(self, *args, **kwargs)
        self.fp16 = precision.takes_fp16(getattr(self, session_attribute))

    cls.__init__ = __init__


if PRECISION != "fp16":
    _feed_what_was_loaded(inference_segnet.Segnet, "model")
    _feed_what_was_loaded(encoder_inference.Encoder, "encoder")
    _feed_what_was_loaded(decoder_inference.ScoreDecoder, "net")

if __name__ == "__main__":
    sys.exit(homr_main.main())
