#!/usr/bin/env python3
"""Crop detected panels with seam-aware overlap union, preserve gutter texts, output raw panels, and validate."""

from __future__ import annotations

import argparse
import difflib
import json
import math
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import CANVAS_HEIGHT, CANVAS_WIDTH, MAX_UPSCALE, PanelsManifest  # noqa: E402

# Optional 16:9 Queen Manga static debug framing constants (Step 6 renders dynamically by default)
BACKDROP_WIDTH = 480
BACKDROP_BOX = (2304, 1296)
CSS_BLUR_PX = 40.0
BACKDROP_BRIGHTNESS = 0.40
BACKDROP_SATURATE = 1.20
BASE_BG_COLOR = (11, 11, 16)
SAFE_MARGIN = 0.06
MIN_PANEL_DIM_PX = 48


def _build_vignette_mask(width: int, height: int, corner_darkness: float = 0.18) -> Image.Image:
    """Create a subtle radial vignette alpha mask for optional 16:9 preview framing."""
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
    """Optional debug helper: compose a panel onto a 1920x1080 blurred/darkened backdrop."""
    src = panel_img.convert("RGB")
    pw, ph = src.size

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

    dark_layer = Image.new("RGB", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0))
    canvas = Image.composite(dark_layer, canvas, _VIGNETTE_MASK)

    usable_w = CANVAS_WIDTH * (1.0 - 2.0 * SAFE_MARGIN)
    usable_h = CANVAS_HEIGHT * (1.0 - 2.0 * SAFE_MARGIN)
    fg_scale = min(usable_w / pw, usable_h / ph, MAX_UPSCALE)
    fg_w = max(1, round(pw * fg_scale))
    fg_h = max(1, round(ph * fg_scale))
    fg = src.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

    fx = (CANVAS_WIDTH - fg_w) // 2
    fy = (CANVAS_HEIGHT - fg_h) // 2

    shadow_layer = Image.new("RGBA", (CANVAS_WIDTH, CANVAS_HEIGHT), (0, 0, 0, 0))
    draw = ImageDraw.Draw(shadow_layer)
    draw.rectangle([fx + 2, fy + 8, fx + fg_w + 2, fy + fg_h + 8], fill=(0, 0, 0, 145))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=12))

    canvas_rgba = canvas.convert("RGBA")
    canvas_rgba.alpha_composite(shadow_layer)
    canvas_rgba.paste(fg, (fx, fy))
    return canvas_rgba.convert("RGB")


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


def _normalize_gutter_list(raw_list: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw_list:
        if isinstance(item, dict) and "text" in item and "y_center" in item:
            text = str(item["text"]).strip()
            if text:
                out.append({"y_center": int(round(item["y_center"])), "text": text})
    return out


def _extract_chunk_detections(
    det_data: dict[str, Any],
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Normalize detections.json into per-chunk panels and gutter_texts."""
    panels_by_chunk: dict[str, list[dict[str, Any]]] = {}
    gutters_by_chunk: dict[str, list[dict[str, Any]]] = {}

    if "chunks" in det_data and isinstance(det_data["chunks"], list):
        for entry in det_data["chunks"]:
            cid = entry["chunk_id"]
            raw_panels = entry.get("panels", entry.get("boxes", []))
            panels_by_chunk[cid] = _normalize_box_list(raw_panels)
            gutters_by_chunk[cid] = _normalize_gutter_list(entry.get("gutter_texts", []))
    elif isinstance(det_data, dict):
        for cid, raw_list in det_data.items():
            if isinstance(raw_list, list):
                panels_by_chunk[cid] = _normalize_box_list(raw_list)
                gutters_by_chunk[cid] = []
    return panels_by_chunk, gutters_by_chunk


def _trim_fade_y_bounds(
    chunk_img: Image.Image,
    lx1: int,
    ly1: int,
    lx2: int,
    ly2: int,
    y_offset: int,
) -> tuple[int, int]:
    """Trim uniform solid white/black fade margins for vertical overlap calculation."""
    crop = chunk_img.crop((lx1, ly1, lx2, ly2))
    arr = np.asarray(crop, dtype=np.uint8)
    if arr.size == 0 or arr.shape[0] < 8:
        return y_offset + ly1, y_offset + ly2

    row_mean = arr.mean(axis=(1, 2))
    row_std = arr.std(axis=(1, 2))
    is_solid_fade = (row_std < 8.0) & ((row_mean >= 242.0) | (row_mean <= 18.0))
    non_fade = np.flatnonzero(~is_solid_fade)
    if len(non_fade) == 0:
        return y_offset + ly1, y_offset + ly2

    ty1 = int(non_fade[0])
    ty2 = int(non_fade[-1]) + 1
    # Guard: keep at least 25% of original height if mostly fade
    orig_h = ly2 - ly1
    if (ty2 - ty1) < max(8, round(orig_h * 0.25)):
        return y_offset + ly1, y_offset + ly2
    return y_offset + ly1 + ty1, y_offset + ly1 + ty2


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


def _merge_two_candidates(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any] | None:
    """Determine if two candidates overlap/seam-clip and return their merged/winning candidate, else None."""
    if a.get("page_scope") != b.get("page_scope"):
        return None

    ax1, ay1, ax2, ay2 = a["global_xyxy"]
    bx1, by1, bx2, by2 = b["global_xyxy"]
    iou, containment = _box_metrics(a["global_xyxy"], b["global_xyxy"])

    # Horizontal overlap check
    ix1, ix2 = max(ax1, bx1), min(ax2, bx2)
    x_overlap = max(0, ix2 - ix1)
    min_w = max(1, min(ax2 - ax1, bx2 - bx1))
    x_ratio = x_overlap / min_w

    # Vertical overlap on fade-trimmed spans
    aty1, aty2 = a["trim_y_span"]
    bty1, bty2 = b["trim_y_span"]
    v_overlap_trim = max(0, min(aty2, bty2) - max(aty1, bty1))
    min_trim_h = max(1, min(aty2 - aty1, bty2 - bty1))
    v_ratio_trim = v_overlap_trim / min_trim_h

    seam_overlap = (a["is_edge_clipped"] or b["is_edge_clipped"]) and v_ratio_trim >= 0.25 and x_ratio >= 0.40
    # Also test IoU/containment on fade-trimmed boxes
    trim_iou, trim_contain = _box_metrics((ax1, aty1, ax2, aty2), (bx1, bty1, bx2, bty2))

    if not (iou >= a["_iou_thresh"] or containment >= a["_contain_thresh"] or trim_iou >= a["_iou_thresh"] or trim_contain >= a["_contain_thresh"] or seam_overlap):
        return None

    ocr = a["ocr_text"] or b["ocr_text"]

    # Case 1: One is unclipped and the other is edge-clipped
    if a["is_edge_clipped"] != b["is_edge_clipped"]:
        unclipped, clipped = (b, a) if a["is_edge_clipped"] else (a, b)
        u_ty1, u_ty2 = unclipped["trim_y_span"]
        c_ty1, c_ty2 = clipped["trim_y_span"]
        extends_above = u_ty1 - c_ty1 > 40
        extends_below = c_ty2 - u_ty2 > 40
        if not extends_above and not extends_below:
            res = dict(unclipped)
            res["ocr_text"] = ocr
            return res

    # Case 2: Both unclipped and redundant -> keep larger
    if not a["is_edge_clipped"] and not b["is_edge_clipped"]:
        winner = a if a["area"] >= b["area"] else b
        res = dict(winner)
        res["ocr_text"] = ocr
        return res

    # Case 3: Clipped box extends meaningfully beyond neighbor, OR two clipped halves -> union [y_min, y_max]!
    ux1 = min(ax1, bx1)
    uy1 = min(ay1, by1)
    ux2 = max(ax2, bx2)
    uy2 = max(ay2, by2)

    top_owner = a if ay1 <= by1 else b
    bot_owner = a if ay2 >= by2 else b
    top_clipped = top_owner.get("top_clipped", False)
    bot_clipped = bot_owner.get("bottom_clipped", False)

    return {
        **a,
        "global_xyxy": (ux1, uy1, ux2, uy2),
        "trim_y_span": (min(aty1, bty1), max(aty2, bty2)),
        "area": (ux2 - ux1) * (uy2 - uy1),
        "top_clipped": top_clipped,
        "bottom_clipped": bot_clipped,
        "is_edge_clipped": top_clipped or bot_clipped,
        "ocr_text": ocr,
    }


def _deduplicate_and_union_candidates(
    candidates: list[dict[str, Any]],
    iou_threshold: float,
    containment_threshold: float,
) -> tuple[list[dict[str, Any]], int]:
    """Iteratively merge/dedup overlapping detections with seam-aware overlap union."""
    items = [{**c, "_iou_thresh": iou_threshold, "_contain_thresh": containment_threshold} for c in candidates]
    merges = 0
    changed = True
    while changed:
        changed = False
        items.sort(key=lambda c: (not c["is_edge_clipped"], c["area"]), reverse=True)
        next_items: list[dict[str, Any]] = []
        consumed = [False] * len(items)
        for i in range(len(items)):
            if consumed[i]:
                continue
            current = items[i]
            for j in range(i + 1, len(items)):
                if consumed[j]:
                    continue
                merged = _merge_two_candidates(current, items[j])
                if merged is not None:
                    current = merged
                    consumed[j] = True
                    merges += 1
                    changed = True
            next_items.append(current)
        items = next_items
    return items, merges


def _sort_reading_order(panels: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    if mode == "manhwa":
        return sorted(panels, key=lambda c: (round(c["global_xyxy"][1] / 25), c["global_xyxy"][0]))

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


def _crop_global_box(
    global_xyxy: tuple[int, int, int, int],
    mode: str,
    chunk_list: list[dict[str, Any]],
    chunk_images: dict[str, Image.Image],
    work_dir: Path,
    fallback_chunk: dict[str, Any],
) -> Image.Image:
    """Crop a global box cleanly, stitching across chunks if a unioned box spans >1 chunk."""
    gx1, gy1, gx2, gy2 = global_xyxy

    def _get_chunk_img(chunk: dict[str, Any]) -> Image.Image:
        cid = chunk["chunk_id"]
        if cid not in chunk_images:
            chunk_images[cid] = Image.open(work_dir / chunk["image_path"]).convert("RGB")
        return chunk_images[cid]

    if mode == "manga":
        c_img = _get_chunk_img(fallback_chunk)
        return c_img.crop((gx1, gy1, gx2, gy2))

    # Fast path: single chunk completely encloses [gy1, gy2]
    for c in chunk_list:
        cy0 = int(c["y_offset"])
        cy1 = cy0 + int(c["height"])
        if cy0 <= gy1 and gy2 <= cy1:
            c_img = _get_chunk_img(c)
            return c_img.crop((gx1, gy1 - cy0, gx2, gy2 - cy0))

    # Multi-chunk stitch path for >chunk_height unioned splashes
    out = Image.new("RGB", (gx2 - gx1, gy2 - gy1))
    for c in sorted(chunk_list, key=lambda x: int(x["y_offset"])):
        cy0 = int(c["y_offset"])
        cy1 = cy0 + int(c["height"])
        band_y0 = max(gy1, cy0)
        band_y1 = min(gy2, cy1)
        if band_y1 <= band_y0:
            continue
        c_img = _get_chunk_img(c)
        band = c_img.crop((gx1, band_y0 - cy0, gx2, band_y1 - cy0))
        out.paste(band, (0, band_y0 - gy1))
    return out


def _norm_text(s: str) -> str:
    return re.sub(r"[^a-z0-9\s]", "", re.sub(r"\s+", " ", s.strip().lower()))


def _dedup_and_attach_gutters(
    gutter_items: list[dict[str, Any]],
    ordered_panels: list[dict[str, Any]],
    mode: str,
) -> int:
    """Deduplicate overlap-zone gutter texts and attach them chronologically to nearest panels."""
    if not gutter_items or not ordered_panels:
        return 0

    sorted_g = sorted(gutter_items, key=lambda g: g["gy"])
    deduped: list[dict[str, Any]] = []
    for g in sorted_g:
        gnorm = _norm_text(g["text"])
        matched = False
        for existing in deduped:
            if g.get("page_scope") != existing.get("page_scope"):
                continue
            if abs(g["gy"] - existing["gy"]) <= 280:
                enorm = _norm_text(existing["text"])
                if not gnorm or not enorm:
                    continue
                ratio = difflib.SequenceMatcher(None, gnorm, enorm).ratio()
                if ratio >= 0.80 or gnorm in enorm or enorm in gnorm:
                    if len(g["text"]) > len(existing["text"]):
                        existing["text"] = g["text"]
                    matched = True
                    break
        if not matched:
            deduped.append(g)

    for p in ordered_panels:
        p["gutter_text_before"] = []
        p["gutter_text_after"] = []

    for g in deduped:
        gy = g["gy"]
        scope = g.get("page_scope")
        pool = [p for p in ordered_panels if p.get("page_scope") == scope] if mode == "manga" else ordered_panels
        if not pool:
            pool = ordered_panels

        def _dist(p: dict[str, Any]) -> int:
            py1, py2 = p["global_xyxy"][1], p["global_xyxy"][3]
            if gy < py1:
                return py1 - gy
            if gy > py2:
                return gy - py2
            return 0

        nearest = min(pool, key=_dist)
        py1, py2 = nearest["global_xyxy"][1], nearest["global_xyxy"][3]
        if gy <= py1 or (gy < (py1 + py2) / 2 and gy >= py1):
            nearest["gutter_text_before"].append(g["text"])
        else:
            nearest["gutter_text_after"].append(g["text"])

    return len(deduped)


def crop_and_prep(
    work_dir: Path,
    detections_path: Path,
    chapter_number: int = 1,
    series_slug: str = "",
    title: str = "",
    source_pdf: str = "",
    iou_threshold: float = 0.45,
    containment_threshold: float = 0.75,
    frame_16x9: bool = False,
) -> dict[str, Any]:
    """Map detections with seam overlap union, preserve gutter texts, crop raw panels, and validate."""
    chunks_meta_path = work_dir / "chunks_meta.json"
    if not chunks_meta_path.is_file():
        raise FileNotFoundError(f"chunks_meta.json not found in {work_dir}; run stitch_and_chunk.py first")
    if not detections_path.is_file():
        raise FileNotFoundError(f"detections.json not found: {detections_path}")

    chunks_meta = json.loads(chunks_meta_path.read_text(encoding="utf-8-sig"))
    det_raw = json.loads(detections_path.read_text(encoding="utf-8-sig"))
    panels_by_chunk, gutters_by_chunk = _extract_chunk_detections(det_raw)

    mode = chunks_meta["mode"]
    chunk_list = chunks_meta["chunks"]
    num_chunks = len(chunk_list)
    page_spans = chunks_meta["page_spans"]

    chunk_images: dict[str, Image.Image] = {}
    candidates: list[dict[str, Any]] = []
    gutter_items: list[dict[str, Any]] = []

    try:
        for chunk in chunk_list:
            cid = chunk["chunk_id"]
            c_idx = int(chunk["index"])
            cw = int(chunk["width"])
            ch = int(chunk["height"])
            y_off = int(chunk["y_offset"])

            boxes = panels_by_chunk.get(cid, [])
            if boxes and cid not in chunk_images:
                chunk_images[cid] = Image.open(work_dir / chunk["image_path"]).convert("RGB")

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

                if (lx2 - lx1) < MIN_PANEL_DIM_PX or (ly2 - ly1) < MIN_PANEL_DIM_PX:
                    continue

                top_clipped = mode == "manhwa" and c_idx > 1 and y_min_c <= 15
                bot_clipped = mode == "manhwa" and c_idx < num_chunks and y_max_c >= 985
                trim_span = (
                    _trim_fade_y_bounds(chunk_images[cid], lx1, ly1, lx2, ly2, y_off)
                    if mode == "manhwa"
                    else (y_off + ly1, y_off + ly2)
                )

                gx1, gy1, gx2, gy2 = lx1, y_off + ly1, lx2, y_off + ly2
                page_num = (
                    int(chunk["page_number"])
                    if mode == "manga"
                    else _owning_page(gy1, gy2, page_spans)
                )
                candidates.append(
                    {
                        "chunk": chunk,
                        "global_xyxy": (gx1, gy1, gx2, gy2),
                        "trim_y_span": trim_span,
                        "area": (gx2 - gx1) * (gy2 - gy1),
                        "top_clipped": top_clipped,
                        "bottom_clipped": bot_clipped,
                        "is_edge_clipped": top_clipped or bot_clipped,
                        "page_scope": "strip" if mode == "manhwa" else f"page_{page_num}",
                        "chunk_or_page": page_num,
                        "ocr_text": item["ocr_text"],
                    }
                )

            for g in gutters_by_chunk.get(cid, []):
                gy = y_off + round(max(0, min(1000, int(g["y_center"]))) / 1000.0 * ch)
                g_page = int(chunk["page_number"]) if mode == "manga" else _owning_page(gy, gy + 1, page_spans)
                gutter_items.append(
                    {
                        "gy": gy,
                        "text": g["text"],
                        "page_scope": "strip" if mode == "manhwa" else f"page_{g_page}",
                    }
                )

        if not candidates:
            raise ValueError("No valid panel detections found in detections.json")

        deduped, seam_merges = _deduplicate_and_union_candidates(
            candidates, iou_threshold, containment_threshold
        )
        ordered = _sort_reading_order(deduped, mode)
        for cand in ordered:
            if mode == "manhwa":
                cand["chunk_or_page"] = _owning_page(
                    cand["global_xyxy"][1], cand["global_xyxy"][3], page_spans
                )

        gutter_count = _dedup_and_attach_gutters(gutter_items, ordered, mode)

        panels_dir = work_dir / "panels"
        panels_dir.mkdir(parents=True, exist_ok=True)
        for old in panels_dir.glob("p_*.png"):
            old.unlink()

        if frame_16x9:
            framed_dir = work_dir / "panels_16x9"
            framed_dir.mkdir(parents=True, exist_ok=True)
            for old in framed_dir.glob("p_*.png"):
                old.unlink()

        manifest_panels: list[dict[str, Any]] = []
        for order_idx, cand in enumerate(ordered, start=1):
            gx1, gy1, gx2, gy2 = cand["global_xyxy"]
            panel_crop = _crop_global_box(
                (gx1, gy1, gx2, gy2),
                mode,
                chunk_list,
                chunk_images,
                work_dir,
                cand["chunk"],
            )

            pid = f"p_{order_idx:04d}"
            raw_rel = f"panels/{pid}.png"
            panel_crop.save(work_dir / raw_rel, format="PNG")

            if frame_16x9:
                framed_img = render_queen_manga_16x9(panel_crop)
                framed_img.save(work_dir / "panels_16x9" / f"{pid}.png", format="PNG")

            if mode == "manhwa":
                ref_w = int(chunks_meta["strip_width"])
                ref_h = int(chunks_meta["strip_height"])
            else:
                ref_w = int(cand["chunk"]["width"])
                ref_h = int(cand["chunk"]["height"])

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
                    "image_path": raw_rel,
                    "source_size": [panel_crop.width, panel_crop.height],
                    "ocr_text": cand["ocr_text"],
                    "gutter_text_before": cand.get("gutter_text_before", []),
                    "gutter_text_after": cand.get("gutter_text_after", []),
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

    manifest["_stats"] = {
        "raw_candidates": len(candidates),
        "seam_merges": seam_merges,
        "final_panels": len(manifest_panels),
        "gutter_texts_attached": gutter_count,
    }
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crop_and_prep_16x9.py",
        description="Deduplicate/union seam detections, preserve gutter texts, crop raw panels, and validate panels.json.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory containing chunks_meta.json.")
    parser.add_argument("--detections", required=True, type=Path, help="JSON file with per-chunk panel boxes and gutter_texts.")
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
    parser.add_argument(
        "--frame-16x9",
        action="store_true",
        help="Also render static 1920x1080 debug frames into panels_16x9/ (disabled by default; Step 6 renders dynamically).",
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
            frame_16x9=args.frame_16x9,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    st = manifest.get("_stats", {})
    print(
        f"OK: Cropped {len(manifest['panels'])} raw panels "
        f"(raw={st.get('raw_candidates')}, merges={st.get('seam_merges')}, "
        f"gutters={st.get('gutter_texts_attached')}) into {args.work_dir / 'panels.json'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
