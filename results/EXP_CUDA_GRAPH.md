# The GPU path: one CUDA graph per batch

Run: 23 Dec 2026 · public data only · same laptop as `EXP_SSD_COLD.md` (RTX 3050 Laptop, 16 logical CPUs, AC power).
Reports: `results/ingest_CUDAgraph_<on|off>_r<k>.json` (aggregates only). Code: `roamingest/embedder.py`.

**Question:** with a GPU, the model is busy for most of a first index while the GPU itself is only 25–30% busy
(`EXP_SSD_COLD.md`). Where does the time go?

## What one batch costs

| 64 photos, fp16 on the GPU | ms |
|---|--:|
| `encode()` alone, nothing else running | 76.7 |
| of which the model itself (GPU-bound) | 58.8 |
| of which zero-fill + row copies + host-to-GPU copy | about 9 |
| **inside the pipeline**, photos only (warm MS-COCO 5k), GPU 36% busy | **139–149** |
| inside the pipeline, the whole cold public set | 202 |

Alone, the forward pass is GPU-bound. Inside the pipeline the same call takes twice as long and the GPU idles for
most of it: the embedding thread launches a few hundred small kernels per batch from Python, and while 12 photo
workers, 4 readers and the video decoders run in the same process, those launches cannot keep the GPU fed. (A
synthetic load of 12 Python threads alone did not reproduce it, so it is the real decoders' mix of Python, I/O and C
work, not the GIL in isolation.)

## The change

The batch shape is already fixed (padded to `--batch`, for determinism), so the whole forward pass, including
the fp16 cast and the normalisation, is captured once as a CUDA graph when the model loads. Each batch is then one
host-to-GPU copy, one graph replay and one copy back. The graph replays the same kernels in the same order:
**vectors are bit-identical** to the step-by-step model (1,000 Flickr30k photos, and `tests/test_cuda_graph.py`).
If capture fails, the embedder logs it and runs step by step as before.

## Results

| | run 1 | run 2 | model busy | model waiting | per batch |
|---|--:|--:|--:|--:|--:|
| warm MS-COCO 5k photos, step by step | 11.6 s | 12.0 s | 98% | | 144–149 ms |
| **warm MS-COCO 5k photos, CUDA graph** | **8.4 s** | **9.0 s** | about 90% | | **97–98 ms** |
| cold whole public set (7,320 files), step by step | 67.2 s | 66.8 s | 46.3 s | 20.6 s | 202 ms |
| **cold whole public set, CUDA graph** | **63.9 s** | **64.7 s** | **31.5 s** | 32.7 s | **138 ms** |

Runs interleaved (graph, step, step, graph). Photos only: **1.33× faster**, GPU 57% busy instead of 36%. Whole
public set: 4% faster. There the model now waits half the time, because the run has become limited by photo
decoding (about 99 photos/s; more video workers, 4 CPU or 3+3, changed nothing: 63–66 s). That matches the
ceiling in `EXP_IMAGES.md` for 12–16 decode threads in one Python process; going past it needs decoding in several
processes, which is the next step for computers with a GPU.
