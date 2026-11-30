#!/usr/bin/env python3
"""Unpack a chapter PDF into ordered PNG pages and compact JPEG preview thumbnails."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image


def extract_pdf(
    pdf_path: Path,
    out_dir: Path,
    dpi: int = 200,
    thumb_width: int = 600,
    thumb_quality: int = 78,
) -> dict:
    """Render every PDF page to PNG and create compact JPEG thumbnails for promo filtering."""
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_path}")
    if dpi < 72 or dpi > 600:
        raise ValueError(f"dpi must be between 72 and 600, got {dpi}")
    if thumb_width < 64:
        raise ValueError(f"thumb_width must be >= 64, got {thumb_width}")

    pages_dir = out_dir / "pages"
    thumbs_dir = pages_dir / "thumbs"
    pages_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    pages_meta: list[dict] = []

    with fitz.open(pdf_path) as doc:
        if doc.page_count == 0:
            raise ValueError(f"PDF has 0 pages: {pdf_path}")

        for idx in range(doc.page_count):
            page_num = idx + 1
            page = doc.load_page(idx)
            pix = page.get_pixmap(matrix=matrix, alpha=False)

            page_rel = f"pages/page_{page_num:04d}.png"
            page_file = out_dir / page_rel
            pix.save(str(page_file))

            # Build compact thumbnail for low-token vision inspection
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            if img.width > thumb_width:
                t_height = max(1, round(img.height * thumb_width / img.width))
                thumb = img.resize((thumb_width, t_height), Image.Resampling.LANCZOS)
            else:
                thumb = img

            thumb_rel = f"pages/thumbs/page_{page_num:04d}.jpg"
            thumb_file = out_dir / thumb_rel
            thumb.save(thumb_file, format="JPEG", quality=thumb_quality, optimize=True)

            pages_meta.append(
                {
                    "page_number": page_num,
                    "image_path": page_rel,
                    "thumb_path": thumb_rel,
                    "width": pix.width,
                    "height": pix.height,
                    "thumb_width": thumb.width,
                    "thumb_height": thumb.height,
                }
            )

    meta = {
        "schema_version": 1,
        "source_pdf": str(pdf_path),
        "page_count": len(pages_meta),
        "dpi": dpi,
        "thumb_max_width": thumb_width,
        "pages": pages_meta,
    }
    (out_dir / "pages_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="extract_pdf.py",
        description="Unpack an input chapter PDF into PNG pages, compact JPEG thumbnails, and pages_meta.json.",
    )
    parser.add_argument("--pdf", required=True, type=Path, help="Path to the input chapter PDF.")
    parser.add_argument("--out-dir", required=True, type=Path, help="Chapter working directory.")
    parser.add_argument("--dpi", type=int, default=200, help="Rasterization DPI (default: 200).")
    parser.add_argument(
        "--thumb-width",
        type=int,
        default=600,
        help="Max width in pixels for preview JPEG thumbnails (default: 600).",
    )
    parser.add_argument(
        "--thumb-quality",
        type=int,
        default=78,
        help="JPEG quality for preview thumbnails (default: 78).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        meta = extract_pdf(
            args.pdf,
            args.out_dir,
            dpi=args.dpi,
            thumb_width=args.thumb_width,
            thumb_quality=args.thumb_quality,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"OK: Extracted {meta['page_count']} pages from {args.pdf} into {args.out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
