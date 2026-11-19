#!/usr/bin/env python3
"""Draw Seeknal Studio's placeholder app icon and pack it as AppIcon.icns.

Standard library only: every size is drawn procedurally (a magnifier mark on a
rounded tile, crossed by an amber/black hazard band that marks the build as
unsigned) and written as PNG with zlib; /usr/bin/iconutil packs the iconset.
The output is a placeholder, not a brand asset. It no longer replaces the
committed AppIcon.icns (the real Seeknal icon, see README.md); by default it
writes placeholder-AppIcon.icns next to this script.
"""

from __future__ import annotations

import argparse
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import zlib


OUTPUT = Path(__file__).resolve().parent / "placeholder-AppIcon.icns"
ICONUTIL = "/usr/bin/iconutil"
# iconset entry name -> pixel size
ICONSET = {
    "icon_16x16.png": 16,
    "icon_16x16@2x.png": 32,
    "icon_32x32.png": 32,
    "icon_32x32@2x.png": 64,
    "icon_128x128.png": 128,
    "icon_128x128@2x.png": 256,
    "icon_256x256.png": 256,
    "icon_256x256@2x.png": 512,
    "icon_512x512.png": 512,
    "icon_512x512@2x.png": 1024,
}
TILE_TOP = (52, 64, 84)
TILE_BOTTOM = (22, 28, 40)
MARK = (236, 241, 247)
AMBER = (245, 184, 0)
BLACK = (24, 24, 24)


def _coverage(distance: float, pixel: float) -> float:
    """Anti-aliased coverage of a signed distance (negative inside)."""
    return min(1.0, max(0.0, 0.5 - distance / pixel))


def _rounded_square(x: float, y: float, half: float, radius: float) -> float:
    qx = abs(x) - half + radius
    qy = abs(y) - half + radius
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    return outside + min(max(qx, qy), 0.0) - radius


def _segment(x: float, y: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx, dy = bx - ax, by - ay
    t = max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / (dx * dx + dy * dy)))
    return math.hypot(x - ax - t * dx, y - ay - t * dy)


def _blend(under: tuple[float, float, float, float], rgb: tuple[int, int, int], alpha: float):
    r, g, b, a = under
    out = alpha + a * (1.0 - alpha)
    if out <= 0.0:
        return (0.0, 0.0, 0.0, 0.0)
    keep = a * (1.0 - alpha)
    return (
        (rgb[0] * alpha + r * keep) / out,
        (rgb[1] * alpha + g * keep) / out,
        (rgb[2] * alpha + b * keep) / out,
        out,
    )


def render_rgba(size: int) -> bytes:
    """RGBA rows for one icon size, drawn in a centred unit coordinate system."""
    pixel = 2.0 / size
    rows = bytearray()
    for row in range(size):
        y = (row + 0.5) * pixel - 1.0
        shade = (y + 1.0) / 2.0
        tile = tuple(round(top + (bottom - top) * shade) for top, bottom in zip(TILE_TOP, TILE_BOTTOM))
        rows.append(0)  # PNG filter type None
        for column in range(size):
            x = (column + 0.5) * pixel - 1.0
            # Apple's grid: an 824/1024 tile with a 185/1024 corner radius.
            tile_distance = _rounded_square(x, y, 0.805, 0.36)
            inside = _coverage(tile_distance, pixel)
            if inside <= 0.0:
                rows += b"\0\0\0\0"
                continue
            colour = _blend((0.0, 0.0, 0.0, 0.0), tile, inside)
            ring = abs(math.hypot(x + 0.12, y + 0.12) - 0.34) - 0.075
            handle = _segment(x, y, 0.15, 0.15, 0.48, 0.48) - 0.085
            colour = _blend(colour, MARK, _coverage(min(ring, handle), pixel) * inside)
            # A band along the lower-left corner, striped across its length.
            band = abs((x - y) / math.sqrt(2.0) + 0.62) - 0.13
            stripe = AMBER if math.floor((x + y) / math.sqrt(2.0) / 0.16) % 2 == 0 else BLACK
            colour = _blend(colour, stripe, _coverage(band, pixel) * inside)
            rows += bytes(
                (round(colour[0]), round(colour[1]), round(colour[2]), round(colour[3] * 255))
            )
    return bytes(rows)


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def render_png(size: int) -> bytes:
    header = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)  # 8-bit RGBA
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(render_rgba(size), 9))
        + _chunk(b"IEND", b"")
    )


def write_iconset(directory: Path) -> Path:
    iconset = Path(directory) / "AppIcon.iconset"
    iconset.mkdir()
    rendered: dict[int, bytes] = {}
    for name, size in ICONSET.items():
        if size not in rendered:
            rendered[size] = render_png(size)
        (iconset / name).write_bytes(rendered[size])
    return iconset


def build_icns(output: Path = OUTPUT) -> Path:
    output = Path(output)
    workdir = Path(tempfile.mkdtemp(prefix="seeknal-icon-"))
    try:
        iconset = write_iconset(workdir)
        packed = workdir / "AppIcon.icns"
        subprocess.run(
            [ICONUTIL, "-c", "icns", "-o", str(packed), str(iconset)],
            check=True,
            capture_output=True,
            timeout=120,
            env={"PATH": "/usr/bin:/bin"},
        )
        shutil.copyfile(packed, output)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--output", type=Path, default=OUTPUT)
    arguments = parser.parse_args()
    print(build_icns(arguments.output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
