"""Read a page's staves at the same time, with the same result as homr 0.7.1. homr_runner installs it when homr
has more than one ONNX Runtime thread (HOMR_ORT_THREADS).

homr reads the staves of a page one after another, and its staff reader (an encoder, then a decoder run once per
symbol) gives one staff at a time all of ONNX Runtime's threads; its small matrix products gain little from more
threads (one decoder step 10.4 ms on 1 thread, 8.5 ms on 2; laptop, 2026-12-02). Here as many staves as homr has
threads are read at once, each in its own thread with its own staff reader (homr's decoder keeps one IO binding
per instance, so a reader cannot be shared between threads) whose sessions use one thread each. Each staff still
goes through homr's own parse_staff_image, and the results are put together in homr's order. On 27 test pages on
4 cores: identical MusicXML, 13.35 -> 11.55 s a page (2026-12-03; 2, 3, 6 or 8 staves at once gained less).

With HOMR_READINGS=1 each staff's other readings (homr_readings) are kept too, and take_variants() gives the page once per
other reading, with that staff read the other way.

parse_staffs below is homr 0.7.1's homr.staff_parsing.parse_staffs (AGPL-3.0) with only its staff loop changed.
homr itself is not modified: its callers look these functions up in their modules, which install() replaces.
"""

import os
import threading
from concurrent.futures import ThreadPoolExecutor

import onnxruntime as ort
from homr import main as homr_main
from homr import staff_parsing as sp
from homr import staff_parsing_tromr as tromr
from homr.simple_logging import eprint
from homr.staff_regions import StaffRegions
from homr.transformer.staff2score import Staff2Score
from homr.transformer.vocabulary import is_upper_or_has_no_position

from . import homr_readings

_local = threading.local()
_pool = None
READINGS = os.environ.get("HOMR_READINGS") == "1"
_variants = []


def _mark_reader_thread():
    _local.reader_thread = True


def _reader(config):
    reader = getattr(_local, "reader", None)
    if reader is None:
        reader = _local.reader = Staff2Score(config)
    return reader


def predict_best(org_image, staff, config):
    """homr's predict_best, with one staff reader per thread instead of one for the process."""
    reader = _reader(config)
    result = homr_readings.predict(reader, org_image) if READINGS else reader.predict(org_image)
    return _shown(result, staff)


def _shown(symbols, staff):
    return symbols if staff.is_grandstaff else [s for s in symbols if is_upper_or_has_no_position(s.position)]


def _read_staff(staff, args):
    """(homr's reading of the staff, its other readings)"""
    result = sp.parse_staff_image(*args)
    return result, [_shown(symbols, staff) for symbols in homr_readings.take()]


def take_variants():
    """The last page once per other reading of a staff, each as homr's list of voices."""
    global _variants
    variants, _variants = _variants, []
    return variants


def parse_staffs(debug, staffs, image, config, selected_staff=-1, page_to_input_image=sp.identity):
    global _variants
    parts = [tuple(range(len(row.staffs))) for row in staffs]
    if len({len(staff.staffs) for staff in staffs}) > 1:
        assigned = sp._assign_parts(staffs)
        if assigned is None:
            eprint("The layout changes on the page, reading every staff on its own")
            staffs = [single for staff in staffs for single in staff.break_apart()]
            parts = [(0,)] * len(staffs)
        else:
            eprint("Staffs are hidden in some systems, parts of the systems:", assigned)
            parts = assigned
    number_of_voices = max(len(staff.staffs) for staff in staffs)
    layout = next(sp._layout(row) for row in staffs if len(row.staffs) == number_of_voices)
    i = 0
    regions = StaffRegions(staffs)
    tasks = []  # (staff_index, voice, i, future), in homr's reading order
    for voice in range(number_of_voices):
        for staff_index, row in enumerate(staffs):
            if voice not in parts[staff_index]:
                continue
            if selected_staff >= 0 and staff_index != selected_staff:
                eprint("Ignoring staff due to selected_staff argument", i)
                i += 1
                continue
            staff = row.staffs[parts[staff_index].index(voice)]
            future = _pool.submit(_read_staff, staff, (debug, i, staff, image, regions, config, page_to_input_image))
            tasks.append((staff_index, voice, i, future))
            i += 1
    results, others = {}, {}
    for staff_index, voice, index, future in tasks:
        result_staff, other_readings = future.result()
        if len(result_staff) == 0:
            eprint("Skipping empty staff", index)
            continue
        results[(staff_index, voice)] = result_staff
        others[(staff_index, voice)] = [symbols for symbols in other_readings if symbols]

    # copies, made before homr puts its own reading together, which changes symbols in place
    copies = {key: homr_readings.plain(symbols) for key, symbols in results.items()} if any(others.values()) else {}
    voices = _put_together(results, parts, layout)
    _variants = [_put_together({**{k: homr_readings.plain(v) for k, v in copies.items()}, key: homr_readings.plain(symbols)},
                               parts, layout) for key, readings in others.items() for symbols in readings]
    return voices


def _put_together(results, parts, layout):
    """homr's end of parse_staffs: the staves of each voice, in order, as one list of symbols."""
    voices = []
    number_of_voices = len(layout)
    for voice in range(number_of_voices):
        result_for_voice = []
        for staff_index, slots in enumerate(parts):
            symbols = results.get((staff_index, voice))
            shown = [results[(staff_index, v)] for v in slots if (staff_index, v) in results]
            if voice not in slots and len(shown) > 0:
                symbols = sp._measure_rests_like(shown[0], layout[voice])
            if symbols is None:
                continue
            result_for_voice.extend(symbols)
            result_for_voice.append(sp.EncodedSymbol("newline"))
        voices.append(sp._clean_up_voice(result_for_voice))
    return voices


def install(threads, plain_session):
    """Reads `threads` staves at once. plain_session: ONNX Runtime's own InferenceSession, which the staff readers'
    sessions use with one thread; sessions created elsewhere (segmentation, title reader) are unchanged."""
    global _pool
    _pool = ThreadPoolExecutor(max_workers=threads, initializer=_mark_reader_thread, thread_name_prefix="staff")
    current = ort.InferenceSession

    class ReaderSession(current):
        def __init__(self, path_or_bytes, sess_options=None, providers=None, provider_options=None, **kwargs):
            if not getattr(_local, "reader_thread", False):
                super().__init__(path_or_bytes, sess_options, providers, provider_options, **kwargs)
                return
            sess_options = sess_options or ort.SessionOptions()
            sess_options.intra_op_num_threads = 1
            sess_options.inter_op_num_threads = 1
            plain_session.__init__(self, path_or_bytes, sess_options, providers, provider_options, **kwargs)

    ort.InferenceSession = ReaderSession
    tromr.predict_best = predict_best
    sp.parse_staffs = parse_staffs
    homr_main.parse_staffs = parse_staffs
