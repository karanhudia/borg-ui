#!/usr/bin/env python3
"""Render every logo and icon in the repo from frontend/public/logo.svg.

Needs rsvg-convert (librsvg) and Pillow. Run it after changing logo.svg.
"""

import io
import shutil
import subprocess
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
MASTER = ROOT / "frontend/public/logo.svg"

ICONS = {
    "logo.png": 512,
    "borg-ui-logo.png": 512,
    "frontend/public/logo.png": 512,
    "frontend/public/logo-rounded.png": 512,
    "frontend/public/icon-512.png": 512,
    "frontend/public/icon-192.png": 192,
    "frontend/public/favicon-32x32.png": 32,
    "frontend/public/favicon-16x16.png": 16,
    "docs/public/favicon.png": 64,
    "docs/public/hero-icon.png": 264,
    "docs/public/hero-icon@2x.png": 528,
}

# The icon fills a square on the left, the text next to it stays as it is.
WORDMARKS = [
    "assets/logo-light.png",
    "assets/logo-dark.png",
    "docs/public/logo-light.png",
    "docs/public/logo-dark.png",
    "docs/public/hero-logo.png",
]


def render(size: int) -> bytes:
    return subprocess.run(
        ["rsvg-convert", "-w", str(size), "-h", str(size), str(MASTER)],
        check=True,
        capture_output=True,
    ).stdout


for path, size in ICONS.items():
    (ROOT / path).write_bytes(render(size))

for path in WORDMARKS:
    image = Image.open(ROOT / path).convert("RGBA")
    image.paste(Image.open(io.BytesIO(render(image.height))).convert("RGBA"), (0, 0))
    image.save(ROOT / path, optimize=True)

shutil.copyfile(MASTER, ROOT / "frontend/public/favicon.svg")
