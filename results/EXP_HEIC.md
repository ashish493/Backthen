# Photo path: HEIC (phone photos)

Run: `results/exp_heic.jsonl` · 22 Dec 2026 · bytes in memory, warm cache, CPU only. Code: `bench/exp_heic.py`.
Set: 120 public Flickr30k photos upscaled to 12 MP (4032×3024 or portrait) and saved as HEIC with 512 px grid tiles,
like an iPhone (1.60 MB each), plus the same pixels as JPEG q90 (1.22 MB each). Built with `bench/make_heic_set.py`.
Caveat: upscaled photos hold less fine detail than real camera photos. HEVC decode time depends mostly on pixel
count and bitrate, so the time per photo is close to real. The quality numbers below are, if anything, kind to the change.

The micro-benchmark ran from a background shell without the pipeline's power-throttling opt-out. Its absolute
numbers are about 2x slower than `EXP_IMAGES.md`; only compare them within this table. The pipeline numbers at
the end are the real ones.

## Where the time goes, one thread (ms per photo, median of 40)

| format, path | decode | thumbnail + model input | total (mean) |
|---|--:|--:|--:|
| HEIC, full decode (before) | 220 | 179 | 424 |
| **HEIC, full decode + box reduction (after)** | 236 | **31** | **271** |
| JPEG, full decode | 126 | 179 | 326 |
| JPEG, reduced-size decode (the default for JPEG) | 39 | 35 | 91 |

HEIC had no reduced path: JPEG decodes at 1/2, 1/4 or 1/8 size inside libjpeg, but HEVC cannot. So both resizes ran
on all 12 MP. The change keeps the full decode, then box-averages by the same factor the JPEG path picks (2/4/8, at
least 2x headroom over the 512 px thumbnail and the 224 px model input) before the resizes. It has the same contract
as the JPEG draft decode: pixel i of the reduced image is the mean of original pixels [i·s, (i+1)·s), so the
resizes sample the same source region.

## 12 photo workers in threads (the pipeline's shape), photos/s

| libheif threads per image | 1 | 2 | 4 (pillow_heif default) | 8 |
|---|--:|--:|--:|--:|
| HEIC, full decode | **6.2** | 5.8 | 5.5 | 5.7 |

Output is byte-identical for every setting. With 12 workers already decoding in parallel, libheif's own threads only
add contention, so the pipeline now uses 1 per image when it runs 4 or more photo workers.
For comparison, the same pixels as JPEG: 15.6 photos/s with full decode, 52.3 with the reduced-size decode.
Decode alone (no resizes) tops out at about 8 photos/s with 4 to 12 threads; separate processes are no faster
(7.5 at 4, 6.1 at 12), so the limit is CPU time in the HEVC decoder (about 0.5 s of one core per 12 MP photo), not Python's lock.

## Quality: box reduction vs the exact path (120 photos)

| check | min | mean | gate |
|---|--:|--:|---|
| thumbnail PSNR | 54.1 dB | 55.4 dB | ≥ 40 dB |
| model input PSNR | 55.3 dB | 56.0 dB | ≥ 40 dB |
| image embedding cosine (ViT-B-32) | 0.9987 | 0.9998 | the JPEG draft path passed at 0.985 |
| top-10 similar-photo overlap | | 0.981 | |

Passes the same gate as the JPEG draft path, by a wide margin. `--photo-decode full` still gives the exact reference.

## In the pipeline (what a user sees)

`roamingest run` on the 120 HEIC photos alone, Internal SSD setting, cold file cache, GPU embedding, two runs each,
interleaved:

| | photos/s | CPU busy |
|---|--:|--:|
| before (full decode, libheif 4 threads) | 13.1, 12.7 | 86%, 87% |
| **after (box reduction, 1 libheif thread per worker)** | **14.6, 14.0** | **72%, 76%** |

About 10% faster with about 12% less CPU. What remains is HEVC decoding itself. The next step up would be the
small preview many phones store inside each HEIC (decode a 320 px or larger image instead of 12 MP). That renders
differently, so like the RAW preview it would need the search-quality gate on real phone photos first.
