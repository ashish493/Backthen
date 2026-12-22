"""The CLIP weights: whether they still need downloading, and how far a running download has got.

The first run on a new computer downloads the image model (about 600 MB for the default) before it can embed
anything. open_clip downloads through `huggingface_hub`, whose own progress bar goes to stderr, where no app sees
it. `DownloadWatch` reports progress instead by watching the partial file grow in the Hugging Face cache. It only
reads the size of files in that cache, and asks the hub for the file's size once (a HEAD request).
"""
import glob
import os
import threading
import time

HF_WEIGHTS_NAME = "open_clip_pytorch_model.bin"


def weights_source(arch, pretrained):
    """-> (repo_id, [file names in the order open_clip tries them]) for weights hosted on the Hugging Face hub, or None
    (a local path, a plain URL or an unknown tag: no progress can be shown for those)."""
    try:
        from open_clip.pretrained import get_pretrained_cfg
    except ImportError:
        return None
    cfg = get_pretrained_cfg(arch, pretrained) or {}
    hub = cfg.get("hf_hub") or ""
    if not hub:
        return None
    repo, fname = os.path.split(hub)                     # as open_clip's download_pretrained splits it
    fname = fname or HF_WEIGHTS_NAME
    try:
        from open_clip.pretrained import _get_safe_alternatives
        names = list(_get_safe_alternatives(fname)) + [fname]
    except ImportError:
        names = [fname]
    return repo, names


def weights_cached(arch, pretrained):
    """True if the weights are already in the local cache, False if open_clip will download them, None if unknown."""
    src = weights_source(arch, pretrained)
    if src is None:
        return None
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return None
    repo, names = src
    for n in names:
        try:
            if isinstance(try_to_load_from_cache(repo, n), str):
                return True
        except Exception:  # noqa: BLE001
            return None
    return False


def _hub_cache():
    try:
        from huggingface_hub import constants
        return constants.HF_HUB_CACHE
    except Exception:  # noqa: BLE001
        return os.path.join(os.path.expanduser("~"), ".cache", "huggingface", "hub")


class DownloadWatch:
    """Calls `report(done=bytes, total=bytes or None, mb_s=float)` about once a second while a download of the given
    model's weights is in progress. Start it just before loading the model and stop it right after."""

    def __init__(self, arch, pretrained, report, interval=1.0):
        self.src = weights_source(arch, pretrained)
        self.report, self.interval = report, interval
        self._stop = threading.Event()
        self.total = None
        self._t = threading.Thread(target=self._loop, daemon=True, name="model-download-watch")

    def start(self):
        if self.src is not None:
            self._t.start()
        return self

    def stop(self):
        self._stop.set()
        if self._t.is_alive():
            self._t.join(timeout=2)

    def _size_on_hub(self):
        """The size of the first file open_clip will try that exists on the hub (safetensors, then .bin)."""
        try:
            from huggingface_hub import get_hf_file_metadata, hf_hub_url
        except ImportError:
            return None
        repo, names = self.src
        for n in names:
            if self._stop.is_set():
                return None
            try:
                size = get_hf_file_metadata(hf_hub_url(repo, n), timeout=10).size
                if size:
                    return int(size)
            except Exception:  # noqa: BLE001
                continue
        return None

    def _loop(self):
        repo, _ = self.src
        blobs = os.path.join(_hub_cache(), "models--" + repo.replace("/", "--"), "blobs")
        threading.Thread(target=lambda: setattr(self, "total", self._size_on_hub()), daemon=True).start()
        last_done, last_t, rate = None, time.monotonic(), 0.0
        while not self._stop.wait(self.interval):
            done = 0
            for p in glob.glob(os.path.join(blobs, "*.incomplete")):
                try:
                    done = max(done, os.path.getsize(p))
                except OSError:
                    pass
            now = time.monotonic()
            if last_done is not None and done >= last_done:
                inst = (done - last_done) / 1e6 / max(1e-6, now - last_t)
                rate = inst if rate == 0 else 0.7 * rate + 0.3 * inst      # smoothed MB/s
            last_t = now
            if last_done is not None and done < last_done:
                continue                                  # the partial file was just renamed: the download finished
            if done != last_done:
                last_done = done
                try:
                    self.report(done=done, total=self.total, mb_s=round(rate, 2))
                except Exception:  # noqa: BLE001
                    pass
