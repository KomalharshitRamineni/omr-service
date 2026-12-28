"""PDF -> MusicXML: render each page with pdftoppm, run homr on it, join the pages.

homr runs in long-lived processes (homr_server), one per page converted at the same time, so its models are
loaded once per process rather than once per page. With HOMR_CMD set, homr is instead started for every page
with that command (tests, or another homr)."""

import json
import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import asdict
from pathlib import Path

from .join import write_joined

log = logging.getLogger("omr.pipeline")
PACKAGE_PARENT = Path(__file__).resolve().parent.parent


class ConversionError(Exception):
    pass


def page_count(pdf, timeout=30):
    try:
        proc = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ConversionError(f"the PDF could not be read within {timeout} s")
    for line in proc.stdout.splitlines():
        if line.startswith("Pages:"):
            return int(line.split()[-1])
    raise ConversionError("not a readable PDF")


def render_page(pdf, page, out_image, dpi, timeout=120):
    """Renders one page in grey as an uncompressed PGM image (out_image, named .pgm). homr reads it with OpenCV as it
    read the PNG: the same pixels and the same MusicXML. PNG's compression took 0.4-2.1 s a page against 0.03 s for
    PGM (laptop, 2026-12-04), most of what had been counted as rendering. A page that takes longer than timeout is
    given up: a malformed one could otherwise hold the worker until Azure stops it, after 4 hours."""
    try:
        subprocess.run(
            ["pdftoppm", "-f", str(page), "-l", str(page), "-r", str(dpi), "-gray", "-singlefile",
             str(pdf), str(out_image.with_suffix(""))],
            check=True, capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise ConversionError(f"could not render the page (timed out after {timeout} s)")


def _homr_env(threads, use_gpu=False, readings=False):
    env = dict(os.environ, PYTHONWARNINGS="ignore", HOMR_ORT_THREADS=str(threads), HOMR_READINGS="1" if readings else "0")
    if not use_gpu:
        env["CUDA_VISIBLE_DEVICES"] = ""
    # homr may run from another folder; let `python -m omr_service...` find this package
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(PACKAGE_PARENT), env.get("PYTHONPATH")]))
    return env


def _last_line(text):
    return (text.strip().splitlines() or ["no output"])[-1][:200]


def run_homr(image, homr_cmd, timeout, threads=0, use_gpu=False):
    """Run homr as a separate process for one image; it writes <image>.musicxml next to the image."""
    try:
        proc = subprocess.run(homr_cmd + [str(image)], cwd=image.parent, env=_homr_env(threads, use_gpu),
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ConversionError(f"timed out after {timeout} s")
    output = image.with_suffix(".musicxml")
    if proc.returncode != 0 or not output.exists():
        raise ConversionError(_last_line(proc.stderr))
    return output


class HomrServer:
    """One homr_server process, started on first use. A page that times out or crashes it restarts it."""

    def __init__(self, cmd, threads, log_path, use_gpu=False, readings=False):
        self.cmd, self.threads, self.log_path, self.use_gpu = cmd, threads, Path(log_path), use_gpu
        self.readings = readings  # also write homr's other readings of the page, for the corrector
        self.proc = None
        self.pages = 0  # pages sent to the current process; homr loads its models during the first

    def _start(self):
        self.pages = 0
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log,
                                     env=_homr_env(self.threads, self.use_gpu, self.readings), cwd=self.log_path.parent,
                                     text=True, bufsize=1)
        self._replies = queue.Queue()
        threading.Thread(target=self._read, args=(self.proc.stdout, self._replies), daemon=True).start()

    @staticmethod
    def _read(stdout, replies):
        for line in stdout:
            replies.put(line)
        replies.put(None)  # the process has ended

    def start(self):
        if self.proc is None or self.proc.poll() is not None:
            self._start()

    def convert(self, image, timeout, timings=None):
        new = self.proc is None or self.proc.poll() is not None
        self.start()
        self.pages += 1
        if timings is not None:
            timings.update(homr_process_new=new, homr_page_in_process=self.pages)
        try:
            self.proc.stdin.write(f"{image}\n")
            self.proc.stdin.flush()
            line = self._replies.get(timeout=timeout)
        except queue.Empty:
            self.close()
            raise ConversionError(f"timed out after {timeout} s")
        except BrokenPipeError:
            line = None
        if line is None:
            self.close()
            raise ConversionError(_last_line(self.log_path.read_text(errors="replace")))
        reply = json.loads(line)
        output = image.with_suffix(".musicxml")
        if not reply.get("ok") or not output.exists():
            raise ConversionError(str(reply.get("error") or "no output")[:200])
        return output

    def close(self):
        if self.proc is not None:
            self.proc.kill()
            self.proc.wait()
            self.proc = None
            self._log.close()


class Homr:
    """Converts one image per call, for up to `slots` callers at once: a pool of homr_server processes, or homr
    started for every page when HOMR_CMD is set."""

    def __init__(self, settings, slots=None):
        self.settings = settings
        self._idle = queue.LifoQueue()  # the most recently used process first: its models are loaded
        if settings.homr_server_cmd:
            for n in range(slots or settings.page_workers):
                self._idle.put(HomrServer(settings.homr_server_cmd, settings.homr_threads,
                                          settings.work_dir / f"homr-{os.getpid()}-{n}.log", settings.use_gpu,
                                          readings=bool(settings.corrector_url)))

    def convert(self, image, timings=None):
        """timings, if given, records whether the page started a homr process and which page of it this was."""
        s = self.settings
        if not s.homr_server_cmd:
            if timings is not None:
                timings.update(homr_process_new=True, homr_page_in_process=1)
            return run_homr(image, s.homr_cmd, s.page_timeout_s, s.homr_threads, s.use_gpu)
        server = self._idle.get()
        try:
            return server.convert(image, s.page_timeout_s, timings)
        finally:
            self._idle.put(server)

    def start(self):
        """Starts the idle homr processes now (Python and homr's imports) instead of on the first page."""
        servers = []
        while True:
            try:
                servers.append(self._idle.get_nowait())
            except queue.Empty:
                break
        try:
            for server in servers:
                server.start()
        finally:
            for server in reversed(servers):  # back in the same order
                self._idle.put(server)

    def close(self):
        while not self._idle.empty():
            self._idle.get().close()


def seconds_since(clock):
    return round(time.perf_counter() - clock, 2)


def other_readings(xml):
    """The files homr_server wrote beside a page's MusicXML with other readings of it."""
    return sorted(xml.parent.glob(f"{xml.stem}.alt*.musicxml"), key=lambda p: int(p.stem.rsplit(".alt", 1)[1]))


def convert_page(pdf, page, work_dir, settings, homr, timings=None, corrector=None):
    """Renders one page and reads it; returns the page's MusicXML file. Raises ConversionError if homr can't.
    With a corrector, the bars homr is unsure of are then checked by a language model; a failure there never fails the
    page. timings gets what it did (corrector: its Correction, corrector_s).
    timings, if given, gets the seconds spent rendering (render_s) and in homr (homr_s), and what Homr.convert
    records."""
    timings = {} if timings is None else timings
    page_dir = Path(work_dir) / f"p{page:02d}"
    page_dir.mkdir(parents=True, exist_ok=True)
    image = page_dir / f"p{page:02d}.pgm"
    clock = time.perf_counter()
    try:
        render_page(pdf, page, image, settings.render_dpi, settings.render_timeout_s)
    except subprocess.CalledProcessError as ex:
        raise ConversionError(f"could not render the page ({_last_line(ex.stderr.decode(errors='replace'))})")
    finally:
        timings["render_s"] = seconds_since(clock)
    clock = time.perf_counter()
    try:
        xml = homr.convert(image, timings)
    finally:
        timings["homr_s"] = seconds_since(clock)
    if corrector is not None:
        clock = time.perf_counter()
        try:
            timings["corrector"] = asdict(corrector.correct(image, xml, other_readings(xml)))
        except Exception:
            log.exception("page %d left as homr read it: the corrector failed", page)
        timings["corrector_s"] = seconds_since(clock)
    return xml


def join_pages(results, failures, out_path, corrected=None):
    """results: {page: MusicXML file}; failures: {page: reason}; corrected: {page: what the corrector did to it}
    (join.join). Returns (musicxml_bytes, warnings, bars to check). Fails only if no page could be read."""
    warnings = [f"page {page} skipped: {failures[page]}" for page in sorted(failures)]
    if not results:
        raise ConversionError("no music found on any page")
    try:
        join_warnings, check = write_joined(sorted(results.items()), out_path, corrected)
    except Exception as ex:  # the same pages would fail the same way, so the job is not retried
        raise ConversionError(f"could not join the pages into one score ({type(ex).__name__})") from ex
    return Path(out_path).read_bytes(), warnings + join_warnings, check
