import logging

from omr_service.config import Settings
from omr_service.diagnostics import Recorder
from omr_service.storage import LocalStore


def test_recorder_uploads_the_worker_log_usage_and_homr_logs(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)  # as the worker's main() does with basicConfig
    monkeypatch.setenv("UPLOAD_LOGS", "1")
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    monkeypatch.setenv("CONTAINER_APP_REPLICA_NAME", "omr-page-worker-gpu-abc")
    settings = Settings()
    settings.work_dir.mkdir(parents=True)
    (settings.work_dir / "homr-1-0.log").write_text("Onnxruntime is not using GPU and therefore falling back to CPU.")
    store = LocalStore(tmp_path / "store")
    recorder = Recorder(settings, store)
    recorder.start()
    logging.getLogger("omr.worker").info("job x page 1: 3.2 s")
    recorder.finish()
    [folder] = (tmp_path / "store" / "blobs" / "diagnostics").iterdir()  # diagnostics/<time>-<replica>/
    assert folder.name.endswith("-omr-page-worker-gpu-abc")
    assert sorted(p.name for p in folder.iterdir()) == ["homr-1-0.log", "usage.csv", "worker.log"]
    assert "job x page 1: 3.2 s" in (folder / "worker.log").read_text()
    assert "falling back to CPU" in (folder / "homr-1-0.log").read_text()


def test_recorder_does_nothing_unless_asked(tmp_path, monkeypatch):
    monkeypatch.delenv("UPLOAD_LOGS", raising=False)
    monkeypatch.setenv("WORK_DIR", str(tmp_path / "work"))
    store = LocalStore(tmp_path / "store")
    recorder = Recorder(Settings(), store)
    recorder.start()
    recorder.finish()
    assert not (tmp_path / "store" / "blobs" / "diagnostics").exists()
