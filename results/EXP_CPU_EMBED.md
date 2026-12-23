# The image model without an NVIDIA GPU: what makes it faster on the CPU

Run: 22–23 Dec 2026 · public data only · i7-12650H laptop CPU (6 performance + 4 efficiency cores, 16 threads, AVX2,
no AVX-512 or native bf16), AC power, model forced onto the CPU (`--device cpu`). Code: `bench/exp_cpu_embed.py` (PyTorch options),
`bench/exp_cpu_embed_ort.py` (ONNX Runtime, OpenVINO), `bench/run_ssd_cold.py --configs ssd_cpu,ssd_cpu_torch --tag
CPUembed` (whole pipeline), reports `results/ingest_CPUembed_<config>_r<k>.json`. Aggregate numbers only.

**Result:** the model now runs in ONNX Runtime when it is on the CPU. A cold first index of the 7,320-file public set
takes **353–364 s instead of 492–495 s (1.38×)**, using 57–62% of the CPU instead of 73%. Embeddings agree with
PyTorch's at cosine ≥ 0.99999, so they pass the quality gate by a wide margin, and public retrieval is unchanged.
The GPU path is unchanged. **Opt-in, faster still:** `--device dml` runs the same graph on the laptop's integrated
GPU through DirectML: **253 s**, 1.95× the old CPU path, with identical embeddings and the CPU 17% busy (section 6).

## 1. The model alone (1,000 Flickr30k photos held in memory)

Inputs made exactly as the pipeline makes them (reduced JPEG decode, 224 px, CLIP mean/std). Speed: images/s,
median over 8 batches after 2 warm-up batches. Quality: each photo's embedding against the fp32 PyTorch reference
(default threads, batch 64), and the top-10 similar-photo overlap within the set, as in `EXP_HEIC.md`.
Repeating the same configuration gave 32.4 to 36.3 images/s over the session, so differences under about 10% are noise.

| change (PyTorch fp32, batch 64, 10 threads unless stated) | images/s | cosine min / mean | top-10 overlap | verdict |
|---|--:|--:|--:|---|
| as shipped (torch's default: 10 threads, one per physical core) | 32.9, 36.0 | reference | reference | |
| threads 4 / 6 / 8 | 25.2 / 28.1 / 30.0 | 1.0000 | 1.000 | slower |
| threads 12 / 14 / 16 | 32.5 / 33.3 / 30.7 | 1.0000 (bit-identical) | 1.000 | no gain |
| `channels_last` | 31.7 | bit-identical | 1.000 | no gain (only the patch embedding is a convolution) |
| bf16 autocast / bf16 weights | 3.6 / 3.8 | 0.9981 / 0.9998 | 0.977 / 0.975 | **9× slower**: no native bf16 on this CPU |
| int8 dynamic quantisation (MLP + attention output) | 53.5 | 0.484 / 0.815 | 0.440 | **fails the gate** |
| int8 dynamic, also the QKV projection | 72.1 | 0.445 / 0.788 | 0.421 | **fails the gate** |
| batch 8 / 16 / 32 / 128 | 29.0 / 31.2 / 33.7 / 38.5 | 1.0000 | 1.000 | no gain beyond noise |
| TorchScript freeze + optimize_for_inference | 37.0 | 1.0000 | 1.000 | within noise |
| open_clip's fused QKV path (its blocks call the three-GEMM cross-attention path) | 37.7 | bit-identical | 1.000 | within noise |
| **ONNX Runtime 1.32 (CPU), default threads** | **45.2** | **1.0000 / 1.0000** | **1.000** | **1.3× faster** |
| ONNX Runtime, 6 / 10 / 16 threads | 42.2 / 44.2 / 47.7 | 1.0000 | 1.000 | |
| ONNX Runtime + its transformer fusions (GELU, skip-LayerNorm) | +2–3% vs plain, interleaved | 1.0000 | | within noise, not used |
| OpenVINO 2026.5 (CPU, latency hint) | 43.9 | 1.0000 | 1.000 | as fast as ONNX Runtime, 5× the download |

What this says:
- **PyTorch is already at this CPU's limit.** 85% of the time is matrix multiplication, at about 350 GFLOP/s. More
  threads stop helping at 10 (the physical cores), and nothing else in PyTorch moves it by more than the noise.
- **int8 cannot be used as is.** CLIP's MLP inputs carry outliers about 100× the median value. A per-tensor 8-bit
  scale cannot hold both. A float simulation of exact 8-bit rounding alone gives mean cosine 0.974 and top-10
  overlap 0.83. PyTorch's CPU kernel behaves like 7-bit activations (the simulation reproduces its 0.82). Per-channel
  weights with per-token activations would reach cosine 0.998 / top-10 0.953 in simulation, still below the gate,
  and no installed CPU kernel does that.
- **ONNX Runtime is the one real gain**, with outputs indistinguishable from PyTorch's (cosine 0.9999999 through the
  product's own `ClipEmbedder`, bit-identical between sessions and for short padded batches).

## 2. In the pipeline: thread settings (cold, whole public set, one run each)

The model alone gains 1.3–1.4×, but the pipeline also runs 12 photo workers, 4 readers and the video decoders on
the same CPU. ONNX Runtime's thread pool spin-waits between operations by default, which takes CPU time from them:

| ONNX Runtime setting | wall | CPU busy |
|---|--:|--:|
| default (10 threads, spin-waiting) | 386 s, 380 s | 72% |
| 16 threads | 407 s | 100% |
| 8 threads | 398 s | 62% |
| default, 6 photo workers instead of 12 | 375 s | 71% |
| **no spin-waiting, default threads (shipped)** | **348 s, 362 s** | **57–60%** |
| no spin-waiting, 16 threads | 340 s | 81% |

No spin-waiting is both faster and lighter. 16 threads without spinning was 2–4% faster again, but used 81% of the
CPU; the shipped setting leaves the laptop usable while it indexes.

## 3. Cold first index, final (`bench/run_ssd_cold.py --configs ssd_cpu,ssd_cpu_torch`, 2 repeats, interleaved)

Every run starts from an empty library with the file cache purged. Same 7,320 public files as `EXP_SSD_COLD.md`
(6,317 photos, 1,003 short videos, 14,633 embeddings). The ONNX graph was already exported (a one-time 12 s, below).

| CPU runtime | run 1 | run 2 | files/s | photos/s | videos/s | model busy | CPU busy | peak RSS | errors |
|---|--:|--:|--:|--:|--:|--:|--:|--:|--:|
| PyTorch (before; `--cpu-runtime torch`) | 491.8 s | 495.3 s | 14.8–14.9 | 12.8–12.9 | 2.0 | 99.9% | 73% | 3.0 GB | 0 |
| **ONNX Runtime (now the default on the CPU)** | **364.1 s** | **353.3 s** | **20.1–20.7** | **17.4–17.9** | **2.8** | 99.8% | **57–62%** | 3.3 GB | 0 |

**1.38× faster.** An earlier interleaved round, before turning spin-waiting off, gave 386/380 s against 465/466 s
(1.21×). The model is still the bottleneck (busy for all but 1 s of the run): about 41 images/s in the pipeline,
against 30 before. This CPU still indexes about 5× slower than with the GPU (68–73 s, `EXP_SSD_COLD.md`).

## 4. Quality: public retrieval

The public benchmarks of `EXP_PUBLIC_RETRIEVAL.md`, each indexed three ways with `roamingest run --storage ssd`
and scored with `bench/public_eval/evaluate_fast.py` (same captions, same text vectors for all three):

| benchmark | ONNX Runtime, CPU | PyTorch, CPU | GPU (fp16, the earlier index) |
|---|---|---|---|
| Flickr30k 1k (5,000 captions): R@1 / R@5 / R@10 / MRR | 0.662 / 0.884 / 0.931 / 0.760 | 0.662 / 0.884 / 0.931 / 0.760 | 0.662 / 0.884 / 0.931 / 0.760 |
| MS-COCO 5k (25,010 captions) | 0.394 / 0.654 / 0.754 / 0.515 | 0.394 / 0.654 / 0.754 / 0.515 | 0.394 / 0.654 / 0.754 / 0.515 |
| MSR-VTT 1k-A video (1,000 captions) | 0.327 / 0.556 / 0.653 / 0.440 | 0.327 / 0.556 / 0.653 / 0.440 | 0.327 / 0.556 / 0.652 / 0.440 |

ONNX Runtime and PyTorch give the same metrics to four decimals on all three; the product's own search agreed with
the fast scorer on 300 of 300 sampled queries for each. Stored vectors, file by file and frame by frame:

| | frames | ONNX Runtime vs PyTorch (CPU), cosine min / median | either CPU index vs GPU, min / median |
|---|--:|--:|--:|
| Flickr30k | 1,000 | 0.99999+ / 1.000000 | 0.99997 / 0.999997 |
| MS-COCO | 5,000 | 0.99999+ / 1.000000 | 0.99988 / 0.999998 |
| MSR-VTT frames | 8,285 | 0.99999+ / 1.000000 | 0.99435 / 0.999997 |

The difference between the two CPU runtimes is far below the fp16 storage step; the GPU's fp16 arithmetic moves
vectors more than the runtime change does. Indexing these sets on the CPU took 21 / 111 / 196 s with ONNX Runtime
against 31 / 155 / 282 s with PyTorch (1.40–1.46×).

## 5. What it costs

- **Download:** `onnxruntime` 16.7 MB and `onnx` 3.1 MB wheels, plus protobuf, ml_dtypes and flatbuffers: about
  21 MB, against the 200 MB CPU build of PyTorch the installer already fetches. OpenVINO would be an 88 MB wheel
  for no extra speed.
- **First run on a computer:** the visual tower is exported once from the loaded PyTorch model (12.5 s here). The
  335 MB graph is kept beside the Hugging Face cache (or in `$ROAM_ONNX_CACHE`) and checked against PyTorch on a fixed
  batch (cosine ≥ 0.9999 per row) before use. Later runs load it in 3.0 s, against 2.7 s for PyTorch.
- **Memory:** peak RSS 3.3 GB against 3.0 GB, because the PyTorch weights and the ONNX session coexist while loading;
  PyTorch's copy is released once the session is ready.
- **Safety:** anything that fails on this path (package missing, export, check, damaged cache file) falls back to
  PyTorch with a log line; a damaged cache file is exported again once. `--cpu-runtime torch` restores the old path.
  Both CPU runtimes write the same `model_id` (`.../fp32`), so one library never splits between them.

## 6. The integrated GPU (opt-in `--device dml`)

Most laptops without an NVIDIA card still have an integrated GPU. This one has an Intel UHD Graphics (the 64-unit
version, about the smallest current Intel iGPU). Same 1,000 photos and checks as section 1:

| runtime on the integrated GPU | images/s | cosine min / mean | top-10 overlap | verdict |
|---|--:|--:|--:|---|
| OpenVINO, its default fp16 | 139.8 | 0.9864 / 0.9998 | 0.975 | **fails the gate** (fp16 on this GPU drifts more than CUDA fp16 does) |
| OpenVINO, fp32 forced | 38.1 | 1.0000 | 1.000 | no faster than the CPU |
| **DirectML (onnxruntime-directml 1.24.4), fp32** | **65.2** | **1.0000 / 1.0000** | **1.000** | **passes, 1.45× ONNX Runtime on the CPU** |
| (DirectML on the NVIDIA card, for reference) | 361 | 1.0000 | 1.000 | CUDA is used there anyway |

In the pipeline (cold, whole public set; reports `ingest_CPUembed_ssd_dml_r0/r1.json`; CPU ONNX Runtime reference run
between them `ingest_CPUembed_ssd_cpu_r2.json`):

| model on | wall | files/s | photos/s | videos/s | CPU busy | peak RSS |
|---|--:|--:|--:|--:|--:|--:|
| CPU, PyTorch (before) | 492–495 s | 14.8 | 12.8 | 2.0 | 73% | 3.0 GB |
| CPU, ONNX Runtime (new default) | 353–365 s | 20.1–20.7 | 17.3–17.9 | 2.8 | 56–62% | 3.3–3.6 GB |
| **integrated GPU, DirectML (opt-in)** | **253.3 s, 253.3 s** | **28.9** | **24.9** | **4.0** | **17–18%** | 3.9–4.0 GB |

The model still sets the pace (busy 252.8 of 253.3 s, about 58 images/s), but it no longer competes with the
decoders, and the laptop is nearly idle while it indexes. Retrieval with the DirectML index: Flickr30k R@1 / R@5 /
R@10 / MRR 0.662 / 0.884 / 0.931 / 0.760 and MS-COCO 0.394 / 0.654 / 0.754 / 0.515, the same to four decimals
as both CPU indexes (300/300 engine ranks agree); indexing took 16 s and 81 s.

Why it is opt-in for now:
- **One GPU and one driver measured.** The DirectML path is checked against PyTorch on a fixed batch every time it
  loads, and falls back to the CPU on any error or mismatch, but a driver fault could still end the process (the
  run then resumes where it stopped). Intel Iris Xe and AMD Radeon iGPUs should be measured before it becomes the
  default for computers without CUDA.
- **Adapter numbering is not stable.** In a bare process DirectML's adapter 0 was the Intel GPU; inside the
  pipeline, after NVDEC loaded, adapter 0 was the NVIDIA card (its utilisation went to 57%). So `--dml-device` takes
  `auto` (the hardware adapter with the most dedicated memory, which on a laptop without a discrete GPU is the
  integrated one), an index, or part of the adapter's name, and the index is looked up in-process with DXGI just
  before the session is made; the chosen adapter is logged and sent with `model_ready`.
- **Packaging.** It needs `onnxruntime-directml` (25 MB wheel) instead of `onnxruntime`: the two install the same
  Python module, and the DirectML build also has the CPU provider. Its latest release is 1.24.4, behind the 1.32
  measured for the CPU path above. The installer still pins `onnxruntime`; switching it is a decision to take after
  the wider GPU check.

## Caveats

- One CPU model (Alder Lake, hybrid cores). The gain comes from ONNX Runtime's matrix kernels and its thread pool,
  so it should carry to other x86 laptops, but the size of it will vary; on a CPU with AVX-512 bf16 or AMX, bf16
  would be worth measuring again.
- `CUDA_VISIBLE_DEVICES=""`, which `bench/run_ssd_cold.py` uses for its CPU configurations, does not hide CUDA on
  Windows (an empty variable is the same as none there; `-1` does hide it). Every CPU and DirectML run here passed
  `--device cpu` / `--device dml` explicitly, and the reports show the NVIDIA GPU at about 1%, so the model numbers
  hold; but FFmpeg still decoded part of the video on NVDEC in those runs, as `EXP_SSD_COLD.md` noted.
- The bench venv has PyTorch's CUDA build, with the model forced onto the CPU; the installer gives CPU-only laptops PyTorch's CPU build.
  Both use the same MKL and oneDNN CPU kernels.
