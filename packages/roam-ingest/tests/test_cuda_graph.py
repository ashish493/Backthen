"""The CUDA embedder replays one captured CUDA graph per batch: it must give exactly the step-by-step vectors."""
import numpy as np
import pytest

from conftest import cuda_ok
from roamingest import embedder as E

pytestmark = [pytest.mark.gpu, pytest.mark.skipif(not cuda_ok(), reason="needs CUDA")]


def test_cuda_graph_is_bit_identical_to_eager():
    rng = np.random.default_rng(4)
    x = [np.kron(b, np.ones((28, 28), dtype=np.float32)) for b in rng.standard_normal((16, 3, 8, 8)).astype(np.float32)]
    e = E.ClipEmbedder(batch=16, device="cuda")
    assert e._graph is not None
    a = e.encode(x)
    graph, e._graph = e._graph, None
    try:
        b = e.encode(x)                                   # the same model, step by step
    finally:
        e._graph = graph
    assert np.array_equal(a, b)
    assert np.array_equal(a[:5], e.encode(x[:5]))         # a short batch is padded to the same shape
