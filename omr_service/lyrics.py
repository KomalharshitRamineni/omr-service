"""Reads the words printed under a voice part, which homr does not read. Same model and settings as corrector.py.

A page has words to read if it has a part on one staff beside another part (a voice with its piano). For each system the
model gets an image of the system and the voice's notes as homr read them, bar by bar, and gives each note its syllable.
A bar whose answer does not have one entry for each note is left without words.
"""

import re
import xml.etree.ElementTree as ET

from . import bar_text, corrector

INSTRUCTIONS = """You read the lyrics printed in a score. The image is one system: a voice part on one staff, with its \
words printed underneath, above the accompaniment.

For each listed bar you get the voice's notes in order, as an OMR program read them (it can be wrong about a pitch or a \
length). Give one entry for each of those notes, in the same order: the syllable printed under the note, exactly as \
spelled, with its punctuation. End a syllable with a hyphen if its word goes on at a later note. Give an empty entry for a \
note that has no syllable of its own, because the one before is held over it. If several verses are printed, read the \
first. Do not add words that are not printed, even if you know the song. If no words are printed under the voice, give \
empty entries."""

SCHEMA = corrector._object(bars={"type": "array", "items": corrector._object(
    bar={"type": "string"}, syllables={"type": "array", "items": {"type": "string"}})})


def voices(root):
    """The parts that may have words: those on one staff, on a page with more than one part."""
    parts = root.findall("part")
    sizes = [sum(i == j for j, _, _ in bar_text.staves(root)) for i in range(len(parts))]
    return [part for part, size in zip(parts, sizes) if size == 1] if len(parts) > 1 else []


def notes(measure):
    """The notes a syllable can stand under: not rests, further notes of a chord, grace notes or the ends of ties."""
    return [n for n in measure.findall("note") if n.find("pitch") is not None and n.find("chord") is None
            and n.find("grace") is None and not any(t.get("type") == "stop" for t in n.findall("tie"))]


def question(page, places, system, part):
    """The message about one system, or None if the voice only rests in it."""
    bars = {n: notes(m) for n, m in bar_text.measures(part).items() if n in places and places[n][0] == system}
    ys = [y for n in bars if places[n][2] for y in places[n][2]]
    if not ys or not any(bars.values()):
        return None
    pad = int(0.35 * (max(ys) - min(ys))) + 20
    strip = page.crop((0, max(0, min(ys) - pad), page.width, min(page.height, max(ys) + pad)))
    lines = ["Bars and the voice's notes:"]
    lines += [f"Bar {n}: {len(found)} notes: {' '.join(bar_text._pitch(note)[0] for note in found)}" for n, found in bars.items() if found]
    return [corrector._png(corrector._fit(strip, 2 * corrector.STRIP_HEIGHT)), {"type": "text", "text": "\n".join(lines)}]


def apply(part, answers):
    """Writes the syllables into the part; returns how many."""
    bars, count, inside = bar_text.measures(part), 0, False
    given = {re.sub(r"\D", "", str(a.get("bar", ""))): a.get("syllables") or [] for a in answers}
    for number, measure in bars.items():
        found, syllables = notes(measure), given.get(number, [])
        if len(found) != len(syllables):
            inside = False
            continue
        for note, syllable in zip(found, syllables):
            syllable = syllable.strip()
            goes_on, text = syllable.endswith("-"), syllable.rstrip("-").strip()
            if not text:
                continue
            lyric = bar_text._sub(note, "lyric", number="1")
            bar_text._sub(lyric, "syllabic", ("middle" if goes_on else "end") if inside else "begin" if goes_on else "single")
            bar_text._sub(lyric, "text", text)
            inside, count = goes_on, count + 1
    return count
