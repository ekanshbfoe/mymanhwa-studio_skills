#!/usr/bin/env python3
"""Crop detected panels with seam-aware overlap union, preserve gutter texts, output raw panels, and validate."""

from __future__ import annotations

import argparse
from collections import OrderedDict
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

# Webtoon pages can be very tall strips
Image.MAX_IMAGE_PIXELS = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_log import emit_cli_result  # noqa: E402
from ram_guard import guarded_image_job  # noqa: E402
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


def _normalize_gutter_list(raw_list: list[Any], chunk_id: str = "") -> list[dict[str, Any]]:
    """Normalize gutter_texts entries accepting y_center, y, or bbox [y_min, x_min, y_max, x_max]."""
    out: list[dict[str, Any]] = []
    ctx = f" in {chunk_id}" if chunk_id else ""
    for idx, item in enumerate(raw_list):
        if not isinstance(item, dict) or "text" not in item:
            raise ValueError(f"Invalid gutter_texts[{idx}]{ctx}: expected dict with 'text', got {item!r}")
        text = str(item["text"]).strip()
        if not text:
            continue
        if item.get("y_center") is not None:
            y_val = float(item["y_center"])
        elif item.get("y") is not None:
            y_val = float(item["y"])
        elif isinstance(item.get("bbox"), (list, tuple)) and len(item["bbox"]) == 4:
            y_min, _, y_max, _ = item["bbox"]
            y_val = (float(y_min) + float(y_max)) / 2.0
        elif item.get("y_min") is not None and item.get("y_max") is not None:
            y_val = (float(item["y_min"]) + float(item["y_max"])) / 2.0
        else:
            raise ValueError(
                f"gutter_texts[{idx}]{ctx} ({text[:40]!r}) lacks usable vertical coordinate "
                "('y_center', 'y', or 'bbox')"
            )
        out.append({"y_center": int(round(y_val)), "text": text})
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
            gutters_by_chunk[cid] = _normalize_gutter_list(entry.get("gutter_texts", []), chunk_id=cid)
    elif isinstance(det_data, dict):
        for cid, raw_list in det_data.items():
            if isinstance(raw_list, list):
                panels_by_chunk[cid] = _normalize_box_list(raw_list)
                gutters_by_chunk[cid] = []
    return panels_by_chunk, gutters_by_chunk


def _shave_horizontal_edges(
    img: Image.Image,
    shave_px: int = 4,
    min_width: int = 160,
) -> tuple[Image.Image, int, int]:
    """Shave 3-4px off outer PDF render edges + any remaining uniform white side hairlines/pillars."""
    w, h = img.size
    if shave_px <= 0 or w < min_width:
        return img, 0, 0
    shave = min(shave_px, max(0, (w - MIN_PANEL_DIM_PX) // 2))
    if shave <= 0:
        return img, 0, 0
    cropped = img.crop((shave, 0, w - shave, h))
    extra_l = 0
    extra_r = 0

    arr = np.asarray(cropped, dtype=np.uint8)
    cw = arr.shape[1]
    if cw >= min_width:
        col_min = np.min(arr, axis=2)
        col_white_solid = (col_min >= 238).mean(axis=0)
        max_white_cols = max(16, int(cw * 0.04))
        while extra_l < max_white_cols and (cw - extra_l - extra_r) > MIN_PANEL_DIM_PX and col_white_solid[extra_l] >= 0.94:
            extra_l += 1
        while extra_r < max_white_cols and (cw - extra_l - extra_r) > MIN_PANEL_DIM_PX and col_white_solid[cw - 1 - extra_r] >= 0.94:
            extra_r += 1

        # Also trim up to 4 additional anti-aliased white hairline columns flanking an interior dark panel
        if (cw - extra_l - extra_r) >= min_width and float(arr[:, extra_l + 16 : cw - extra_r - 16, :].mean()) < 90.0:
            col_bright = (col_min >= 220).mean(axis=0)
            for _ in range(4):
                if extra_l + extra_r + 16 < cw and col_bright[extra_l] >= 0.65:
                    extra_l += 1
                else:
                    break
            for _ in range(4):
                if extra_l + extra_r + 16 < cw and col_bright[cw - 1 - extra_r] >= 0.65:
                    extra_r += 1
                else:
                    break

        if extra_l > 0 or extra_r > 0:
            cropped = cropped.crop((extra_l, 0, cw - extra_r, h))

    return cropped, shave + extra_l, shave + extra_r


# Fix #1: Universal pixel-edge snap & dead-void trim defaults
EDGE_SNAP_MAX_RATIO = 0.15
EDGE_SNAP_MAX_PX = 200
EDGE_SNAP_NEIGHBOR_GAP = 4
EDGE_SNAP_GUTTER_CONFIRM_PX = 4
EDGE_SNAP_DENSE_STD = 18.0
EDGE_SNAP_DENSE_EDGE_FRAC = 0.03
EDGE_SNAP_FADE_STD = 12.0
EDGE_SNAP_FADE_EDGE_FRAC = 0.015
EDGE_SNAP_FADE_CONFIRM_PX = 12


def _line_edge_frac(line_rgb: np.ndarray) -> float:
    """Fraction of adjacent pixels along a 1D RGB line (N, 3) with sharp color jump > 20."""
    if line_rgb.shape[0] < 2:
        return 0.0
    diff = np.abs(line_rgb[1:].astype(np.int16) - line_rgb[:-1].astype(np.int16)).max(axis=1)
    return float((diff > 20).mean())


def _is_uniform_gutter_line(line_rgb: np.ndarray) -> bool:
    """Return True if a 1D RGB row/column (N, 3) is uniform white, black, or near-constant solid gutter."""
    if line_rgb.size == 0:
        return True
    spatial_std = float(line_rgb.std(axis=0).max())
    mean = float(line_rgb.mean())
    if (np.min(line_rgb, axis=1) >= 240).mean() >= 0.975 or (spatial_std < 6.0 and mean >= 240.0):
        return True
    if (np.max(line_rgb, axis=1) <= 20).mean() >= 0.975 or (spatial_std < 6.0 and mean <= 20.0):
        return True
    if spatial_std < 2.5:
        spread = float((np.percentile(line_rgb, 98, axis=0) - np.percentile(line_rgb, 2, axis=0)).max())
        if spread <= 6.0:
            return True
    return False


def _is_dense_artwork_line(line_rgb: np.ndarray) -> bool:
    """Return True if a 1D RGB row/column (N, 3) contains dense non-uniform artwork (not soft fade/gutter)."""
    if line_rgb.size == 0 or _is_uniform_gutter_line(line_rgb):
        return False
    spatial_std = float(line_rgb.std(axis=0).max())
    edge_frac = _line_edge_frac(line_rgb)
    return spatial_std >= EDGE_SNAP_DENSE_STD or edge_frac >= EDGE_SNAP_DENSE_EDGE_FRAC


def _is_soft_fade_line(line_rgb: np.ndarray) -> bool:
    """Return True if a 1D RGB line looks like a soft borderless fade/gradient (low spatial std & minimal ink edges)."""
    if line_rgb.size == 0 or _is_uniform_gutter_line(line_rgb):
        return False
    spatial_std = float(line_rgb.std(axis=0).max())
    return spatial_std < EDGE_SNAP_FADE_STD and _line_edge_frac(line_rgb) < EDGE_SNAP_FADE_EDGE_FRAC


def _trim_solid_color_void_bars(
    core: np.ndarray,
    top: int,
    bottom: int,
    full_arr: np.ndarray | None = None,
) -> tuple[int, int]:
    """Conservatively trim outer achromatic/near-neutral dead void bars (never trimming colored art or gradients)."""
    if bottom - top <= MIN_PANEL_DIM_PX:
        return top, bottom

    # Per-channel spatial std across width (never confuse a flat neutral bar like (48,52,62) with textured art)
    row_spatial_std = core.std(axis=1).max(axis=1)
    row_mean_rgb = core.mean(axis=1)
    # Full-width check prevents trimming inside a framed solid-color panel (vertical border lines at left/right)
    edge_arr = full_arr if full_arr is not None else core
    edge_spatial_std = edge_arr.std(axis=1).max(axis=1)

    def _is_flat_solid(idx: int, ref_rgb: np.ndarray) -> bool:
        if row_spatial_std[idx] >= 2.5 or edge_spatial_std[idx] >= 10.0:
            return False
        # Near-neutral/achromatic only (protects blue skies, orange frames, pink rom-com panels, etc.)
        if float(ref_rgb.max() - ref_rgb.min()) > 15.0:
            return False
        if float(np.abs(row_mean_rgb[idx] - ref_rgb).max()) > 4.0:
            return False
        spread = float((np.percentile(core[idx], 98, axis=0) - np.percentile(core[idx], 2, axis=0)).max())
        return spread <= 6.0

    def _leads_into_gradient(stop_idx: int, step: int, limit_idx: int) -> bool:
        """Detect smooth vertical gradient immediately past a solid outer bar (avoid trimming dark sky/fades)."""
        samples = 0
        max_step_delta = 0.0
        max_local_std = 0.0
        cur = stop_idx
        prev_rgb = row_mean_rgb[stop_idx - step] if 0 <= stop_idx - step < core.shape[0] else row_mean_rgb[stop_idx]
        while samples < 16 and cur != limit_idx:
            max_local_std = max(max_local_std, float(row_spatial_std[cur]))
            delta = float(np.abs(row_mean_rgb[cur] - prev_rgb).max())
            max_step_delta = max(max_step_delta, delta)
            prev_rgb = row_mean_rgb[cur]
            cur += step
            samples += 1
        return samples >= 8 and max_local_std < 4.5 and max_step_delta < 4.5

    # Top solid bar
    edge_rgb = row_mean_rgb[top]
    new_top = top
    while (bottom - new_top) > MIN_PANEL_DIM_PX and _is_flat_solid(new_top, edge_rgb):
        new_top += 1
    if new_top > top:
        # Only commit trim if at least 4 flat rows AND does not fade smoothly into a gradient
        if (new_top - top) >= 4 and not _leads_into_gradient(new_top, 1, bottom):
            top = new_top

    # Bottom solid bar
    edge_rgb = row_mean_rgb[bottom - 1]
    new_bot = bottom
    while (new_bot - top) > MIN_PANEL_DIM_PX and _is_flat_solid(new_bot - 1, edge_rgb):
        new_bot -= 1
    if new_bot < bottom:
        if (bottom - new_bot) >= 4 and not _leads_into_gradient(new_bot - 1, -1, top - 1):
            bottom = new_bot

    return top, bottom


def _scan_outward_edge(
    band_arr: np.ndarray,
    direction: int,
    max_expand: int,
    gutter_confirm_px: int = EDGE_SNAP_GUTTER_CONFIRM_PX,
    fade_confirm_px: int = EDGE_SNAP_FADE_CONFIRM_PX,
) -> int:
    """Scan outward along axis 0 of band_arr (ordered from box edge outward) to recover clipped artwork.

    Returns non-negative pixel expansion amount. Only expands if dense artwork crosses the edge.
    """
    n_lines = band_arr.shape[0]
    limit = min(n_lines, max_expand)
    if limit <= 0:
        return 0

    gutter_run = 0
    fade_run = 0
    last_art_offset = 0
    for off in range(limit):
        line = band_arr[off]
        if _is_uniform_gutter_line(line):
            gutter_run += 1
            fade_run = 0
            if gutter_run >= gutter_confirm_px:
                return max(0, off + 1 - gutter_run)
        elif _is_soft_fade_line(line):
            fade_run += 1
            gutter_run = 0
            if fade_run >= fade_confirm_px:
                # Stop before soft borderless fade-out rather than over-expanding
                return last_art_offset
        else:
            gutter_run = 0
            fade_run = 0
            last_art_offset = off + 1

    # Reached cap/neighbor limit without hitting gutter: keep only dense artwork recovery
    return last_art_offset


def _compute_neighbor_limits(
    box: tuple[int, int, int, int],
    neighbors: list[tuple[int, int, int, int]],
    strip_w: int,
    strip_h: int,
    neighbor_gap: int = EDGE_SNAP_NEIGHBOR_GAP,
) -> tuple[int, int, int, int]:
    """Return strict (limit_left, limit_top, limit_right, limit_bottom) stopping before neighboring panel boxes."""
    gx1, gy1, gx2, gy2 = box
    w = max(1, gx2 - gx1)
    h = max(1, gy2 - gy1)
    cx = 0.5 * (gx1 + gx2)
    cy = 0.5 * (gy1 + gy2)

    lim_l, lim_t, lim_r, lim_b = 0, 0, strip_w, strip_h
    for nx1, ny1, nx2, ny2 in neighbors:
        nw = max(1, nx2 - nx1)
        nh = max(1, ny2 - ny1)
        ncx = 0.5 * (nx1 + nx2)
        ncy = 0.5 * (ny1 + ny2)

        x_ov = min(gx2, nx2) - max(gx1, nx1)
        if x_ov >= max(20, int(round(0.1 * min(w, nw)))):
            if ncy < cy and ny2 <= gy1 + 40:
                lim_t = max(lim_t, min(gy1, ny2 + neighbor_gap))
            elif ncy > cy and ny1 >= gy2 - 40:
                lim_b = min(lim_b, max(gy2, ny1 - neighbor_gap))

        y_ov = min(gy2, ny2) - max(gy1, ny1)
        if y_ov >= max(20, int(round(0.1 * min(h, nh)))):
            if ncx < cx and nx2 <= gx1 + 40:
                lim_l = max(lim_l, min(gx1, nx2 + neighbor_gap))
            elif ncx > cx and nx1 >= gx2 - 40:
                lim_r = min(lim_r, max(gx2, nx1 - neighbor_gap))

    return lim_l, lim_t, lim_r, lim_b


def snap_box_edges_on_image(
    strip_crop: Image.Image,
    local_box: tuple[int, int, int, int],
    local_limits: tuple[int, int, int, int],
    max_expand_ratio: float = EDGE_SNAP_MAX_RATIO,
    max_expand_px: int = EDGE_SNAP_MAX_PX,
    gutter_confirm_px: int = EDGE_SNAP_GUTTER_CONFIRM_PX,
) -> tuple[tuple[int, int, int, int], dict[str, int]]:
    """Universal pixel-edge snap on an image patch containing local_box and its surrounding gutter context.

    Expands an edge outward ONLY if dense artwork is cut across both sides of the edge,
    stopping at the first confirmed uniform gutter, soft borderless fade, bounded cap
    (max(max_expand_px, dim * max_expand_ratio)), or strict neighbor limit.
    """
    arr = np.asarray(strip_crop.convert("RGB") if strip_crop.mode != "RGB" else strip_crop, dtype=np.uint8)
    img_h, img_w = arr.shape[:2]
    lx1, ly1, lx2, ly2 = local_box
    lx1 = max(0, min(img_w - 1, lx1))
    ly1 = max(0, min(img_h - 1, ly1))
    lx2 = max(lx1 + 1, min(img_w, lx2))
    ly2 = max(ly1 + 1, min(img_h, ly2))

    lim_l = max(0, min(lx1, local_limits[0]))
    lim_t = max(0, min(ly1, local_limits[1]))
    lim_r = min(img_w, max(lx2, local_limits[2]))
    lim_b = min(img_h, max(ly2, local_limits[3]))

    box_w = lx2 - lx1
    box_h = ly2 - ly1
    cap_x = max(max_expand_px, int(round(box_w * max_expand_ratio)))
    cap_y = max(max_expand_px, int(round(box_h * max_expand_ratio)))

    margin_x = max(6, int(round(box_w * 0.015))) if box_w >= 120 else 0
    margin_y = max(6, int(round(box_h * 0.015))) if box_h >= 120 else 0
    xc0, xc1 = lx1 + margin_x, lx2 - margin_x
    yc0, yc1 = ly1 + margin_y, ly2 - margin_y
    if xc1 <= xc0:
        xc0, xc1 = lx1, lx2
    if yc1 <= yc0:
        yc0, yc1 = ly1, ly2

    deltas = {"left": 0, "top": 0, "right": 0, "bottom": 0}

    # Top edge
    avail_t = min(cap_y, ly1 - lim_t)
    if avail_t > 0:
        in_slice = arr[ly1 : min(ly2, ly1 + 3), xc0:xc1, :]
        out_line = arr[ly1 - 1, xc0:xc1, :]
        if any(_is_dense_artwork_line(in_slice[k]) for k in range(in_slice.shape[0])) and _is_dense_artwork_line(out_line):
            band = arr[ly1 - 1 : ly1 - avail_t - 1 if (ly1 - avail_t - 1) >= 0 else None : -1, xc0:xc1, :]
            exp_t = _scan_outward_edge(band, -1, avail_t, gutter_confirm_px=gutter_confirm_px)
            if exp_t > 0:
                deltas["top"] = exp_t

    # Bottom edge
    avail_b = min(cap_y, lim_b - ly2)
    if avail_b > 0:
        in_slice = arr[max(ly1, ly2 - 3) : ly2, xc0:xc1, :]
        out_line = arr[ly2, xc0:xc1, :]
        if any(_is_dense_artwork_line(in_slice[k]) for k in range(in_slice.shape[0])) and _is_dense_artwork_line(out_line):
            band = arr[ly2 : ly2 + avail_b, xc0:xc1, :]
            exp_b = _scan_outward_edge(band, 1, avail_b, gutter_confirm_px=gutter_confirm_px)
            if exp_b > 0:
                deltas["bottom"] = exp_b

    # Left edge (only when strictly inside strip width)
    avail_l = min(cap_x, lx1 - lim_l)
    if avail_l > 0:
        in_slice = arr[yc0:yc1, lx1 : min(lx2, lx1 + 3), :]
        out_line = arr[yc0:yc1, lx1 - 1, :]
        if any(_is_dense_artwork_line(in_slice[:, k, :]) for k in range(in_slice.shape[1])) and _is_dense_artwork_line(out_line):
            # Transpose columns -> axis 0 so _scan_outward_edge operates identically
            band = np.transpose(
                arr[yc0:yc1, lx1 - 1 : lx1 - avail_l - 1 if (lx1 - avail_l - 1) >= 0 else None : -1, :],
                (1, 0, 2),
            )
            exp_l = _scan_outward_edge(band, -1, avail_l, gutter_confirm_px=gutter_confirm_px)
            if exp_l > 0:
                deltas["left"] = exp_l

    # Right edge (only when strictly inside strip width)
    avail_r = min(cap_x, lim_r - lx2)
    if avail_r > 0:
        in_slice = arr[yc0:yc1, max(lx1, lx2 - 3) : lx2, :]
        out_line = arr[yc0:yc1, lx2, :]
        if any(_is_dense_artwork_line(in_slice[:, k, :]) for k in range(in_slice.shape[1])) and _is_dense_artwork_line(out_line):
            band = np.transpose(arr[yc0:yc1, lx2 : lx2 + avail_r, :], (1, 0, 2))
            exp_r = _scan_outward_edge(band, 1, avail_r, gutter_confirm_px=gutter_confirm_px)
            if exp_r > 0:
                deltas["right"] = exp_r

    new_box = (
        lx1 - deltas["left"],
        ly1 - deltas["top"],
        lx2 + deltas["right"],
        ly2 + deltas["bottom"],
    )
    return new_box, deltas


def _snap_candidate_to_gutters(
    reader: "_PageStripReader",
    cand: dict[str, Any],
    neighbor_boxes: list[tuple[int, int, int, int]],
    strip_w: int,
    strip_h: int,
    max_expand_ratio: float = EDGE_SNAP_MAX_RATIO,
    max_expand_px: int = EDGE_SNAP_MAX_PX,
    neighbor_gap: int = EDGE_SNAP_NEIGHBOR_GAP,
) -> tuple[tuple[int, int, int, int], dict[str, int]]:
    """Crop padded patch from reader, run universal pixel-edge snap respecting neighbor limits, and return global box."""
    gx1, gy1, gx2, gy2 = cand["global_xyxy"]
    lim_l, lim_t, lim_r, lim_b = _compute_neighbor_limits(
        (gx1, gy1, gx2, gy2),
        neighbor_boxes,
        strip_w,
        strip_h,
        neighbor_gap=neighbor_gap,
    )
    cap_x = max(max_expand_px, int(round((gx2 - gx1) * max_expand_ratio)))
    cap_y = max(max_expand_px, int(round((gy2 - gy1) * max_expand_ratio)))

    pad_l = min(cap_x, gx1 - lim_l)
    pad_t = min(cap_y, gy1 - lim_t)
    pad_r = min(cap_x, lim_r - gx2)
    pad_b = min(cap_y, lim_b - gy2)
    if pad_l <= 0 and pad_t <= 0 and pad_r <= 0 and pad_b <= 0:
        return (gx1, gy1, gx2, gy2), {"left": 0, "top": 0, "right": 0, "bottom": 0}

    px1 = max(0, gx1 - pad_l)
    py1 = max(0, gy1 - pad_t)
    px2 = min(strip_w, gx2 + pad_r)
    py2 = min(strip_h, gy2 + pad_b)
    patch = reader.crop_global_box((px1, py1, px2, py2), cand["chunk"])
    try:
        local_box = (gx1 - px1, gy1 - py1, gx2 - px1, gy2 - py1)
        local_lims = (lim_l - px1, lim_t - py1, lim_r - px1, lim_b - py1)
        new_local, deltas = snap_box_edges_on_image(
            patch,
            local_box,
            local_lims,
            max_expand_ratio=max_expand_ratio,
            max_expand_px=max_expand_px,
        )
    finally:
        patch.close()

    return (px1 + new_local[0], py1 + new_local[1], px1 + new_local[2], py1 + new_local[3]), deltas


def _trim_empty_vertical_gutters(img: Image.Image) -> tuple[Image.Image, int, int]:
    """Trim pure white, pure black, and uniform solid-color dead outer bars (never trimming gradients/artwork)."""
    arr = np.asarray(img, dtype=np.uint8)
    h, w = arr.shape[:2]
    if h < 8 or arr.size == 0:
        return img, 0, h

    margin_ignore = max(6, int(round(w * 0.015))) if w >= 120 else 0
    core = arr[:, margin_ignore : w - margin_ignore, :] if margin_ignore > 0 else arr

    row_mean = core.mean(axis=(1, 2))
    row_std = core.std(axis=(1, 2))
    white_row = ((np.min(core, axis=2) >= 240).mean(axis=1) >= 0.97) | ((row_std < 8.0) & (row_mean >= 240.0))
    black_row = ((np.max(core, axis=2) <= 20).mean(axis=1) >= 0.97) | ((row_std < 8.0) & (row_mean <= 20.0))
    is_empty = white_row | black_row

    non_empty = np.flatnonzero(~is_empty)
    if len(non_empty) == 0:
        return img, 0, h

    top = int(non_empty[0])
    bottom = int(non_empty[-1]) + 1

    # Peel a stray <=8px outer horizontal border line separated by >=20px of solid empty gutter (e.g. neighbor frame sliver)
    while bottom - top > MIN_PANEL_DIM_PX:
        run_end = top
        while run_end < min(bottom, top + 9) and not is_empty[run_end]:
            run_end += 1
        if 0 < (run_end - top) <= 8 and run_end < bottom and is_empty[run_end]:
            gap_end = run_end
            while gap_end < bottom and is_empty[gap_end]:
                gap_end += 1
            if (gap_end - run_end) >= 20 and (bottom - gap_end) >= MIN_PANEL_DIM_PX:
                top = gap_end
                continue
        break

    while bottom - top > MIN_PANEL_DIM_PX:
        run_start = bottom
        while run_start > max(top, bottom - 9) and not is_empty[run_start - 1]:
            run_start -= 1
        if 0 < (bottom - run_start) <= 8 and run_start > top and is_empty[run_start - 1]:
            gap_start = run_start
            while gap_start > top and is_empty[gap_start - 1]:
                gap_start -= 1
            if (run_start - gap_start) >= 20 and (gap_start - top) >= MIN_PANEL_DIM_PX:
                bottom = gap_start
                continue
        break

    # Also trim strictly uniform near-neutral dead solid void bars (never trimming colored art or gradients)
    top, bottom = _trim_solid_color_void_bars(core, top, bottom, full_arr=arr)

    if top > 0 or bottom < h:
        return img.crop((0, top, img.width, bottom)), top, bottom
    return img, 0, h


def _split_double_panel_crop(
    img: Image.Image,
    min_gutter_h: int = 120,
    min_gutter_ratio: float = 0.12,
    min_sub_h: int = 450,
) -> list[tuple[Image.Image, int, int]]:
    """Detect genuinely thick interior horizontal gutter bars separating two substantial panels and split cleanly."""
    w, h = img.size
    thresh_h = max(min_gutter_h, int(round(h * min_gutter_ratio)))
    if h < (2 * min_sub_h + thresh_h):
        return [(img, 0, h)]

    arr = np.asarray(img, dtype=np.uint8)
    margin_ignore = max(6, int(round(w * 0.015))) if w >= 120 else 0
    core = arr[:, margin_ignore : w - margin_ignore, :] if margin_ignore > 0 else arr
    row_std = core.std(axis=(1, 2))
    white_row = (np.min(core, axis=2) >= 242).mean(axis=1) >= 0.985
    black_row = (np.max(core, axis=2) <= 18).mean(axis=1) >= 0.985
    is_gutter = (white_row | black_row) & (row_std < 9.0)

    # Find thick interior contiguous gutter bands separating substantial panels (>= min_sub_h each)
    candidate_bands: list[tuple[int, int]] = []
    i = min_sub_h
    limit = h - min_sub_h
    while i < limit:
        if not is_gutter[i]:
            i += 1
            continue
        j = i + 1
        while j < h and is_gutter[j]:
            j += 1
        if (j - i) >= thresh_h and i >= min_sub_h and (h - j) >= min_sub_h:
            candidate_bands.append((i, j))
        i = j

    if not candidate_bands:
        return [(img, 0, h)]

    # Keep only split points where every resulting trimmed sub-panel stays substantial (>= min_sub_h)
    valid_bands: list[tuple[int, int]] = []
    prev_y = 0
    for idx_b, (b0, b1) in enumerate(candidate_bands):
        next_limit = candidate_bands[idx_b + 1][0] if idx_b + 1 < len(candidate_bands) else h
        left_probe = img.crop((0, prev_y, w, b0))
        _, ly0, ly1 = _trim_empty_vertical_gutters(left_probe)
        left_probe.close()
        right_probe = img.crop((0, b1, w, next_limit))
        _, ry0, ry1 = _trim_empty_vertical_gutters(right_probe)
        right_probe.close()
        if (ly1 - ly0) >= min_sub_h and (ry1 - ry0) >= min_sub_h:
            valid_bands.append((b0, b1))
            prev_y = b1

    if not valid_bands:
        return [(img, 0, h)]

    segments: list[tuple[int, int]] = []
    cursor = 0
    for b0, b1 in valid_bands:
        segments.append((cursor, b0))
        cursor = b1
    segments.append((cursor, h))

    out: list[tuple[Image.Image, int, int]] = []
    for sy0, sy1 in segments:
        raw_sub = img.crop((0, sy0, w, sy1))
        trimmed_sub, ty0, ty1 = _trim_empty_vertical_gutters(raw_sub)
        if trimmed_sub is not raw_sub:
            raw_sub.close()
        if trimmed_sub.height >= min_sub_h:
            out.append((trimmed_sub, sy0 + ty0, sy0 + ty1))
        else:
            trimmed_sub.close()
    return out or [(img, 0, h)]


def _is_zero_value_filler_panel(
    img: Image.Image,
    blank_threshold: float = 0.85,
) -> tuple[bool, str]:
    """Conservative visual-content floor: flag >85% blank void OR flat low-detail achromatic cloud/sky filler."""
    if img.width < MIN_PANEL_DIM_PX or img.height < MIN_PANEL_DIM_PX:
        return True, f"too_small_{img.width}x{img.height}"
    arr = np.asarray(img.convert("RGB") if img.mode != "RGB" else img, dtype=np.uint8)
    if arr.size == 0:
        return True, "empty"

    h, w = arr.shape[:2]
    white_frac = float((np.min(arr, axis=2) >= 238).mean())
    black_frac = float((np.max(arr, axis=2) <= 20).mean())
    dom_frac = max(white_frac, black_frac)

    gy = np.abs(arr[1:].astype(np.int16) - arr[:-1].astype(np.int16)).max(axis=2) > 22
    gx = np.abs(arr[:, 1:].astype(np.int16) - arr[:, :-1].astype(np.int16)).max(axis=2) > 22
    edge_frac = float(0.5 * (gy.mean() + gx.mean()))

    bg_val = 255 if white_frac >= black_frac else 0
    diff = np.max(np.abs(arr.astype(np.int16) - bg_val), axis=2)
    ink_frac = float((diff > 32).mean())
    kind = "white" if white_frac >= black_frac else "black"

    # Track 1: >85% solid white/black void with minimal detail (and tiny >88% blank ellipsis/edge slivers)
    if dom_frac > blank_threshold:
        if dom_frac > 0.94 and ink_frac < 0.035:
            return True, f"filler_{kind}_{dom_frac * 100:.1f}%_ink_{ink_frac * 100:.2f}%"
        if h < 220 and dom_frac > 0.88 and edge_frac < 0.012:
            return True, f"filler_sliver_{kind}_{dom_frac * 100:.1f}%_edge_{edge_frac * 100:.2f}%"
        if ink_frac < 0.045 and edge_frac < 0.015:
            return True, f"filler_{kind}_{dom_frac * 100:.1f}%_edge_{edge_frac * 100:.2f}%"

    # Track 2: Flat low-detail achromatic cloud/fog/sky boxes (keeps colorful night skies like 1:09:05 intact)
    pad_y = min(16, h // 8)
    pad_x = min(16, w // 8)
    core = arr[pad_y : max(pad_y + 1, h - pad_y), pad_x : max(pad_x + 1, w - pad_x), :]
    core_std = float(core.mean(axis=2).std())
    chroma = float((core.max(axis=2).astype(np.int16) - core.min(axis=2).astype(np.int16)).mean())
    if edge_frac <= 0.0075 and core_std <= 35.0 and chroma <= 5.0 and (white_frac >= 0.45 or black_frac >= 0.45):
        return True, f"filler_flat_cloud_edge_{edge_frac * 100:.2f}%_std_{core_std:.1f}_chroma_{chroma:.1f}"

    return False, ""


def _trim_fade_y_bounds_from_crop(
    crop: Image.Image,
    gy1: int,
    gy2: int,
) -> tuple[int, int]:
    """Trim uniform solid white/black fade margins on an already cropped box."""
    _, ty1, ty2 = _trim_empty_vertical_gutters(crop)
    return gy1 + ty1, gy1 + ty2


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
    return _trim_fade_y_bounds_from_crop(crop, y_offset + ly1, y_offset + ly2)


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


class _PageStripReader:
    """Bounded-memory direct cropper over kept source pages (eliminates ~180 MB intermediate chunks/*.png)."""

    def __init__(
        self,
        work_dir: Path,
        mode: str,
        page_spans: list[dict[str, Any]],
        chunk_list: list[dict[str, Any]],
        max_cached_pages: int = 6,
    ) -> None:
        self.work_dir = work_dir
        self.mode = mode
        self.page_spans = page_spans
        self.chunk_list = chunk_list
        self.max_cached_pages = max_cached_pages
        self._page_cache: OrderedDict[int, Image.Image] = OrderedDict()
        self._chunk_images: dict[str, Image.Image] = {}

        # Resolve page_number -> image_path via page_spans, pages_meta.json fallback, or standard naming
        self.page_paths: dict[int, Path] = {}
        pages_meta_path = work_dir / "pages_meta.json"
        meta_map: dict[int, str] = {}
        if pages_meta_path.is_file():
            pm = json.loads(pages_meta_path.read_text(encoding="utf-8-sig"))
            for p in pm.get("pages", []):
                meta_map[int(p["page_number"])] = str(p["image_path"])

        for span in page_spans:
            pnum = int(span["page_number"])
            rel = span.get("image_path") or meta_map.get(pnum) or f"pages/page_{pnum:04d}.png"
            cand = work_dir / rel
            if cand.is_file():
                self.page_paths[pnum] = cand

        self._spans_by_page = {int(s["page_number"]): s for s in page_spans}
        self.has_all_source_pages = bool(page_spans) and len(self.page_paths) == len(self._spans_by_page)

    def _get_page_img(self, page_num: int) -> Image.Image:
        if page_num in self._page_cache:
            self._page_cache.move_to_end(page_num)
            return self._page_cache[page_num]

        span = self._spans_by_page[page_num]
        img = Image.open(self.page_paths[page_num]).convert("RGB")
        tw, th = int(span["width"]), int(span["height"])
        if img.size != (tw, th):
            img = img.resize((tw, th), Image.Resampling.LANCZOS)
        self._page_cache[page_num] = img
        while len(self._page_cache) > self.max_cached_pages:
            _, evicted = self._page_cache.popitem(last=False)
            evicted.close()
        return img

    def _get_chunk_img(self, chunk: dict[str, Any]) -> Image.Image:
        cid = chunk["chunk_id"]
        if cid not in self._chunk_images:
            rel = chunk.get("image_path") or f"chunks/{cid}.png"
            p = self.work_dir / rel
            if not p.is_file():
                raise FileNotFoundError(
                    f"Neither source page images nor intermediate chunk {p} exist in {self.work_dir}"
                )
            self._chunk_images[cid] = Image.open(p).convert("RGB")
        return self._chunk_images[cid]

    def crop_global_box(
        self,
        global_xyxy: tuple[int, int, int, int],
        fallback_chunk: dict[str, Any],
    ) -> Image.Image:
        """Crop a global box directly from resized source pages (or chunk PNG fallback)."""
        gx1, gy1, gx2, gy2 = global_xyxy

        if self.has_all_source_pages:
            if self.mode == "manga":
                pnum = int(fallback_chunk["page_number"])
                return self._get_page_img(pnum).crop((gx1, gy1, gx2, gy2))

            overlapping = [
                span for span in self.page_spans if int(span["y_end"]) > gy1 and int(span["y_start"]) < gy2
            ]
            if len(overlapping) == 1:
                span = overlapping[0]
                p_img = self._get_page_img(int(span["page_number"]))
                y0 = int(span["y_start"])
                return p_img.crop((gx1, gy1 - y0, gx2, gy2 - y0))

            out = Image.new("RGB", (gx2 - gx1, gy2 - gy1))
            for span in sorted(overlapping, key=lambda s: int(s["y_start"])):
                sy0 = max(gy1, int(span["y_start"]))
                sy1 = min(gy2, int(span["y_end"]))
                if sy1 <= sy0:
                    continue
                p_img = self._get_page_img(int(span["page_number"]))
                y0 = int(span["y_start"])
                band = p_img.crop((gx1, sy0 - y0, gx2, sy1 - y0))
                out.paste(band, (0, sy0 - gy1))
            return out

        # Fallback: read from chunks/*.png when source pages are missing
        if self.mode == "manga":
            return self._get_chunk_img(fallback_chunk).crop((gx1, gy1, gx2, gy2))

        for c in self.chunk_list:
            cy0 = int(c["y_offset"])
            cy1 = cy0 + int(c["height"])
            if cy0 <= gy1 and gy2 <= cy1:
                return self._get_chunk_img(c).crop((gx1, gy1 - cy0, gx2, gy2 - cy0))

        out = Image.new("RGB", (gx2 - gx1, gy2 - gy1))
        for c in sorted(self.chunk_list, key=lambda x: int(x["y_offset"])):
            cy0 = int(c["y_offset"])
            cy1 = cy0 + int(c["height"])
            band_y0 = max(gy1, cy0)
            band_y1 = min(gy2, cy1)
            if band_y1 <= band_y0:
                continue
            band = self._get_chunk_img(c).crop((gx1, band_y0 - cy0, gx2, band_y1 - cy0))
            out.paste(band, (0, band_y0 - gy1))
        return out

    def close(self) -> None:
        for img in self._page_cache.values():
            img.close()
        self._page_cache.clear()
        for img in self._chunk_images.values():
            img.close()
        self._chunk_images.clear()


def _crop_global_box(
    global_xyxy: tuple[int, int, int, int],
    mode: str,
    chunk_list: list[dict[str, Any]],
    chunk_images: dict[str, Image.Image],
    work_dir: Path,
    fallback_chunk: dict[str, Any],
) -> Image.Image:
    """Legacy wrapper for chunk-based cropping."""
    gx1, gy1, gx2, gy2 = global_xyxy

    def _get_chunk_img(chunk: dict[str, Any]) -> Image.Image:
        cid = chunk["chunk_id"]
        if cid not in chunk_images:
            chunk_images[cid] = Image.open(work_dir / chunk["image_path"]).convert("RGB")
        return chunk_images[cid]

    if mode == "manga":
        return _get_chunk_img(fallback_chunk).crop((gx1, gy1, gx2, gy2))

    for c in chunk_list:
        cy0 = int(c["y_offset"])
        cy1 = cy0 + int(c["height"])
        if cy0 <= gy1 and gy2 <= cy1:
            return _get_chunk_img(c).crop((gx1, gy1 - cy0, gx2, gy2 - cy0))

    out = Image.new("RGB", (gx2 - gx1, gy2 - gy1))
    for c in sorted(chunk_list, key=lambda x: int(x["y_offset"])):
        cy0 = int(c["y_offset"])
        cy1 = cy0 + int(c["height"])
        band_y0 = max(gy1, cy0)
        band_y1 = min(gy2, cy1)
        if band_y1 <= band_y0:
            continue
        band = _get_chunk_img(c).crop((gx1, band_y0 - cy0, gx2, band_y1 - cy0))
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
    if not chunks_meta_path.is_file() and (work_dir / "chunks.json").is_file():
        chunks_meta_path = work_dir / "chunks.json"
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

    candidates: list[dict[str, Any]] = []
    gutter_items: list[dict[str, Any]] = []

    with guarded_image_job("crop_and_prep"):
        reader = _PageStripReader(work_dir, mode, page_spans, chunk_list)
        try:
            for chunk in chunk_list:
                cid = chunk["chunk_id"]
                c_idx = int(chunk["index"])
                cw = int(chunk["width"])
                ch = int(chunk["height"])
                y_off = int(chunk["y_offset"])

                boxes = panels_by_chunk.get(cid, [])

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

                    gx1, gy1, gx2, gy2 = lx1, y_off + ly1, lx2, y_off + ly2
                    top_clipped = mode == "manhwa" and c_idx > 1 and y_min_c <= 15
                    bot_clipped = mode == "manhwa" and c_idx < num_chunks and y_max_c >= 985
                    if mode == "manhwa":
                        probe_crop = reader.crop_global_box((gx1, gy1, gx2, gy2), chunk)
                        trim_span = _trim_fade_y_bounds_from_crop(probe_crop, gy1, gy2)
                        probe_crop.close()
                    else:
                        trim_span = (gy1, gy2)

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

            # Prep each panel: edge snap -> edge shave -> auto-trim top/bottom empty gutters -> split double-panel gutters -> drop fillers
            cleaned_entries: list[dict[str, Any]] = []
            edge_snapped_count = 0
            edge_shaved_count = 0
            gutter_trimmed_count = 0
            multi_panel_splits = 0
            dropped_filler_panels: list[dict[str, Any]] = []
            fallback_first: tuple[dict[str, Any], Image.Image, tuple[int, int, int, int]] | None = None

            orig_boxes_all = [c["global_xyxy"] for c in ordered]
            for idx_ord, cand in enumerate(ordered, start=1):
                gx1, gy1, gx2, gy2 = cand["global_xyxy"]
                if mode == "manhwa":
                    ref_w = int(chunks_meta["strip_width"])
                    ref_h = int(chunks_meta["strip_height"])
                else:
                    ref_w = int(cand["chunk"]["width"])
                    ref_h = int(cand["chunk"]["height"])

                # Fix #1: snap edges cutting into dense artwork outward to uniform gutter (bounded, strict neighbor stop)
                neighbor_boxes = [
                    orig_boxes_all[j]
                    for j in range(len(ordered))
                    if j != (idx_ord - 1) and ordered[j].get("page_scope") == cand.get("page_scope")
                ]
                snapped_box, snap_deltas = _snap_candidate_to_gutters(
                    reader, cand, neighbor_boxes, ref_w, ref_h
                )
                if any(v > 0 for v in snap_deltas.values()):
                    gx1, gy1, gx2, gy2 = snapped_box
                    cand = {**cand, "global_xyxy": snapped_box, "snap_deltas": snap_deltas}
                    edge_snapped_count += 1

                raw_crop = reader.crop_global_box((gx1, gy1, gx2, gy2), cand["chunk"])
                if fallback_first is None:
                    fallback_first = (cand, raw_crop.copy(), (gx1, gy1, gx2, gy2))

                # Refinement #3: check >85% blank-void / flat-cloud filler on raw crop BEFORE trimming/splitting
                raw_filler, raw_reason = _is_zero_value_filler_panel(raw_crop)
                if raw_filler:
                    dropped_filler_panels.append(
                        {
                            "source_order": idx_ord,
                            "bbox_px": [gx1, gy1, gx2, gy2],
                            "reason": raw_reason,
                        }
                    )
                    raw_crop.close()
                    continue

                shaved_crop, dl, dr = _shave_horizontal_edges(raw_crop)
                if shaved_crop is not raw_crop:
                    raw_crop.close()
                    edge_shaved_count += 1
                sgx1, sgx2 = gx1 + dl, gx2 - dr

                trimmed_crop, ty1, ty2 = _trim_empty_vertical_gutters(shaved_crop)
                if trimmed_crop is not shaved_crop:
                    shaved_crop.close()
                    gutter_trimmed_count += 1
                sgy1, sgy2 = gy1 + ty1, gy1 + ty2

                sub_panels = _split_double_panel_crop(trimmed_crop)
                if len(sub_panels) > 1:
                    multi_panel_splits += len(sub_panels) - 1
                    trimmed_crop.close()

                for sub_img, ry1, ry2 in sub_panels:
                    f_gx1, f_gy1, f_gx2, f_gy2 = sgx1, sgy1 + ry1, sgx2, sgy1 + ry2
                    is_filler, filler_reason = _is_zero_value_filler_panel(sub_img)
                    if is_filler:
                        dropped_filler_panels.append(
                            {
                                "source_order": idx_ord,
                                "bbox_px": [f_gx1, f_gy1, f_gx2, f_gy2],
                                "reason": filler_reason,
                            }
                        )
                        sub_img.close()
                        continue

                    own_page = (
                        int(cand["chunk"]["page_number"])
                        if mode == "manga"
                        else _owning_page(f_gy1, f_gy2, page_spans)
                    )
                    cleaned_entries.append(
                        {
                            **cand,
                            "global_xyxy": (f_gx1, f_gy1, f_gx2, f_gy2),
                            "chunk_or_page": own_page,
                            "_crop_img": sub_img,
                        }
                    )

            if not cleaned_entries and fallback_first is not None:
                fb_cand, fb_img, fb_box = fallback_first
                cleaned_entries.append({**fb_cand, "global_xyxy": fb_box, "_crop_img": fb_img})
                dropped_filler_panels.clear()
            elif fallback_first is not None:
                fallback_first[1].close()

            gutter_count = _dedup_and_attach_gutters(gutter_items, cleaned_entries, mode)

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
            for order_idx, cand in enumerate(cleaned_entries, start=1):
                gx1, gy1, gx2, gy2 = cand["global_xyxy"]
                panel_crop = cand.pop("_crop_img")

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
                panel_crop.close()
        finally:
            reader.close()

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
        "edge_snapped": edge_snapped_count,
        "edge_shaved": edge_shaved_count,
        "gutter_trimmed": gutter_trimmed_count,
        "multi_panel_splits": multi_panel_splits,
        "dropped_filler_count": len(dropped_filler_panels),
        "dropped_filler_panels": dropped_filler_panels,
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
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full JSON manifest + stats to stdout instead of compact summary.",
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
    summary = [
        (
            f"OK: Cropped {len(manifest['panels'])} raw panels "
            f"(raw={st.get('raw_candidates')}, merges={st.get('seam_merges')}, "
            f"gutters={st.get('gutter_texts_attached')}) into {args.work_dir / 'panels.json'}"
        ),
        (
            f"CLEANUP: snapped={st.get('edge_snapped')}, shaved={st.get('edge_shaved')}, trimmed={st.get('gutter_trimmed')}, "
            f"splits={st.get('multi_panel_splits')}, filler_dropped={st.get('dropped_filler_count')}"
        ),
    ]
    emit_cli_result(args.work_dir, "crop_and_prep_16x9", manifest, summary, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
