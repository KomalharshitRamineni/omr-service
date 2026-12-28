"""homr's other readings of a staff (omr_service.homr_readings), with a small made-up decoder in place of homr's: its
next symbol depends on every symbol before it, through the cache, as the real one's does."""

import random
from types import SimpleNamespace

import numpy as np
import pytest
from homr.transformer.vocabulary import Vocabulary

from omr_service import homr_readings as hr

VOCAB = Vocabulary()
RHYTHMS = [VOCAB.rhythm[r] for r in ("note_4", "note_8", "note_2", "rest_4", "barline")]
INPUTS = ("rhythms", "pitchs", "lifts", "articulations", "slurs")
LENGTH = 60


class Net:
    """Both of the decoder's networks and their bindings in one."""

    def __init__(self, seed):
        self.seed, self.inputs, self.names, self.runs = seed, {}, [], 0

    def bind_cpu_input(self, name, value):
        self.inputs[name] = value

    bind_ortvalue_input = bind_cpu_input

    def bind_output(self, name, *_):
        self.names.append(name)

    def run_with_iobinding(self, iobinding):
        self.runs += 1
        history = self.inputs["cache_in0"] + (tuple(int(self.inputs[name].item()) for name in INPUTS),)
        image = float(self.inputs["context"].sum()) if "context" in self.inputs else self.inputs["cache_in2"]
        assert int(self.inputs["cache_len"][0]) == len(history) - 1
        rng = random.Random(f"{self.seed} {image} {history}")
        rhythm = np.full(len(VOCAB.rhythm), -50.0)
        for r in RHYTHMS:
            rhythm[r] = rng.uniform(0, 3)
        rhythm[VOCAB.rhythm["EOS"]] = 60.0 if len(history) > LENGTH else -50.0
        heads = [rhythm] + [np.array([rng.random() for _ in v]) for v in (VOCAB.pitch, VOCAB.lift, VOCAB.position,
                                                                            VOCAB.articulation, VOCAB.slur)]
        values = [SimpleNamespace(numpy=lambda h=h: h[None, None, :]) for h in heads]
        values.append(SimpleNamespace(numpy=lambda: np.ones(2)))
        out = dict(zip(HEADS, values), cache_out0=history, cache_out2=image)
        self.outputs, self.names = [out[name] for name in self.names], []

    def get_outputs(self):
        return self.outputs


HEADS = ["rhythm", "pitch", "lift", "position", "articulation", "slur", "attention"]


def decoder(seed):
    net = Net(seed)
    inverse = {f"inv_{n}_vocab": {i: t for t, i in getattr(VOCAB, n).items()}
               for n in ("rhythm", "pitch", "lift", "articulation", "slur", "position")}
    return SimpleNamespace(net=net, step_net=net, io_binding=net, step_binding=net, device="cpu", device_id=0, max_seq_len=100,
                           eos_token=VOCAB.rhythm["EOS"], output_names=HEADS, step_outputs=[*HEADS, "cache_out0"],
                           step_caches=["cache_in0", "cache_in2"],
                           init_cache=lambda: ([(), 0.0], ["cache_in0", "cache_in2"], ["cache_out0", "cache_out2"]), **inverse)


def same(a, b):
    return hr._key(a["symbols"]) == hr._key(b["symbols"]) and a["steps"] == b["steps"] and a["logp"] == pytest.approx(b["logp"])


@pytest.mark.parametrize("seed", range(6))
def test_going_on_from_the_saved_state_reads_the_same_as_starting_again(seed):
    dec, context = decoder(seed), np.ones(3, dtype=np.float32)
    own = hr.read(dec, context, {})
    assert own["ended"] and len(own["symbols"]) == LENGTH and 0 < len(own["saved"]) <= hr.BRANCHES
    saved_steps = 0
    for _, i in hr.least_certain(own["steps"], {}):
        forced = {i: own["steps"][i][1]}
        child = hr.read(dec, context, forced, own, i)
        assert same(child, hr.read(dec, context, forced))
        assert not same(child, own)
        for _, j in hr.least_certain(child["steps"], forced):  # also at steps the first reading did not save
            both = {**forced, j: child["steps"][j][1]}
            before = dec.net.runs
            grandchild = hr.read(dec, context, both, child, j)
            middle = dec.net.runs
            assert same(grandchild, hr.read(dec, context, both))
            saved_steps += (dec.net.runs - middle) - (middle - before)
    assert saved_steps > 0


def test_homrs_own_reading_comes_first_and_the_others_differ():
    dec, context = decoder(1), np.ones(3, dtype=np.float32)
    own, *others = hr.readings(dec, context)
    assert hr._key(own) == hr._key(hr.read(dec, context, {})["symbols"])
    keys = [hr._key(r) for r in [own, *others]]
    assert others and len(set(keys)) == len(keys)
    assert all(s.coordinates is not None for s in own)


def test_if_the_other_readings_fail_homrs_is_still_delivered(monkeypatch):
    original = hr.read
    monkeypatch.setattr(hr, "read", lambda dec, context, forced, *more: original(dec, context, forced, *more) if not forced else 1 / 0)
    assert len(hr.readings(decoder(1), np.ones(3, dtype=np.float32))) == 1
