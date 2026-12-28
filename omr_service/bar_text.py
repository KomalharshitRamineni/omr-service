"""Bars of homr's MusicXML as short text and back, for the corrector (corrector.py). Standard library only.

Per staff, voices are separated by '||' and events by spaces; an event is 'rest/<d>', '<pitch>/<d>' or
'[<pitch> <pitch> ...]/<d>', then '~' if tied to the next note. <pitch> is the sounding pitch (C4 is middle C, F#3, Bb2,
## and bb for doubles); <d> is 1, 2, 4, 8, 16, 32 or 64, then '.' per dot, then 't' for a triplet value, or 'grace'.

A bar written from text has simple beams (within a beat) and no slurs, dynamics or articulations. It keeps the clef,
key, time signature and barlines of the bar it replaces.
"""

import copy
import math
import re
import xml.etree.ElementTree as ET
from fractions import Fraction

QUARTERS = {"1": Fraction(4), "2": Fraction(2), "4": Fraction(1), "8": Fraction(1, 2), "16": Fraction(1, 4),
            "32": Fraction(1, 8), "64": Fraction(1, 16)}
TYPES = {"1": "whole", "2": "half", "4": "quarter", "8": "eighth", "16": "16th", "32": "32nd", "64": "64th"}
NUMBERS = {name: number for number, name in TYPES.items()} | {"breve": "0", "128th": "128"}
SIGNS = {1: "#", 2: "##", -1: "b", -2: "bb"}
ALTER = {"#": 1, "##": 2, "b": -1, "bb": -2, "n": 0, None: 0}
STEPS = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
TOKEN = re.compile(r"\[[^\]]*\]\S*|\S+")  # a chord keeps its spaces
PITCH = re.compile(r"(?P<step>[A-G])(?P<sign>##|bb|#|b|n)?(?P<octave>-?\d)")
EVENT = re.compile(r"(?P<body>rest|\[[^\]]*\]|[A-G](?:##|bb|#|b|n)?-?\d)/"
                   r"(?P<value>grace|(?P<base>\d+)(?P<dots>\.*)(?P<triplet>t?))(?P<tie>~?)")
VOICES_A_STAFF = 4  # voices 1-4 on a part's first staff, 5-8 on its second, as homr numbers them


# ---- reading -------------------------------------------------------------------------------------------------------

def staves(root):
    """[(part index, staff number, name)] in score order: upper and lower for one piano part, otherwise named by part."""
    parts = root.findall("part")
    counts = [max([int(e.text) for e in part.iter("staves")] + [int(e.text) for e in part.iter("staff")] + [1])
              for part in parts]
    if counts == [2]:
        return [(0, 1, "upper"), (0, 2, "lower")]
    names = [(p.findtext("part-name") or "").strip().lower() or "part" for p in root.findall("part-list/score-part")]
    out = []
    for i, count in enumerate(counts):
        name = names[i] if i < len(names) else "part"
        if names.count(name) > 1:
            name += f" {names[:i + 1].count(name)}"
        out += [(i, s, name if count == 1 else f"{name} {('upper', 'lower')[s - 1] if count == 2 else f'staff {s}'}")
                for s in range(1, count + 1)]
    return out


def measures(part):
    return {m.get("number"): m for m in part.findall("measure")}


def _value(note, divisions):
    """A note's length as text, or None if MusicXML does not say."""
    if note.find("grace") is not None:
        return "grace"
    number, dots = NUMBERS.get(note.findtext("type") or ""), len(note.findall("dot"))
    if number is None:  # a whole-bar rest has no type: from its length
        length = Fraction(int(note.findtext("duration") or 0), divisions)
        for number, quarters in QUARTERS.items():
            for dots in range(3):
                if length == quarters * (2 - Fraction(1, 2 ** dots)):
                    return number + "." * dots
        return None
    return number + "." * dots + ("t" if note.find("time-modification") is not None else "")


def _pitch(note):
    p = note.find("pitch")
    step, octave = p.findtext("step"), int(p.findtext("octave"))
    alter = int(float(p.findtext("alter") or 0))
    return f"{step}{SIGNS.get(alter, '')}{octave}", 12 * octave + STEPS[step] + alter


def _starts_tie(note):
    return any(t.get("type") == "start" for t in note.findall("tie"))


def _bar(measure, divisions):
    """{staff number: text} of one <measure>."""
    voices = {}  # (staff, voice) -> events
    for note in measure.findall("note"):
        events = voices.setdefault((int(note.findtext("staff") or 1), note.findtext("voice") or "1"), [])
        pitch = _pitch(note) if note.find("pitch") is not None else None
        if note.find("chord") is not None and events and pitch:
            events[-1]["pitches"].append(pitch)
            events[-1]["tie"] |= _starts_tie(note)
        else:
            events.append({"pitches": [pitch] if pitch else [], "value": _value(note, divisions) or "4",
                           "tie": _starts_tie(note)})
    texts = {}
    for (staff, _), events in sorted(voices.items(), key=lambda v: (v[0][0], int(v[0][1]) if v[0][1].isdigit() else 0)):
        words = []
        for e in events:
            names = [name for name, _ in sorted(e["pitches"], key=lambda p: p[1])]
            body = "rest" if not names else names[0] if len(names) == 1 else f"[{' '.join(names)}]"
            words.append(f"{body}/{e['value']}{'~' if e['tie'] else ''}")
        texts.setdefault(staff, []).append(" ".join(words))
    return {staff: " || ".join(lines) for staff, lines in texts.items()}


def _walk(part):
    """(measure, divisions, bar length in force or None, length of the music in it) for every bar of a part."""
    divisions, full = 1, None
    for measure in part.findall("measure"):
        now = longest = Fraction(0)
        for e in measure:
            if e.tag == "attributes":
                divisions = int(e.findtext("divisions") or divisions)
                beats, beat_type = e.findtext("time/beats"), e.findtext("time/beat-type")
                if beats and beat_type:
                    full = Fraction(4 * sum(int(b) for b in beats.split("+")), int(beat_type))
            elif e.tag in ("backup", "forward") or (e.tag == "note" and e.find("grace") is None and e.find("chord") is None):
                length = Fraction(int(e.findtext("duration") or 0), divisions)
                now += -length if e.tag == "backup" else length
                longest = max(longest, now)
        yield measure, divisions, full, longest


def bar_texts(root):
    """({bar number: {staff name: text}}, {numbers of the bars that do not add up}). A short first or last bar may be a
    pickup or its other half, so it is not counted."""
    names = {(i, s): name for i, s, name in staves(root)}
    texts, odd = {}, set()
    for i, part in enumerate(root.findall("part")):
        bars = list(_walk(part))
        for n, (measure, divisions, full, length) in enumerate(bars):
            number = measure.get("number")
            found = _bar(measure, divisions)
            texts.setdefault(number, {}).update({names[i, s]: found.get(s, "(empty)") for j, s in names if j == i})
            if full is not None and (length > full or (length < full and 0 < n < len(bars) - 1)):
                odd.add(number)
    return texts, odd


def header(root):
    """The first key and time signature of every staff, as homr read them."""
    out = []
    parts = root.findall("part")
    for i, _, name in staves(root):
        fifths = parts[i].findtext("measure/attributes/key/fifths") or "0"
        beats, beat_type = (parts[i].findtext(f"measure/attributes/time/{t}") for t in ("beats", "beat-type"))
        out.append(f"{name}: key {int(fifths):+d} sharps, time {f'{beats}/{beat_type}' if beats and beat_type else '?'}")
    return "; ".join(out)


# ---- writing -------------------------------------------------------------------------------------------------------

def _event(token):
    m = EVENT.fullmatch(token)
    if not m:
        raise ValueError(f"cannot read {token!r}")
    body, grace = m["body"], m["value"] == "grace"
    pitches = [] if body == "rest" else body[1:-1].split() if body.startswith("[") else [body]
    if (body != "rest" and not pitches) or not all(PITCH.fullmatch(p) for p in pitches):
        raise ValueError(f"cannot read the pitches of {token!r}")
    if not grace and m["base"] not in QUARTERS:
        raise ValueError(f"unknown length in {token!r}")
    dots = 0 if grace else len(m["dots"])
    quarters = Fraction(0) if grace else QUARTERS[m["base"]] * (2 - Fraction(1, 2 ** dots))
    triplet = bool(m["triplet"])
    return {"pitches": pitches, "grace": grace, "quarters": quarters * Fraction(2, 3) if triplet else quarters,
            "type": "eighth" if grace else TYPES[m["base"]], "dots": dots, "triplet": triplet, "tie": bool(m["tie"])}


def parse(text):
    """A staff's text as voices of events. Raises ValueError if any of it cannot be read."""
    text = (text or "").strip()
    voices = [] if text in ("", "(empty)") else [[_event(t) for t in TOKEN.findall(v)] for v in text.split("||")]
    voices = [v for v in voices if v]
    if len(voices) > VOICES_A_STAFF:
        raise ValueError("too many voices on a staff")
    return voices


def length(voices):
    return max((sum((e["quarters"] for e in v), Fraction(0)) for v in voices), default=Fraction(0))


def _sub(parent, tag, text=None, **attributes):
    e = ET.SubElement(parent, tag, attributes)
    e.text = text
    return e


def _note(event, pitch, chord, voice, staff, divisions, beam):
    n = ET.Element("note")
    if event["grace"]:
        _sub(n, "grace")
    if chord:
        _sub(n, "chord")
    if pitch is None:
        _sub(n, "rest")
    else:
        m = PITCH.fullmatch(pitch)
        p = _sub(n, "pitch")
        _sub(p, "step", m["step"])
        if ALTER[m["sign"]]:
            _sub(p, "alter", str(ALTER[m["sign"]]))
        _sub(p, "octave", m["octave"])
    if not event["grace"]:
        duration = event["quarters"] * divisions
        if duration.denominator != 1:
            raise ValueError("a length is too fine to write")
        _sub(n, "duration", str(duration.numerator))
    if event["tie"] and pitch:
        _sub(n, "tie", type="start")
    _sub(n, "voice", str(voice))
    _sub(n, "type", event["type"])
    for _ in range(event["dots"]):
        _sub(n, "dot")
    if event["triplet"]:
        ratio = _sub(n, "time-modification")
        _sub(ratio, "actual-notes", "3")
        _sub(ratio, "normal-notes", "2")
    _sub(n, "staff", str(staff))
    if beam and not chord:
        _sub(n, "beam", beam, number="1")
    if event["tie"] and pitch:
        _sub(_sub(n, "notations"), "tied", type="start")
    return n


def _beams(events, beat):
    """begin, continue or end for each run of two or more short notes inside one beat."""
    marks, group, now = [None] * len(events), [], Fraction(0)

    def close():
        if len(group) > 1:
            marks[group[0]], marks[group[-1]] = "begin", "end"
            for i in group[1:-1]:
                marks[i] = "continue"
        group.clear()

    for i, e in enumerate(events):
        short = e["pitches"] and not e["grace"] and e["type"] in ("eighth", "16th", "32nd", "64th")
        if not short or now % beat == 0:
            close()
        if short:
            group.append(i)
        now += e["quarters"]
    close()
    return marks


def beat(part):
    """The beat notes are beamed in: a dotted quarter in 6/8, 9/8 and 12/8, otherwise the lower number's note."""
    beats, beat_type = part.findtext(".//time/beats") or "", part.findtext(".//time/beat-type") or ""
    if not beats.isdigit() or not beat_type.isdigit():
        return Fraction(1)
    if beat_type == "8" and int(beats) % 3 == 0 and int(beats) > 3:
        return Fraction(3, 2)
    return Fraction(4, int(beat_type))


def build(voices_by_staff, divisions, beat_length):
    """A <measure> from {staff number: voices as parse() gives them}."""
    measure, previous = ET.Element("measure"), Fraction(0)
    for staff, voices in sorted(voices_by_staff.items()):
        for v, events in enumerate(voices):
            if previous:
                _sub(_sub(measure, "backup"), "duration", str(int(previous * divisions)))
            voice = 1 + (staff - 1) * VOICES_A_STAFF + v
            for event, beam in zip(events, _beams(events, beat_length)):
                for i, pitch in enumerate(event["pitches"] or [None]):
                    measure.append(_note(event, pitch, i > 0, voice, staff, divisions, beam))
            previous = length([events])
    return measure


def common_divisions(roots):
    return math.lcm(192, *(int(d.text) for root in roots for d in root.iter("divisions")))


def rescale(root, target):
    """Changes every duration to target divisions of a quarter note."""
    for part in root.findall("part"):
        divisions = 1
        for e in part.iter():
            if e.tag == "divisions":
                divisions, e.text = int(e.text), str(target)
            elif e.tag == "duration":
                e.text = str(int(e.text) * target // divisions)


def replace(part, number, new, written):
    """Puts new (a <measure>) in the place of bar number, with that bar's layout and its clef, key and time at the start.
    A bar written from text also takes its barlines, and a clef change inside it, which goes to the bar's end."""
    index = next(i for i, m in enumerate(part) if m.tag == "measure" and m.get("number") == number)
    old, new = part[index], copy.deepcopy(new)

    def opening(measure):
        out = []
        for e in measure:
            if e.tag not in ("print", "attributes"):
                break
            out.append(e)
        return out

    for e in opening(new):
        new.remove(e)
    start = opening(old)
    for i, e in enumerate(start):
        new.insert(i, copy.deepcopy(e))
    if written:
        for e in old:
            if e.tag == "barline" and e.get("location") == "left":
                new.insert(len(start), copy.deepcopy(e))
            elif e.tag == "barline" or (e.tag == "attributes" and e not in start):
                new.append(copy.deepcopy(e))
    new.attrib.update(old.attrib)
    part[index] = new


def finish_ties(part, numbers):
    """Ends the ties that start or end in the given bars: a written note only says that a tie starts."""
    now, open_ties = Fraction(0), {}  # (staff, pitch) -> (when the tied note ends, its bar)
    for measure, divisions, _, music in list(_walk(part)):
        at = last = now
        for e in measure:
            if e.tag in ("backup", "forward"):
                step = Fraction(int(e.findtext("duration") or 0), divisions)
                at += -step if e.tag == "backup" else step
            if e.tag != "note" or e.find("grace") is not None:
                continue
            duration = Fraction(int(e.findtext("duration") or 0), divisions)
            if e.find("chord") is None:
                last, at = at, at + duration
            if e.find("pitch") is None:
                continue
            key = (e.findtext("staff") or "1", _pitch(e)[1])
            ends, bar = open_ties.pop(key, (None, None))
            here = measure.get("number")
            if ends == last and {bar, here} & numbers and not any(t.get("type") == "stop" for t in e.findall("tie")):
                tie = ET.Element("tie", type="stop")
                e.insert(list(e).index(e.find("duration")) + 1, tie)
                notations = e.find("notations")
                if notations is None:
                    notations = _sub(e, "notations")
                notations.insert(0, ET.Element("tied", type="stop"))
            if _starts_tie(e):
                open_ties[key] = (last + duration, here)
        now += music
