"""Crop detected panels, deduplicate overlap boxes, render 16:9 Queen Manga frames, and validate panels.json."""

from __future__ import annotations

import argparse
import json
import math
import subprocess
import sys
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import CANVAS_HEIGHT, CANVAS_WIDTH, MAX_UPSCALE, PanelsManifest  # noqa: E402

# Phase 1 visual-style-guide.md backdrop & framing constants
BACKDROP_WIDTH = 480
BACKDROP_BOX = (2304, 1296)  # 120% cover of 1920x1080
CSS_BLUR_PX = 40.0
BACKDROP_BRIGHTNESS = 0.40
BACKDROP_SATURATE = 1.20
BASE_BG_COLOR = (11, 11, 16)  # #0b0b10
SAFE_MARGIN = 0.06  # 6% viewport padding


def _build_vignette_mask(width: int, height: int, corner_darkness: float = 0.18) -> Image.Image:
    """Create a subtle radial vignette alpha mask for the 16:9 backdrop."""
    # Generate at 1/8 scale and upscale smoothly for speed.
    sw, sh = max(1, width // 8), max(1, height // 8)
    mask = Image.new("L", (sw, sh), 0)
    cx, cy = (sw - 1) / 2.0, (sh - 1) / 2.0
    max_r = math.hypot(cx, cy) or 1.0
    px = mask.load()
    for y in range(sh):
        for x in range(sw):
            r = math.hypot(x - cx, y - cy) / max_r
            alpha = int(round(255 * corner_darkness * max(0.0, (r - 0.35) / 0.65) ** 1.6))
            px[x, y] = max(0, min(255, alpha))
    return mask.resize((width, height), Image.Resampling.BILINEAR)


_VIGNETTE_MASK = _build_vignette_mask(CANVAS_WIDTH, CANVAS_HEIGHT)


def render_queen_manga_16x9(panel_img: Image.Image) -> Image.Image:
    """Compose a single panel onto a 1920x1080 blurred/darkened backdrop (Phase 1 spec)."""
    src = panel_img.convert("RGB")
    pw, ph = src.size

    # 1. Pre-blurred 480px-wide backdrop scaled to 120% cover box (2304x1296)
    small_h = max(1, round(ph * BACKDROP_WIDTH / pw))
    small = src.resize((BACKDROP_WIDTH, small_h), Image.Resampling.LANCZOS)
    cover_scale = max(BACKDROP_BOX[0] / small.width, BACKDROP_BOX[1] / small.height)
    blurred = small.filter(ImageFilter.GaussianBlur(radius=CSS_BLUR_PX / cover_scale))
    blurred = ImageEnhance.Color(blurred).enhance(BACKDROP_SATURATE)
    blurred = ImageEnhance.Brightness(blurred).enhance(BACKDROP_BRIGHTNESS)

    canvas_scale = max(CANVAS_WIDTH / blurred.width, CANVAS_HEIGHT / blurred.height)
    bg_w = max(CANVAS_WIDTH, round(blurred.width * canvas_scale))
    bg_h = max(CANVAS_HEIGHT, round(blurred.height * canvas_scale))
    bg_resized = blurred.resize((bg_w, bg_h), Image.Resampling.LANCZOS)
    left = (bg_w - CANVAS_WIDTH) // 2
    top = (bg_h - CANVAS_HEIGHT) // 2
    canvas = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), BASE_BG_COLOR)
    canvas.paste(bg_resized.crop((left, top, left + CANVAS_WIDTH, top + CANVAS_HEIGHT)), (0, 0))

    # Subtle radial corner vignette so the centered panel pops off the sidebars
    dark_layer = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0))
    canvas = Image.composite(dark_layer, canvas, _VIGNETTE_MASK)

    # 2. Foreground fitContain with 6% viewport padding and MAX_UPSCALE = 2.0 guard
    usable_w = CANVAS_WIDTH * (1.0 - 2.0 * SAFE_MARGIN)
    usable_h = CANVAS_HEIGHT * (1.0 - 2.0 * SAFE_MARGIN)
    fg_scale = min(usable_w / pw, usable_h / ph, MAX_UPSCALE)
    fg_w = max(1, round(pw * fg_scale))
    fg_h = max(1, round(ph * fg_scale))
    fg = src.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

    fx = (CANVAS_WIDTH - fg_w) // 2
    fy = (CANVAS_HEIGHT - fg_h) // 2

    # Soft drop shadow behind foreground panel
    pad = 24
    shadow_layer = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(shadow_layer)
    draw.rectangle(
        [fx + 2, fy + 8, fx + fg_w + 2, fy + fg_h + 8],
        fill=(0, 0, 0, 145),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=pad / 2))

    canvas_rgba = canvas.convert("RGBA")
    canvas_rgba.alpha_composite(shadow_layer)
    canvas_rgba.paste(fg, (fx, fy))
    return canvas_rgba.convert("RGB")


def _extract_chunk_detections(det_data: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    """Normalize detections.json into {chunk_id: [{"bbox": [y1,x1,y2,x2], "ocr_text": str}]}."""
    by_chunk: dict[str, list[dict[str, Any]]] = {}

    if "chunks" in det_data and isinstance(det_data["chunks"], list):
        items = det_data["chunks"]
        for entry in items:
            cid = entry["chunk_id"]
            raw_list = entry.get("boxes", entry.get("panels", []))
            by_chunk[cid] = _normalize_box_list(raw_list)
    elif isinstance(det_data, dict):
        for cid, raw_list in det_data.items():
            if isinstance(raw_list, list):
                by_chunk[cid] = _normalize_box_list(raw_list)
    return by_chunk


def _normalize_box_list(raw_list: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if isinstance(item, (list, tuple)) and len(item) == 4:
            out.append({"bbox": [int(round(v)) for v in item], "ocr_text": ""})
        elif isinstance(item, dict) and "bbox" in item:
            out.append(
                {
                    "bbox": [int(round(v)) for v in item["bbox"]],
                    "ocr_text": str(item.get("ocr_text", "")),
                }
            )
    return out


def _box_metrics(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> tuple[float, float]:
    """Return (IoU, max_containment) between two (x1, y1, x2, y2) boxes."""
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    if ix2 <= ix1 or iy2 <= iy1:
        return 0.0, 0.0
    inter = (ix2 - ix1) * (iy2 - iy1)
    area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
    area_b = max(1, (bx2 - bx1) * (by2 - by1))
    iou = inter / (area_a + area_b - inter)
    containment = inter / min(area_a, area_b)
    return iou, containment


def _deduplicate_candidates(
    candidates: list[dict[str, Any]],
    iou_threshold: float,
    containment_threshold: float,
) -> list[dict[str, Any]]:
    """Keep the unclipped, largest box among overlapping chunk-boundary duplicates."""
    ordered = sorted(
        candidates,
        key=lambda c: (not c["clipped"], c["area"]),
        reverse=True,
    )
    kept: list[dict[str, Any]] = []
    for cand in ordered:
        dup = False
        for existing in kept:
            if cand.get("page_scope") != existing.get("page_scope"):
                continue
            iou, containment = _box_metrics(cand["global_xyxy"], existing["global_xyxy"])
            if iou >= iou_threshold or containment >= containment_threshold:
                dup = True
                if not existing["ocr_text"] and cand["ocr_text"]:
                    existing["ocr_text"] = cand["ocr_text"]
                break
        if not dup:
            kept.append(cand)
    return kept


def _sort_reading_order(panels: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    if mode == "manhwa":
        # Top-to-bottom, with minor horizontal tie-breaking for side-by-side panels.
        return sorted(panels, key=lambda c: (round(c["global_xyxy"][1] / 25), c["global_xyxy"][0]))

    # Manga: page ascending, then row-by-row top-to-bottom, right-to-left within a row.
    by_page: dict[int, list[dict[str, Any]]] = {}
    for p in panels:
        by_page.setdefault(int(p["chunk_or_page"]), []).append(p)

    sorted_all: list[dict[str, Any]] = []
    for page_num in sorted(by_page.keys()):
        items = sorted(by_page[page_num], key=lambda c: c["global_xyxy"][1])
        rows: list[list[dict[str, Any]]] = []
        for item in items:
            _, y1, _, y2 = item["global_xyxy"]
            placed = False
            for row in rows:
                ry1 = min(r["global_xyxy"][1] for r in row)
                ry2 = max(r["global_xyxy"][3] for r in row)
                v_overlap = max(0, min(y2, ry2) - max(y1, ry1))
                min_h = max(1, min(y2 - y1, ry2 - ry1))
                if v_overlap / min_h >= 0.35:
                    row.append(item)
                    placed = True
                    break
            if not placed:
                rows.append([item])
        for row in rows:
            row.sort(key=lambda c: -((c["global_xyxy"][0] + c["global_xyxy"][2]) / 2.0))
            sorted_all.extend(row)
    return sorted_all


def _owning_page(gy1: int, gy2: int, page_spans: list[dict[str, Any]]) -> int:
    """Return the source page_number with the largest vertical overlap with [gy1, gy2]."""
    best_page = int(page_spans[0]["page_number"])
    best_overlap = -1
    for span in page_spans:
        overlap = min(gy2, int(span["y_end"])) - max(gy1, int(span["y_start"]))
        if overlap > best_overlap:
            best_overlap = overlap
            best_page = int(span["page_number"])
    return best_page


def crop_and_prep(
    work_dir: Path,
    detections_path: Path,
    chapter_number: int = 1,
    series_slug: str = "",
    title: str = "",
    source_pdf: str = "",
    iou_threshold: float = 0.45,
    containment_threshold: float = 0.75,
) -> dict[str, Any]:
    """Map chunk detections, deduplicate overlaps, crop raw & 16:9 frames, and validate panels.json."""
    chunks_meta_path = work_dir / "chunks_meta.json"
    if not chunks_meta_path.is_file():
        raise FileNotFoundError(f"chunks_meta.json not found in {work_dir}; run stitch_and_chunk.py first")
    if not detections_path.is_file():
        raise FileNotFoundError(f"detections.json not found: {detections_path}")

    chunks_meta = json.loads(chunks_meta_path.read_text(encoding="utf-8"))
    det_raw = json.loads(detections_path.read_text(encoding="utf-8"))
    det_by_chunk = _extract_chunk_detections(det_raw)

    mode = chunks_meta["mode"]
    chunk_list = chunks_meta["chunks"]
    num_chunks = len(chunk_list)
    page_spans = chunks_meta["page_spans"]

    candidates: list[dict[str, Any]] = []
    for chunk in chunk_list:
        cid = chunk["chunk_id"]
        c_idx = int(chunk["index"])
        cw = int(chunk["width"])
        ch = int(chunk["height"])
        y_off = int(chunk["y_offset"])
        boxes = det_by_chunk.get(cid, [])

        for item in boxes:
            y_min, x_min, y_max, x_max = item["bbox"]
            y_min_c = max(0, min(999, y_min))
            x_min_c = max(0, min(999, x_min))
            y_max_c = max(y_min_c + 1, min(1000, y_max))
            x_max_c = max(x_min_c + 1, min(1000, x_max))

            lx1 = max(0, min(cw - 1, round(x_min_c / 1000.0 * cw)))
            lx2 = max(lx1 + 1, min(cw, round(x_max_c / 1000.0 * cw)))
            ly1 = max(0, min(ch - 1, round(y_min_c / 1000.0 * ch)))
            ly2 = max(ly1 + 1, min(ch, round(y_max_c / 1000.0 * ch)))

            clipped = False
            if mode == "manhwa":
                if c_idx > 1 and y_min_c <= 10:
                    clipped = True
                if c_idx < num_chunks and y_max_c >= 990:
                    clipped = True

            gx1, gy1, gx2, gy2 = lx1, y_off + ly1, lx2, y_off + ly2
            page_num = (
                int(chunk["page_number"])
                if mode == "manga"
                else _owning_page(gy1, gy2, page_spans)
            )
            candidates.append(
                {
                    "chunk": chunk,
                    "local_xyxy": (lx1, ly1, lx2, ly2),
                    "global_xyxy": (gx1, gy1, gx2, gy2),
                    "area": (gx2 - gx1) * (gy2 - gy1),
                    "clipped": clipped,
                    "page_scope": "strip" if mode == "manhwa" else f"page_{page_num}",
                    "chunk_or_page": page_num,
                    "ocr_text": item["ocr_text"],
                }
            )

    if not candidates:
        raise ValueError("No valid panel detections found in detections.json")

    deduped = _deduplicate_candidates(candidates, iou_threshold, containment_threshold)
    ordered = _sort_reading_order(deduped, mode)

    raw_dir = work_dir / "panels_raw"
    framed_dir = work_dir / "panels_16x9"
    raw_dir.mkdir(parents=True, exist_ok=True)
    framed_dir.mkdir(parents=True, exist_ok=True)
    for old in list(raw_dir.glob("p_*.png")) + list(framed_dir.glob("p_*.png")):
        old.unlink()

    chunk_images: dict[str, Image.Image] = {}
    manifest_panels: list[dict[str, Any]] = []
    try:
        for order_idx, cand in enumerate(ordered, start=1):
            chunk = cand["chunk"]
            cid = chunk["chunk_id"]
            if cid not in chunk_images:
                chunk_images[cid] = Image.open(work_dir / chunk["image_path"]).convert("RGB")
            c_img = chunk_images[cid]

            lx1, ly1, lx2, ly2 = cand["local_xyxy"]
            panel_crop = c_img.crop((lx1, ly1, lx2, ly2))

            pid = f"p_{order_idx:04d}"
            raw_rel = f"panels_raw/{pid}.png"
            framed_rel = f"panels_16x9/{pid}.png"
            panel_crop.save(work_dir / raw_rel, format="PNG")

            framed_img = render_queen_manga_16x9(panel_crop)
            framed_img.save(work_dir / framed_rel, format="PNG")

            gx1, gy1, gx2, gy2 = cand["global_xyxy"]
            if mode == "manhwa":
                ref_w = int(chunks_meta["strip_width"])
                ref_h = int(chunks_meta["strip_height"])
            else:
                ref_w = int(chunk["width"])
                ref_h = int(chunk["height"])

            ny1 = max(0, min(999, round(gy1 / ref_h * 1000)))
            nx1 = max(0, min(999, round(gx1 / ref_w * 1000)))
            ny2 = max(ny1 + 1, min(1000, round(gy2 / ref_h * 1000)))
            nx2 = max(nx1 + 1, min(1000, round(gx2 / ref_w * 1000)))

            manifest_panels.append(
                {
                    "panel_id": pid,
                    "order": order_idx,
                    "chunk_or_page": cand["chunk_or_page"],
                    "bbox": [ny1, nx1, ny2, nx2],
                    "image_path": framed_rel,
                    "source_size": [panel_crop.width, panel_crop.height],
                    "ocr_text": cand["ocr_text"],
                }
            )
    finally:
        for img in chunk_images.values():
            img.close()

    manifest = {
        "schema_version": 1,
        "series_slug": series_slug,
        "chapter_number": chapter_number,
        "chapter_id": f"ch_{chapter_number:04d}",
        "title": title,
        "layout": "strip" if mode == "manhwa" else "page",
        "source_pdf": source_pdf or chunks_meta.get("source_pdf", ""),
        "dropped_pages": chunks_meta.get("dropped_pages", []),
        "panels": manifest_panels,
    }

    PanelsManifest.model_validate(manifest)
    panels_json_path = work_dir / "panels.json"
    panels_json_path.write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )

    val = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_DIR / "validate_stage.py"),
            "--stage",
            "panels",
            "--file",
            str(panels_json_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if val.returncode != 0:
        raise RuntimeError(f"validate_stage.py failed on {panels_json_path}: {val.stderr or val.stdout}")

    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crop_and_prep_16x9.py",
        description="Deduplicate chunk detections, crop panels, render 1920x1080 Queen Manga frames, and write panels.json.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory containing chunks_meta.json.")
    parser.add_argument("--detections", required=True, type=Path, help="JSON file with per-chunk panel bounding boxes.")
    parser.add_argument("--chapter-number", type=int, default=1, help="Chapter number (default: 1).")
    parser.add_argument("--series-slug", default="", help="Optional series slug.")
    parser.add_argument("--title", default="", help="Optional chapter title.")
    parser.add_argument("--source-pdf", default="", help="Optional source PDF path override.")
    parser.add_argument("--iou-threshold", type=float, default=0.45, help="Overlap NMS IoU threshold (default: 0.45).")
    parser.add_argument(
        "--containment-threshold",
        type=float,
        default=0.75,
        help="Overlap NMS containment threshold (default: 0.75).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        manifest = crop_and_prep(
            args.work_dir,
            args.detections,
            chapter_number=args.chapter_number,
            series_slug=args.series_slug,
            title=args.title,
            source_pdf=args.source_pdf,
            iou_threshold=args.iou_threshold,
            containment_threshold=args.containment_threshold,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(f"OK: Cropped and framed {len(manifest['panels'])} panels into {args.work_dir / 'panels.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
