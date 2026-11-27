"""What a worker run did, saved for looking at afterwards: UPLOAD_LOGS=1 (the GPU test stack).

Container Apps jobs' console output does not reach the Log Analytics workspace (checked 2026-11-27, live CPU
workers too), so a run's own messages were lost: homr's (for example that ONNX Runtime fell back to the CPU)
and the worker's. With UPLOAD_LOGS=1 the worker writes its log to a file, samples the machine every
SAMPLE_SECONDS (load average and, if nvidia-smi is there, GPU use and memory), and when it ends uploads these
files and homr's logs to diagnostics/<replica>/ in the job store.
"""

import logging
import os
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

SAMPLE_SECONDS = 2
log = logging.getLogger("omr.diagnostics")


def replica_name():
    return os.environ.get("CONTAINER_APP_REPLICA_NAME") or socket.gethostname()


def _gpu_sample(nvidia_smi):
    if not nvidia_smi:
        return ""
    try:
        out = subprocess.run([nvidia_smi, "--query-gpu=utilization.gpu,memory.used",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=5)
        return out.stdout.strip().replace(", ", ",")
    except (OSError, subprocess.SubprocessError):
        return ""


class Recorder:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.enabled = settings.upload_logs
        self.dir = Path(settings.work_dir) / "diagnostics"
        self._stop = threading.Event()
        self._thread = None
        self._handler = None

    def start(self):
        if not self.enabled:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        self._handler = logging.FileHandler(self.dir / "worker.log")
        self._handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logging.getLogger().addHandler(self._handler)
        nvidia_smi = shutil.which("nvidia-smi")
        log.info("replica %s, %d CPUs, nvidia-smi %s, PAGE_WORKERS %d, HOMR_GPU_PRECISION %s", replica_name(),
                 os.cpu_count() or 0, nvidia_smi or "not found", self.settings.page_workers,
                 os.environ.get("HOMR_GPU_PRECISION", "fp16"))
        self._thread = threading.Thread(target=self._sample, args=(nvidia_smi,), daemon=True)
        self._thread.start()

    def _sample(self, nvidia_smi):
        with open(self.dir / "usage.csv", "w") as out:
            out.write("time,load_1min,gpu_util_percent,gpu_memory_mib\n")
            while not self._stop.is_set():
                load = os.getloadavg()[0] if hasattr(os, "getloadavg") else ""
                out.write(f"{time.strftime('%H:%M:%S')},{load},{_gpu_sample(nvidia_smi) or ','}\n")
                out.flush()
                self._stop.wait(SAMPLE_SECONDS)

    def finish(self):
        """Stops sampling and uploads the files; never raises (the run's work is already saved)."""
        if not self.enabled:
            return
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)
        logging.getLogger().removeHandler(self._handler)
        self._handler.close()
        files = sorted(self.dir.glob("*")) + sorted(Path(self.settings.work_dir).glob("homr-*.log"))
        prefix = f"diagnostics/{time.strftime('%Y%m%d-%H%M%S')}-{replica_name()}"
        for path in files:
            try:
                self.store.put(f"{prefix}/{path.name}", path.read_bytes(), "text/plain")
            except Exception:  # noqa: BLE001  (diagnostics only)
                pass
