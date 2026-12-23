"""The image model on the CPU (no CUDA): what makes it faster, one change at a time, on public photos.

usage: python bench/exp_cpu_embed.py [--photos DIR] [--n 1000] [--speed-batches 6] [--tests base,threads,...]
                                     [--out results/exp_cpu_embed.jsonl]

Inputs: the first --n photos of DIR (default: Flickr30k 1k test, public), turned into model inputs exactly as the
pipeline does (draft decode, 224 px, CLIP mean/std) and held in memory, so only the model is timed.
Speed: images/s of the model alone, after 2 warm-up batches, median over --speed-batches full batches.
Quality, for every change: cosine of each image's embedding against the fp32 reference (default threads, batch 64),
and top-10 similar-photo overlap (nearest neighbours within the set), as in bench/exp_heic.py. Aggregates only.

Tests (comma list):
  base        fp32, batch 64, torch's default thread count (the shipped CPU path)
  threads     torch.set_num_threads 4..16, batch 64
  (--interop N sets torch's inter-op threads at start-up, before any parallel work, for a separate run)
  chlast      channels_last memory format (only the patch embedding is a convolution)
  bf16        bfloat16 autocast, and bf16 weights
  int8        dynamic int8 quantisation of the Linear layers (MLP + attention output), and also the fused QKV
  batch       batch 8..128 at the default threads
  jit         TorchScript trace + freeze + optimize_for_inference (oneDNN fusions, no new dependency)
  fused       open_clip's own fused-QKV self-attention path (its ResidualAttentionBlock passes k_x = v_x = x, which
              takes the three-GEMM cross-attention path)
"""
import argparse
import concurrent.futures as cf
import copy
import glob
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "packages", "roam-ingest", "src"))
import numpy as np  # noqa: E402
import torch  # noqa: E402
import torch.nn.functional as F  # noqa: E402

from roamingest import transforms as T  # noqa: E402
from roamingest.embedder import DEFAULT_MODEL  # noqa: E402
from roamingest.images import decode_photo, model_input_and_thumb  # noqa: E402
from roamingest.system import set_power  # noqa: E402

DEFAULT_THREADS = torch.get_num_threads()


def load_inputs(folder, n):
    files = sorted(glob.glob(os.path.join(folder, "*.jpg")))[:n]

    def one(f):
        with open(f, "rb") as fh:
            data = fh.read()
        im, orig, s, _ = decode_photo(data, ".jpg", mode="draft")
        return model_input_and_thumb(im, orig, s)[1]
    with cf.ThreadPoolExecutor(12) as ex:
        return np.stack(list(ex.map(one, files)))


def load_visual():
    import open_clip
    model, _, _ = open_clip.create_model_and_transforms(DEFAULT_MODEL[0], pretrained=DEFAULT_MODEL[1])
    return model.visual.float().eval()


def self_attn_path(visual):
    """Call each block's attention with k_x = v_x = None, so open_clip uses its fused QKV projection."""
    import types
    for blk in visual.transformer.resblocks:
        blk.attention = types.MethodType(
            lambda self, q_x, k_x=None, v_x=None, attn_mask=None: self.attn(q_x, attn_mask=attn_mask), blk)
    return visual


def qkv_as_linear(visual):
    """Give each attention block an nn.Linear for its fused QKV projection (open_clip keeps it as a bare parameter, so
    dynamic quantisation skips it). Same maths: x @ W^T + b, split into q, k, v."""
    import types
    for blk in visual.transformer.resblocks:
        at = blk.attn
        lin = torch.nn.Linear(at.in_proj_weight.shape[1], at.in_proj_weight.shape[0])
        lin.weight, lin.bias = at.in_proj_weight, at.in_proj_bias
        at.qkv = lin

        def fwd(self, x, k_x=None, v_x=None, attn_mask=None):
            n, l, c = x.shape
            q, k, v = self.qkv(x).reshape(n, l, 3, self.num_heads, self.head_dim).permute(2, 0, 3, 1, 4)
            x = F.scaled_dot_product_attention(q, k, v, attn_mask=attn_mask, scale=self.scale)
            return self.out_proj(x.transpose(1, 2).reshape(n, l, c))
        at.forward = types.MethodType(fwd, at)
    return visual


class Runner:
    """One configuration: model variant + batch + threads + input transform; encode() pads to a fixed batch like the
    product (ClipEmbedder)."""

    def __init__(self, model, batch=64, threads=None, chlast=False, autocast=None, dtype=torch.float32):
        self.model, self.batch, self.threads = model, batch, threads or DEFAULT_THREADS
        self.chlast, self.autocast, self.dtype = chlast, autocast, dtype

    def run(self, x):
        torch.set_num_threads(self.threads)
        with torch.inference_mode():
            t = torch.from_numpy(x)
            if self.chlast:
                t = t.contiguous(memory_format=torch.channels_last)
            t = t.to(self.dtype)
            if self.autocast:
                with torch.autocast("cpu", dtype=self.autocast):
                    e = self.model(t)
            else:
                e = self.model(t)
            return F.normalize(e.float(), dim=-1).half().numpy()

    def encode_all(self, X):
        out, b = [], self.batch
        for i in range(0, len(X), b):
            chunk = X[i:i + b]
            pad = np.zeros((b, *X.shape[1:]), dtype=np.float32)
            pad[:len(chunk)] = chunk
            out.append(self.run(pad)[:len(chunk)])
        return np.concatenate(out).astype(np.float32)

    def speed(self, X, n_batches):
        b = self.batch
        xs = [np.ascontiguousarray(X[(i * b) % (len(X) - b):(i * b) % (len(X) - b) + b]) for i in range(n_batches + 2)]
        for x in xs[:2]:
            self.run(x)
        ts = []
        for x in xs[2:]:
            t = time.perf_counter()
            self.run(x)
            ts.append(time.perf_counter() - t)
        med = statistics.median(ts)
        return dict(img_s=round(b / med, 1), img_s_mean=round(b * len(ts) / sum(ts), 1), batch_s=round(med, 3))


def quality(ref, e):
    c = (ref * e).sum(1) / np.linalg.norm(ref, axis=1) / np.linalg.norm(e, axis=1)
    nn_a = np.argsort(-(ref @ ref.T), axis=1)[:, 1:11]
    nn_b = np.argsort(-(e @ e.T), axis=1)[:, 1:11]
    overlap = float(np.mean([len(set(x) & set(y)) / 10 for x, y in zip(nn_a, nn_b)]))
    top1 = float(np.mean(nn_a[:, 0] == nn_b[:, 0]))
    return dict(cos_min=round(float(c.min()), 5), cos_mean=round(float(c.mean()), 5), top10_overlap=round(overlap, 4),
                same_top1=round(top1, 4), identical=bool(np.array_equal(ref, e)),
                max_abs_diff=float(np.abs(ref - e).max()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--photos", default="D:/roam_eval_public/media/flickr")
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--speed-batches", type=int, default=6)
    ap.add_argument("--tests", default="base,threads,chlast,bf16,int8,batch,jit,fused,base")
    ap.add_argument("--out", default=None)
    ap.add_argument("--quality", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--interop", type=int, default=0, help="torch inter-op threads (0 = default)")
    a = ap.parse_args()
    if a.interop:
        torch.set_num_interop_threads(a.interop)

    throttle_off, _ = set_power("off")                    # as the pipeline does (its default --throttle off)
    t = time.perf_counter()
    X = load_inputs(a.photos, a.n)
    print(f"# power throttling off: {throttle_off}; {len(X)} model inputs in {time.perf_counter() - t:.1f} s; torch "
          f"{torch.__version__}, default threads {DEFAULT_THREADS}, inter-op {torch.get_num_interop_threads()}, logical "
          f"CPUs {os.cpu_count()}", flush=True)
    fp32 = load_visual()
    rows = []

    def rec(**kw):
        rows.append(kw)
        print(json.dumps(kw), flush=True)
        if a.out:
            with open(a.out, "a") as fh:
                fh.write(json.dumps(kw) + "\n")

    ref = Runner(fp32).encode_all(X) if a.quality else None

    def measure(test, name, runner, check=True):
        r = dict(test=test, variant=name, batch=runner.batch, threads=runner.threads, **runner.speed(X, a.speed_batches))
        if check and ref is not None:
            r.update(quality(ref, runner.encode_all(X)))
        rec(n=len(X), **r)

    for test in a.tests.split(","):
        if test == "base":
            measure("base", "fp32", Runner(fp32), check=False)
        elif test == "threads":
            for n in (4, 6, 8, 10, 12, 14, 16):
                measure("threads", f"fp32_t{n}", Runner(fp32, threads=n))
        elif test == "chlast":
            m = copy.deepcopy(fp32).to(memory_format=torch.channels_last)
            measure("chlast", "channels_last", Runner(m, chlast=True))
        elif test == "bf16":
            measure("bf16", "bf16_autocast", Runner(fp32, autocast=torch.bfloat16))
            measure("bf16", "bf16_weights", Runner(copy.deepcopy(fp32).bfloat16(), dtype=torch.bfloat16))
        elif test == "int8":
            q = torch.ao.quantization.quantize_dynamic(copy.deepcopy(fp32), {torch.nn.Linear}, dtype=torch.qint8)
            measure("int8", "int8_dynamic_linear", Runner(q))
            q2 = torch.ao.quantization.quantize_dynamic(qkv_as_linear(copy.deepcopy(fp32)), {torch.nn.Linear},
                                                        dtype=torch.qint8)
            measure("int8", "int8_dynamic_linear_qkv", Runner(q2))
        elif test == "fused":
            measure("fused", "fused_qkv", Runner(self_attn_path(copy.deepcopy(fp32))))
        elif test == "batch":
            for b in (8, 16, 32, 64, 128):
                measure("batch", f"fp32_b{b}", Runner(fp32, batch=b))
        elif test == "jit":
            m = copy.deepcopy(fp32)
            with torch.inference_mode(False), torch.no_grad():
                tr = torch.jit.trace(m, torch.from_numpy(np.ascontiguousarray(X[:64])), check_trace=False)
                tr = torch.jit.optimize_for_inference(torch.jit.freeze(tr.eval()))

            class J(Runner):
                def run(self, x):
                    torch.set_num_threads(self.threads)
                    with torch.no_grad():
                        return F.normalize(self.model(torch.from_numpy(x)).float(), dim=-1).half().numpy()
            measure("jit", "jit_freeze_ofi", J(tr))
        else:
            raise SystemExit(f"unknown test {test}")


if __name__ == "__main__":
    main()
