"""The activity log behind the app's log panel: lines from indexing events, kept per run on disk, downloadable."""
import json
import logging
import os
import sys
import time

from roamengine import server
from roamengine.activity_log import ActivityLog, LogHandler
from roamengine.ingest_manager import IngestManager


def _feed(mgr, events, stderr=()):
    """Run the manager's event handling on canned worker output (no subprocess)."""
    class P:
        def __init__(self):
            self.stdout = iter(json.dumps(e) + "\n" for e in events)
            self.stderr = iter(stderr)

        def wait(self):
            return 0
    p = P()
    mgr.proc = p
    mgr.state = dict(running=True, started=time.time(), committed=0, total=None, phase="starting")
    mgr._t = dict(progress=0.0, beat=0.0, last_commit=time.time(), committed=0, stall_warned=False, dl_pct=-1)
    mgr._drain_stderr(p, [])
    mgr._pump(p)
    return [r["text"] for r in mgr.log.since(0)[0]]


def test_first_run_story_is_in_the_log(tmp_path):
    mgr = IngestManager(str(tmp_path))
    texts = _feed(mgr, [
        dict(event="starting", python="3.13.1"),
        dict(event="discovered", media=80, photos=77, videos=3, to_process=80, resumed=0),
        dict(event="model_loading", model="ViT-B-32/laion2b_s34b_b79k", download=True),
        dict(event="model_download", done=60_000_000, total=600_000_000, mb_s=0.3),
        dict(event="model_download", done=61_000_000, total=600_000_000, mb_s=0.3),    # same 10% step: no new line
        dict(event="model_download", done=300_000_000, total=600_000_000, mb_s=0.3),
        dict(event="model_ready", model="ViT-B-32/laion2b_s34b_b79k", device="cpu", load_s=1800.0),
        dict(event="progress", committed=50, total=80),
        dict(event="progress", committed=80, total=80),
        dict(event="report", files_processed=80, files_resumed_skipped=0, wall_s=12.0, errors={"photo:OSError": 1}),
    ], stderr=["[ingest] [error] photo stage failed: OSError\n", "SomeWarning: careful\n"])
    joined = "\n".join(texts)
    assert "downloading it now" in joined
    assert sum("Downloading the search model" in t for t in texts) == 2
    assert "Search model ready on CPU" in joined and "No NVIDIA GPU" in joined
    assert "Indexed 80 of 80 files" in joined and "Indexing finished: 80 files indexed" in joined
    assert "could not read 1 × photo:OSError" in joined
    levels = {r["text"]: r["level"] for r in mgr.log.since(0)[0]}
    assert levels["[error] photo stage failed: OSError"] == "error"
    assert levels["SomeWarning: careful"] == "warn"
    st = mgr.status()
    assert st["phase"] == "done" and st["model"]["state"] == "ready"


def test_status_shows_download_progress_and_eta(tmp_path):
    mgr = IngestManager(str(tmp_path))
    mgr.state = dict(running=True, started=time.time(), committed=0, total=80, phase="ingesting",
                     model=dict(state="downloading", done=100_000_000, total=600_000_000, mb_s=2.0))
    st = mgr.status()
    assert st["model"]["eta_s"] == 250 and st["eta_s"] is None


def test_stall_warning(tmp_path):
    mgr = IngestManager(str(tmp_path))
    s = dict(total=100, committed=10, started=time.time())
    mgr._t = dict(progress=0.0, beat=0.0, last_commit=time.time() - 600, committed=10, stall_warned=False, dl_pct=-1)
    mgr._log_event("heartbeat", dict(cpu=3.0, disk_mb_s=0.0), s)
    mgr._log_event("heartbeat", dict(cpu=3.0, disk_mb_s=0.0), s)
    warns = [r for r in mgr.log.since(0)[0] if r["level"] == "warn"]
    assert len(warns) == 1 and "No file saved for 10 min" in warns[0]["text"]


def test_run_file_and_previous_run_after_restart(tmp_path):
    log = ActivityLog()
    folder = str(tmp_path / "logs")
    for i in range(12):                                   # only the newest KEEP_RUN_FILES are kept
        log.open_run_file(folder)
        log.add(f"run {i}")
        log.close_run_file()
        os.rename(log.file_path, os.path.join(folder, f"ingest-20260101-0000{i:02d}.log"))
    assert len(os.listdir(folder)) <= 11
    later = ActivityLog()
    later.load_previous(folder)
    texts = [r["text"] for r in later.since(0)[0]]
    assert any("run 11" in t for t in texts) and not any("run 10" in t for t in texts)


def test_logging_records_reach_the_log():
    log = ActivityLog()
    h = LogHandler(log)
    lg = logging.getLogger("roamengine.test_log")
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        lg.info("hello")
        logging.getLogger("someone.else").addHandler(h)
        logging.getLogger("someone.else").info("ignored")
        logging.getLogger("someone.else").warning("seen")
    finally:
        lg.removeHandler(h)
        logging.getLogger("someone.else").removeHandler(h)
    texts = [r["text"] for r in log.since(0)[0]]
    assert texts == ["hello", "seen"]


def test_api_logs_and_export(library, tmp_path, monkeypatch):
    lib = str(tmp_path / "lib")
    import shutil
    shutil.copytree(library[1], lib)
    api = server.Api(lib)
    api.engine.warm_text = lambda: None
    api.log.add("something happened", level="warn")
    r = api.logs({"since": "0"}, {})
    assert r["lines"][-1]["text"] == "something happened" and r["last"] == r["lines"][-1]["seq"]
    assert api.logs({"since": str(r["last"])}, {})["lines"] == []
    t = api.log_text()
    assert t.startswith("Backthen activity log") and "something happened" in t
    monkeypatch.setattr(server, "_downloads_folder", lambda: str(tmp_path / "dl"))
    out = api.logs_export({}, {})["path"]
    assert os.path.dirname(out) == str(tmp_path / "dl") and out.endswith(".txt")
    assert "something happened" in open(out, encoding="utf-8").read()


def test_downloads_folder_exists_on_this_machine():
    if sys.platform == "win32":
        assert os.path.isabs(server._downloads_folder())
