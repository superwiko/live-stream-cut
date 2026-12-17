#!/usr/bin/env python3
"""Generate the flat minimalist LiveCut macOS app icon (.icns) and tray template icons.

Design (Option B — Swiss Flat Minimalist):
- Crisp flat off-white macOS rounded-square (#FAFAFA) with subtle neutral hairline rim
- Bold flat obsidian-black (#111111) rounded film-frame with a 45-degree diagonal cut gap
  cleanly separating the lower-right corner
- Single vivid flat vermilion-red (#F43F5E) live recording dot inside the upper-right

Uses only Python stdlib (``struct``, ``zlib``, ``math``) plus macOS ``sips`` and ``iconutil``.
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

_INV_SQRT2 = 1.0 / math.sqrt(2.0)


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


def _frame_and_dot_sdf(nx: float, ny: float, *, scale: float = 1.0) -> tuple[float, float]:
    """Return ``(d_sliced_frame, d_dot)`` in normalized coordinates."""
    sx = nx / scale
    sy = ny / scale

    # Rounded film-frame ring centered cleanly inside the canvas
    d_box = _sdf_rounded_box(sx, sy, 0.495, 0.455, 0.145)
    d_ring = abs(d_box) - 0.068

    # 45-degree diagonal cut band across lower-right corner (x + y = const)
    # Only active in the lower-right region so top/left strokes stay untouched.
    if sx > -0.05 and sy > -0.05:
        d_cut_band = abs((sx + sy) * _INV_SQRT2 - 0.485) - 0.052
        d_frame = max(d_ring, -d_cut_band)
    else:
        d_frame = d_ring

    # Live recording dot in upper-right interior of frame
    d_dot = math.hypot(sx - 0.205, sy + 0.165) - 0.096
    return (d_frame * scale, d_dot * scale)


def render_icon_rgba(size: int = 1024) -> bytes:
    """Render the flat white/black/vermilion macOS rounded-square LiveCut icon into RGBA rows."""
    aa = 2.0 / size
    rows: list[bytes] = []
    inv_size = 1.0 / size

    for y in range(size):
        ny = (y + 0.5) * inv_size * 2.0 - 1.0
        row = bytearray(size * 4)
        offset = 0

        for x in range(size):
            nx = (x + 0.5) * inv_size * 2.0 - 1.0

            # 1. Standard macOS rounded-square card (~10% outer canvas margin)
            d_card = _sdf_rounded_box(nx, ny, 0.805, 0.805, 0.365)
            card_alpha = 1.0 - _smoothstep(-aa, aa, d_card)
            if card_alpha <= 0.001:
                offset += 4
                continue

            # Crisp flat off-white card (#FAFAFA)
            r, g, b = 250.0, 250.0, 250.0

            # Subtle flat hairline outer border (#D4D4D8) for clean edge on light backdrops
            rim_dist = abs(d_card + 0.008) - 0.008
            rim_mask = (1.0 - _smoothstep(-aa, aa, rim_dist)) * 0.55
            if rim_mask > 0.0:
                r, g, b = _blend(r, g, b, 212.0, 212.0, 216.0, rim_mask)

            # 2. Bold obsidian-black (#111111) diagonally sliced rounded frame
            d_frame, d_dot = _frame_and_dot_sdf(nx, ny, scale=1.0)
            frame_mask = 1.0 - _smoothstep(-aa, aa, d_frame)
            if frame_mask > 0.0:
                r, g, b = _blend(r, g, b, 17.0, 17.0, 17.0, frame_mask)

            # 3. Vivid flat vermilion-red (#F43F5E) live recording dot
            dot_mask = 1.0 - _smoothstep(-aa, aa, d_dot)
            if dot_mask > 0.0:
                r, g, b = _blend(r, g, b, 244.0, 63.0, 94.0, dot_mask)

            row[offset] = int(_clamp(r, 0.0, 255.0))
            row[offset + 1] = int(_clamp(g, 0.0, 255.0))
            row[offset + 2] = int(_clamp(b, 0.0, 255.0))
            row[offset + 3] = int(_clamp(card_alpha * 255.0, 0.0, 255.0))
            offset += 4

        rows.append(b"\x00" + bytes(row))

    return b"".join(rows)


def render_tray_template_rgba(size: int = 44) -> bytes:
    """Render a monochrome macOS menu-bar Template icon (black silhouette on transparent alpha)."""
    aa = 2.4 / size
    rows: list[bytes] = []
    inv_size = 1.0 / size

    for y in range(size):
        ny = (y + 0.5) * inv_size * 2.0 - 1.0
        row = bytearray(size * 4)
        offset = 0

        for x in range(size):
            nx = (x + 0.5) * inv_size * 2.0 - 1.0
            d_frame, d_dot = _frame_and_dot_sdf(nx, ny, scale=1.42)
            d_shape = min(d_frame, d_dot)
            alpha = 1.0 - _smoothstep(-aa, aa, d_shape)
            if alpha > 0.001:
                row[offset] = 0
                row[offset + 1] = 0
                row[offset + 2] = 0
                row[offset + 3] = int(_clamp(alpha * 255.0, 0.0, 255.0))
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


def generate_icns(
    output_icns: Path,
    *,
    render_size: int = 1024,
    preview_png: Path | None = None,
    tray_dir: Path | None = None,
) -> Path:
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
        if preview_png is not None:
            preview_target = preview_png.expanduser().resolve()
            preview_target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(master_png, preview_target)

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

    if tray_dir is not None:
        tdir = tray_dir.expanduser().resolve()
        tdir.mkdir(parents=True, exist_ok=True)
        write_rgba_png(tdir / "trayTemplate.png", 18, render_tray_template_rgba(18))
        write_rgba_png(tdir / "trayTemplate@2x.png", 36, render_tray_template_rgba(36))

    if not output_icns.is_file() or output_icns.stat().st_size == 0:
        raise RuntimeError(f"Failed to generate icns file at {output_icns}")

    print(f"[make_icon] generated {output_icns} ({output_icns.stat().st_size} bytes)")
    return output_icns


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate packaging/LiveCut.icns and optional tray template PNGs."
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
        default=1024,
        help="Master render resolution in pixels (default: 1024).",
    )
    parser.add_argument(
        "--preview-png",
        type=Path,
        default=None,
        help="Optional path to also save the rendered master PNG.",
    )
    parser.add_argument(
        "--tray-dir",
        type=Path,
        default=None,
        help="Optional directory to write trayTemplate.png (18px) and trayTemplate@2x.png (36px).",
    )
    args = parser.parse_args(argv)
    generate_icns(
        args.out,
        render_size=args.render_size,
        preview_png=args.preview_png,
        tray_dir=args.tray_dir,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
