#!/usr/bin/env python3
"""Drop promo pages, stitch/slice chapter pages into chunks, and generate 720px vision previews."""

from __future__ import annotations

import argparse
from collections import OrderedDict
import gc
import json
import statistics
import sys
from pathlib import Path

import numpy as np
from PIL import Image

from cli_log import emit_cli_result
from ram_guard import guarded_image_job

# Webtoon PDF strips at 200 DPI routinely exceed Pillow's default 89M-pixel warning limit.
Image.MAX_IMAGE_PIXELS = None


def _is_blank_spacer_chunk(
    chunk_img: Image.Image,
    uniform_threshold: float = 0.985,
) -> tuple[bool, str]:
    """Return (is_blank, reason) for >98.5% solid white/black spacer chunks with zero text/art."""
    arr = np.asarray(chunk_img.convert("RGB") if chunk_img.mode != "RGB" else chunk_img)
    if arr.size == 0:
        return True, "empty"
    white_frac = float(np.all(arr >= 242, axis=2).mean())
    black_frac = float(np.all(arr <= 15, axis=2).mean())
    dom_frac = max(white_frac, black_frac)
    if dom_frac <= uniform_threshold:
        return False, ""

    # Safety guard: preserve sparse standalone gutter text/thin panel frames even on >98.5% blank pages.
    bg_val = 255 if white_frac >= black_frac else 0
    ink_mask = np.max(np.abs(arr.astype(np.int16) - bg_val), axis=2) > 35
    ink_rows = int(ink_mask.any(axis=1).sum())
    if ink_rows >= 8:
        return False, ""
    kind = "white" if white_frac >= black_frac else "black"
    return True, f"blank_{kind}_{dom_frac * 100:.2f}%"


def parse_dropped_pages(raw: str | None) -> list[int]:
    """Parse --dropped-pages from comma list, JSON array, or JSON file path."""
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    candidate = Path(text)
    if candidate.is_file():
        data = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            values = data.get("dropped_pages", [])
        elif isinstance(data, list):
            values = data
        else:
            raise ValueError(f"Unsupported dropped-pages JSON structure in {candidate}")
        return sorted({int(x) for x in values})

    if text.startswith("["):
        values = json.loads(text)
        if not isinstance(values, list):
            raise ValueError("--dropped-pages JSON must be a list of integers")
        return sorted({int(x) for x in values})

    return sorted({int(part.strip()) for part in text.split(",") if part.strip()})


def _compute_chunk_windows(total_height: int, chunk_height: int, overlap: int) -> list[tuple[int, int]]:
    """Compute [y_start, y_end) vertical windows covering [0, total_height) with overlap."""
    if total_height <= chunk_height:
        return [(0, total_height)]
    step = chunk_height - overlap
    if step <= 0:
        raise ValueError(f"chunk_height ({chunk_height}) must be greater than overlap ({overlap})")

    windows: list[tuple[int, int]] = []
    y = 0
    while y < total_height:
        y_end = min(total_height, y + chunk_height)
        windows.append((y, y_end))
        if y_end == total_height:
            break
        y += step
        if y + chunk_height >= total_height:
            final_start = max(0, total_height - chunk_height)
            if final_start > windows[-1][0]:
                windows.append((final_start, total_height))
            break
    return windows


def _compute_row_stats_for_image(
    img: Image.Image,
    block_rows: int = 1024,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute per-row (row_std, row_mean, chroma) in small vertical blocks to keep RAM bounded."""
    h = img.height
    w = img.width
    if h <= 0 or w <= 0:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty, empty

    margin_ignore = min(8, max(4, int(round(w * 0.007)))) if w >= 120 else 0
    row_std = np.empty(h, dtype=np.float32)
    row_mean = np.empty(h, dtype=np.float32)
    chroma = np.empty(h, dtype=np.float32)

    for y0 in range(0, h, block_rows):
        y1 = min(h, y0 + block_rows)
        crop = img.crop((0, y0, w, y1))
        rgb = crop.convert("RGB") if crop.mode != "RGB" else crop
        arr = np.asarray(rgb, dtype=np.uint8)
        core = arr[:, margin_ignore : w - margin_ignore, :] if margin_ignore > 0 else arr
        row_std[y0:y1] = core.std(axis=(1, 2), dtype=np.float64).astype(np.float32)
        row_mean[y0:y1] = core.mean(axis=(1, 2), dtype=np.float64).astype(np.float32)
        chroma[y0:y1] = (core.max(axis=2).astype(np.int16) - core.min(axis=2).astype(np.int16)).mean(axis=1)
        if rgb is not crop:
            rgb.close()
        crop.close()

    return row_std, row_mean, chroma


def _bands_from_row_stats(
    row_std: np.ndarray,
    row_mean: np.ndarray,
    chroma: np.ndarray,
    min_band_h: int = 6,
) -> tuple[list[tuple[int, int]], np.ndarray]:
    """Identify contiguous clean uniform neutral (white/black/gray) horizontal gutter bands from 1D row stats."""
    h = len(row_std)
    if h == 0:
        return [], np.zeros(0, dtype=np.float32)
    # Reject colorful solid art panels (e.g. orange/blue/red walls) — gutters are white, black, or neutral flat gray
    is_neutral = (row_mean >= 235.0) | (row_mean <= 25.0) | (chroma <= 14.0)
    uniform = (row_std < 6.5) & is_neutral

    bands: list[tuple[int, int]] = []
    i = 0
    while i < h:
        if not uniform[i]:
            i += 1
            continue
        j = i + 1
        while j < h and uniform[j]:
            j += 1
        if (j - i) >= min_band_h:
            bands.append((i, j))
        i = j
    return bands, row_std


def _find_clean_gutter_bands(strip: Image.Image, min_band_h: int = 6) -> tuple[list[tuple[int, int]], np.ndarray]:
    """Identify contiguous clean uniform neutral (white/black/gray) horizontal gutter bands in a vertical strip."""
    if strip.width == 0 or strip.height == 0:
        return [], np.zeros(0, dtype=np.float32)
    row_std, row_mean, chroma = _compute_row_stats_for_image(strip)
    return _bands_from_row_stats(row_std, row_mean, chroma, min_band_h=min_band_h)


def _snap_to_gutter(
    target_y: int,
    lo: int,
    hi: int,
    bands: list[tuple[int, int]],
    row_std: np.ndarray,
) -> tuple[int, bool, tuple[int, int] | None]:
    """Pick the best uniform gutter near target_y; keep target_y unchanged if already cleanly on/at a gutter."""
    if hi < lo:
        return target_y, False, None
    target_y = max(lo, min(hi, target_y))

    # Do not drift unnecessarily if target_y is already on or immediately bordering a clean gutter band
    for b0, b1 in bands:
        if (b0 - 2) <= target_y <= (b1 + 2):
            return target_y, True, (b0, b1)
    if 0 <= target_y < len(row_std) and float(row_std[target_y]) < 6.5:
        return target_y, True, (target_y, target_y + 1)

    best_y: int | None = None
    best_band: tuple[int, int] | None = None
    best_score = float("inf")
    for b0, b1 in bands:
        ov0, ov1 = max(lo, b0), min(hi, b1 - 1)
        if ov1 < ov0:
            continue
        mid = (b0 + b1) // 2
        cand = max(ov0, min(ov1, mid))
        band_len = b1 - b0
        # Prefer wide clean gutters near target_y
        score = abs(cand - target_y) - min(120, band_len) * 2.0
        if score < best_score:
            best_score = score
            best_y = cand
            best_band = (b0, b1)

    if best_y is not None:
        return best_y, True, best_band

    # Subtle fallback: check immediate narrow uniform row within +-min(120, (hi-lo)//2)
    r_lo = max(lo, target_y - min(120, (hi - lo) // 2))
    r_hi = min(hi, target_y + min(120, (hi - lo) // 2))
    if r_hi >= r_lo and len(row_std) > r_hi:
        sub = row_std[r_lo : r_hi + 1]
        min_idx = int(np.argmin(sub))
        if float(sub[min_idx]) < 8.5:
            ry = r_lo + min_idx
            return ry, True, (ry, ry + 1)
    return target_y, False, None


def _compute_gutter_aware_windows_from_bands(
    total_height: int,
    bands: list[tuple[int, int]],
    row_std: np.ndarray,
    chunk_height: int,
    overlap: int,
) -> tuple[list[tuple[int, int]], dict[str, int]]:
    """Compute [y_start, y_end) chunk windows snapped to clean horizontal gutters from precomputed bands."""
    if total_height <= chunk_height:
        return [(0, total_height)], {"gutter_bands": len(bands), "snapped_cuts": 0, "total_cuts": 0} if bands else {"gutter_bands": 0, "snapped_cuts": 0, "total_cuts": 0}
    step = chunk_height - overlap
    if step <= 0:
        raise ValueError(f"chunk_height ({chunk_height}) must be greater than overlap ({overlap})")

    search_r = min(900, max(200, chunk_height // 4))
    min_ov = max(80, overlap // 2)

    windows: list[tuple[int, int]] = []
    snapped_cuts = 0
    total_cuts = 0
    y = 0

    while y < total_height:
        if y + chunk_height >= total_height:
            if not windows or total_height > windows[-1][1]:
                windows.append((y, total_height))
            break

        target_end = y + chunk_height
        lo_end = max(y + int(chunk_height * 0.65), target_end - search_r)
        hi_end = min(total_height - 1, target_end + search_r)
        y_end, snapped_end, end_band = _snap_to_gutter(target_end, lo_end, hi_end, bands, row_std)
        total_cuts += 1
        if snapped_end:
            snapped_cuts += 1

        windows.append((y, y_end))
        if y_end >= total_height:
            break

        if snapped_end and end_band is not None:
            # Cut landed cleanly inside an empty horizontal gutter band: start next chunk inside the same gutter band
            # so zero earlier panels or faces get sliced at the top of the next chunk.
            b0, _ = end_band
            next_y = max(y + 100, min(y_end, b0))
            total_cuts += 1
            snapped_cuts += 1
            if next_y + chunk_height >= total_height:
                windows.append((next_y, total_height))
                break
            y = next_y
            continue

        ideal_next = max(y + 100, y_end - overlap)
        if ideal_next + chunk_height >= total_height:
            raw_final_start = max(y + 100, total_height - chunk_height)
            lo_st = max(y + 100, raw_final_start - search_r)
            hi_st = min(y_end - min_ov, raw_final_start + search_r)
            final_start, snapped_st, _ = _snap_to_gutter(raw_final_start, lo_st, hi_st, bands, row_std)
            total_cuts += 1
            if snapped_st:
                snapped_cuts += 1
            if final_start > windows[-1][0]:
                windows.append((final_start, total_height))
            break

        lo_st = max(y + 100, ideal_next - search_r)
        hi_st = min(y_end - min_ov, ideal_next + search_r)
        next_y, snapped_st, _ = _snap_to_gutter(ideal_next, lo_st, hi_st, bands, row_std)
        total_cuts += 1
        if snapped_st:
            snapped_cuts += 1
        if next_y <= y:
            next_y = y + step
        y = next_y

    return windows, {
        "gutter_bands": len(bands),
        "snapped_cuts": snapped_cuts,
        "total_cuts": total_cuts,
    }


def _compute_gutter_aware_chunk_windows(
    strip: Image.Image,
    chunk_height: int,
    overlap: int,
) -> tuple[list[tuple[int, int]], dict[str, int]]:
    """Compute [y_start, y_end) chunk windows snapped to clean horizontal gutters so cuts never slice artwork/faces."""
    total_height = strip.height
    if total_height <= chunk_height:
        return [(0, total_height)], {"gutter_bands": 0, "snapped_cuts": 0, "total_cuts": 0}
    step = chunk_height - overlap
    if step <= 0:
        raise ValueError(f"chunk_height ({chunk_height}) must be greater than overlap ({overlap})")

    bands, row_std = _find_clean_gutter_bands(strip, min_band_h=6)
    return _compute_gutter_aware_windows_from_bands(total_height, bands, row_std, chunk_height, overlap)


def _save_preview_jpeg(
    img: Image.Image,
    out_path: Path,
    preview_width: int = 720,
    quality: int = 82,
) -> tuple[int, int]:
    """Save a lightweight JPEG preview for vision subagents while keeping aspect ratio."""
    if img.width > preview_width:
        p_height = max(1, round(img.height * preview_width / img.width))
        preview = img.resize((preview_width, p_height), Image.Resampling.LANCZOS)
    else:
        preview = img
    preview.save(out_path, format="JPEG", quality=quality, optimize=True)
    size = preview.size
    if preview is not img:
        preview.close()
    return size


class _StreamingPageWindowReader:
    """Bounded-LRU page reader that slices strip windows [y0, y1) without holding full chapter strips in RAM."""

    def __init__(self, work_dir: Path, page_spans: list[dict], norm_width: int, max_cached_pages: int = 2) -> None:
        self.work_dir = work_dir
        self.page_spans = page_spans
        self.norm_width = norm_width
        self.max_cached_pages = max(1, max_cached_pages)
        self._cache: OrderedDict[int, Image.Image] = OrderedDict()

    def _get_resized_page(self, span: dict) -> Image.Image:
        pnum = int(span["page_number"])
        if pnum in self._cache:
            self._cache.move_to_end(pnum)
            return self._cache[pnum]

        src = self.work_dir / span["image_path"]
        with Image.open(src) as opened:
            img = opened.convert("RGB")
        if img.width != self.norm_width:
            new_h = max(1, round(img.height * self.norm_width / img.width))
            resized = img.resize((self.norm_width, new_h), Image.Resampling.LANCZOS)
            img.close()
            img = resized

        self._cache[pnum] = img
        while len(self._cache) > self.max_cached_pages:
            _, evicted = self._cache.popitem(last=False)
            evicted.close()
        return img

    def slice_window(self, y0: int, y1: int) -> tuple[Image.Image, list[int]]:
        """Assemble chunk image for [y0, y1) and return owning source page numbers."""
        win_h = max(1, y1 - y0)
        chunk_img = Image.new("RGB", (self.norm_width, win_h))
        src_pages: list[int] = []
        for span in self.page_spans:
            py0 = int(span["y_start"])
            py1 = int(span["y_end"])
            if py1 <= y0 or py0 >= y1:
                continue
            ov0 = max(y0, py0)
            ov1 = min(y1, py1)
            if ov1 <= ov0:
                continue
            src_pages.append(int(span["page_number"]))
            page_img = self._get_resized_page(span)
            piece = page_img.crop((0, ov0 - py0, self.norm_width, ov1 - py0))
            chunk_img.paste(piece, (0, ov0 - y0))
            piece.close()
        return chunk_img, src_pages

    def close(self) -> None:
        while self._cache:
            _, img = self._cache.popitem(last=False)
            img.close()


def stitch_and_chunk(
    work_dir: Path,
    mode: str = "manhwa",
    dropped_pages: list[int] | None = None,
    chunk_height: int = 4800,
    overlap: int = 1200,
    target_width: int | None = None,
    preview_width: int = 720,
    preview_quality: int = 82,
    keep_full_chunks: bool = False,
    blank_threshold: float = 0.985,
) -> dict:
    """Filter promo/blank chunks and produce chunks_preview/*.jpg + chunks_meta.json (plus optional chunks/*.png)."""
    meta_path = work_dir / "pages_meta.json"
    if not meta_path.is_file():
        raise FileNotFoundError(f"pages_meta.json not found in {work_dir}; run extract_pdf.py first")

    pages_meta = json.loads(meta_path.read_text(encoding="utf-8"))
    dropped = sorted(set(dropped_pages or []))
    dropped_set = set(dropped)

    kept = [p for p in pages_meta["pages"] if int(p["page_number"]) not in dropped_set]
    if not kept:
        raise ValueError("No pages left after dropping promo pages")

    chunks_dir = work_dir / "chunks"
    previews_dir = work_dir / "chunks_preview"
    if chunks_dir.exists():
        for old in chunks_dir.glob("chunk_*.png"):
            old.unlink()
    if keep_full_chunks:
        chunks_dir.mkdir(parents=True, exist_ok=True)
    elif chunks_dir.is_dir() and not any(chunks_dir.iterdir()):
        chunks_dir.rmdir()
    previews_dir.mkdir(parents=True, exist_ok=True)
    for old in previews_dir.glob("chunk_*.jpg"):
        old.unlink()

    chunks: list[dict] = []
    skipped_blank_chunks: list[dict] = []
    page_spans: list[dict] = []

    with guarded_image_job("stitch_and_chunk"):
        if mode == "manga":
            idx = 0
            for p in kept:
                src = work_dir / p["image_path"]
                page_num = int(p["page_number"])
                with Image.open(src) as img:
                    rgb = img.convert("RGB")
                    try:
                        w, h = rgb.size
                        page_spans.append(
                            {
                                "page_number": page_num,
                                "image_path": p["image_path"],
                                "y_start": 0,
                                "y_end": h,
                                "width": w,
                                "height": h,
                            }
                        )
                        is_blank, blank_reason = _is_blank_spacer_chunk(rgb, uniform_threshold=blank_threshold)
                        if is_blank:
                            skipped_blank_chunks.append(
                                {"page_number": page_num, "y_offset": 0, "height": h, "reason": blank_reason}
                            )
                            continue
                        idx += 1
                        chunk_rel = f"chunks/chunk_{idx:04d}.png" if keep_full_chunks else None
                        preview_rel = f"chunks_preview/chunk_{idx:04d}.jpg"
                        if keep_full_chunks and chunk_rel:
                            rgb.save(work_dir / chunk_rel, format="PNG")
                        pw, ph = _save_preview_jpeg(
                            rgb,
                            work_dir / preview_rel,
                            preview_width=preview_width,
                            quality=preview_quality,
                        )
                    finally:
                        rgb.close()
                chunks.append(
                    {
                        "chunk_id": f"chunk_{idx:04d}",
                        "index": idx,
                        "image_path": chunk_rel,
                        "preview_path": preview_rel,
                        "y_offset": 0,
                        "width": w,
                        "height": h,
                        "preview_width": pw,
                        "preview_height": ph,
                        "page_number": page_num,
                        "source_pages": [page_num],
                    }
                )
            strip_width = None
            strip_height = None
        elif mode == "manhwa":
            widths = [int(p["width"]) for p in kept]
            # Default to 1080px when raw pages exceed 1080px unless caller overrides --target-width
            default_w = min(1080, int(statistics.median(widths))) if max(widths) > 1080 else int(statistics.median(widths))
            norm_width = target_width if target_width is not None else default_w
            if norm_width < 64:
                raise ValueError(f"target_width must be >= 64, got {norm_width}")

            # Pass 1 (low-RAM): scan per-row luminance/chroma statistics page-by-page without holding the strip in RAM
            std_parts: list[np.ndarray] = []
            mean_parts: list[np.ndarray] = []
            chroma_parts: list[np.ndarray] = []
            total_height = 0
            for page_idx, p in enumerate(kept, start=1):
                src = work_dir / p["image_path"]
                with Image.open(src) as opened:
                    img = opened.convert("RGB")
                try:
                    if img.width != norm_width:
                        new_h = max(1, round(img.height * norm_width / img.width))
                        resized = img.resize((norm_width, new_h), Image.Resampling.LANCZOS)
                        img.close()
                        img = resized
                    p_std, p_mean, p_chroma = _compute_row_stats_for_image(img)
                    std_parts.append(p_std)
                    mean_parts.append(p_mean)
                    chroma_parts.append(p_chroma)
                    y_start = total_height
                    total_height += img.height
                    page_num = int(p["page_number"])
                    page_spans.append(
                        {
                            "page_number": page_num,
                            "image_path": p["image_path"],
                            "y_start": y_start,
                            "y_end": total_height,
                            "width": img.width,
                            "height": img.height,
                        }
                    )
                finally:
                    img.close()
                if page_idx % 25 == 0:
                    gc.collect()

            if std_parts:
                row_std = np.concatenate(std_parts)
                row_mean = np.concatenate(mean_parts)
                chroma = np.concatenate(chroma_parts)
            else:
                empty = np.zeros(0, dtype=np.float32)
                row_std, row_mean, chroma = empty, empty, empty
            std_parts.clear()
            mean_parts.clear()
            chroma_parts.clear()

            bands, row_std = _bands_from_row_stats(row_std, row_mean, chroma, min_band_h=6)
            del row_mean, chroma
            windows, gutter_cut_stats = _compute_gutter_aware_windows_from_bands(
                total_height, bands, row_std, chunk_height, overlap
            )
            del row_std
            gc.collect()

            # Pass 2 (low-RAM): slice each gutter-snapped window using a 2-page bounded LRU cache
            reader = _StreamingPageWindowReader(work_dir, page_spans, norm_width, max_cached_pages=2)
            idx = 0
            try:
                for win_idx, (y0, y1) in enumerate(windows, start=1):
                    chunk_img, src_pages = reader.slice_window(y0, y1)
                    try:
                        is_blank, blank_reason = _is_blank_spacer_chunk(chunk_img, uniform_threshold=blank_threshold)
                        if is_blank:
                            skipped_blank_chunks.append(
                                {"window_index": win_idx, "y_offset": y0, "height": y1 - y0, "reason": blank_reason}
                            )
                            continue
                        idx += 1
                        chunk_rel = f"chunks/chunk_{idx:04d}.png" if keep_full_chunks else None
                        preview_rel = f"chunks_preview/chunk_{idx:04d}.jpg"
                        if keep_full_chunks and chunk_rel:
                            chunk_img.save(work_dir / chunk_rel, format="PNG")
                        pw, ph = _save_preview_jpeg(
                            chunk_img,
                            work_dir / preview_rel,
                            preview_width=preview_width,
                            quality=preview_quality,
                        )
                    finally:
                        chunk_img.close()
                    chunks.append(
                        {
                            "chunk_id": f"chunk_{idx:04d}",
                            "index": idx,
                            "image_path": chunk_rel,
                            "preview_path": preview_rel,
                            "y_offset": y0,
                            "width": norm_width,
                            "height": y1 - y0,
                            "preview_width": pw,
                            "preview_height": ph,
                            "source_pages": src_pages,
                        }
                    )
            finally:
                reader.close()
            strip_width = norm_width
            strip_height = total_height
        else:
            raise ValueError(f"Unsupported mode {mode!r}; expected 'manhwa' or 'manga'")

    if mode != "manhwa":
        gutter_cut_stats = None

    if not chunks:
        raise ValueError("All chunks were filtered out as blank spacers; check input pages or --blank-threshold")

    out_meta = {
        "schema_version": 1,
        "mode": mode,
        "source_pdf": pages_meta.get("source_pdf", ""),
        "dropped_pages": dropped,
        "kept_pages": [int(p["page_number"]) for p in kept],
        "keep_full_chunks": keep_full_chunks,
        "blank_threshold": blank_threshold,
        "skipped_blank_count": len(skipped_blank_chunks),
        "skipped_blank_chunks": skipped_blank_chunks,
        "strip_width": strip_width,
        "strip_height": strip_height,
        "chunk_height": chunk_height if mode == "manhwa" else None,
        "overlap": overlap if mode == "manhwa" else None,
        "gutter_cut_stats": gutter_cut_stats if mode == "manhwa" else None,
        "preview_max_width": preview_width,
        "page_spans": page_spans,
        "chunks": chunks,
    }
    (work_dir / "chunks_meta.json").write_text(
        json.dumps(out_meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return out_meta


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stitch_and_chunk.py",
        description="Filter promo pages, stitch/slice chunks, and build 720px vision previews.",
    )
    parser.add_argument("--work-dir", required=True, type=Path, help="Chapter working directory with pages_meta.json.")
    parser.add_argument(
        "--mode",
        choices=("manhwa", "manga"),
        default="manhwa",
        help="Layout mode: manhwa stitches vertically & slices chunks; manga passes pages directly (default: manhwa).",
    )
    parser.add_argument(
        "--dropped-pages",
        default="",
        help="Comma-separated page numbers, JSON array, or path to JSON with dropped_pages.",
    )
    parser.add_argument("--chunk-height", type=int, default=4800, help="Chunk height in px for manhwa mode (default: 4800).")
    parser.add_argument("--overlap", type=int, default=1200, help="Vertical overlap in px between chunks (default: 1200).")
    parser.add_argument(
        "--target-width",
        type=int,
        default=None,
        help="Optional normalized width for manhwa stitching (defaults to min(1080, median kept page width)).",
    )
    parser.add_argument(
        "--preview-width",
        type=int,
        default=720,
        help="Max width in px for lightweight chunks_preview/*.jpg detection JPEGs (default: 720).",
    )
    parser.add_argument(
        "--preview-quality",
        type=int,
        default=82,
        help="JPEG quality for chunks_preview/*.jpg (default: 82).",
    )
    parser.add_argument(
        "--keep-full-chunks",
        action="store_true",
        help="Also write intermediate full-resolution chunks/*.png for debugging (default: omit to save ~180 MB).",
    )
    parser.add_argument(
        "--blank-threshold",
        type=float,
        default=0.985,
        help="Skip uniform solid white/black spacer chunks above this fraction with zero text/art (default: 0.985).",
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
        dropped = parse_dropped_pages(args.dropped_pages)
        meta = stitch_and_chunk(
            args.work_dir,
            mode=args.mode,
            dropped_pages=dropped,
            chunk_height=args.chunk_height,
            overlap=args.overlap,
            target_width=args.target_width,
            preview_width=args.preview_width,
            preview_quality=args.preview_quality,
            keep_full_chunks=args.keep_full_chunks,
            blank_threshold=args.blank_threshold,
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    summary = [
        (
            f"OK: Prepared {len(meta['chunks'])} chunks ({meta['mode']} mode, "
            f"dropped pages={meta['dropped_pages']}, skipped_blank_chunks={meta['skipped_blank_count']}, "
            f"keep_full_chunks={meta['keep_full_chunks']}) in {args.work_dir}"
        ),
        f"STATS: strip={meta.get('strip_width')}x{meta.get('strip_height')}px | kept_pages={len(meta.get('kept_pages', []))}",
    ]
    emit_cli_result(args.work_dir, "stitch_and_chunk", meta, summary, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
