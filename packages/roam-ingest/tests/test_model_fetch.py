"""The first run on a computer downloads the image model: the app must be told, with progress (no network here)."""
import os
import threading
import time

from roamingest import model_fetch as mf
from roamingest.config import IngestConfig
from roamingest.pipeline import Ingestor


def test_default_model_is_on_the_hub():
    repo, names = mf.weights_source("ViT-B-32", "laion2b_s34b_b79k")
    assert repo == "laion/CLIP-ViT-B-32-laion2B-s34B-b79K"
    assert names[-1] == mf.HF_WEIGHTS_NAME and len(names) >= 1
    assert mf.weights_source("ViT-B-32", "no-such-tag") is None


def test_download_watch_reports_a_growing_partial_file(tmp_path, monkeypatch):
    monkeypatch.setattr(mf, "_hub_cache", lambda: str(tmp_path))
    blobs = tmp_path / "models--laion--CLIP-ViT-B-32-laion2B-s34B-b79K" / "blobs"
    blobs.mkdir(parents=True)
    part = blobs / "abc.incomplete"
    seen = []
    w = mf.DownloadWatch("ViT-B-32", "laion2b_s34b_b79k", lambda **kw: seen.append(kw), interval=0.05)
    w._size_on_hub = lambda: 3000                        # no network in tests
    w.start()
    for n in (1000, 2000):
        part.write_bytes(b"x" * n)
        time.sleep(0.25)
    os.replace(part, blobs / "abc")                      # finished: the partial file is renamed
    time.sleep(0.25)
    w.stop()
    done = [s["done"] for s in seen]
    assert 1000 in done and 2000 in done
    assert done == sorted(done), "progress never goes backwards (not even when the partial file is renamed)"
    assert seen[-1]["total"] == 3000


def test_model_events_come_before_any_file(tmp_path, monkeypatch, dataset):
    """A model that must be downloaded is announced (model_loading with download=True), progress is forwarded, and
    model_ready follows, all before the first file is saved. Before this, a new computer showed 0% for the whole
    download (hours on a slow connection) with nothing to say why."""
    import roamingest.pipeline as pl
    monkeypatch.setattr(pl, "weights_cached", lambda arch, pre: False)

    class FakeWatch:
        def __init__(self, arch, pre, report, interval=1.0):
            self.report = report

        def start(self):
            self.report(done=10, total=100, mb_s=1.0)
            return self

        def stop(self):
            pass
    monkeypatch.setattr(pl, "DownloadWatch", FakeWatch)

    from roamingest.embedder import ClipEmbedder
    real = ClipEmbedder(batch=16)

    class Loaded:                                         # the "download", then the real (cached) model
        def __new__(cls, *a, **k):
            time.sleep(0.05)
            return real

    events = []
    cfg = IngestConfig(roots=[dataset[0]], out_dir=str(tmp_path / "out"), batch=16, photo_workers=2, quiet=True,
                       timeline=False, min_free_gb=1.0, limit=6)
    ing = Ingestor(cfg, on_progress=lambda e: events.append(e))
    monkeypatch.setattr(ing, "_load_embedder", lambda cls, arch, pre: Ingestor._load_embedder(ing, Loaded, arch, pre))
    rep = ing.run()
    assert rep["unaccounted_files"] == 0
    kinds = [e["event"] for e in events]
    assert kinds.index("discovered") < kinds.index("model_loading") < kinds.index("model_download") < kinds.index("model_ready")
    assert kinds.index("model_ready") < kinds.index("progress")
    first = next(e for e in events if e["event"] == "model_loading")
    assert first["download"] is True and first["model"] == "ViT-B-32/laion2b_s34b_b79k"
    assert next(e for e in events if e["event"] == "model_download")["done"] == 10


def test_heartbeat_is_throttled():
    ing = Ingestor(IngestConfig(roots=["."], out_dir=".", quiet=True), on_progress=lambda e: beats.append(e))
    beats = []
    ing._last_beat = time.monotonic() - 100
    for _ in range(5):
        ing._heartbeat(dict(cpu=50.0, disk_mb_s=10.0, committed=3, q_read=1, t=1.0))
    assert len(beats) == 1 and beats[0]["event"] == "heartbeat" and "t" not in beats[0]
    assert threading.active_count() >= 1
