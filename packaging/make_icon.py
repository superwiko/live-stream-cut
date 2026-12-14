#!/usr/bin/env python3
"""Generate a clean modern dark-mode rounded LiveCut macOS app icon (.icns).

Uses only Python stdlib (``struct``, ``zlib``, ``math``) to synthesize a high-resolution
RGBA PNG, then invokes macOS built-in ``sips`` and ``iconutil`` to produce ``LiveCut.icns``.
"""

from __future__ import annotations

import argparse
import math
import shutil
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

ICONSET_SPECS: tuple[tuple[str, int], ...] = (
    ("icon_16x16.png", 16),
    ("icon_16x16@2x.png", 32),
    ("icon_32x32.png", 32),
    ("icon_32x32@2x.png", 64),
    ("icon_128x128.png", 128),
    ("icon_128x128@2x.png", 256),
    ("icon_256x256.png", 256),
    ("icon_256x256@2x.png", 512),
    ("icon_512x512.png", 512),
    ("icon_512x512@2x.png", 1024),
)


def _clamp(v: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return lo if v < lo else (hi if v > hi else v)


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = _clamp((x - edge0) / (edge1 - edge0))
    return t * t * (3.0 - 2.0 * t)


def _sdf_rounded_box(px: float, py: float, bx: float, by: float, r: float) -> float:
    qx = abs(px) - bx + r
    qy = abs(py) - by + r
    outside = math.hypot(max(qx, 0.0), max(qy, 0.0))
    inside = min(max(qx, qy), 0.0)
    return outside + inside - r


def _sdf_segment(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
) -> float:
    pax, pay = px - ax, py - ay
    bax, bay = bx - ax, by - ay
    denom = bax * bax + bay * bay
    h = _clamp((pax * bax + pay * bay) / denom) if denom > 0.0 else 0.0
    return math.hypot(pax - bax * h, pay - bay * h)


def _sdf_triangle(
    px: float,
    py: float,
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
) -> float:
    e0x, e0y = x1 - x0, y1 - y0
    e1x, e1y = x2 - x1, y2 - y1
    e2x, e2y = x0 - x2, y0 - y2

    v0x, v0y = px - x0, py - y0
    v1x, v1y = px - x1, py - y1
    v2x, v2y = px - x2, py - y2

    d0 = _sdf_segment(px, py, x0, y0, x1, y1)
    d1 = _sdf_segment(px, py, x1, y1, x2, y2)
    d2 = _sdf_segment(px, py, x2, y2, x0, y0)
    dist = min(d0, d1, d2)

    c0 = e0x * v0y - e0y * v0x
    c1 = e1x * v1y - e1y * v1x
    c2 = e2x * v2y - e2y * v2x
    inside = (c0 >= 0.0 and c1 >= 0.0 and c2 >= 0.0) or (c0 <= 0.0 and c1 <= 0.0 and c2 <= 0.0)
    return -dist if inside else dist


def _blend(
    dst_r: float,
    dst_g: float,
    dst_b: float,
    src_r: float,
    src_g: float,
    src_b: float,
    alpha: float,
) -> tuple[float, float, float]:
    inv = 1.0 - alpha
    return (
        src_r * alpha + dst_r * inv,
        src_g * alpha + dst_g * inv,
        src_b * alpha + dst_b * inv,
    )


def render_icon_rgba(size: int = 512) -> bytes:
    """Render a crisp dark-mode macOS rounded-square LiveCut icon into raw RGBA rows."""
    aa = 2.2 / size
    rows: list[bytes] = []
    inv_size = 1.0 / size

    for y in range(size):
        ny = (y + 0.5) * inv_size * 2.0 - 1.0  # -1..1 top to bottom
        row = bytearray(size * 4)
        offset = 0

        for x in range(size):
            nx = (x + 0.5) * inv_size * 2.0 - 1.0  # -1..1 left to right

            # 1. Outer macOS squircle-like rounded card (with standard 10% icon margin)
            d_card = _sdf_rounded_box(nx, ny, 0.82, 0.82, 0.36)
            card_alpha = 1.0 - _smoothstep(-aa, aa, d_card)
            if card_alpha <= 0.001:
                offset += 4
                continue

            # Rich slate-indigo dark gradient background
            grad = _clamp(0.5 * (ny + 1.0) * 0.65 + 0.5 * (nx + 1.0) * 0.35)
            r = 15.0 + 18.0 * grad
            g = 21.0 + 22.0 * grad
            b = 38.0 + 36.0 * grad

            # Subtle top-left cool cyan ambient glow
            d_glow = math.hypot(nx + 0.36, ny + 0.40)
            glow = math.exp(-d_glow * d_glow * 3.2) * 0.28
            r, g, b = _blend(r, g, b, 56.0, 189.0, 248.0, glow)

            # Subtle bottom-right violet ambient glow
            d_glow2 = math.hypot(nx - 0.42, ny - 0.42)
            glow2 = math.exp(-d_glow2 * d_glow2 * 3.0) * 0.22
            r, g, b = _blend(r, g, b, 129.0, 140.0, 248.0, glow2)

            # Crisp subtle rim highlight around outer rounded card
            rim = (1.0 - _smoothstep(0.0, 0.022, abs(d_card + 0.015))) * 0.26
            if rim > 0.0:
                r, g, b = _blend(r, g, b, 196.0, 218.0, 255.0, rim)

            # 2. Inner cinema/clip frame (cyan -> indigo gradient stroke)
            d_frame = _sdf_rounded_box(nx, ny + 0.02, 0.50, 0.36, 0.11)
            frame_fill = 1.0 - _smoothstep(-aa, aa, d_frame)
            if frame_fill > 0.0:
                r, g, b = _blend(r, g, b, 10.0, 14.0, 26.0, frame_fill * 0.58)

            frame_stroke = 1.0 - _smoothstep(0.032 - aa, 0.032 + aa, abs(d_frame))
            if frame_stroke > 0.0:
                t_col = _clamp((nx + 0.55) / 1.10)
                sr = 56.0 + (139.0 - 56.0) * t_col
                sg = 189.0 + (120.0 - 189.0) * t_col
                sb = 248.0 + (250.0 - 248.0) * t_col
                r, g, b = _blend(r, g, b, sr, sg, sb, frame_stroke * 0.96)

            # 3. Timeline cut bar at bottom with accent split marker
            d_bar = _sdf_rounded_box(nx, ny - 0.52, 0.46, 0.048, 0.048)
            bar_mask = 1.0 - _smoothstep(-aa, aa, d_bar)
            if bar_mask > 0.0:
                if nx < 0.08:
                    r, g, b = _blend(r, g, b, 56.0, 189.0, 248.0, bar_mask * 0.92)
                else:
                    r, g, b = _blend(r, g, b, 71.0, 85.0, 105.0, bar_mask * 0.72)

            # Vertical cut-head tick across timeline bar
            d_tick = _sdf_rounded_box(nx - 0.08, ny - 0.52, 0.026, 0.095, 0.024)
            tick_mask = 1.0 - _smoothstep(-aa, aa, d_tick)
            if tick_mask > 0.0:
                r, g, b = _blend(r, g, b, 248.0, 250.0, 252.0, tick_mask)

            # 4. Center play/clip triangle (slightly rounded via SDF offset)
            d_tri = _sdf_triangle(
                nx,
                ny + 0.02,
                -0.13,
                -0.19,
                -0.13,
                0.19,
                0.22,
                0.0,
            ) - 0.028
            tri_mask = 1.0 - _smoothstep(-aa, aa, d_tri)
            if tri_mask > 0.0:
                r, g, b = _blend(r, g, b, 248.0, 250.0, 252.0, tri_mask)

            # 5. Live recording coral-red indicator dot at top-right of frame
            d_dot = math.hypot(nx - 0.36, ny + 0.24)
            dot_halo = math.exp(-d_dot * d_dot * 65.0) * 0.45
            if dot_halo > 0.005:
                r, g, b = _blend(r, g, b, 244.0, 63.0, 94.0, dot_halo)
            dot_mask = 1.0 - _smoothstep(0.082 - aa, 0.082 + aa, d_dot)
            if dot_mask > 0.0:
                r, g, b = _blend(r, g, b, 251.0, 74.0, 106.0, dot_mask)

            row[offset] = int(_clamp(r, 0.0, 255.0))
            row[offset + 1] = int(_clamp(g, 0.0, 255.0))
            row[offset + 2] = int(_clamp(b, 0.0, 255.0))
            row[offset + 3] = int(_clamp(card_alpha * 255.0, 0.0, 255.0))
            offset += 4

        rows.append(b"\x00" + bytes(row))

    return b"".join(rows)


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    body = chunk_type + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def write_rgba_png(path: Path, size: int, raw_scanlines: bytes) -> None:
    """Encode raw filter-0 RGBA scanlines as a valid PNG file."""
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0)
    compressed = zlib.compress(raw_scanlines, level=6)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)


def generate_icns(output_icns: Path, *, render_size: int = 512) -> Path:
    """Render master PNG and compile macOS ``.icns`` via ``sips`` and ``iconutil``."""
    output_icns = output_icns.expanduser().resolve()
    output_icns.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="livecut-icon-") as tmp:
        tmp_dir = Path(tmp)
        master_png = tmp_dir / "master.png"
        iconset_dir = tmp_dir / "LiveCut.iconset"
        iconset_dir.mkdir(parents=True, exist_ok=True)

        raw = render_icon_rgba(render_size)
        write_rgba_png(master_png, render_size, raw)

        for filename, px in ICONSET_SPECS:
            target = iconset_dir / filename
            if px == render_size:
                shutil.copy2(master_png, target)
            else:
                subprocess.run(
                    ["sips", "-z", str(px), str(px), str(master_png), "--out", str(target)],
                    check=True,
                    capture_output=True,
                    text=True,
                )

        subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(output_icns)],
            check=True,
            capture_output=True,
            text=True,
        )

    if not output_icns.is_file() or output_icns.stat().st_size == 0:
        raise RuntimeError(f"Failed to generate icns file at {output_icns}")

    print(f"[make_icon] generated {output_icns} ({output_icns.stat().st_size} bytes)")
    return output_icns


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate packaging/LiveCut.icns via stdlib + sips/iconutil."
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path(__file__).resolve().parent / "LiveCut.icns",
        help="Target .icns output path.",
    )
    parser.add_argument(
        "--render-size",
        type=int,
        default=512,
        help="Master render resolution in pixels (default: 512).",
    )
    args = parser.parse_args(argv)
    generate_icns(args.out, render_size=args.render_size)
    return 0


if __name__ == "__main__":
    sys.exit(main())
