"""Where HEIC photo time goes, and what makes it cheaper (warm cache, bytes in memory, CPU only).

usage: python bench/exp_heic.py SET_DIR [--out results/exp_heic.jsonl]
SET_DIR holds heic/ and jpeg/ from bench/make_heic_set.py (identical pixels in both formats).

1. Single thread, per photo: decode vs the rest (thumbnail + model input), HEIC vs JPEG (full and draft decode).
2. The pipeline's shape: 12 photo workers in threads, files/s, for each libheif DECODE_THREADS setting.
3. Output check: every DECODE_THREADS setting must give bit-identical thumbnails and model inputs.
4. Candidate: "reduce" = full decode, then a box reduction by 2/4/8 (the same factor rule as the JPEG draft path)
   before the thumbnail and model-input resizes. Not bit-identical: PSNR of both outputs and CLIP cosine against
   the exact path are reported, as for the JPEG draft path in EXP_IMAGES.md (min cosine 0.985 there, passed the gate).
Aggregate numbers only.
"""
import argparse
import concurrent.futures as cf
import glob
import hashlib
import io
import json
import os
import statistics
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "packages", "roam-ingest", "src"))
import numpy as np  # noqa: E402
import pillow_heif  # noqa: E402

from roamingest import transforms as T  # noqa: E402
from roamingest.images import decode_photo, model_input_and_thumb  # noqa: E402


def load(folder, ext):
    out = []
    for f in sorted(glob.glob(os.path.join(folder, "*" + ext))):
        with open(f, "rb") as fh:
            out.append(fh.read())
    return out


def decode_reduce(data, margin=2):
    """Full HEIC decode, then Image.reduce by the factor the JPEG draft path would pick (box average: pixel i of the
    result covers original pixels [i*s, (i+1)*s), the same contract as a draft decode)."""
    im = T.decode_image(io.BytesIO(data))
    w, h = im.size                                        # already oriented
    s = 1
    while s < 8 and max(w, h) // (s * 2) >= margin * T.THUMB_LONG_EDGE and min(w, h) // (s * 2) >= margin * T.MODEL_SIZE:
        s *= 2
    return (im.reduce(s) if s > 1 else im), (w, h), s, "reduce"


def one(data, ext, mode):
    t0 = time.perf_counter()
    im, orig, s, _ = decode_reduce(data) if mode == "reduce" else decode_photo(data, ext, mode=mode)
    t1 = time.perf_counter()
    thumb, x = model_input_and_thumb(im, orig, s)
    t2 = time.perf_counter()
    return t1 - t0, t2 - t1, thumb, x


def digest(thumb, x):
    return hashlib.sha1(thumb.tobytes() + x.tobytes()).hexdigest()


def single(blobs, ext, mode, n):
    dec, rest, hashes = [], [], []
    for b in blobs[:n]:
        d, r, th, x = one(b, ext, mode)
        dec.append(d * 1000)
        rest.append(r * 1000)
        hashes.append(digest(th, x))
    return dict(decode_ms_p50=round(statistics.median(dec), 1), rest_ms_p50=round(statistics.median(rest), 1),
                total_ms_mean=round(statistics.mean(d + r for d, r in zip(dec, rest)), 1)), hashes


def pooled(blobs, ext, mode, workers):
    t0 = time.perf_counter()
    with cf.ThreadPoolExecutor(workers) as ex:
        res = list(ex.map(lambda b: one(b, ext, mode), blobs))
    wall = time.perf_counter() - t0
    return dict(files_s=round(len(blobs) / wall, 1), wall_s=round(wall, 2)), [digest(r[2], r[3]) for r in res]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("set_dir")
    ap.add_argument("--out", default=None)
    ap.add_argument("--workers", type=int, default=12)
    ap.add_argument("--single-n", type=int, default=40)
    a = ap.parse_args()
    heic = load(os.path.join(a.set_dir, "heic"), ".heic")
    jpeg = load(os.path.join(a.set_dir, "jpeg"), ".jpg")
    rows = []

    def rec(**kw):
        rows.append(kw)
        print(json.dumps(kw), flush=True)

    default_threads = pillow_heif.options.DECODE_THREADS
    # 1. single thread
    for name, blobs, ext, mode in (("heic", heic, ".heic", "full"), ("jpeg_full", jpeg, ".jpg", "full"),
                                   ("jpeg_draft", jpeg, ".jpg", "draft")):
        r, _ = single(blobs, ext, mode, a.single_n)
        rec(test="single_thread", fmt=name, n=a.single_n, heif_threads=default_threads, **r)
    ref = None
    # 2. pipeline shape: 12 threads, per libheif decode-thread setting
    for th in (1, 2, 4, 8):
        pillow_heif.options.DECODE_THREADS = th
        pooled(heic[:24], ".heic", "full", a.workers)                     # warm-up
        r, h = pooled(heic, ".heic", "full", a.workers)
        ref = ref or h
        rec(test="pool", fmt="heic", workers=a.workers, heif_threads=th, n=len(heic), identical=h == ref, **r)
    pillow_heif.options.DECODE_THREADS = default_threads
    for name, mode in (("jpeg_full", "full"), ("jpeg_draft", "draft")):
        r, _ = pooled(jpeg, ".jpg", mode, a.workers)
        rec(test="pool", fmt=name, workers=a.workers, n=len(jpeg), **r)
    # 4. candidate: reduce before resampling (HEIC), quality against the exact path
    pillow_heif.options.DECODE_THREADS = default_threads
    r, _ = single(heic, ".heic", "reduce", a.single_n)
    rec(test="single_thread", fmt="heic_reduce", n=a.single_n, heif_threads=default_threads, **r)
    r, _ = pooled(heic, ".heic", "reduce", a.workers)
    rec(test="pool", fmt="heic_reduce", workers=a.workers, n=len(heic), heif_threads=default_threads, **r)
    ref_out = [one(b, ".heic", "full")[2:] for b in heic]
    red_out = [one(b, ".heic", "reduce")[2:] for b in heic]

    def psnr(a8, b8):
        mse = float(np.mean((a8.astype(np.float64) - b8.astype(np.float64)) ** 2))
        return 99.0 if mse == 0 else 10 * np.log10(255.0 ** 2 / mse)
    mean, std = np.array(T.MEAN).reshape(3, 1, 1), np.array(T.STD).reshape(3, 1, 1)
    to8 = lambda x: np.clip((x * std + mean) * 255.0, 0, 255)            # noqa: E731
    p_thumb = [psnr(np.asarray(a[0]), np.asarray(b[0])) for a, b in zip(ref_out, red_out)]
    p_input = [psnr(to8(a[1]), to8(b[1])) for a, b in zip(ref_out, red_out)]
    cos = None
    try:
        from roamingest.embedder import ClipEmbedder
        emb = ClipEmbedder(batch=16)
        ea, eb = [], []
        for i in range(0, len(heic), 16):
            ea.append(emb.encode([x[1] for x in ref_out[i:i + 16]]))
            eb.append(emb.encode([x[1] for x in red_out[i:i + 16]]))
        ea, eb = np.concatenate(ea).astype(np.float32), np.concatenate(eb).astype(np.float32)
        c = (ea * eb).sum(1) / np.linalg.norm(ea, axis=1) / np.linalg.norm(eb, axis=1)
        nn_a = np.argsort(-(ea @ ea.T), axis=1)[:, 1:11]
        nn_b = np.argsort(-(eb @ eb.T), axis=1)[:, 1:11]
        overlap = float(np.mean([len(set(x) & set(y)) / 10 for x, y in zip(nn_a, nn_b)]))
        cos = dict(cos_min=round(float(c.min()), 4), cos_mean=round(float(c.mean()), 4), top10_overlap=round(overlap, 3))
    except Exception as e:  # noqa: BLE001
        cos = dict(embedding_check=f"skipped: {type(e).__name__}")
    rec(test="quality", fmt="heic_reduce_vs_full", n=len(heic), thumb_psnr_min=round(min(p_thumb), 1),
        thumb_psnr_mean=round(float(np.mean(p_thumb)), 1), input_psnr_min=round(min(p_input), 1),
        input_psnr_mean=round(float(np.mean(p_input)), 1), **cos)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")


if __name__ == "__main__":
    main()
