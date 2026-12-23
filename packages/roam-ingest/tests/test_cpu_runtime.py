"""The image model on the CPU through ONNX Runtime (cpu_runtime): same embeddings as PyTorch, deterministic, and a
fallback to PyTorch whenever that path fails. Skipped when onnx / onnxruntime are not installed."""
import os

import numpy as np
import pytest

from conftest import load
from roamingest import embedder as E

pytestmark = [pytest.mark.filterwarnings("ignore::DeprecationWarning"),
              pytest.mark.skipif(not E.onnx_available(), reason="onnx / onnxruntime not installed")]
BATCH = 16


@pytest.fixture(scope="module")
def onnx_cache(tmp_path_factory):
    d = str(tmp_path_factory.mktemp("onnx_cache"))
    old = os.environ.get("ROAM_ONNX_CACHE")
    os.environ["ROAM_ONNX_CACHE"] = d
    yield d
    if old is None:
        os.environ.pop("ROAM_ONNX_CACHE", None)
    else:
        os.environ["ROAM_ONNX_CACHE"] = old


@pytest.fixture(scope="module")
def ort_emb(onnx_cache):
    return E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="onnx")


@pytest.fixture(scope="module")
def torch_cpu_emb():
    return E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="torch")


def rows(n, seed=0):
    """Smooth pseudo-images in model-input space (no data needed)."""
    rng = np.random.default_rng(seed)
    base = rng.standard_normal((n, 3, 8, 8)).astype(np.float32)
    return [np.kron(b, np.ones((28, 28), dtype=np.float32)) for b in base]


def cos(a, b):
    a, b = a.astype(np.float32), b.astype(np.float32)
    return (a * b).sum(1) / np.linalg.norm(a, axis=1) / np.linalg.norm(b, axis=1)


def test_onnx_matches_torch_on_cpu(ort_emb, torch_cpu_emb):
    assert ort_emb.runtime == "onnxruntime" and torch_cpu_emb.runtime == "torch"
    assert ort_emb.info == torch_cpu_emb.info                     # one model_id for both CPU runtimes
    x = rows(BATCH)
    a, b = ort_emb.encode(x), torch_cpu_emb.encode(x)
    assert a.dtype == np.float16 and a.shape == b.shape
    assert cos(a, b).min() > 0.9999


def test_onnx_is_deterministic_and_padding_independent(ort_emb, onnx_cache):
    x = rows(BATCH, seed=1)
    full = ort_emb.encode(x)
    assert np.array_equal(full, ort_emb.encode(x))
    assert np.array_equal(full[:3], ort_emb.encode(x[:3]))        # a short batch is padded to the same shape
    again = E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="onnx")   # from the cache, a new session
    assert np.array_equal(full, again.encode(x))


def test_damaged_cache_is_exported_again(ort_emb, onnx_cache):
    with open(ort_emb.ort.path, "wb") as fh:
        fh.write(b"not an onnx file")
    e = E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="onnx")
    assert e.runtime == "onnxruntime"
    assert np.array_equal(e.encode(rows(4, seed=2)), ort_emb.encode(rows(4, seed=2)))


def test_auto_falls_back_to_torch(onnx_cache, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("no export today")
    monkeypatch.setattr(E, "OrtVisual", broken)
    said = []
    e = E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="auto", log=said.append)
    assert e.runtime == "torch" and e.model is not None
    assert any("using PyTorch" in s for s in said)
    with pytest.raises(RuntimeError):
        E.ClipEmbedder(batch=BATCH, device="cpu", cpu_runtime="onnx")


def test_pipeline_on_onnx_runtime(dataset, ort_emb, torch_cpu_emb, tmp_path):
    """A whole run with the ONNX Runtime embedder: same files, frames and statuses as PyTorch on the CPU, vectors
    within cosine 0.9999, and the runtime in the report."""
    from roamingest.config import IngestConfig
    from roamingest.pipeline import Ingestor
    root, _ = dataset
    outs = {}
    for name, emb in (("ort", ort_emb), ("torch", torch_cpu_emb)):
        out = str(tmp_path / name)
        rep = Ingestor(IngestConfig(roots=[root], out_dir=out, quiet=True, timeline=False, batch=BATCH, photo_workers=4,
                                    min_free_gb=1.0, device="cpu"), embedder=emb).run()
        assert sum(rep["errors"].values()) == 0
        assert rep["config"]["runtime"] == emb.runtime
        outs[name] = load(out)
    a, b = outs["ort"], outs["torch"]
    assert a.keys() == b.keys()
    for rel in a:
        assert a[rel][:2] == b[rel][:2]                            # status, number of embeddings
        fa, fb = a[rel][2], b[rel][2]
        assert [f[:3] for f in fa] == [f[:3] for f in fb]          # frame index, timestamp, sampling method
        if fa:
            va = np.stack([np.frombuffer(f[3], dtype=np.float16) for f in fa])
            vb = np.stack([np.frombuffer(f[3], dtype=np.float16) for f in fb])
            assert cos(va, vb).min() > 0.9999


def test_dml_without_directml_falls_back_to_cpu(onnx_cache, monkeypatch):
    monkeypatch.setattr(E, "dml_available", lambda: False)
    said = []
    e = E.ClipEmbedder(batch=BATCH, device="dml", log=said.append)
    assert e.device == "cpu" and e.runtime in ("onnxruntime", "torch")
    assert any("DirectML unavailable" in s for s in said)


@pytest.mark.skipif(not E.dml_available(), reason="onnxruntime-directml not installed")
def test_dml_matches_cpu(onnx_cache, ort_emb):
    e = E.ClipEmbedder(batch=BATCH, device="dml")
    assert e.device == "dml" and e.runtime == "onnxruntime-directml" and e.info == ort_emb.info
    x = rows(BATCH, seed=3)
    a = e.encode(x)
    assert np.array_equal(a, e.encode(x))
    assert cos(a, ort_emb.encode(x)).min() > 0.9999

