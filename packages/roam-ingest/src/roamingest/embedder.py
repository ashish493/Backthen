"""CLIP image embedder. Batches are always padded to a fixed size, so a row's embedding does not depend on its
batch neighbours (determinism, T1). Output: L2-normalised float16.

On a computer without CUDA the visual tower runs in ONNX Runtime when it is installed (`cpu_runtime="auto"`): about
1.3x the images/s of PyTorch on the same CPU, with embeddings that agree with PyTorch's to a cosine of 0.99999 or
better (results/EXP_CPU_EMBED.md). The ONNX graph is exported from the loaded PyTorch model once per model, batch
size and library versions, checked against PyTorch, and kept next to the Hugging Face cache. Anything that goes
wrong on that path falls back to PyTorch.

`device="dml"` (opt-in) runs the same fp32 graph on a DirectX 12 GPU through DirectML (the onnxruntime-directml
build), e.g. a laptop's integrated GPU: 65 images/s on an Intel UHD iGPU against 45 for ONNX Runtime on the CPU, with
identical embeddings. It is checked against PyTorch every time it loads, and falls back to the CPU if anything fails."""
import os
import re
import tempfile
import warnings

import numpy as np

from . import transforms as T

DEFAULT_MODEL = ("ViT-B-32", "laion2b_s34b_b79k")
CPU_RUNTIMES = ("auto", "onnx", "torch")
ONNX_OPSET = 17
ONNX_CHECK_COS = 0.9999                       # an export must agree with PyTorch at least this well, row by row


def onnx_cache_dir():
    """Where exported ONNX graphs are kept: $ROAM_ONNX_CACHE, else a folder beside the Hugging Face hub cache."""
    d = os.environ.get("ROAM_ONNX_CACHE")
    if d:
        return d
    from .model_fetch import _hub_cache
    return os.path.join(os.path.dirname(os.path.abspath(_hub_cache())), "roamingest-onnx")


def dml_available():
    try:
        import onnxruntime
        return "DmlExecutionProvider" in onnxruntime.get_available_providers()
    except Exception:  # noqa: BLE001
        return False


def dml_adapters():
    """Display adapters in DXGI order, as DirectML numbers them in this process: [(index, description, dedicated MB,
    software)]. The order can change with the process's state (on a laptop with NVIDIA Optimus, loading NVDEC can put
    the NVIDIA GPU first), so the index is looked up here, right before the session is made. [] off Windows."""
    if os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class LUID(ctypes.Structure):
        _fields_ = [("Low", wintypes.DWORD), ("High", wintypes.LONG)]

    class DESC1(ctypes.Structure):
        _fields_ = [("Description", wintypes.WCHAR * 128), ("VendorId", wintypes.UINT), ("DeviceId", wintypes.UINT),
                    ("SubSysId", wintypes.UINT), ("Revision", wintypes.UINT), ("DedicatedVideoMemory", ctypes.c_size_t),
                    ("DedicatedSystemMemory", ctypes.c_size_t), ("SharedSystemMemory", ctypes.c_size_t),
                    ("AdapterLuid", LUID), ("Flags", wintypes.UINT)]

    class GUID(ctypes.Structure):
        _fields_ = [("a", wintypes.DWORD), ("b", wintypes.WORD), ("c", wintypes.WORD), ("d", ctypes.c_ubyte * 8)]

    def method(obj, idx, *argtypes):                      # COM vtable call
        vt = ctypes.cast(ctypes.cast(obj, ctypes.POINTER(ctypes.c_void_p))[0], ctypes.POINTER(ctypes.c_void_p))
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vt[idx])
    iid = GUID(0x770aae78, 0xf26f, 0x4dba, (ctypes.c_ubyte * 8)(0xa8, 0x29, 0x25, 0x3c, 0x83, 0xd1, 0xb3, 0x87))
    factory, out = ctypes.c_void_p(), []
    if ctypes.WinDLL("dxgi").CreateDXGIFactory1(ctypes.byref(iid), ctypes.byref(factory)) != 0:
        return []
    try:
        i = 0
        while True:
            a = ctypes.c_void_p()
            if method(factory, 12, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))(factory, i, ctypes.byref(a)) != 0:
                break                                     # IDXGIFactory1::EnumAdapters1: DXGI_ERROR_NOT_FOUND at the end
            d = DESC1()
            method(a, 10, ctypes.POINTER(DESC1))(a, ctypes.byref(d))      # IDXGIAdapter1::GetDesc1
            out.append((i, d.Description, d.DedicatedVideoMemory >> 20, bool(d.Flags & 2)))
            method(a, 2)(a)                               # Release
            i += 1
    finally:
        method(factory, 2)(factory)
    return out


def pick_dml_adapter(spec="auto"):
    """-> (index, description). spec: 'auto' (the hardware adapter with the most dedicated memory: on a laptop
    without a discrete GPU, its integrated GPU), an index, or part of the adapter's name (e.g. 'intel')."""
    hw = [a for a in dml_adapters() if not a[3]]
    if str(spec).lstrip("-").isdigit():
        i = int(spec)
        return i, next((a[1] for a in dml_adapters() if a[0] == i), "?")
    if spec in ("auto", "", None):
        if not hw:
            return 0, "?"
        best = max(hw, key=lambda a: a[2])
        return best[0], best[1]
    match = [a for a in hw if str(spec).lower() in a[1].lower()]
    if not match:
        raise RuntimeError(f"no display adapter matches {spec!r}")
    return match[0][0], match[0][1]


def onnx_available():
    try:
        import onnx  # noqa: F401  (needed by torch.onnx.export)
        import onnxruntime  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


class OrtVisual:
    """The visual tower in ONNX Runtime (CPU, or a GPU through DirectML). Same contract as model.visual: (batch, 3, 224, 224) float32 ->
    (batch, dim) float32 features, before normalisation. The batch size is fixed in the graph."""

    def __init__(self, visual, batch, arch, pretrained, log=None, dml_device=None):
        import open_clip
        import torch
        log = log or (lambda msg: None)
        key = f"{arch}-{pretrained}-b{batch}-openclip{open_clip.__version__}-torch{torch.__version__.split('+')[0]}-op{ONNX_OPSET}"
        self.path = os.path.join(onnx_cache_dir(), re.sub(r"[^A-Za-z0-9._-]+", "_", key) + ".onnx")
        self.batch, self.dml_device = batch, dml_device
        fresh = not os.path.exists(self.path)
        if fresh:
            log("preparing the image model for this processor (one time only)")
            self._export(visual, batch)
        try:
            self.sess = self._session()
        except Exception:  # noqa: BLE001
            if fresh:
                raise
            os.remove(self.path)                          # a damaged cache file: export it again, once
            self._export(visual, batch)
            fresh = True
            self.sess = self._session()
        if fresh or dml_device is not None:              # a GPU driver can change between runs: check every load
            self._check(visual)
        self.name = self.sess.get_inputs()[0].name

    def _session(self):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.log_severity_level = 3
        # One thread per physical core (ONNX Runtime's default), and no spin-waiting: spinning threads take CPU time
        # from the photo and video decoders. In the pipeline this was 1.07x faster at 58% instead of 72% CPU; 16
        # threads were 4% faster again but at 81% CPU (results/EXP_CPU_EMBED.md).
        so.add_session_config_entry("session.intra_op.allow_spinning", "0")
        if self.dml_device is not None:
            so.enable_mem_pattern = False                 # both required by the DirectML provider
            so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            return ort.InferenceSession(self.path, so, providers=[("DmlExecutionProvider", {"device_id": self.dml_device})])
        return ort.InferenceSession(self.path, so, providers=["CPUExecutionProvider"])

    def _export(self, visual, batch):
        import torch
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(suffix=".onnx.part", dir=os.path.dirname(self.path))
        os.close(fd)
        try:
            x = torch.zeros((batch, 3, T.MODEL_SIZE, T.MODEL_SIZE), dtype=torch.float32)
            with torch.no_grad(), warnings.catch_warnings():
                warnings.simplefilter("ignore")
                torch.onnx.export(visual, x, tmp, input_names=["image"], output_names=["features"],
                                  opset_version=ONNX_OPSET, dynamo=False)
            os.replace(tmp, self.path)                    # atomic: a concurrent run sees the whole file or none
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _check(self, visual):
        """The export must give PyTorch's features (a fixed pseudo-random batch, so no data is needed)."""
        import torch
        x = np.random.default_rng(0).standard_normal((self.batch, 3, T.MODEL_SIZE, T.MODEL_SIZE)).astype(np.float32)
        with torch.no_grad():
            ref = visual(torch.from_numpy(x)).float().numpy()
        out = self.sess.run(None, {self.sess.get_inputs()[0].name: x})[0]
        cos = (ref * out).sum(1) / np.linalg.norm(ref, axis=1) / np.linalg.norm(out, axis=1)
        if not np.all(np.isfinite(out)) or float(cos.min()) < ONNX_CHECK_COS:
            if self.dml_device is None:                   # on the CPU the file is at fault; on a GPU, the device
                os.remove(self.path)
            raise RuntimeError(f"ONNX export does not match PyTorch (min cosine {float(cos.min()):.6f})")

    def __call__(self, x):
        return self.sess.run(None, {self.name: x})[0]


class ClipEmbedder:
    def __init__(self, batch=64, device="auto", arch=DEFAULT_MODEL[0], pretrained=DEFAULT_MODEL[1], cpu_runtime="auto",
                 log=None, dml_device="auto"):
        import open_clip
        import torch
        if cpu_runtime not in CPU_RUNTIMES:
            raise ValueError(f"cpu_runtime must be one of {CPU_RUNTIMES}")
        self.torch = torch
        if device == "auto":
            device = "cuda" if torch.cuda.is_available() else "cpu"
        dml, device = device == "dml", ("cpu" if device == "dml" else device)     # torch side of DirectML: CPU
        self.device, self.batch = device, batch
        self.half = device == "cuda"
        model, _, _ = open_clip.create_model_and_transforms(arch, pretrained=pretrained)
        cfg = open_clip.get_model_preprocess_cfg(model)
        size = cfg.get("size", 224)
        size = size if isinstance(size, int) else size[0]
        same = lambda u, v: all(abs(x - y) < 1e-4 for x, y in zip(u, v))    # noqa: E731
        if size != T.MODEL_SIZE or not same(cfg.get("mean", T.MEAN), T.MEAN) or not same(cfg.get("std", T.STD), T.STD):
            raise ValueError(f"{arch}/{pretrained} needs {size} px input with mean {cfg.get('mean')}; the pipeline makes "
                             f"{T.MODEL_SIZE} px with CLIP mean/std")
        model = model.eval()
        self.model = (model.half() if self.half else model.float()).to(device)
        dim = int(self.model.visual.output_dim)
        dtype = "fp16" if self.half else "fp32"
        self.runtime, self.ort, self.adapter = "torch", None, None
        if dml:
            try:
                if not dml_available():
                    raise RuntimeError("onnxruntime-directml is not installed")
                index, self.adapter = pick_dml_adapter(dml_device)
                self.ort = OrtVisual(self.model.visual, batch, arch, pretrained, log=log, dml_device=index)
                self.device, self.runtime, self.model = "dml", "onnxruntime-directml", None
                if log:
                    log(f"image model on {self.adapter} through DirectML")
            except Exception as e:  # noqa: BLE001
                self.adapter = None
                if log:
                    log(f"DirectML unavailable ({type(e).__name__}: {str(e)[:120]}); using the CPU")
        if self.ort is None and device == "cpu" and (cpu_runtime == "onnx" or (cpu_runtime == "auto" and onnx_available())):
            try:
                self.ort = OrtVisual(self.model.visual, batch, arch, pretrained, log=log)
                self.runtime = "onnxruntime"
                self.model = None                         # the ONNX session holds its own copy of the weights
            except Exception as e:  # noqa: BLE001
                if cpu_runtime == "onnx":
                    raise
                if log:
                    log(f"ONNX Runtime unavailable ({type(e).__name__}: {str(e)[:120]}); using PyTorch on the CPU")
        # model_id names the model and its precision; ONNX Runtime fp32 agrees with PyTorch fp32 (cosine >= 0.99999),
        # so both CPU runtimes write the same model_id and one library never splits between them.
        self.info = dict(model_id=f"open_clip/{arch}/{pretrained}/{dtype}", name=arch, pretrained=pretrained,
                         dim=dim, dtype="float16", preprocess=T.PREPROCESS)
        self._x = np.zeros((batch, 3, T.MODEL_SIZE, T.MODEL_SIZE), dtype=np.float32)
        self._graph = None
        if self.device == "cuda":
            try:
                self._capture()
            except Exception as e:  # noqa: BLE001
                self._graph = None
                if log:
                    log(f"CUDA graph unavailable ({type(e).__name__}); running the model step by step")
        self.encode([])                                   # warm-up (cuDNN autotune, allocator)

    def _capture(self):
        """Record the whole fixed-shape forward pass once as a CUDA graph; each batch is then one replay instead of a
        few hundred kernel launches from Python, which the decoder threads slow down. Same kernels in the same order,
        so the vectors are bit-identical to running it step by step."""
        torch = self.torch
        F = torch.nn.functional
        self._static_in = torch.zeros(self._x.shape, dtype=torch.float32, device="cuda")
        side = torch.cuda.Stream()
        side.wait_stream(torch.cuda.current_stream())
        with torch.cuda.stream(side), torch.no_grad():
            for _ in range(3):                            # warm-up outside the graph (cuBLAS handles, autotune)
                F.normalize(self.model.encode_image(self._static_in.half()).float(), dim=-1).half()
        torch.cuda.current_stream().wait_stream(side)
        graph = torch.cuda.CUDAGraph()
        with torch.cuda.graph(graph), torch.no_grad():
            self._static_out = F.normalize(self.model.encode_image(self._static_in.half()).float(), dim=-1).half()
        self._graph = graph

    def encode(self, rows):
        """rows: list of float32 CHW arrays (len <= batch) -> float16 array (len(rows), dim)."""
        torch = self.torch
        x = self._x
        x[:] = 0
        for i, r in enumerate(rows):
            x[i] = r
        oom = getattr(torch.cuda, "OutOfMemoryError", RuntimeError)
        try:
            e = self._run(x)
        except oom:
            if self.device != "cuda":
                raise
            # One retry after freeing the allocator cache: same padded shape, so the vectors are unchanged. Splitting
            # the batch would change the shape and is not guaranteed bit-identical, so a second failure is fatal.
            torch.cuda.empty_cache()
            e = self._run(x)
        return e[:len(rows)]

    def _run(self, x):
        if self.ort is not None:
            e = self.ort(x).astype(np.float32)
            n = np.maximum(np.linalg.norm(e, axis=1, keepdims=True), 1e-12)     # as torch.nn.functional.normalize
            return (e / n).astype(np.float16)
        torch = self.torch
        if self._graph is not None:
            self._static_in.copy_(torch.from_numpy(x))
            self._graph.replay()
            return self._static_out.cpu().numpy()
        with torch.no_grad():
            t = torch.from_numpy(x).to(self.device)
            e = self.model.encode_image(t.half() if self.half else t).float()
            e = torch.nn.functional.normalize(e, dim=-1).half().cpu().numpy()
        if self.device == "cuda":
            torch.cuda.synchronize()
        return e
