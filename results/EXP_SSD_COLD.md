# First index from an internal SSD, cold (public data)

Run: `results/ingest_SSDcold_<config>_r<k>.json` · 22 Dec 2026 · `bench/run_ssd_cold.py` · internal NVMe SSD, 16
logical CPUs, NVIDIA laptop GPU, AC power. Every run starts from an empty library with the file cache purged
(`--cold`), so it measures a first index. The three configurations were interleaved, with the order reversed in the
second round. The model was already downloaded: the one-time 605 MB download comes on top (below).

Data, all public: CC0 demo library (80 files), MS-COCO 5k test photos, Flickr30k 1k test photos, MSR-VTT 1k test
clips, and 120 phone-size HEIC photos (`EXP_HEIC.md`). Total 7,320 files, 1.57 GB: 6,317 photos (6,197 JPEG,
120 HEIC) and 1,003 short H.264 videos, which give 14,633 embeddings.

| configuration | run 1 | run 2 | files/s | photos/s | videos/s | CPU busy | GPU busy | errors |
|---|--:|--:|--:|--:|--:|--:|--:|--:|
| **Internal SSD setting**, GPU | 67.7 s | 73.3 s | 100–108 | 86–93 | 13.7–14.8 | 44–49% | 25–30% | 0 |
| hard-drive setting on the same SSD, GPU | 74.2 s | 71.4 s | 99–103 | 85–89 | 13.5–14.1 | 42–45% | 25% | 0 |
| **Internal SSD setting, no CUDA** (model on the CPU) | 492.5 s | 472.2 s | 14.9–15.5 | 12.8–13.4 | 2.0–2.1 | 72–73% | 1% | 0 |

What this says:

- **With a GPU, a first index is fast.** About 100 files/s, 22 MB/s on this mix of small public photos and short
  clips. Disk reads average 23 to 28 MB/s, a small share of what the SSD can deliver; the SSD is not the limit.
- **The drive setting hardly matters on an SSD.** The hard-drive setting (1 reader, disk order, video prefetch) was
  within run-to-run noise of the SSD setting (mean 72.8 s vs 70.5 s). So the app sometimes starting with the
  hard-drive setting before its drive check answered (fixed) cost little. It was not why a library looked stuck.
- **Without CUDA, the image model sets the pace: 6.8× slower.** The model on the CPU was busy for 471.6 of 472.2 s
  (about 31 images/s for 14,633 images); decoding kept up easily. In this configuration only CUDA was hidden: FFmpeg
  still decoded 396 of the videos on the GPU's video decoder. That makes no difference here, since the model is
  the bottleneck. A laptop with fewer cores than this one will be slower in proportion.

## The one-time model download

Before the first file of the first library is indexed, the 605 MB image model is downloaded from Hugging Face.
Measured here: 200 s at 3.0 MB/s over plain HTTP, 186 s to 231 s in fresh app runs. Before this change the app
showed nothing during it. At 0.5 MB/s it is about 20 minutes, and on a connection that keeps dropping it may never
finish. The hub's Xet transfer showed no progress for minutes at a time even on a working connection, so the app
now turns it off for this download.

## Rough scale for a 12 GB phone library (estimate, not measured)

Phone photos are 12 MP, so each takes more decoding than these public photos, but the model does the same work per
image. On this machine, about 4,000 photos and a few dozen videos would take about 1 to 3 minutes with a GPU and
about 3 to 10 minutes on the CPU. A slower laptop, or more video, might be several times that. Four to five hours
with no progress at all fits the model download stalling or failing, not slow indexing.
