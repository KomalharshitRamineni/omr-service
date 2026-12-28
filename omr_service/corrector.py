"""A vision language model checks the bars homr is unsure of against the printed page. Off unless CORRECTOR_URL is set.

homr_server writes the page as homr read it and once per other reading of a staff (homr_readings). A bar is doubtful if
those readings differ or homr's does not add up. For each system with doubtful bars the model gets an image of the
system, an enlarged image of each doubtful bar and the readings as text, and for each of those bars picks a reading or
writes the bar. Everything else on the page stays as homr read it, and so does any bar the model gives no usable answer
for: a refused or late call, text that cannot be read, or a written bar that no longer adds up where homr's did.

Then, on a page with a voice part, the model reads the words printed under it (lyrics.py): homr reads none.

Bars wrong before and after, measured 2026-12-28 with GPT-6.2 Sol, medium: 273 and 208 of 554 on 20 poor piano scans, 115 and
79 of 578 on 20 clearer ones, 15 and 15 of 160 on nine scores exported from a notation program; one right bar was made
wrong. A page cost GBP 0.034 on average.

Spending: only PDFs of up to CORRECTOR_MAX_PAGES pages are checked, and once the day's calls have cost
CORRECTOR_DAILY_GBP (list prices, all services sharing the storage account) pages are delivered as homr read them.
"""

import base64
import datetime
import io
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from PIL import Image

from . import bar_text

log = logging.getLogger("omr.corrector")
LETTERS = "ABCDEFGHIJ"
MAX_EDGE, STRIP_HEIGHT, ZOOM_HEIGHT, MAX_ZOOM = 2576, 500, 700, 4.0  # image sizes in pixels, and the most they are enlarged
MAX_ANSWER_TOKENS = 16000
SCOPE = "https://cognitiveservices.azure.com/.default"

INSTRUCTIONS = """You check optical music recognition (OMR) output against a printed score, bar by bar.

The first image is one system of the score. Zoomed crops of single bars follow, each labelled with its bar number (bar \
positions are estimated, so a crop may show part of the neighbouring bars). For each listed bar the OMR program offers \
one or more readings (A, B, ...).

For each listed bar, read the printed bar carefully: pitches (count lines and spaces from the clef, including ledger \
lines; apply the key signature and any accidentals), note values (filled or hollow heads, stems, flags, beams, dots), \
triplet marks, rests, chords, ties and voices. Then choose the reading that matches the print. Judge each bar on its \
own: readings of different bars come from different attempts and can be combined freely. If no reading matches the \
print, answer 'write' and write the bar as printed in 'staves', one entry for each staff with the staff's name as listed, \
in the notation given (voices of one staff separated by '||', each voice filling the bar); otherwise leave 'staves' \
empty. Only write a bar you can read clearly; if you cannot, choose the closest reading instead. Keep each reason to one \
short sentence."""

NOTATION = """Notation: sounding pitch with octave (C4 = middle C; # sharp, b flat; key-signature sharps and flats \
included, e.g. with 1 sharp every F is F#), then /duration (1 whole, 2 half, 4 quarter, 8 eighth, 16, 32; '.' dotted; \
't' triplet value); [..] is a chord; rest; ~ tie to the next note; grace = grace note; '||' separates voices on one staff."""

_TEXT = {"type": "string"}


def _object(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


SCHEMA = _object(bars={"type": "array", "items": _object(
    bar=_TEXT, choice=_TEXT, staves={"type": "array", "items": _object(staff=_TEXT, text=_TEXT)}, reason=_TEXT)})


@dataclass
class Correction:
    doubtful: int = 0
    changed: list[int] = field(default_factory=list)  # numbers of the page's bars that are no longer as homr read them
    calls: int = 0
    failed: int = 0  # systems left as homr read them because the call failed
    cost_gbp: float = 0.0
    syllables: int = 0  # words of a voice part written into the page


# ---- what to ask ---------------------------------------------------------------------------------------------------

def layout(root):
    """{bar number: (system, x range, y range)} on the page image, from the positions homr notes beside each symbol (root
    parsed with its comments). The ranges are None for a bar without any."""
    found = {}
    for index, part in enumerate(root.findall("part")):
        system = -1
        for measure in part.findall("measure"):
            if system < 0 or measure.find("print[@new-system='yes']") is not None:
                system += 1
            points = [tuple(map(int, re.findall(r"-?\d+", e.text)[:2])) for e in measure.iter()
                      if e.tag is ET.Comment and "imgpos" in (e.text or "")]
            entry = found.setdefault(measure.get("number"), [system, []])
            if index == 0:
                entry[0] = system
            entry[1] += points
    return {number: (system, *((min(v), max(v)) if points else None for v in (list(zip(*points)) or [(), ()])))
            for number, (system, points) in found.items()}


def doubtful_bars(texts, odd):
    """{bar number: [(staves as text, index of the first page that has them, adds up)]}, homr's reading first. texts and
    odd: bar_text.bar_texts of homr's page, then of each other reading."""
    out = {}
    for number in texts[0]:
        versions = []
        for k, page in enumerate(texts):
            if number in page and all(page[number] != seen for seen, _, _ in versions):
                versions.append((page[number], k, number not in odd[k]))
        if len(versions) > 1 or number in odd[0]:
            out[number] = versions[:len(LETTERS)]
    return out


def _png(image):
    data = io.BytesIO()
    image.save(data, format="PNG")
    return {"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(data.getvalue()).decode()}}


def _fit(image, height):
    scale = min(MAX_ZOOM, max(1.0, height / image.height), MAX_EDGE / max(image.size))
    return image if scale == 1.0 else image.resize((round(image.width * scale), round(image.height * scale)), Image.LANCZOS)


def _lines(staves):
    return "; ".join(f"{name}: {text}" for name, text in staves.items())


def question(page, places, system, header, homr_texts, doubtful):
    """The message about one system's doubtful bars: images and text."""
    numbers = [n for n, (s, _, _) in places.items() if s == system]
    ys = [y for n in numbers if places[n][2] for y in places[n][2]]
    pad = int(0.35 * (max(ys) - min(ys))) + 20
    top, bottom = max(0, min(ys) - pad), min(page.height, max(ys) + pad)
    content = [{"type": "text", "text": "The system:"}, _png(_fit(page.crop((0, top, page.width, bottom)), STRIP_HEIGHT))]
    placed = [n for n in numbers if places[n][1]]
    for i, n in enumerate(placed):
        if n not in doubtful:
            continue
        x0, x1 = places[n][1]
        left = (places[placed[i - 1]][1][1] + x0) / 2 if i else 0
        right = (x1 + places[placed[i + 1]][1][0]) / 2 if i + 1 < len(placed) else page.width
        margin = 0.25 * abs(right - left)
        box = (max(0, int(min(left, x0) - margin)), top, min(page.width, int(max(right, x1) + margin)), bottom)
        content += [{"type": "text", "text": f"Zoom of bar {n}:"}, _png(_fit(page.crop(box), ZOOM_HEIGHT))]
    lines = [NOTATION, "", f"Key and time signature as read: {header}", "",
             "The OMR's first reading of the whole system, for context:"]
    lines += [f"Bar {n}: {_lines(homr_texts[n])}" for n in numbers] + ["", "Bars to check:"]
    for n in numbers:
        if n in doubtful:
            lines.append(f"Bar {n}:")
            lines += [f"  {letter}: {_lines(staves)}{'' if adds_up else '  (does not add up to the time signature)'}"
                      for letter, (staves, _, adds_up) in zip(LETTERS, doubtful[n])]
    lines += ["", "For each bar to check, give the letter of the reading that matches the print, or 'write' with the bar "
              "written out."]
    return content + [{"type": "text", "text": "\n".join(lines)}]


# ---- putting the answers in ----------------------------------------------------------------------------------------

def _written(root, number, answer, homr_text, adds_up, divisions):
    """{part index: <measure>} for the parts whose staves the model wrote differently from homr. Raises ValueError if it
    cannot be read, or no longer adds up where homr's reading did."""
    given = {str(s.get("staff", "")).strip().lower(): s.get("text", "") for s in answer.get("staves") or []}
    names = bar_text.staves(root)
    if not given or not set(given) <= {name for _, _, name in names}:
        raise ValueError(f"staves not recognised: {sorted(given)}")
    out = {}
    for i, part in enumerate(root.findall("part")):
        before = {s: bar_text.parse(homr_text[name]) for j, s, name in names if j == i}
        after = {s: bar_text.parse(given.get(name) or homr_text[name]) for j, s, name in names if j == i}
        if after == before:
            continue
        if adds_up and any(bar_text.length(after[s]) != bar_text.length(before[s]) for s in after if before[s]):
            raise ValueError("the written bar does not add up")
        out[i] = bar_text.build(after, divisions, bar_text.beat(part))
    return out


def apply(roots, doubtful, answers):
    """Changes roots[0], homr's page, bar by bar as the answers say; returns the numbers of the bars changed."""
    divisions = bar_text.common_divisions(roots)
    for root in roots:
        bar_text.rescale(root, divisions)
    pages = [[bar_text.measures(part) for part in root.findall("part")] for root in roots]
    parts, changed = roots[0].findall("part"), set()
    for answer in answers:
        number = re.sub(r"\D", "", str(answer.get("bar", "")))
        choice = str(answer.get("choice", "")).strip().upper()
        if number not in doubtful or number in changed:
            continue
        versions = doubtful[number]
        if choice == "WRITE":
            staves, _, adds_up = versions[0]
            try:
                new = _written(roots[0], number, answer, staves, adds_up, divisions)
            except ValueError as ex:
                log.info("bar %s left as read: %s", number, ex)
                continue
            for i, measure in new.items():
                bar_text.replace(parts[i], number, measure, written=True)
            if new:
                changed.add(number)
        elif choice in LETTERS[1:len(versions)] and len(choice) == 1:
            k = versions[LETTERS.index(choice)][1]
            for i, part in enumerate(parts):
                bar_text.replace(part, number, pages[k][i][number], written=False)
            changed.add(number)
    for part in parts:
        bar_text.finish_ties(part, changed)
    return sorted(int(n) for n in changed)


from . import lyrics  # noqa: E402  (it uses the helpers above)


# ---- the model -----------------------------------------------------------------------------------------------------

class Corrector:
    """store: where the day's spending is counted; None for no daily limit (tests on a laptop)."""

    def __init__(self, settings, store=None):
        self.settings, self.store = settings, store
        self._credential, self._lock = None, threading.Lock()

    def wants(self, pages_total):
        return bool(self.settings.corrector_url) and pages_total <= self.settings.corrector_max_pages

    def _headers(self):
        if self.settings.corrector_key:
            return {"api-key": self.settings.corrector_key}
        with self._lock:
            if self._credential is None:
                from azure.identity import DefaultAzureCredential
                self._credential = DefaultAzureCredential()
        return {"Authorization": f"Bearer {self._credential.get_token(SCOPE).token}"}  # azure-identity keeps the token

    def ask(self, content, until, instructions=INSTRUCTIONS, schema=SCHEMA):
        """(the model's answers, GBP) for one system. Waits and tries again when the service is busy, until the time
        until; raises an error after that."""
        s = self.settings
        body = {"model": s.corrector_model, "max_completion_tokens": MAX_ANSWER_TOKENS, "reasoning_effort": s.corrector_effort,
                "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": content}],
                "response_format": {"type": "json_schema", "json_schema": {"name": "answer", "schema": schema, "strict": True}}}
        data, attempt = json.dumps(body).encode(), 0
        while True:
            request = urllib.request.Request(s.corrector_url, data=data, method="POST",
                                             headers={"Content-Type": "application/json", **self._headers()})
            try:
                with urllib.request.urlopen(request, timeout=max(1, until - time.monotonic())) as response:
                    reply = json.loads(response.read())
                break
            except urllib.error.HTTPError as ex:
                wait = float(ex.headers.get("retry-after") or 2 ** attempt)
                if (ex.code != 429 and ex.code < 500) or time.monotonic() + wait > until:
                    raise RuntimeError(f"HTTP {ex.code}: {ex.read(300).decode(errors='replace')}") from None
                attempt += 1
                time.sleep(wait)
        usage = reply.get("usage") or {}
        cost = (usage.get("prompt_tokens", 0) * s.corrector_gbp_in + usage.get("completion_tokens", 0) * s.corrector_gbp_out) / 1e6
        try:
            answers = json.loads(reply["choices"][0]["message"].get("content") or "")["bars"]
        except (ValueError, KeyError, IndexError):  # cut short or refused: paid for, but no answer
            answers = None
        return answers, cost

    def _day(self):
        return f"spend/{datetime.datetime.now(datetime.timezone.utc):%Y-%m-%d}/"

    def spent_today(self):
        return sum(float(name.rsplit("/", 1)[1].split("-")[0]) for name in self.store.list(self._day())) if self.store else 0.0

    def correct(self, image, xml, others):
        """Checks one page: image, homr's MusicXML file xml (changed in place) and the files of the other readings."""
        out, s = Correction(), self.settings
        comments = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        places = layout(ET.parse(xml, parser=comments).getroot())
        roots = [ET.parse(path).getroot() for path in [xml, *others]]
        texts, odd = zip(*(bar_text.bar_texts(root) for root in roots))
        doubtful = {n: v for n, v in doubtful_bars(texts, odd).items() if places[n][1]}
        out.doubtful = len(doubtful)
        systems = sorted({places[n][0] for n in doubtful})
        sung = lyrics.voices(roots[0])
        if not systems and not sung:
            return out
        if self.spent_today() >= s.corrector_daily_gbp:
            log.warning("today's limit of GBP %.2f is reached: page left as read", s.corrector_daily_gbp)
            out.failed = len(systems)
            return out
        spent = []
        header, until = bar_text.header(roots[0]), time.monotonic() + s.corrector_timeout_s
        with Image.open(image) as opened:
            page = opened.convert("L")

        def ask_all(questions, *about):
            """The answers to every question, in one list; a question that fails has none."""
            def one(content):
                try:
                    answers, cost = self.ask(content, until, *about)
                    spent.append(cost)
                    return answers
                except Exception as ex:
                    log.warning("a system is left as read: %s: %s", type(ex).__name__, ex)

            with ThreadPoolExecutor(s.corrector_calls) as pool:
                replies = list(pool.map(one, questions))
            out.calls += len(replies)
            out.failed += sum(answers is None for answers in replies)
            return [a for answers in replies for a in answers or []]

        try:
            out.changed = apply(roots, doubtful, ask_all(
                question(page, places, system, header, texts[0], {n: v for n, v in doubtful.items() if places[n][0] == system})
                for system in systems))
            for part in sung:
                asked = [lyrics.question(page, places, system, part) for system in sorted({p[0] for p in places.values()})]
                out.syllables += lyrics.apply(part, ask_all([q for q in asked if q], lyrics.INSTRUCTIONS, lyrics.SCHEMA))
        finally:
            out.cost_gbp = round(sum(spent), 5)
            if self.store and out.cost_gbp:
                self.store.put(f"{self._day()}{out.cost_gbp:.5f}-{uuid.uuid4().hex}", b"")
        if out.changed or out.syllables:
            ET.ElementTree(roots[0]).write(xml, encoding="unicode", xml_declaration=True)
        return out
