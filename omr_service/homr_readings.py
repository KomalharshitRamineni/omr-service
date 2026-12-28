"""homr's other readings of each staff, for the corrector (corrector.py). homr_server uses it when HOMR_READINGS=1.

homr reads a staff one symbol at a time and always takes the most likely next symbol. Here the staff is read the same
way (the first reading is homr's own, unchanged), and then again with the second most likely rhythm symbol forced at
each of the least certain steps (at most BRANCHES, where the two are within MARGIN). If bars of the staff differ in
length from its typical bar, up to ROUNDS rounds of such readings also look for one with fewer of them. A reading that
never ends, or is far less likely than homr's (MAX_DROP), is left out, and so are repeats. A staff homr is sure of has
no other readings, so clean print costs little.

read() is homr_decoder_fix.generate with the choice of symbol opened up; it needs that module's edited decoder. Up to
the forced step a reading is the same as the one it branches from, so it goes on from that one's saved state there
instead of from the start of the staff. The other readings carry no positions on the page: only homr's own reading is
used for those.
"""

import copy
import statistics
import threading
from fractions import Fraction

import numpy as np
from homr.music_xml_generator import GroupClock, add_tuplet_start_stop, group_into_chords, split_mixed_chords
from homr.simple_logging import eprint
from homr.transformer import decoder_inference as di
from homr.transformer import staff2score
from homr.transformer.vocabulary import EncodedSymbol, remove_duplicated_symbols
from homr.triplet_restoration import restore_unmarked_triplets

from . import homr_decoder_fix

MARGIN, BRANCHES, ROUNDS, MAX_DROP = 0.5, 6, 2, 20.0
HEADS = ("rhythm", "pitch", "lift", "position", "articulation", "slur")  # the decoder's outputs, in order
NOT_ALTERNATIVES = {"PAD", "BOS", "EOS", "[PAD]", "[BOS]", "[EOS]"}

_local = threading.local()


def _softmax(x):
    x = x.astype(np.float64)
    e = np.exp(x - x.max())
    return e / e.sum()


def _best_note(logits):
    """The most likely token other than "no note" (0 in every head but rhythm)."""
    return int(np.argmax(logits[1:])) + 1


def least_certain(steps, forced):
    """The steps to branch at: the BRANCHES smallest margins under MARGIN, as [(margin, step)]."""
    return sorted((margin, i) for i, (margin, second) in enumerate(steps)
                  if margin < MARGIN and second is not None and i not in forced)[:BRANCHES]


def read(dec, context, forced, parent=None, at=0):
    """One reading of a staff, with the rhythm tokens in forced ({step: token}) taken instead of the most likely ones.
    parent: the reading it branches from at step at; it goes on from the parent's last saved state up to there."""
    zero = np.array([[0]], dtype=np.int64)
    last = {"rhythm": np.array([[1]], dtype=np.int64), "pitch": zero, "lift": zero, "articulation": zero, "slur": zero}
    fixed, running = {}, {}  # cross-attention caches from the first step; self-attention caches of the last step
    symbols, steps, logp, saved = [], [], 0.0, {}  # saved: {step: (running, last, logp) before that step}
    # the parent saved the steps it was least certain of, so not always this one
    at = max((i for i in parent["saved"] if i <= at), default=0) if parent else 0
    if at:
        fixed, (running, last, logp) = parent["fixed"], parent["saved"][at]
        running, symbols, steps = dict(running), plain(parent["symbols"][:at]), parent["steps"][:at]
        saved = {i: state for i, state in parent["saved"].items() if i < at}
    else:
        cache, kv_in, kv_out = dec.init_cache()
    for step in range(at, dec.max_seq_len):
        before = (dict(running), last, logp)
        first = step == 0
        binding = dec.io_binding if first else dec.step_binding
        for name, head in (("rhythms", "rhythm"), ("pitchs", "pitch"), ("lifts", "lift"),
                           ("articulations", "articulation"), ("slurs", "slur")):
            binding.bind_cpu_input(name, last[head])
        binding.bind_cpu_input("cache_len", np.array([step], dtype=np.int64))
        if first:
            binding.bind_cpu_input("context", context)
            for name, value in zip(kv_in, cache, strict=True):
                binding.bind_ortvalue_input(name, value)
            names = dec.output_names + kv_out
        else:
            for name in dec.step_caches:
                binding.bind_ortvalue_input(name, fixed[name] if name in fixed else running[name])
            names = dec.step_outputs
        for name in names:
            binding.bind_output(name, dec.device, dec.device_id)
        (dec.net if first else dec.step_net).run_with_iobinding(iobinding=binding)
        outputs = binding.get_outputs()
        for name, value in zip(names[7:], outputs[7:], strict=True):
            target = fixed if first and homr_decoder_fix._is_cross_attention(name) else running
            target["cache_in" + name[len("cache_out"):]] = value
        logits = {head: outputs[i].numpy()[0, -1, :] for i, head in enumerate(HEADS)}
        ids = {head: int(logits[head].argmax()) for head in HEADS}

        p = _softmax(logits["rhythm"])
        order = np.argsort(p)[::-1]
        second = next((int(i) for i in order[1:] if dec.inv_rhythm_vocab[int(i)] not in NOT_ALTERNATIVES), None)
        steps.append((float(p[order[0]] - (p[second] if second is not None else 0.0)), second))
        if step and steps[-1][0] < MARGIN and second is not None and step not in forced:
            saved[step] = before
            branches = {i for _, i in least_certain(steps, forced)}
            saved = {i: state for i, state in saved.items() if i in branches}  # each holds up to some 10 MB
        if step in forced:
            ids["rhythm"] = forced[step]
            token = dec.inv_rhythm_vocab[forced[step]]
            if token.startswith("note") and ids["pitch"] == 0:
                ids["pitch"] = _best_note(logits["pitch"])
                ids["lift"] = ids["lift"] or _best_note(logits["lift"])
            elif not token.startswith(("note", "rest")):
                ids.update(pitch=0, lift=0, articulation=0, slur=0)
        logp += float(np.log(p[ids["rhythm"]]))
        if dec.inv_rhythm_vocab[ids["rhythm"]].startswith("note"):
            logp += float(np.log(_softmax(logits["pitch"])[ids["pitch"]]))
        if ids["rhythm"] == dec.eos_token:
            return {"symbols": symbols, "steps": steps, "logp": logp, "ended": True, "fixed": fixed, "saved": saved}
        sample = {head: np.array([[ids[head]]]) for head in HEADS}
        vocab = {"rhythm": dec.inv_rhythm_vocab, "pitch": dec.inv_pitch_vocab, "lift": dec.inv_lift_vocab,
                 "articulation": dec.inv_articulation_vocab, "slur": dec.inv_slur_vocab,
                 "position": dec.inv_position_vocab}
        symbols.append(EncodedSymbol(**{head: di.detokenize(sample[head], vocab[head])[0] for head in HEADS},
                                     coordinates=outputs[6].numpy()))
        last = {head: sample[head] for head in last}
    return {"symbols": symbols, "steps": steps, "logp": logp, "ended": False, "fixed": fixed, "saved": saved}


def plain(symbols):
    """Copies without the attention arrays, so that putting staves together for one reading does not change another."""
    out = []
    for symbol in symbols:
        symbol = copy.copy(symbol)
        symbol.coordinates = symbol.image_coordinates = None
        out.append(symbol)
    return out


def bar_lengths(symbols):
    """Bar lengths in quarter notes, timed as homr's MusicXML writer times them."""
    voice = restore_unmarked_triplets(remove_duplicated_symbols(plain(symbols)))
    lengths, length, clock = [], Fraction(0), GroupClock()
    for chord in split_mixed_chords(add_tuplet_start_stop(group_into_chords(voice))):
        if chord.is_barline() or (chord.symbols and chord.symbols[0].rhythm.startswith("timeSignature")):
            if length > 0:
                lengths.append(length)
                length, clock = Fraction(0), GroupClock()
            continue
        timed = [s.get_duration().fraction for s in chord.symbols
                 if s.rhythm.startswith(("note", "rest")) and s.get_duration().fraction > 0]
        if timed and not (len(chord.symbols) == 1 and chord.symbols[0].rhythm.endswith("m")):
            clock.wait_for_voices(chord)
            length = max(length, clock.time + max(timed))
            clock.advance(chord)
    return lengths + [length] if length > 0 else lengths


def odd_bars(symbols):
    """Bars longer than the staff's typical bar, or shorter and neither first nor last."""
    lengths = bar_lengths(symbols)
    if len(lengths) < 3:
        return 0
    typical = statistics.median(lengths)
    return sum(x > typical or (x < typical and 0 < i < len(lengths) - 1) for i, x in enumerate(lengths))


def _key(symbols):
    return tuple((s.rhythm, s.pitch, s.lift, s.position, s.articulation, s.slur) for s in symbols)


def readings(dec, context):
    """[homr's own reading, then the others], each a list of symbols. If the others fail, homr's is still delivered."""
    own = read(dec, context, {})
    try:
        return [own["symbols"], *_others(dec, context, own)]
    except Exception as ex:
        eprint(f"other readings of a staff left out: {type(ex).__name__}: {ex}")
        return [own["symbols"]]


def _others(dec, context, own):
    best, forced, odd, others = own, {}, odd_bars(own["symbols"]), []

    def usable(r):
        return r["ended"] and own["logp"] - r["logp"] <= MAX_DROP

    for turn in range(ROUNDS):
        if turn and not odd:
            break
        chosen = None
        for _, step in least_certain(best["steps"], forced):
            trial = {**forced, step: best["steps"][step][1]}
            r = read(dec, context, trial, best, step)
            if turn == 0:
                others.append(r)
            n = odd_bars(r["symbols"]) if odd and usable(r) else odd
            if n < odd and (chosen is None or (n, -r["logp"]) < (chosen[0], -chosen[1]["logp"])):
                if chosen:
                    chosen[1]["saved"] = {}
                chosen = (n, r, trial)
            else:
                r["saved"] = {}  # only the reading that is branched from next needs them
        if chosen is None:
            break
        odd, best, forced = chosen
    kept, seen = [], {_key(own["symbols"])}
    for r in [*others, best]:
        if usable(r) and _key(r["symbols"]) not in seen:
            seen.add(_key(r["symbols"]))
            kept.append(r["symbols"])
    return kept


def predict(reader, image):
    """Staff2Score.predict, keeping the staff's other readings for take()."""
    _local.others = []
    if getattr(reader.decoder, "step_net", None) is None:  # no edited decoder: homr's own reading only
        return reader.predict(image)
    context = reader.encoder.generate(staff2score._transform(image=image))
    if context.dtype != np.float32:
        context = context.astype(np.float32)
    own, *_local.others = readings(reader.decoder, context)
    return own


def take():
    """The other readings of the staff this thread read last."""
    others, _local.others = getattr(_local, "others", []), []
    return others
