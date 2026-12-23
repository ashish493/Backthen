# Changelog

## Unreleased
- **Faster indexing without an NVIDIA GPU: the image model runs in ONNX Runtime on the CPU** (`results/EXP_CPU_EMBED.md`).
  New `--cpu-runtime auto|onnx|torch` (default `auto`): when the model is on the CPU and `onnxruntime` + `onnx` are
  installed (extra `roamingest[onnx]`; the installer adds them, about 21 MB), the visual tower is exported to ONNX
  once (about 12 s, 335 MB, kept beside the Hugging Face cache or in `$ROAM_ONNX_CACHE`), checked against PyTorch, and
  run by ONNX Runtime with one thread per physical core and no spin-waiting. Cold first index of the 7,320-file public
  set on a 16-thread laptop CPU: 353 to 364 s instead of 492 to 495 s (1.38x), at 57 to 62% CPU instead of 73%.
  Embeddings agree with PyTorch's at cosine ≥ 0.99999 and keep the same `model_id`; public retrieval is unchanged. Any failure on that path falls back to PyTorch; the GPU path is
  unchanged. `model_ready` events and run reports now carry `runtime`.
- **Opt-in: the image model on an integrated GPU through DirectML (`--device dml`).** Needs `onnxruntime-directml`
  instead of `onnxruntime`. Same fp32 graph as the CPU path, checked against PyTorch every time it loads, CPU
  fallback on any failure. Cold first index of the public set on an Intel UHD iGPU: 253 s (1.95x the old CPU path,
  1.42x ONNX Runtime on the CPU) with the CPU 17% busy and identical retrieval. `--dml-device auto|<index>|<name>`;
  the adapter is looked up in-process, because DirectML's numbering changes once NVDEC is loaded. Opt-in until it
  has been measured on more GPUs (`results/EXP_CPU_EMBED.md`, section 6).
- **GPU: each batch is one CUDA graph replay.** The fixed-shape forward pass is captured once at load; vectors are
  bit-identical. Photos embed 1.33x faster inside the pipeline (warm MS-COCO 5k: 8.4–9.0 s instead of 11.6–12.0 s);
  the cold public set 4% faster (63.9–64.7 s instead of 66.8–67.2 s), now limited by photo decoding
  (`results/EXP_CUDA_GRAPH.md`). Falls back to step-by-step if capture fails.
- **The first index on a new computer no longer looks stuck.** Before any file can be embedded, the image model is
  downloaded once (605 MB for the default). That download was silent: the app showed "0 of N files" and no photos
  for its whole length, hours on a slow connection. RoamIngest now reports it: `model_loading` (with `download`),
  `model_download` (bytes done, total, MB/s, about once a second) and `model_ready` (device, load time), all before
  the first file. Library: `roamingest.model_fetch`.
- **`heartbeat` event** every 10 s while files are processed: CPU, disk MB/s, GPU, queue depths, files saved
  (aggregates only), so a slow run can be told apart from a stuck one.
- **HEIC photos about 10% faster, with 12% less CPU** (`results/EXP_HEIC.md`). With `--photo-decode draft` (the
  default), a HEIC is box-reduced by 2/4/8 after decoding, before the thumbnail and model-input resizes (the same
  rule and source regions as the JPEG reduced decode; embedding cosine ≥ 0.9987 against the exact path). With 4 or
  more photo workers, libheif decodes each image on one thread instead of four. `--photo-decode full` is unchanged.

## 0.1.1
- **Duplicate skip, on by default (`--dedup skip`).** A file whose size and head/tail content ID match a committed asset is linked without a full read or decode. It is linked only when it is not the duplicate set's owner (the smallest path), so the manifest is identical to `--dedup off`.
- **Disk-order reads (`--read-order auto|path|disk`).** `auto` uses physical on-disk order with `--storage hdd`, with owners first within same-size groups.
- **Optional `--route-key content`.** No longer implied by dedup.
- **355 GB archive:** 98.2 → 87.1 min, 48 GB less read, every row and embedding identical (`results/EXP_SPEED_DEDUP_ORDER.md`).

## 0.1.0 (Phase 3)
Migrated from `bench/ingest.py` (commit f071ae3), which is now a thin wrapper.

Validated against that implementation on the 170-file set A:
- **Photos:** all 124 embeddings bit-identical.
- **Unrotated videos:** identical.
- **Wall time:** 50.1 s, against 49.3 s for the old implementation.

**Manifest v1**
- Tables: `sources`, `assets` (content identity), `asset_files` (file identity), `frames` (with sampling provenance), `embeddings`, `models`, `runs`, `file_stats`.
- Read-only views `files`/`emb` in the v0 layout.
- `roamingest migrate` converts v0 manifests and keeps a backup.

**Probing**
- EXIF capture time, offset, GPS and orientation.
- Video `creation_time` and ISO 6709 location.
- Google Takeout sidecars (`photoTakenTime`, `geoData`, `geoDataExif`), matched by five naming rules.

**Videos**
- Display rotation is read from the stream and applied to every frame. NVDEC frames lose it otherwise. 20 of 46 set A videos are portrait and were previously embedded sideways: the median cosine between the old and corrected frame is 0.77.
- A video thumbnail is taken from the first sampled frame.

**Formats:** NEF via a LibRaw half-size demosaic (the embedded preview is opt-in: it failed the search gate, `results/raw_preview.json`); GIF (first frame); 3GP.

**Change handling**
- Missing-file marking.
- Move detection by content ID.
- Removal of orphaned assets and their thumbnails.
- Deterministic ownership of duplicates.
  - Byte-identical copies used to get different embeddings, because the decoder route hashes the path.
  - Under v1's one-asset-per-content rule, whichever copy finished last won.
  - Now the copy with the smallest path owns the frames.

**Fixes**
- With `--video-cpu 0`, videos in codecs NVDEC cannot decode were queued for a CPU pool that did not exist and were silently never written. They now go to the NVDEC workers, which decode them on the CPU.
- The report's `unaccounted_files` must be 0.

**Other**
- Full content hashes are computed at no extra read cost for files already in memory; `roamingest hash` fills the rest.
- CLI: `inventory`, `run`, `status`, `verify`, `hash`, `migrate`.
- Python API: `Ingestor`, `IngestConfig`, `on_progress` events, cancel token.
- pytest suite on synthetic data.
