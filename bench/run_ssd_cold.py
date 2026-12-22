"""Cold first-index benchmark from an internal SSD, on public media only (no personal files).

usage: python bench/run_ssd_cold.py OUT_ROOT [--repeats 2] [--configs ssd,hdd,ssd_cpu]

Roots (all public): the CC0 demo library, MS-COCO 5k and Flickr30k 1k test photos, MSR-VTT 1k test clips, and the
phone-like HEIC/JPEG set from bench/make_heic_set.py. Every run starts from an empty library with the file cache
purged (--cold), so it measures a first index. Configurations, interleaved across repeats:
  ssd      the app's "Internal SSD" setting (4 readers, no prefetch, path order)
  hdd      the "External / hard drive" setting on the same SSD (1 reader, disk order, video prefetch): what the app
           used when the drive check had not answered yet, and the Library view's default
  ssd_cpu  "Internal SSD" on a laptop without an NVIDIA GPU (CUDA hidden: the model and all video decode on the CPU)
Reports: results/ingest_SSDcold_<config>_r<k>.json (aggregates only).
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time

ROOTS = ["D:/roam_demo/media", "D:/roam_eval_public/media/coco", "D:/roam_eval_public/media/flickr",
         "D:/roam_eval_public/media/msrvtt", "D:/Roam/out/heic_public"]
CONFIGS = {
    "ssd": (["--storage", "ssd"], {}),
    "hdd": (["--storage", "hdd"], {}),
    "ssd_cpu": (["--storage", "ssd", "--device", "cpu"], {"CUDA_VISIBLE_DEVICES": ""}),
}
HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "..", "results")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("out_root")
    ap.add_argument("--repeats", type=int, default=2)
    ap.add_argument("--configs", default="ssd,hdd,ssd_cpu")
    a = ap.parse_args()
    names = a.configs.split(",")
    for r in range(a.repeats):
        for name in (names if r % 2 == 0 else names[::-1]):          # interleave, alternate the order
            args, env_extra = CONFIGS[name]
            out = os.path.join(a.out_root, f"{name}_r{r}")
            shutil.rmtree(out, ignore_errors=True)
            report = os.path.join(RESULTS, f"ingest_SSDcold_{name}_r{r}.json")
            env = dict(os.environ, **env_extra)
            cmd = [sys.executable, "-m", "roamingest.cli", "run", *ROOTS, "--out-dir", out, "--cold", "--quiet",
                   "--no-timeline", "--min-free-gb", "5", "--report", report, *args]
            t0 = time.time()
            p = subprocess.run(cmd, env=env, capture_output=True, text=True)
            wall = time.time() - t0
            rep = json.load(open(report)) if os.path.exists(report) else {}
            print(json.dumps(dict(config=name, repeat=r, rc=p.returncode, process_wall_s=round(wall, 1),
                                  ingest_wall_s=rep.get("wall_s"), files=rep.get("files_processed"),
                                  errors=rep.get("errors"))), flush=True)
            if p.returncode:
                print(p.stderr[-2000:], file=sys.stderr)
            shutil.rmtree(out, ignore_errors=True)               # derived files: thumbnails, manifest


if __name__ == "__main__":
    main()
