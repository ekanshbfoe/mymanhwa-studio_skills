#!/usr/bin/env python3
"""Unpack a chapter PDF into ordered PNG pages and compact JPEG preview thumbnails."""

from __future__ import annotations

import argparse
from collections import Counter
import json
import sys
from pathlib import Path

import gc
import fitz  # PyMuPDF
import numpy as np
from PIL import Image

from cli_log import emit_cli_result
from ram_guard import guarded_image_job

# Webtoon PDF strips at 200 DPI routinely exceed Pillow's default 89M-pixel warning limit.
Image.MAX_IMAGE_PIXELS = None


def _scan_page_horizontal_bounds(
    page: fitz.Page,
    matrix: fitz.Matrix,
    white_threshold: int,
) -> tuple[int, int, int | None, int | None]:
    """Return (width, height, x_min, x_max) of non-white columns, or (w, h, None, None) for pure white-void."""
    pix = page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    col_min = arr.min(axis=0)
    non_white = np.where(col_min < white_threshold)[0]
    if non_white.size == 0:
        return pix.width, pix.height, None, None
    return pix.width, pix.height, int(non_white[0]), int(non_white[-1]) + 1


def _is_boundary_banner_outlier(
    page: fitz.Page,
    matrix: fitz.Matrix,
    int_x_min: int,
    int_x_max: int,
    white_threshold: int,
    is_first: bool,
    int_margin_ratio: float,
    interior_count: int,
) -> bool:
    """Return True when first/last page exceeds interior bounds solely due to a scanlation banner."""
    pix = page.get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
    h, w = arr.shape
    outside_mask = np.zeros(h, dtype=bool)
    if int_x_min > 0:
        outside_mask |= (arr[:, :int_x_min] < white_threshold).any(axis=1)
    if int_x_max < w:
        outside_mask |= (arr[:, int_x_max:] < white_threshold).any(axis=1)

    outside_idx = np.where(outside_mask)[0]
    if outside_idx.size == 0:
        return False

    outside_frac = float(outside_idx.size) / float(h)
    # Split banner + story strip (e.g. top credits banner on page 1 or bottom recruitment banner on last page).
    if outside_frac < 0.55:
        if is_first and int(outside_idx[-1]) < round(0.55 * h):
            return True
        if not is_first and int(outside_idx[0]) > round(0.45 * h):
            return True

    # Standalone full-width promo/credits page flanking heavily pillarboxed (>=20%) interior story pages.
    if interior_count >= 5 and int_margin_ratio >= 0.20:
        return True
    return False


def _compute_global_horizontal_trim(
    doc: fitz.Document,
    matrix: fitz.Matrix,
    white_threshold: int = 245,
    min_margin_ratio: float = 0.04,
) -> dict:
    """Compute a single chapter-wide [x_min, x_max] crop box across pages of the dominant width."""
    scans: list[dict] = []
    width_counts: Counter[int] = Counter()

    for idx in range(doc.page_count):
        page_num = idx + 1
        w, h, x0, x1 = _scan_page_horizontal_bounds(doc.load_page(idx), matrix, white_threshold)
        width_counts[w] += 1
        scans.append(
            {
                "page_number": page_num,
                "width": w,
                "height": h,
                "x_min": x0,
                "x_max": x1,
            }
        )

    dominant_width = width_counts.most_common(1)[0][0]
    same_width_pages = [s for s in scans if s["width"] == dominant_width]
    content_pages = [s for s in same_width_pages if s["x_min"] is not None]

    if not content_pages:
        return {
            "applied": False,
            "reason": "all_blank",
            "original_width": dominant_width,
            "trimmed_width": dominant_width,
            "x_min": 0,
            "x_max": dominant_width,
            "margin_ratio": 0.0,
            "excluded_banner_pages": [],
        }

    x_min = min(int(s["x_min"]) for s in content_pages)
    x_max = max(int(s["x_max"]) for s in content_pages)
    excluded_banners: list[int] = []

    # Guard against wide first/last scanlation banners masking uniform pillarboxed interior story pages.
    if len(content_pages) >= 5:
        first_num = 1
        last_num = doc.page_count
        interior = [s for s in content_pages if s["page_number"] not in (first_num, last_num)]
        if len(interior) >= 3:
            int_x_min = min(int(s["x_min"]) for s in interior)
            int_x_max = max(int(s["x_max"]) for s in interior)
            int_margin_ratio = (int_x_min + (dominant_width - int_x_max)) / float(dominant_width)
            if int_margin_ratio > min_margin_ratio and (x_min < int_x_min or x_max > int_x_max):
                kept_for_bounds: list[dict] = list(interior)
                for boundary in [s for s in content_pages if s["page_number"] in (first_num, last_num)]:
                    if int(boundary["x_min"]) >= int_x_min and int(boundary["x_max"]) <= int_x_max:
                        kept_for_bounds.append(boundary)
                        continue
                    is_first = boundary["page_number"] == first_num
                    if _is_boundary_banner_outlier(
                        doc.load_page(boundary["page_number"] - 1),
                        matrix,
                        int_x_min,
                        int_x_max,
                        white_threshold,
                        is_first=is_first,
                        int_margin_ratio=int_margin_ratio,
                        interior_count=len(interior),
                    ):
                        excluded_banners.append(boundary["page_number"])
                    else:
                        kept_for_bounds.append(boundary)
                x_min = min(int(s["x_min"]) for s in kept_for_bounds)
                x_max = max(int(s["x_max"]) for s in kept_for_bounds)

    margin_px = x_min + (dominant_width - x_max)
    margin_ratio = margin_px / float(dominant_width)
    trimmed_width = x_max - x_min

    if margin_ratio <= min_margin_ratio or trimmed_width < 64:
        return {
            "applied": False,
            "reason": "below_min_margin_ratio" if margin_ratio <= min_margin_ratio else "trimmed_width_too_small",
            "original_width": dominant_width,
            "trimmed_width": dominant_width,
            "x_min": 0,
            "x_max": dominant_width,
            "margin_ratio": round(margin_ratio, 4),
            "excluded_banner_pages": excluded_banners,
        }

    return {
        "applied": True,
        "reason": "uniform_white_margins",
        "original_width": dominant_width,
        "trimmed_width": trimmed_width,
        "x_min": x_min,
        "x_max": x_max,
        "margin_ratio": round(margin_ratio, 4),
        "excluded_banner_pages": excluded_banners,
    }


def extract_pdf(
    pdf_path: Path,
    out_dir: Path,
    dpi: int = 200,
    thumb_width: int = 600,
    thumb_quality: int = 78,
    white_threshold: int = 245,
    min_margin_ratio: float = 0.04,
    auto_trim: bool = True,
) -> dict:
    """Render every PDF page to PNG (with optional global horizontal trim) and create compact JPEG thumbnails."""
    if not pdf_path.is_file():
        raise FileNotFoundError(f"PDF file not found: {pdf_path}")
    if dpi < 72 or dpi > 600:
        raise ValueError(f"dpi must be between 72 and 600, got {dpi}")
    if thumb_width < 64:
        raise ValueError(f"thumb_width must be >= 64, got {thumb_width}")
    if white_threshold < 1 or white_threshold > 255:
        raise ValueError(f"white_threshold must be between 1 and 255, got {white_threshold}")
    if min_margin_ratio < 0.0 or min_margin_ratio >= 0.9:
        raise ValueError(f"min_margin_ratio must be in [0.0, 0.9), got {min_margin_ratio}")

    pages_dir = out_dir / "pages"
    thumbs_dir = pages_dir / "thumbs"
    pages_dir.mkdir(parents=True, exist_ok=True)
    thumbs_dir.mkdir(parents=True, exist_ok=True)

    zoom = dpi / 72.0
    matrix = fitz.Matrix(zoom, zoom)
    pages_meta: list[dict] = []

    with guarded_image_job("extract_pdf"):
        with fitz.open(pdf_path) as doc:
            if doc.page_count == 0:
                raise ValueError(f"PDF has 0 pages: {pdf_path}")

            if auto_trim:
                trim_info = _compute_global_horizontal_trim(
                    doc,
                    matrix,
                    white_threshold=white_threshold,
                    min_margin_ratio=min_margin_ratio,
                )
            else:
                first_pix = doc.load_page(0).get_pixmap(matrix=matrix, colorspace=fitz.csGRAY, alpha=False)
                trim_info = {
                    "applied": False,
                    "reason": "disabled",
                    "original_width": first_pix.width,
                    "trimmed_width": first_pix.width,
                    "x_min": 0,
                    "x_max": first_pix.width,
                    "margin_ratio": 0.0,
                    "excluded_banner_pages": [],
                }
                first_pix = None

            trimmed_count = 0
            for idx in range(doc.page_count):
                page_num = idx + 1
                page = doc.load_page(idx)
                pix = page.get_pixmap(matrix=matrix, alpha=False)
                img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                pix_w = pix.width
                pix = None

                if trim_info["applied"] and pix_w == trim_info["original_width"]:
                    cropped = img.crop((trim_info["x_min"], 0, trim_info["x_max"], img.height))
                    img.close()
                    img = cropped
                    trimmed_count += 1

                page_rel = f"pages/page_{page_num:04d}.png"
                page_file = out_dir / page_rel
                img.save(page_file, format="PNG")

                # Build compact thumbnail for low-token vision inspection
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
                        "width": img.width,
                        "height": img.height,
                        "thumb_width": thumb.width,
                        "thumb_height": thumb.height,
                    }
                )
                if thumb is not img:
                    thumb.close()
                img.close()
                if page_num % 25 == 0:
                    gc.collect()

            trim_info["trimmed_pages"] = trimmed_count
            if trim_info["applied"]:
                banner_note = (
                    f", excluded banner pages={trim_info['excluded_banner_pages']}"
                    if trim_info["excluded_banner_pages"]
                    else ""
                )
                trim_msg = (
                    f"Auto-trim: width {trim_info['original_width']}px -> {trim_info['trimmed_width']}px "
                    f"[x_min={trim_info['x_min']}, x_max={trim_info['x_max']}] "
                    f"(margin={trim_info['margin_ratio'] * 100:.1f}%, applied to {trimmed_count}/{len(pages_meta)} pages{banner_note})"
                )
            else:
                trim_msg = (
                    f"Auto-trim: skipped (original width={trim_info['original_width']}px, "
                    f"margin={trim_info['margin_ratio'] * 100:.1f}%, reason={trim_info['reason']})"
                )
            trim_info["summary"] = trim_msg

    meta = {
        "schema_version": 1,
        "source_pdf": str(pdf_path),
        "page_count": len(pages_meta),
        "dpi": dpi,
        "thumb_max_width": thumb_width,
        "horizontal_trim": trim_info,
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
    parser.add_argument(
        "--white-threshold",
        type=int,
        default=245,
        help="Luminance threshold [1-255] for uniform white side-margin auto-trim (default: 245).",
    )
    parser.add_argument(
        "--min-margin-ratio",
        type=float,
        default=0.04,
        help="Minimum combined left+right white margin fraction to trigger trim (default: 0.04).",
    )
    parser.add_argument(
        "--no-trim",
        action="store_true",
        help="Disable global horizontal white-margin auto-trim.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full JSON metadata to stdout instead of compact summary.",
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
            white_threshold=args.white_threshold,
            min_margin_ratio=args.min_margin_ratio,
            auto_trim=not args.no_trim,
        )
    except (FileNotFoundError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    trim_summary = (meta.get("horizontal_trim") or {}).get("summary", "")
    summary = [f"OK: Extracted {meta['page_count']} pages from {args.pdf} into {args.out_dir}"]
    if trim_summary:
        summary.append(trim_summary)
    emit_cli_result(args.out_dir, "extract_pdf", meta, summary, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
