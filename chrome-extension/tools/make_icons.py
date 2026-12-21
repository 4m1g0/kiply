#!/usr/bin/env python3
"""Generate the extension icons (a white K on a blue rounded square) as plain PNG files. Stdlib only.

Usage: python3 tools/make_icons.py   (writes icons/icon{16,32,48,128}.png next to this script's parent)
"""
import math
import struct
import zlib
from pathlib import Path

BG = (26, 86, 219)        # the Kiply blue (#1A56DB)
FG = (255, 255, 255)      # white letter


def in_rounded_square(x, y, r):
    """x, y in [0, 1]; corner radius r."""
    dx = max(r - x, 0.0, x - (1 - r))
    dy = max(r - y, 0.0, y - (1 - r))
    return dx * dx + dy * dy <= r * r


def dist_to_segment(px, py, ax, ay, bx, by):
    vx, vy = bx - ax, by - ay
    t = ((px - ax) * vx + (py - ay) * vy) / (vx * vx + vy * vy)
    t = max(0.0, min(1.0, t))
    cx, cy = ax + t * vx, ay + t * vy
    return math.hypot(px - cx, py - cy)


def sample(x, y):
    """Colour (r, g, b, a) of the glyph at normalised coordinates: a white K on the rounded blue square."""
    if not in_rounded_square(x, y, 0.22):
        return (0, 0, 0, 0)
    colour = BG
    w = 0.062  # half the stroke width
    # stem, then the upper arm (to the top right) and the leg (to the bottom right), both leaving the stem
    # at the same point so the K reads as one letter at 16 px
    hit = (
        (0.30 - w <= x <= 0.30 + w and 0.22 <= y <= 0.78)
        or dist_to_segment(x, y, 0.32, 0.51, 0.69, 0.22) <= w
        or dist_to_segment(x, y, 0.40, 0.45, 0.70, 0.78) <= w
    )
    if hit:
        colour = FG
    return colour + (255,)


def render(size, ss=6):
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            acc = [0, 0, 0, 0]
            for sy in range(ss):
                for sx in range(ss):
                    r, g, b, a = sample((px + (sx + 0.5) / ss) / size, (py + (sy + 0.5) / ss) / size)
                    acc[0] += r * a
                    acc[1] += g * a
                    acc[2] += b * a
                    acc[3] += a
            n = ss * ss
            alpha = acc[3] / n
            if acc[3] == 0:
                row += bytes((0, 0, 0, 0))
            else:
                row += bytes((round(acc[0] / acc[3]), round(acc[1] / acc[3]), round(acc[2] / acc[3]), round(alpha)))
        rows.append(bytes(row))
    return rows


def write_png(path, size, rows):
    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + r for r in rows)
    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(raw, 9))
    png += chunk(b"IEND", b"")
    path.write_bytes(png)


def main():
    out = Path(__file__).resolve().parent.parent / "icons"
    out.mkdir(exist_ok=True)
    for size in (16, 32, 48, 128):
        write_png(out / f"icon{size}.png", size, render(size))
        print("wrote", out / f"icon{size}.png")


if __name__ == "__main__":
    main()
