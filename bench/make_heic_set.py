"""Phone-like HEIC test photos from public benchmark images (no personal media).

usage: python bench/make_heic_set.py SRC_DIR OUT_DIR [N]

Takes the first N JPEGs of SRC_DIR (sorted; e.g. the extracted MS-COCO or Flickr30k test images), scales each to
12 MP (4032 x 3024, landscape or portrait as the source), and writes it twice: OUT_DIR/heic/<name>.heic, encoded the
way iPhones store photos (HEVC in a grid of 512 px tiles), and OUT_DIR/jpeg/<name>.jpg at quality 90, so HEIC and
JPEG costs can be compared on identical pixels.

Caveat: upscaled pictures hold less fine detail than real 12 MP photos, so the files are smaller and decode somewhat
faster than a camera's. Decode cost is driven mostly by pixel count, which matches.
"""
import glob
import os
import sys
import time

from PIL import Image
import pillow_heif

SRC, OUT = sys.argv[1], sys.argv[2]
N = int(sys.argv[3]) if len(sys.argv) > 3 else 300
pillow_heif.register_heif_opener()
pillow_heif.options.GRID_TILE_SIZE = 512                 # iPhone HEIC: 512 x 512 HEVC tiles

os.makedirs(os.path.join(OUT, "heic"), exist_ok=True)
os.makedirs(os.path.join(OUT, "jpeg"), exist_ok=True)
files = sorted(glob.glob(os.path.join(SRC, "*.jpg")))[:N]
t0, nh, nj = time.time(), 0, 0
for i, f in enumerate(files):
    stem = os.path.splitext(os.path.basename(f))[0]
    with Image.open(f) as im:
        im = im.convert("RGB")
        size = (4032, 3024) if im.width >= im.height else (3024, 4032)
        big = im.resize(size, Image.Resampling.BICUBIC)
    h = os.path.join(OUT, "heic", stem + ".heic")
    j = os.path.join(OUT, "jpeg", stem + ".jpg")
    if not os.path.exists(h):
        big.save(h, format="HEIF", quality=80)
    if not os.path.exists(j):
        big.save(j, format="JPEG", quality=90)
    nh += os.path.getsize(h)
    nj += os.path.getsize(j)
    if (i + 1) % 50 == 0:
        print(f"{i + 1}/{len(files)}  {time.time() - t0:.0f} s", flush=True)
print(f"{len(files)} photos: HEIC {nh / 1e6:.0f} MB ({nh / len(files) / 1e6:.2f} MB each), "
      f"JPEG {nj / 1e6:.0f} MB ({nj / len(files) / 1e6:.2f} MB each)")
