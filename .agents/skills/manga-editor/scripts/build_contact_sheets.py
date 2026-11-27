"""Pack cropped panels into numbered 4x4 contact sheets for lightweight visual curation."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int = 20) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in ("arialbd.ttf", "arial.ttf", "DejaVuSans-Bold.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def build_contact_sheets(
    work_dir: Path,
    cols: int = 4,
    rows: int = 4,
    cell_w: int = 420,
    cell_h: int = 420,
    quality: int = 85,
) -> dict[str, Any]:
    """Render 4x4 contact_sheets/sheet_XXXX.jpg files from panels.json."""
    panels_path = work_dir / "panels.json"
    if not panels_path.is_file():
        raise FileNotFoundError(f"panels.json not found in {work_dir}")

    manifest = json.loads(panels_path.read_text(encoding="utf-8"))
    panels = manifest.get("panels", [])
    if not panels:
        raise ValueError("panels.json contains 0 panels")

    sheets_dir = work_dir / "contact_sheets"
    sheets_dir.mkdir(parents=True, exist_ok=True)
    for old in sheets_dir.glob("sheet_*.jpg"):
        old.unlink()

    per_sheet = cols * rows
    num_sheets = math.ceil(len(panels) / per_sheet)
    header_h = 34
    pad = 10
    sheet_w = cols * cell_w
    sheet_h = rows * cell_h
    font = _load_font(20)

    sheets_meta: list[dict[str, Any]] = []
    for s_idx in range(num_sheets):
        batch = panels[s_idx * per_sheet : (s_idx + 1) * per_sheet]
        canvas = Image.new("RGB", (sheet_w, sheet_h), (18, 18, 24))
        draw = ImageDraw.Draw(canvas)

        panel_ids_on_sheet: list[str] = []
        for idx, p in enumerate(batch):
            r = idx // cols
            c = idx % cols
            x0 = c * cell_w
            y0 = r * cell_h
            pid = p["panel_id"]
            panel_ids_on_sheet.append(pid)

            # Cell background & border
            draw.rectangle([x0 + 2, y0 + 2, x0 + cell_w - 3, y0 + cell_h - 3], fill=(28, 28, 36), outline=(72, 74, 92), width=2)
            # Label banner
            draw.rectangle([x0 + 2, y0 + 2, x0 + cell_w - 3, y0 + header_h], fill=(40, 44, 62))
            sz = p.get("source_size") or [0, 0]
            has_txt = " [T]" if (p.get("gutter_text_before") or p.get("gutter_text_after")) else ""
            label = f"{pid} ({sz[0]}x{sz[1]}){has_txt}"
            draw.text((x0 + 10, y0 + 6), label, fill=(245, 245, 255), font=font)

            img_path = work_dir / p["image_path"]
            with Image.open(img_path) as pim:
                rgb = pim.convert("RGB")
                avail_w = cell_w - 2 * pad
                avail_h = cell_h - header_h - 2 * pad
                scale = min(avail_w / rgb.width, avail_h / rgb.height)
                tw = max(1, round(rgb.width * scale))
                th = max(1, round(rgb.height * scale))
                thumb = rgb.resize((tw, th), Image.Resampling.LANCZOS)
                px = x0 + (cell_w - tw) // 2
                py = y0 + header_h + (avail_h + 2 * pad - th) // 2
                canvas.paste(thumb, (px, py))

        sheet_rel = f"contact_sheets/sheet_{s_idx + 1:04d}.jpg"
        canvas.save(work_dir / sheet_rel, format="JPEG", quality=quality, optimize=True)
        sheets_meta.append(
            {
                "sheet_id": f"sheet_{s_idx + 1:04d}",
                "image_path": sheet_rel,
                "panel_ids": panel_ids_on_sheet,
            }
        )

    meta = {
        "schema_version": 1,
        "total_panels": len(panels),
        "grid": f"{cols}x{rows}",
        "sheets": sheets_meta,
    }
    (work_dir / "contact_sheets_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_contact_sheets.py",
        description="Pack cropped panels from panels.json into numbered 4x4 JPEG contact sheets.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory containing panels.json.")
    parser.add_argument("--cols", type=int, default=4, help="Columns per sheet (default: 4).")
    parser.add_argument("--rows", type=int, default=4, help="Rows per sheet (default: 4).")
    parser.add_argument("--cell-w", type=int, default=420, help="Cell width in px (default: 420).")
    parser.add_argument("--cell-h", type=int, default=420, help="Cell height in px (default: 420).")
    parser.add_argument("--quality", type=int, default=85, help="JPEG quality (default: 85).")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        meta = build_contact_sheets(
            args.work_dir,
            cols=args.cols,
            rows=args.rows,
            cell_w=args.cell_w,
            cell_h=args.cell_h,
            quality=args.quality,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK: Built {len(meta['sheets'])} contact sheets for {meta['total_panels']} panels "
        f"in {args.work_dir / 'contact_sheets'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
