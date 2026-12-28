"""Settings, read once from environment variables."""

import math
import os
import shlex
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SITE_ORIGIN = "https://kind-island-00d8a3f03.2.azurestaticapps.net"


def _int(name, default):
    return int(os.environ.get(name, default))


def _homr_cmd():
    # homr runs from each page's folder, so a relative path to it must be made absolute here.
    # The default runs homr through homr_runner, which sets its ONNX Runtime thread count, without homr's title
    # reader (the join writes no title; see homr_server).
    if "HOMR_CMD" not in os.environ:
        return [sys.executable, "-m", "omr_service.homr_runner", "--no-title"]
    cmd = shlex.split(os.environ["HOMR_CMD"])
    if os.sep in cmd[0]:
        cmd[0] = str(Path(cmd[0]).resolve())
    return cmd


def _homr_server_cmd():
    # By default homr stays loaded between pages (homr_server). HOMR_CMD (homr started per page) or
    # HOMR_SERVER=0 turns that off.
    if "HOMR_CMD" in os.environ or os.environ.get("HOMR_SERVER", "1") == "0":
        return None
    return [sys.executable, "-m", "omr_service.homr_server"]


def _quota(path, period_path=None):
    """CPUs allowed by one cgroup file, or None: v2 cpu.max ("400000 100000" = 4, "max 100000" = none)
    or v1 cpu.cfs_quota_us (-1 = none) with cpu.cfs_period_us."""
    try:
        if period_path is None:
            quota, period = path.read_text().split()
        else:
            quota, period = path.read_text().strip(), period_path.read_text().strip()
        if quota in ("max", "-1"):
            return None
        return int(quota) / int(period)
    except (OSError, ValueError):
        return None


def available_cpus(root=Path("/sys/fs/cgroup"), proc_cgroup=Path("/proc/self/cgroup")):
    """CPUs this process may use: the tightest CPU limit of its cgroup (a container's vCPU limit) and the
    cgroups above it, if any; otherwise the CPUs it may run on. In a container /sys/fs/cgroup is usually the
    container's own cgroup; outside one, the process's cgroup path comes from /proc/self/cgroup."""
    limits = [_quota(root / "cpu.max"), _quota(root / "cpu/cpu.cfs_quota_us", root / "cpu/cpu.cfs_period_us")]
    try:
        for line in proc_cgroup.read_text().splitlines():
            if line.startswith("0::"):  # cgroup v2: check the process's cgroup and every parent
                path = root / line[3:].strip().lstrip("/")
                while path != root and root in path.parents:
                    limits.append(_quota(path / "cpu.max"))
                    path = path.parent
    except OSError:
        pass
    limits = [limit for limit in limits if limit]
    if limits:
        return max(1, math.ceil(min(limits)))
    return len(os.sched_getaffinity(0))


def _homr_threads():
    threads = _int("HOMR_THREADS", 0)
    if threads > 0:
        return threads
    return max(1, available_cpus() // max(1, _int("PAGE_WORKERS", 1)))


@dataclass(frozen=True)
class Settings:
    homr_cmd: list[str] = field(default_factory=_homr_cmd)
    homr_server_cmd: list[str] | None = field(default_factory=_homr_server_cmd)
    # let homr use a GPU if the worker has one (otherwise it is hidden from homr)
    use_gpu: bool = field(default_factory=lambda: os.environ.get("USE_GPU", "0") == "1")
    allowed_origins: list[str] = field(
        default_factory=lambda: [o.strip() for o in os.environ.get("ALLOWED_ORIGINS", SITE_ORIGIN).split(",") if o.strip()]
    )
    # generous defaults while testing; tighten them later through the environment
    max_upload_mb: int = field(default_factory=lambda: _int("MAX_UPLOAD_MB", 100))
    max_pages: int = field(default_factory=lambda: _int("MAX_PAGES", 200))
    # each page is a message on the queue, so the limit counts pages
    max_queued_pages: int = field(default_factory=lambda: _int("MAX_QUEUED_PAGES", 400))
    # after this long a finished job is answered as unknown (0: never); its files are not deleted
    result_ttl_s: int = field(default_factory=lambda: _int("RESULT_TTL_SECONDS", 0))
    page_timeout_s: int = field(default_factory=lambda: _int("PAGE_TIMEOUT_SECONDS", 900))
    retry_after_s: int = field(default_factory=lambda: _int("RETRY_AFTER_SECONDS", 60))
    # deliveries of a page's message before the worker skips the page
    max_attempts: int = field(default_factory=lambda: _int("MAX_ATTEMPTS", 3))
    # seconds before a message whose page or join failed is tried again (twice that the second time, and so on)
    retry_delay_s: int = field(default_factory=lambda: _int("RETRY_DELAY_SECONDS", 10))
    render_dpi: int = field(default_factory=lambda: _int("RENDER_DPI", 300))
    render_timeout_s: int = field(default_factory=lambda: _int("RENDER_TIMEOUT_SECONDS", 120))
    # pages one worker converts at the same time, each by its own homr process
    page_workers: int = field(default_factory=lambda: max(1, _int("PAGE_WORKERS", 1)))
    # ONNX Runtime threads per homr process; by default the CPUs available divided by PAGE_WORKERS
    homr_threads: int = field(default_factory=_homr_threads)
    # temporary files while converting
    work_dir: Path = field(default_factory=lambda: Path(os.environ.get("WORK_DIR", tempfile.gettempdir())) / "omr-jobs")
    # jobs live in this Azure Storage account; if it is empty, in a local folder instead
    storage_account: str = field(default_factory=lambda: os.environ.get("STORAGE_ACCOUNT", ""))
    blob_container: str = field(default_factory=lambda: os.environ.get("BLOB_CONTAINER", "jobs"))
    queue_name: str = field(default_factory=lambda: os.environ.get("QUEUE_NAME", "omr-pages"))
    store_dir: Path = field(default_factory=lambda: Path(os.environ.get("STORE_DIR", Path(tempfile.gettempdir()) / "omr-store")))
    # POST /warm (the upload page opening) queues a warm-up message: the worker it starts waits this long for
    # pages, so a PDF uploaded meanwhile does not wait for a worker to start
    warm_wait_s: int = field(default_factory=lambda: _int("WARM_WAIT_SECONDS", 60))
    # at most one warm-up message per this many seconds, however many pages are opened
    warm_every_s: int = field(default_factory=lambda: max(1, _int("WARM_EVERY_SECONDS", 60)))
    # With WARM_QUEUE_NAME set, a warm-up queues WARM_WORKERS messages on that queue instead of one on the page
    # queue, and every worker takes at most one of them as it starts, so each worker the warm-up starts waits
    # for pages (the worker job needs a scale rule on that queue too). Each costs about 90 s of a worker if no
    # PDF follows.
    warm_queue_name: str = field(default_factory=lambda: os.environ.get("WARM_QUEUE_NAME", ""))
    warm_workers: int = field(default_factory=lambda: max(1, _int("WARM_WORKERS", 1)))
    # the corrector (corrector.py): the chat completions address of the model that checks doubtful bars; empty: off
    corrector_url: str = field(default_factory=lambda: os.environ.get("CORRECTOR_URL", ""))
    corrector_model: str = field(default_factory=lambda: os.environ.get("CORRECTOR_MODEL", "gpt-6.2-sol"))
    corrector_effort: str = field(default_factory=lambda: os.environ.get("CORRECTOR_EFFORT", "medium"))
    # a key for that address; empty: sign in with Entra ID (the managed identity in Azure)
    corrector_key: str = field(default_factory=lambda: os.environ.get("CORRECTOR_KEY", ""), repr=False)
    corrector_max_pages: int = field(default_factory=lambda: _int("CORRECTOR_MAX_PAGES", 10))
    corrector_daily_gbp: float = field(default_factory=lambda: float(os.environ.get("CORRECTOR_DAILY_GBP", "2")))
    # seconds one page may spend on the model; systems not answered by then stay as homr read them
    corrector_timeout_s: int = field(default_factory=lambda: _int("CORRECTOR_TIMEOUT_SECONDS", 90))
    corrector_calls: int = field(default_factory=lambda: max(1, _int("CORRECTOR_CALLS", 6)))  # systems asked about at once
    # GBP per million tokens in and out (GPT-6.2 Sol, $2 and $10 at 1 USD = 0.85 GBP)
    corrector_gbp_in: float = field(default_factory=lambda: float(os.environ.get("CORRECTOR_GBP_IN", "1.70")))
    corrector_gbp_out: float = field(default_factory=lambda: float(os.environ.get("CORRECTOR_GBP_OUT", "8.50")))
