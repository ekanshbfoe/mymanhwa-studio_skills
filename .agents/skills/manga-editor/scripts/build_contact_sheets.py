#!/usr/bin/env python3
"""Pack cropped panels into numbered JPEG contact sheets for curation (4x4) or story reading (3x2)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_log import emit_cli_result  # noqa: E402
from crop_and_prep_16x9 import _PageStripReader  # noqa: E402

PEEK_PAD_PX = 200
PEEK_DIM_FACTOR = 0.45
PEEK_BORDER_COLOR = (28, 224, 102)

PRESETS: dict[str, dict[str, Any]] = {
    "curate": {
        "cols": 4,
        "rows": 4,
        "cell_w": 420,
        "cell_h": 420,
        "quality": 85,
        "out_subdir": "contact_sheets",
        "prefix": "sheet",
        "meta_filename": "contact_sheets_meta.json",
    },
    "story": {
        "cols": 3,
        "rows": 2,
        "cell_w": 534,  # 3 * 534 = 1602px wide
        "cell_h": 640,
        "quality": 70,
        "out_subdir": "story_sheets",
        "prefix": "story",
        "meta_filename": "story_sheets_meta.json",
    },
}


def _load_font(size: int = 20) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _build_source_reader(work_dir: Path) -> tuple[_PageStripReader | None, dict[str, Any] | None]:
    """Open bounded-memory _PageStripReader if chunks_meta.json and source pages/chunks are available."""
    chunks_meta_path = work_dir / "chunks_meta.json"
    if not chunks_meta_path.is_file() and (work_dir / "chunks.json").is_file():
        chunks_meta_path = work_dir / "chunks.json"
    if not chunks_meta_path.is_file():
        return None, None
    try:
        cm = json.loads(chunks_meta_path.read_text(encoding="utf-8-sig"))
        mode = cm["mode"]
        chunk_list = cm.get("chunks", [])
        page_spans = cm.get("page_spans", [])
        reader = _PageStripReader(work_dir, mode, page_spans, chunk_list)
    except Exception:
        return None, None

    if reader.has_all_source_pages:
        return reader, cm
    # Also allow fallback to intermediate chunks/*.png if every chunk image exists
    has_chunks = bool(chunk_list) and all(
        (work_dir / (c.get("image_path") or f"chunks/{c['chunk_id']}.png")).is_file()
        for c in chunk_list
    )
    if has_chunks:
        return reader, cm
    reader.close()
    return None, None


def resolve_panel_source_box(
    panel: dict[str, Any],
    panel_img: Image.Image,
    reader: _PageStripReader,
    chunks_meta: dict[str, Any],
) -> tuple[tuple[int, int, int, int], int, int, dict[str, Any]]:
    """Resolve exact pixel (gx1, gy1, gx2, gy2) of a cut panel inside its source strip or page.

    Uses panels.json bbox as anchor and fast downsampled template matching against panel_img
    to undo 1/1000 strip-height quantization (exact to ~1-2px even on 400k+ px manhwa strips).
    Returns (xyxy, ref_w, ref_h, fallback_chunk).
    """
    mode = chunks_meta["mode"]
    chunk_list = chunks_meta["chunks"]
    pw, ph = panel_img.size
    ny1, nx1, ny2, nx2 = [int(round(v)) for v in panel["bbox"]]

    if mode == "manga":
        pnum = int(panel["chunk_or_page"])
        fallback_chunk = next(
            (c for c in chunk_list if int(c.get("page_number", -1)) == pnum),
            chunk_list[0],
        )
        ref_w = int(fallback_chunk["width"])
        ref_h = int(fallback_chunk["height"])
    else:
        fallback_chunk = chunk_list[0]
        ref_w = int(chunks_meta["strip_width"])
        ref_h = int(chunks_meta["strip_height"])

    ax1 = max(0, min(ref_w - 1, round(nx1 / 1000.0 * ref_w)))
    ax2 = max(ax1 + 1, min(ref_w, round(nx2 / 1000.0 * ref_w)))
    ay1 = max(0, min(ref_h - 1, round(ny1 / 1000.0 * ref_h)))
    ay2 = max(ay1 + 1, min(ref_h, round(ny2 / 1000.0 * ref_h)))

    quant_y = ref_h / 1000.0
    quant_x = ref_w / 1000.0

    # If quantization is tiny and dimensions match closely, anchor box is already exact
    if quant_y <= 3.0 and abs((ay2 - ay1) - ph) <= 6 and abs((ax2 - ax1) - pw) <= 6:
        gx1 = max(0, min(ref_w - pw, ax1))
        gy1 = max(0, min(ref_h - ph, ay1))
        return (gx1, gy1, gx1 + pw, gy1 + ph), ref_w, ref_h, fallback_chunk

    # Template-match panel_img inside a bounded search window around the quantized bbox
    pad_y = min(1200, max(64, int(round(quant_y * 1.6 + abs((ay2 - ay1) - ph) * 0.6))))
    pad_x = min(200, max(24, int(round(quant_x * 4.0 + abs((ax2 - ax1) - pw) * 0.5))))
    sx1 = max(0, min(ax1 - pad_x, ref_w - pw))
    sy1 = max(0, min(ay1 - pad_y, ref_h - ph))
    sx2 = min(ref_w, max(ax2 + pad_x, sx1 + pw))
    sy2 = min(ref_h, max(ay2 + pad_y, sy1 + ph))

    # For huge widths/heights match on downsampled grayscale for speed (~3ms)
    scale = min(1.0, 96.0 / max(1, pw), 160.0 / max(1, ph))
    if pw >= 8 and ph >= 8 and (sx2 - sx1) >= pw and (sy2 - sy1) >= ph:
        win = reader.crop_global_box((sx1, sy1, sx2, sy2), fallback_chunk).convert("L")
        tpl = panel_img.convert("L")
        tw = max(4, round(pw * scale))
        th = max(4, round(ph * scale))
        ww = max(tw, round(win.width * scale))
        wh = max(th, round(win.height * scale))
        tpl_s = np.asarray(tpl.resize((tw, th), Image.Resampling.BILINEAR), dtype=np.float32)
        win_s = np.asarray(win.resize((ww, wh), Image.Resampling.BILINEAR), dtype=np.float32)
        win.close()
        tpl.close()

        # Vectorized SAD over valid (dy, dx) offsets
        ny_off = wh - th + 1
        nx_off = ww - tw + 1
        if ny_off >= 1 and nx_off >= 1:
            best_score = float("inf")
            best_dy, best_dx = 0, 0
            # Step 2 first when search window is large, then refine +-2
            step_y = 2 if ny_off > 40 else 1
            step_x = 2 if nx_off > 16 else 1
            for dy in range(0, ny_off, step_y):
                for dx in range(0, nx_off, step_x):
                    diff = float(np.abs(win_s[dy : dy + th, dx : dx + tw] - tpl_s).mean())
                    if diff < best_score:
                        best_score = diff
                        best_dy, best_dx = dy, dx
            if step_y > 1 or step_x > 1:
                y_lo, y_hi = max(0, best_dy - 2), min(ny_off, best_dy + 3)
                x_lo, x_hi = max(0, best_dx - 2), min(nx_off, best_dx + 3)
                for dy in range(y_lo, y_hi):
                    for dx in range(x_lo, x_hi):
                        diff = float(np.abs(win_s[dy : dy + th, dx : dx + tw] - tpl_s).mean())
                        if diff < best_score:
                            best_score = diff
                            best_dy, best_dx = dy, dx
            gx1 = max(0, min(ref_w - pw, sx1 + round(best_dx / max(1e-6, scale))))
            gy1 = max(0, min(ref_h - ph, sy1 + round(best_dy / max(1e-6, scale))))
            return (gx1, gy1, gx1 + pw, gy1 + ph), ref_w, ref_h, fallback_chunk

    gx1 = max(0, min(ref_w - pw, ax1))
    gy1 = max(0, min(ref_h - ph, ay1))
    return (gx1, gy1, gx1 + pw, gy1 + ph), ref_w, ref_h, fallback_chunk


def render_peek_window(
    reader: _PageStripReader,
    exact_box: tuple[int, int, int, int],
    ref_w: int,
    ref_h: int,
    fallback_chunk: dict[str, Any],
    peek_pad_px: int = PEEK_PAD_PX,
    dim_factor: float = PEEK_DIM_FACTOR,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Render source context with +peek_pad_px dimmed (~45%) outside the cut and full brightness inside."""
    gx1, gy1, gx2, gy2 = exact_box
    cx1 = max(0, gx1 - peek_pad_px)
    cy1 = max(0, gy1 - peek_pad_px)
    cx2 = min(ref_w, gx2 + peek_pad_px)
    cy2 = min(ref_h, gy2 + peek_pad_px)

    patch = reader.crop_global_box((cx1, cy1, cx2, cy2), fallback_chunk).convert("RGB")
    arr = np.asarray(patch, dtype=np.float32)
    dimmed = np.clip(arr * dim_factor, 0, 255).astype(np.uint8)
    ix1, iy1, ix2, iy2 = gx1 - cx1, gy1 - cy1, gx2 - cx1, gy2 - cy1
    dimmed[iy1:iy2, ix1:ix2, :] = arr[iy1:iy2, ix1:ix2, :].astype(np.uint8)
    patch.close()
    return Image.fromarray(dimmed, mode="RGB"), (ix1, iy1, ix2, iy2)


def build_contact_sheets(
    work_dir: Path,
    preset: str = "curate",
    cols: int | None = None,
    rows: int | None = None,
    cell_w: int | None = None,
    cell_h: int | None = None,
    quality: int | None = None,
    peek_pad_px: int = PEEK_PAD_PX,
) -> dict[str, Any]:
    """Render numbered JPEG contact sheets from panels.json using 'curate' (4x4 Peek-Window) or 'story' (3x2) preset."""
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset {preset!r}; expected one of {sorted(PRESETS.keys())}")
    cfg = PRESETS[preset]
    c_cols = cols if cols is not None else int(cfg["cols"])
    c_rows = rows if rows is not None else int(cfg["rows"])
    c_cell_w = cell_w if cell_w is not None else int(cfg["cell_w"])
    c_cell_h = cell_h if cell_h is not None else int(cfg["cell_h"])
    c_quality = quality if quality is not None else int(cfg["quality"])
    out_subdir = str(cfg["out_subdir"])
    prefix = str(cfg["prefix"])
    meta_filename = str(cfg["meta_filename"])

    panels_path = work_dir / "panels.json"
    if not panels_path.is_file():
        raise FileNotFoundError(f"panels.json not found in {work_dir}")

    manifest = json.loads(panels_path.read_text(encoding="utf-8-sig"))
    panels = manifest.get("panels", [])
    if not panels:
        raise ValueError("panels.json contains 0 panels")

    sheets_dir = work_dir / out_subdir
    sheets_dir.mkdir(parents=True, exist_ok=True)
    for old in sheets_dir.glob(f"{prefix}_*.jpg"):
        old.unlink()

    per_sheet = c_cols * c_rows
    num_sheets = math.ceil(len(panels) / per_sheet)
    header_h = 36
    pad = 10
    sheet_w = c_cols * c_cell_w
    sheet_h = c_rows * c_cell_h
    font = _load_font(22 if preset == "story" else 20)

    sheets_meta: list[dict[str, Any]] = []
    reader: _PageStripReader | None = None
    chunks_meta: dict[str, Any] | None = None
    peek_used_count = 0
    peek_fallback_count = 0
    if preset == "curate" and peek_pad_px > 0:
        reader, chunks_meta = _build_source_reader(work_dir)

    try:
        for s_idx in range(num_sheets):
            batch = panels[s_idx * per_sheet : (s_idx + 1) * per_sheet]
            canvas = Image.new("RGB", (sheet_w, sheet_h), (18, 18, 24))
            draw = ImageDraw.Draw(canvas)

            panel_ids_on_sheet: list[str] = []
            for idx, p in enumerate(batch):
                r = idx // c_cols
                c = idx % c_cols
                x0 = c * c_cell_w
                y0 = r * c_cell_h
                pid = p["panel_id"]
                panel_ids_on_sheet.append(pid)

                draw.rectangle(
                    [x0 + 2, y0 + 2, x0 + c_cell_w - 3, y0 + c_cell_h - 3],
                    fill=(28, 28, 36),
                    outline=(72, 74, 92),
                    width=2,
                )
                draw.rectangle([x0 + 2, y0 + 2, x0 + c_cell_w - 3, y0 + header_h], fill=(40, 44, 62))
                sz = p.get("source_size") or [0, 0]
                has_txt = " [T]" if (p.get("gutter_text_before") or p.get("gutter_text_after")) else ""
                label = f"{pid} ({sz[0]}x{sz[1]}){has_txt}"
                draw.text((x0 + 10, y0 + 6), label, fill=(245, 245, 255), font=font)

                img_path = work_dir / p["image_path"]
                with Image.open(img_path) as pim:
                    rgb = pim.convert("RGB")
                    cut_rect_on_src: tuple[int, int, int, int] | None = None
                    if preset == "curate" and reader is not None and chunks_meta is not None:
                        try:
                            exact_box, ref_w, ref_h, fb_chunk = resolve_panel_source_box(p, rgb, reader, chunks_meta)
                            peek_img, cut_rect_on_src = render_peek_window(
                                reader, exact_box, ref_w, ref_h, fb_chunk, peek_pad_px=peek_pad_px
                            )
                            rgb.close()
                            rgb = peek_img
                            peek_used_count += 1
                        except Exception:
                            cut_rect_on_src = None
                            peek_fallback_count += 1
                    elif preset == "curate":
                        peek_fallback_count += 1

                    avail_w = c_cell_w - 2 * pad
                    avail_h = c_cell_h - header_h - 2 * pad
                    scale = min(avail_w / rgb.width, avail_h / rgb.height)
                    tw = max(1, round(rgb.width * scale))
                    th = max(1, round(rgb.height * scale))
                    thumb = rgb.resize((tw, th), Image.Resampling.LANCZOS)
                    px = x0 + (c_cell_w - tw) // 2
                    py = y0 + header_h + (avail_h + 2 * pad - th) // 2
                    canvas.paste(thumb, (px, py))

                    if cut_rect_on_src is not None:
                        ix1, iy1, ix2, iy2 = cut_rect_on_src
                        bx1 = px + round(ix1 * scale)
                        by1 = py + round(iy1 * scale)
                        bx2 = px + round(ix2 * scale)
                        by2 = py + round(iy2 * scale)
                        draw.rectangle(
                            [bx1, by1, max(bx1 + 1, bx2 - 1), max(by1 + 1, by2 - 1)],
                            outline=PEEK_BORDER_COLOR,
                            width=3,
                        )
                    rgb.close()

            sheet_id = f"{prefix}_{s_idx + 1:04d}"
            sheet_rel = f"{out_subdir}/{sheet_id}.jpg"
            canvas.save(work_dir / sheet_rel, format="JPEG", quality=c_quality, optimize=True)
            sheets_meta.append(
                {
                    "sheet_id": sheet_id,
                    "image_path": sheet_rel,
                    "panel_ids": panel_ids_on_sheet,
                }
            )
    finally:
        if reader is not None:
            reader.close()

    meta: dict[str, Any] = {
        "schema_version": 1,
        "preset": preset,
        "total_panels": len(panels),
        "grid": f"{c_cols}x{c_rows}",
        "sheet_width": sheet_w,
        "sheet_height": sheet_h,
        "quality": c_quality,
        "sheets": sheets_meta,
    }
    if preset == "curate":
        meta["peek_pad_px"] = peek_pad_px if peek_used_count > 0 else 0
        meta["peek_panels"] = peek_used_count
        meta["peek_fallbacks"] = peek_fallback_count
    (work_dir / meta_filename).write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_contact_sheets.py",
        description="Pack cropped panels from panels.json into 4x4 curate sheets or 3x2 compressed story reading sheets.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory containing panels.json.")
    parser.add_argument(
        "--preset",
        choices=sorted(PRESETS.keys()),
        default="curate",
        help="Sheet layout preset: 'curate' (4x4 in contact_sheets/) or 'story' (3x2 ~1600px q=70 in story_sheets/).",
    )
    parser.add_argument("--cols", type=int, default=None, help="Override columns per sheet.")
    parser.add_argument("--rows", type=int, default=None, help="Override rows per sheet.")
    parser.add_argument("--cell-w", type=int, default=None, help="Override cell width in px.")
    parser.add_argument("--cell-h", type=int, default=None, help="Override cell height in px.")
    parser.add_argument("--quality", type=int, default=None, help="Override JPEG quality.")
    parser.add_argument("--verbose", action="store_true", help="Print full JSON sheet metadata to stdout instead of compact summary.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        meta = build_contact_sheets(
            args.work_dir,
            preset=args.preset,
            cols=args.cols,
            rows=args.rows,
            cell_w=args.cell_w,
            cell_h=args.cell_h,
            quality=args.quality,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    out_dir = args.work_dir / PRESETS[args.preset]["out_subdir"]
    summary = [
        (
            f"OK: Built {len(meta['sheets'])} '{args.preset}' sheets ({meta['grid']}, {meta['sheet_width']}x{meta['sheet_height']}) "
            f"for {meta['total_panels']} panels in {out_dir}"
        )
    ]
    emit_cli_result(args.work_dir, "build_contact_sheets", meta, summary, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
