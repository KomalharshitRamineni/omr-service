"""The corrector (omr_service.corrector, bar_text): what is asked, how answers go into the score, and its limits. The
model is replaced by a function; its accuracy is measured on real pages outside the tests (2026-12-28)."""

import io
import json
import time
import urllib.error
import xml.etree.ElementTree as ET
from dataclasses import replace

import pytest
from helpers import make_pdf, run_worker, upload
from PIL import Image

from omr_service import bar_text, corrector, jobs, worker
from omr_service.corrector import Corrector
from omr_service.join import write_joined

GOOD, SHORT = "C5/4 D5/4 E5/4 F5/4", "C5/4 D5/4 E5/4"
BASS = "[C3 E3]/2 G2/2"


def note(event, staff, at, back):
    """One staff of a bar; back: how far to go back first (the length of the staff written before it)."""
    m = bar_text.build({staff: bar_text.parse(event)}, 4, 1)
    out = ""
    for i, n in enumerate(m.findall("note")):
        out += ET.tostring(n, encoding="unicode").replace("</note>", f"<!-- imgpos: {at + 20 * i}, {100 if staff == 1 else 200} --></note>")
    return f"<backup><duration>{back}</duration></backup>{out}" if back else out


def page(path, bars, voice=None, extra=None):
    """A piano page (with a voice part above if voice is given) of 4/4 bars: [(upper, lower)] as text, 3 bars a system."""
    def part(number, rows, staves):
        out = f'<part id="P{number}">'
        for i, row in enumerate(rows):
            out += f'<measure number="{i + 1}">'
            if i % 3 == 0 and i:
                out += '<print new-system="yes" />'
            if i == 0:
                clefs = "".join(f'<clef number="{s}"><sign>{"GF"[s - 1]}</sign><line>{(2, 4)[s - 1]}</line></clef>' for s in range(1, staves + 1))
                out += (f"<attributes><divisions>4</divisions><key><fifths>0</fifths></key><time><beats>4</beats><beat-type>4</beat-type></time>"
                        f"<staves>{staves}</staves>{clefs}</attributes>")
            lengths = [0] + [int(4 * bar_text.length(bar_text.parse(text))) for text in row]
            out += "".join(note(text, s, 100 + 200 * (i % 3), lengths[s - 1]) for s, text in enumerate(row, 1))
            out += (extra or {}).get(i + 1, "") + "</measure>"
        return out + "</part>"

    names = ["Voice", "Piano"] if voice else ["Piano"]
    listed = "".join(f'<score-part id="P{i}"><part-name>{n}</part-name></score-part>' for i, n in enumerate(names, 1))
    parts = part(1, [(v,) for v in voice], 1) + part(2, bars, 2) if voice else part(1, bars, 2)
    path.write_text(f'<score-partwise version="4.0"><part-list>{listed}</part-list>{parts}</score-partwise>')
    return path


def answer(bar, choice, **staves):
    return {"bar": bar, "choice": choice, "staves": [{"staff": k, "text": v} for k, v in staves.items()], "reason": ""}


@pytest.fixture
def on(settings):
    return replace(settings, corrector_url="https://model.example/chat", corrector_key="test-key", corrector_timeout_s=5)


def run(settings, tmp_path, monkeypatch, bars, others=(), answers=(), words=(), store=None, **more):
    """Corrects a page with a model that gives answers; returns (Correction, {bar: staves}, the page, messages sent)."""
    image = tmp_path / "p01.png"
    Image.new("L", (800, 300), 255).save(image)
    xml = page(tmp_path / "p01.musicxml", bars, **more)
    paths = [page(tmp_path / f"p01.alt{i}.musicxml", other, **more) for i, other in enumerate(others, 1)]
    sent = []

    def ask(self, content, until, *about):
        sent.append(content)
        return list(words if about else answers), 0.05

    monkeypatch.setattr(Corrector, "ask", ask)
    result = Corrector(settings, store).correct(image, xml, paths)
    root = ET.parse(xml).getroot()
    return result, bar_text.bar_texts(root)[0], root, sent


def test_text_goes_to_musicxml_and_back():
    for text in ("C4/4 rest/8 F#4/8 [Bb3 D4 F4]/2", "E5/4. F##5/8 || C4/2 Dbb4/2", "C5/8t D5/8t E5/8t G5/grace A5/2.", "C4/1~"):
        measure = bar_text.build({1: bar_text.parse(text)}, 192, 1)
        assert bar_text._bar(measure, 192) == {1: text}


@pytest.mark.parametrize("text", ["H4/4", "C4", "C4/5", "[]/4", "[C4 X]/4", "C4/4 and so on"])
def test_text_that_cannot_be_read_is_refused(text):
    with pytest.raises(ValueError):
        bar_text.parse(text)


def test_a_page_homr_is_sure_of_costs_nothing(on, tmp_path, monkeypatch):
    result, _, _, sent = run(on, tmp_path, monkeypatch, [(GOOD, BASS)] * 4, others=[[(GOOD, BASS)] * 4])
    assert (result.doubtful, result.calls, result.changed, sent) == (0, 0, [], [])


def test_only_systems_with_doubtful_bars_are_asked_about(on, tmp_path, monkeypatch):
    bars = [(GOOD, BASS)] * 4 + [(SHORT, BASS)] + [(GOOD, BASS)]
    result, texts, _, sent = run(on, tmp_path, monkeypatch, bars, answers=[answer("5", "A")])
    assert result.doubtful == 0  # the lower staff fills the bar, so it adds up
    bars[4] = (SHORT, "C3/2.")
    result, texts, _, sent = run(on, tmp_path, monkeypatch, bars, answers=[answer("5", "A")])
    assert (result.doubtful, result.calls, result.changed) == (1, 1, [])
    images = [part for part in sent[0] if part["type"] == "image_url"]
    assert len(images) == 2  # the second system and one bar
    assert "Bar 5:\n  A: upper: " + SHORT in sent[0][-1]["text"] and "Bar 1:" not in sent[0][-1]["text"]
    assert "does not add up" in sent[0][-1]["text"]


def test_a_chosen_reading_replaces_the_bar(on, tmp_path, monkeypatch):
    homr, other = [(GOOD, BASS)] * 3, [(GOOD, BASS), ("C5/2 E5/2", BASS), (GOOD, BASS)]
    result, texts, _, _ = run(on, tmp_path, monkeypatch, homr, others=[other], answers=[answer("2", "B")])
    assert result.changed == [2] and result.cost_gbp == 0.05
    assert texts["2"] == {"upper": "C5/2 E5/2", "lower": BASS}
    assert texts["1"] == texts["3"] == {"upper": GOOD, "lower": BASS}


def test_a_written_bar_keeps_its_clef_key_time_and_repeat(on, tmp_path, monkeypatch):
    repeat = '<barline location="right"><repeat direction="backward" /></barline>'
    homr, other = [(GOOD, BASS)] * 2, [("C5/1", BASS), (GOOD, BASS)]
    result, texts, root, _ = run(on, tmp_path, monkeypatch, homr, others=[other], extra={1: repeat},
                                 answers=[answer("Bar 1", "write", upper="C5/2~ C5/4 G5/4")])
    bar = root.find("part/measure")
    assert result.changed == [1]
    assert texts["1"] == {"upper": "C5/2~ C5/4 G5/4", "lower": BASS}  # the staff the model left out stays
    assert [bar.findtext(f"attributes/{t}") for t in ("key/fifths", "time/beats")] == ["0", "4"]
    assert len(bar.findall("attributes/clef")) == 2 and bar[-1].find("repeat") is not None
    tied = [[t.get("type") for t in n.findall("tie")] for n in bar.findall("note")][:3]
    assert tied == [["start"], ["stop"], []]


@pytest.mark.parametrize("bad", [
    answer("1", "write", upper="C5/2 D5/4"),  # no longer adds up
    answer("1", "write", upper="C5/2 what?"),  # cannot be read
    answer("1", "write", cello="C5/1"),  # no such staff
    answer("1", "write", upper=GOOD, lower=BASS),  # the same as homr's
    answer("1", "Z"), answer("1", "AB"), answer("9", "B"), answer("3", "B"), {"bar": "1"}, answer("", "write", upper="C5/1"),
])
def test_an_unusable_answer_leaves_the_page_as_homr_read_it(on, tmp_path, monkeypatch, bad):
    homr, other = [(GOOD, BASS)] * 3, [("C5/1", BASS), (GOOD, BASS), (GOOD, BASS)]
    result, texts, _, _ = run(on, tmp_path, monkeypatch, homr, others=[other], answers=[bad])
    assert result.changed == [] and texts["1"] == {"upper": GOOD, "lower": BASS}


def test_voice_and_piano_change_only_the_staff_that_differs(on, tmp_path, monkeypatch):
    voice = ["G4/2 A4/2", "B4/1", "C5/1"]
    homr, other = [(GOOD, BASS)] * 3, [(GOOD, BASS), ("C5/1", BASS), (GOOD, BASS)]
    result, texts, _, sent = run(on, tmp_path, monkeypatch, homr, others=[other], voice=voice,
                                 answers=[answer("2", "write", voice="B4/2 rest/2")])
    assert result.changed == [2]
    assert texts["2"] == {"voice": "B4/2 rest/2", "piano upper": GOOD, "piano lower": BASS}
    assert "voice: key +0 sharps, time 4/4; piano upper" in sent[0][-1]["text"]


def test_words_go_under_the_voices_notes(on, tmp_path, monkeypatch):
    words = [{"bar": "1", "syllables": ["Flü-", "gel,"]}, {"bar": "2", "syllables": ["one", "too many"]},
             {"bar": "Bar 3", "syllables": ["", "ja"]}]
    result, _, root, sent = run(on, tmp_path, monkeypatch, [(GOOD, BASS)] * 3, words=words, voice=["G4/2 A4/2", "B4/1", "rest/2 G4/4 A4/4"])
    assert (result.syllables, result.changed, result.calls, len(sent)) == (3, [], 1, 1)  # bar 2 does not match its notes
    assert "Bar 3: 2 notes: G4 A4" in sent[0][-1]["text"]
    assert [(n.findtext("lyric/text"), n.findtext("lyric/syllabic")) for n in root.find("part").iter("note")] == [
        ("Flü", "begin"), ("gel,", "end"), (None, None), (None, None), (None, None), ("ja", "single")]
    out = tmp_path / "joined.musicxml"
    warnings, _ = write_joined([(1, tmp_path / "p01.musicxml")], out, {1: {"changed": [], "syllables": 3}})
    assert warnings == ["the words were read by a language model (AI); compare with the printed page"]
    assert [e.findtext("text") for e in ET.parse(out).getroot().iter("lyric")] == ["Flü", "gel,", "ja"]

def test_no_calls_once_the_days_limit_is_spent(on, store, tmp_path, monkeypatch):
    on = replace(on, corrector_daily_gbp=0.08)
    homr, other = [(GOOD, BASS)] * 3, [("C5/1", BASS), (GOOD, BASS), (GOOD, BASS)]
    calls = [run(on, tmp_path, monkeypatch, homr, others=[other], answers=[answer("1", "B")], store=store)[0].calls for _ in range(3)]
    assert calls == [1, 1, 0]
    assert Corrector(on, store).spent_today() == pytest.approx(0.10)


def test_a_failed_call_leaves_that_system_as_read(on, tmp_path, monkeypatch):
    image = tmp_path / "p01.png"
    Image.new("L", (800, 300), 255).save(image)
    xml = page(tmp_path / "p01.musicxml", [("C5/1 C5/4", BASS)] * 6)
    monkeypatch.setattr(Corrector, "ask", lambda self, content, until, *about: (_ for _ in ()).throw(TimeoutError("late"))
                        if "Bar 1:" in content[-1]["text"] else ([answer("4", "write", upper=GOOD)], 0.01))
    result = Corrector(on).correct(image, xml, [])
    assert (result.calls, result.failed, result.changed) == (2, 1, [4])


class Reply(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass


def test_a_busy_model_is_asked_again_and_a_refusal_is_not(on, monkeypatch):
    good = json.dumps({"choices": [{"message": {"content": json.dumps({"bars": [answer("1", "A")]})}}],
                       "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 100_000}}).encode()
    replies, seen = [429, good, 400, b'{"choices": [{"message": {"content": "{"}}]}'], []

    def urlopen(request, timeout):
        seen.append(request)
        r = replies.pop(0)
        if isinstance(r, int):
            raise urllib.error.HTTPError(request.full_url, r, "", {"retry-after": "0"}, io.BytesIO(b"no"))
        return Reply(r)

    monkeypatch.setattr(corrector.urllib.request, "urlopen", urlopen)
    c = Corrector(on)
    answers, cost = c.ask([], time.monotonic() + 5)
    assert answers == [answer("1", "A")] and cost == pytest.approx(1.70 + 0.85) and len(seen) == 2
    assert seen[0].get_header("Api-key") == "test-key" and "test-key" not in repr(on)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        c.ask([], time.monotonic() + 5)
    assert c.ask([], time.monotonic() + 5) == (None, 0.0)  # an answer cut short


def test_the_teacher_is_told_which_bars_changed(client, store, on, monkeypatch):
    """Through the worker: page 2's only bar is bar 2 of the joined score."""
    def correct(self, image, xml, others):
        return corrector.Correction(doubtful=1, calls=1, cost_gbp=0.05, changed=[1] if image.stem == "p02" else [])

    monkeypatch.setattr(Corrector, "correct", correct)
    job_id = upload(client, make_pdf(2)).json()["id"]
    run_worker(store, on)
    body = client.get(f"/omr/{job_id}").json()
    assert body["status"] == "done" and len(body["warnings"]) == 1
    assert body["warnings"][0].startswith("bar 2 changed by a language model (AI)")
    assert jobs.load(store, job_id)["page_timings"][1]["corrector"]["cost_gbp"] == 0.05


@pytest.mark.parametrize("limit, used", [(1, 0), (2, 2)])
def test_long_pdfs_are_not_checked_and_a_broken_corrector_costs_no_page(client, store, on, monkeypatch, limit, used):
    calls = []
    monkeypatch.setattr(Corrector, "correct", lambda self, *a: calls.append(a) or 1 / 0)
    job_id = upload(client, make_pdf(2)).json()["id"]
    run_worker(store, replace(on, corrector_max_pages=limit))
    body = client.get(f"/omr/{job_id}").json()
    assert (body["status"], body["warnings"], len(calls)) == ("done", [], used)


def test_off_by_default(settings, monkeypatch):
    monkeypatch.delenv("CORRECTOR_URL", raising=False)
    assert not Corrector(settings).wants(1) and worker.Corrector is Corrector


def test_cancel_stops_the_pages_still_queued(client, store, settings):
    job_id = upload(client, make_pdf(3)).json()["id"]
    worker.process_next(store, settings)
    body = client.post(f"/omr/{job_id}/cancel").json()
    assert (body["status"], body["error"], body["pages_done"]) == ("failed", "cancelled", 1)
    run_worker(store, settings)
    assert len(jobs.finished_pages(jobs.page_files(store, job_id))) == 1 and store.queue_length() == 0
    assert client.get(f"/omr/{job_id}").json()["error"] == "cancelled"
    assert client.get(f"/omr/{job_id}/musicxml").status_code == 409


def test_cancel_leaves_a_finished_job_alone(client, store, settings):
    job_id = upload(client, make_pdf(1)).json()["id"]
    run_worker(store, settings)
    assert client.post(f"/omr/{job_id}/cancel").json()["status"] == "done"
    assert client.get(f"/omr/{job_id}/musicxml").status_code == 200
    assert client.post(f"/omr/{'0' * 32}/cancel").status_code == 404
