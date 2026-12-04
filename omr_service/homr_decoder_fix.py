"""homr's staff reader with its cross-attention reading the image encoding as cached (homr 0.7.1). Call install().

homr's decoder loop (transformer/decoder_inference.py, ScoreDecoder.generate) passes the staff's image encoding
(`context`, 1,280 positions) at the first step and, after it, `context[:, :1]` instead of the empty context its
training code (x-transformers) uses: homr's comment calls it a work-around for an ONNX Reshape error. Every later step
therefore appends a key and a value made from the encoding's first position to each of the 8 cross-attention caches,
so attention reads 1,280 + n positions with that one counted n + 1 times, and the growing caches are copied at every
step. Here the first step runs homr's own decoder and every later step runs an edited copy of it (made when the
image is built by tools/build_decoder_step.py, next to homr's file) whose cross-attention reads the 1,280 cached
positions as they are. The weights are unchanged.

Laptop, 4 threads, 27 pages (2026-12-04): 14% less time a page; the music the same on 20 pages and a few notes
different on 7. Polish benchmark (112 pages, scored as the service delivers them): mean OMR-NED 0.2613 -> 0.2601,
better on 36 pages, worse on 17, the same on 59.

HOMR_DECODER_FIX=0 leaves homr's own loop. generate below is homr 0.7.1's ScoreDecoder.generate (AGPL-3.0) with only
the decoder run per step changed. GPU and fp16 decoders keep homr's loop (the edited copy is fp32, for the CPU).
"""

import os
from pathlib import Path

import numpy as np
import onnxruntime as ort
from homr.simple_logging import eprint
from homr.transformer import decoder_inference as di
from homr.transformer.configs import default_config
from homr.transformer.vocabulary import EncodedSymbol

SUFFIX = "-xattn-step.onnx"


def step_model_path(decoder_path=None):
    """Where the edited copy of homr's decoder is: HOMR_DECODER_STEP_MODEL if set (e.g. outside the image), else next
    to homr's own decoder, where the image build puts it."""
    if os.environ.get("HOMR_DECODER_STEP_MODEL"):
        return Path(os.environ["HOMR_DECODER_STEP_MODEL"])
    decoder = Path(decoder_path or default_config.filepaths.decoder_path)
    return decoder.with_name(decoder.stem + SUFFIX)


_homr_init = di.ScoreDecoder.__init__
_homr_generate = di.ScoreDecoder.generate


def _init(self, *args, **kwargs):
    _homr_init(self, *args, **kwargs)
    self.step_net = None
    if self.fp16 or self.use_gpu:
        return
    # ort.InferenceSession as patched when the reader is made (homr_runner's thread count; one thread in a reader
    # thread of homr_parallel_staves), as for homr's own decoder
    self.step_net = ort.InferenceSession(str(step_model_path(self.config.filepaths.decoder_path)))
    self.step_binding = self.step_net.io_binding()
    self.step_outputs = [o.name for o in self.step_net.get_outputs()]
    self.step_caches = [i.name for i in self.step_net.get_inputs() if i.name.startswith("cache_in")]


def _is_cross_attention(cache_name):
    return int(cache_name[len("cache_out"):]) % 4 in (2, 3)


def generate(self, start_tokens, nonote_tokens, **kwargs):
    if self.step_net is None:
        return _homr_generate(self, start_tokens, nonote_tokens, **kwargs)
    if len(start_tokens.shape) == 1:
        start_tokens = start_tokens[None, :]

    out_rhythm = start_tokens
    out_pitch = out_lift = out_articulations = out_slurs = nonote_tokens
    cache, kv_input_names, kv_output_names = self.init_cache()
    context = kwargs["context"]
    fixed, running = {}, {}  # cross-attention caches from the first step; self-attention caches of the last step

    symbols: list[EncodedSymbol] = []
    for step in range(self.max_seq_len):
        first = step == 0
        binding = self.io_binding if first else self.step_binding
        binding.bind_cpu_input("rhythms", out_rhythm[:, -1:])
        binding.bind_cpu_input("pitchs", out_pitch[:, -1:])
        binding.bind_cpu_input("lifts", out_lift[:, -1:])
        binding.bind_cpu_input("articulations", out_articulations[:, -1:])
        binding.bind_cpu_input("slurs", out_slurs[:, -1:])
        binding.bind_cpu_input("cache_len", np.array([step], dtype=np.int64))
        if first:
            binding.bind_cpu_input("context", context)
            for name, cache_val in zip(kv_input_names, cache, strict=True):
                binding.bind_ortvalue_input(name, cache_val)
            output_names = self.output_names + kv_output_names
        else:
            for name in self.step_caches:
                binding.bind_ortvalue_input(name, fixed[name] if name in fixed else running[name])
            output_names = self.step_outputs
        for name in output_names:
            binding.bind_output(name, self.device, self.device_id)
        (self.net if first else self.step_net).run_with_iobinding(iobinding=binding)
        outputs = binding.get_outputs()
        for name, value in zip(output_names[7:], outputs[7:], strict=True):
            target = fixed if first and _is_cross_attention(name) else running
            target["cache_in" + name[len("cache_out"):]] = value

        # from here on as in homr: greedy decoding, the highest logit of each output
        rhythmsp, pitchsp, liftsp, positionsp, articulationsp, slursp = (o.numpy() for o in outputs[:6])
        attention = outputs[6].numpy()

        rhythm_sample = np.array([[rhythmsp[:, -1, :].argmax()]])
        pitch_sample = np.array([[pitchsp[:, -1, :].argmax()]])
        lift_sample = np.array([[liftsp[:, -1, :].argmax()]])
        articulation_sample = np.array([[articulationsp[:, -1, :].argmax()]])
        slur_sample = np.array([[slursp[:, -1, :].argmax()]])
        position_sample = np.array([[positionsp[:, -1, :].argmax()]])

        if rhythm_sample[0][0] == self.eos_token:
            break

        symbols.append(EncodedSymbol(
            rhythm=di.detokenize(rhythm_sample, self.inv_rhythm_vocab)[0],
            pitch=di.detokenize(pitch_sample, self.inv_pitch_vocab)[0],
            lift=di.detokenize(lift_sample, self.inv_lift_vocab)[0],
            articulation=di.detokenize(articulation_sample, self.inv_articulation_vocab)[0],
            slur=di.detokenize(slur_sample, self.inv_slur_vocab)[0],
            position=di.detokenize(position_sample, self.inv_position_vocab)[0],
            coordinates=attention,
        ))

        out_lift = np.concatenate((out_lift, lift_sample), axis=-1)
        out_pitch = np.concatenate((out_pitch, pitch_sample), axis=-1)
        out_rhythm = np.concatenate((out_rhythm, rhythm_sample), axis=-1)
        out_articulations = np.concatenate((out_articulations, articulation_sample), axis=-1)
        out_slurs = np.concatenate((out_slurs, slur_sample), axis=-1)

    return symbols


def install():
    """Replaces homr's decoder loop if HOMR_DECODER_FIX is not 0 and the edited decoder exists; returns whether."""
    if os.environ.get("HOMR_DECODER_FIX", "1") == "0":
        return False
    if not step_model_path().exists():
        eprint(f"homr_decoder_fix: {step_model_path()} not found; homr's own decoder loop is used")
        return False
    di.ScoreDecoder.__init__ = _init
    di.ScoreDecoder.generate = generate
    return True
