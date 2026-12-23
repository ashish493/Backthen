"""Previews of the running index's newest files, shown before anything is indexed (the model loads or downloads)."""
import io
import json
import os
import threading
import urllib.error
import urllib.request

import numpy as np
from PIL import Image

from roamengine import server
from roamingest.pipeline import early_sample

from conftest import COLOURS


def _start(library_dir):
    seen = []
    httpd = server.serve(library_dir, ready=seen.append)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    info = json.loads(seen[0])
    return httpd, f"http://127.0.0.1:{info['port']}", info["token"]


def _get(url, token=None):
    req = urllib.request.Request(url, headers={"X-Roam-Token": token} if token else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()


def _mean(jpeg_bytes):
    return np.asarray(Image.open(io.BytesIO(jpeg_bytes)).convert("RGB"), np.float32).mean((0, 1))


def test_early_sample_prefers_the_newest_files():
    todo = [dict(path=f"p{i}.jpg", kind="photo", mtime_ns=i) for i in range(1000)]
    todo += [dict(path=f"v{i}.mp4", kind="video", mtime_ns=i) for i in range(30)]
    s = early_sample(todo, photos=40, videos=10, newest=400)
    photos = [e for e in s if e["kind"] == "photo"]
    videos = [e for e in s if e["kind"] == "video"]
    assert len(photos) == 40 and len(videos) == 10 and len({e["path"] for e in s}) == 50
    assert all(int(e["path"][1:-4]) >= 600 for e in photos)          # among the 400 newest
    assert early_sample([]) == []


def test_early_previews_served_by_index_only(library):
    root, lib = library
    httpd, base, token = _start(lib)
    try:
        assert json.loads(_get(f"{base}/api/ingest/early", token))["items"] == []   # no run: nothing to show
        httpd.RequestHandlerClass.api.ingest.early = [
            dict(path=os.path.join(root, "a", "red.jpg"), kind="photo"),
            dict(path=os.path.join(root, "b", "blue_then_red.mp4"), kind="video")]
        items = json.loads(_get(f"{base}/api/ingest/early?n=5", token))["items"]
        assert sorted((i["k"], i["media_type"]) for i in items) == [(0, "photo"), (1, "video")]
        red = _mean(_get(f"{base}/early/0?token={token}"))
        assert np.abs(red - COLOURS["red"]).max() < 25
        blue = _mean(_get(f"{base}/early/1?token={token}"))      # a third of the way in: still the blue half
        assert np.abs(blue - COLOURS["blue"]).max() < 25
        for url, code in ((f"{base}/early/7?token={token}", 404), (f"{base}/early/0", 403)):
            try:
                _get(url)
                raise AssertionError(url)
            except urllib.error.HTTPError as e:
                assert e.code == code
    finally:
        httpd.shutdown()


def test_manager_keeps_the_sample_out_of_status(tmp_path):
    from roamengine.ingest_manager import IngestManager
    from test_activity_log import _feed
    mgr = IngestManager(str(tmp_path))
    _feed(mgr, [dict(event="discovered", media=3, photos=2, videos=1, to_process=3, resumed=0,
                     early=[dict(path="C:/x/a.jpg", kind="photo"), dict(path="C:/x/b.mp4", kind="video"), "junk"])])
    assert [e["path"] for e in mgr.early] == ["C:/x/a.jpg", "C:/x/b.mp4"]
    assert "early" not in json.dumps(mgr.status())                      # paths never go to the app
    assert mgr.early_path(1) == ("C:/x/b.mp4", "video")
