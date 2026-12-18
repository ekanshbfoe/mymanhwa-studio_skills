#!/usr/bin/env python3
"""Pack cropped panels into numbered JPEG contact sheets for curation (4x4) or story reading (3x2)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_log import emit_cli_result  # noqa: E402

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


def build_contact_sheets(
    work_dir: Path,
    preset: str = "curate",
    cols: int | None = None,
    rows: int | None = None,
    cell_w: int | None = None,
    cell_h: int | None = None,
    quality: int | None = None,
) -> dict[str, Any]:
    """Render numbered JPEG contact sheets from panels.json using 'curate' (4x4) or 'story' (3x2) preset."""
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
                avail_w = c_cell_w - 2 * pad
                avail_h = c_cell_h - header_h - 2 * pad
                scale = min(avail_w / rgb.width, avail_h / rgb.height)
                tw = max(1, round(rgb.width * scale))
                th = max(1, round(rgb.height * scale))
                thumb = rgb.resize((tw, th), Image.Resampling.LANCZOS)
                px = x0 + (c_cell_w - tw) // 2
                py = y0 + header_h + (avail_h + 2 * pad - th) // 2
                canvas.paste(thumb, (px, py))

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

    meta = {
        "schema_version": 1,
        "preset": preset,
        "total_panels": len(panels),
        "grid": f"{c_cols}x{c_rows}",
        "sheet_width": sheet_w,
        "sheet_height": sheet_h,
        "quality": c_quality,
        "sheets": sheets_meta,
    }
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
