"""Drop promo pages and stitch/slice chapter pages into detection chunks."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path

from PIL import Image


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
        # Avoid tiny trailing slivers by snapping the final window to end cleanly at total_height.
        if y + chunk_height >= total_height:
            final_start = max(0, total_height - chunk_height)
            if final_start > windows[-1][0]:
                windows.append((final_start, total_height))
            break
    return windows


def stitch_and_chunk(
    work_dir: Path,
    mode: str = "manhwa",
    dropped_pages: list[int] | None = None,
    chunk_height: int = 2800,
    overlap: int = 700,
    target_width: int | None = None,
) -> dict:
    """Filter promo pages and produce chunks/*.png + chunks_meta.json."""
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
    chunks_dir.mkdir(parents=True, exist_ok=True)
    for old in chunks_dir.glob("chunk_*.png"):
        old.unlink()

    chunks: list[dict] = []
    page_spans: list[dict] = []

    if mode == "manga":
        for idx, p in enumerate(kept, start=1):
            src = work_dir / p["image_path"]
            with Image.open(src) as img:
                rgb = img.convert("RGB")
                chunk_rel = f"chunks/chunk_{idx:04d}.png"
                rgb.save(work_dir / chunk_rel, format="PNG")
                w, h = rgb.size
            page_num = int(p["page_number"])
            page_spans.append(
                {
                    "page_number": page_num,
                    "y_start": 0,
                    "y_end": h,
                    "width": w,
                    "height": h,
                }
            )
            chunks.append(
                {
                    "chunk_id": f"chunk_{idx:04d}",
                    "index": idx,
                    "image_path": chunk_rel,
                    "y_offset": 0,
                    "width": w,
                    "height": h,
                    "page_number": page_num,
                    "source_pages": [page_num],
                }
            )
        strip_width = None
        strip_height = None
    elif mode == "manhwa":
        widths = [int(p["width"]) for p in kept]
        norm_width = target_width if target_width is not None else int(statistics.median(widths))
        if norm_width < 64:
            raise ValueError(f"target_width must be >= 64, got {norm_width}")

        resized_pages: list[tuple[int, Image.Image]] = []
        total_height = 0
        for p in kept:
            src = work_dir / p["image_path"]
            img = Image.open(src).convert("RGB")
            if img.width != norm_width:
                new_h = max(1, round(img.height * norm_width / img.width))
                img = img.resize((norm_width, new_h), Image.Resampling.LANCZOS)
            y_start = total_height
            total_height += img.height
            page_num = int(p["page_number"])
            page_spans.append(
                {
                    "page_number": page_num,
                    "y_start": y_start,
                    "y_end": total_height,
                    "width": img.width,
                    "height": img.height,
                }
            )
            resized_pages.append((y_start, img))

        strip = Image.new("RGB", (norm_width, total_height))
        for y_start, img in resized_pages:
            strip.paste(img, (0, y_start))
            img.close()

        windows = _compute_chunk_windows(total_height, chunk_height, overlap)
        for idx, (y0, y1) in enumerate(windows, start=1):
            chunk_img = strip.crop((0, y0, norm_width, y1))
            chunk_rel = f"chunks/chunk_{idx:04d}.png"
            chunk_img.save(work_dir / chunk_rel, format="PNG")
            src_pages = [
                span["page_number"]
                for span in page_spans
                if span["y_end"] > y0 and span["y_start"] < y1
            ]
            chunks.append(
                {
                    "chunk_id": f"chunk_{idx:04d}",
                    "index": idx,
                    "image_path": chunk_rel,
                    "y_offset": y0,
                    "width": norm_width,
                    "height": y1 - y0,
                    "source_pages": src_pages,
                }
            )
        strip.close()
        strip_width = norm_width
        strip_height = total_height
    else:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'manhwa' or 'manga'")

    out_meta = {
        "schema_version": 1,
        "mode": mode,
        "source_pdf": pages_meta.get("source_pdf", ""),
        "dropped_pages": dropped,
        "kept_pages": [int(p["page_number"]) for p in kept],
        "strip_width": strip_width,
        "strip_height": strip_height,
        "chunk_height": chunk_height if mode == "manhwa" else None,
        "overlap": overlap if mode == "manhwa" else None,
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
        description="Filter promo pages and stitch/slice pages into overlapping chunks for panel detection.",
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
    parser.add_argument("--chunk-height", type=int, default=2800, help="Chunk height in px for manhwa mode (default: 2800).")
    parser.add_argument("--overlap", type=int, default=700, help="Vertical overlap in px between chunks (default: 700).")
    parser.add_argument(
        "--target-width",
        type=int,
        default=None,
        help="Optional normalized width for manhwa stitching (defaults to median kept page width).",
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
        )
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK: Prepared {len(meta['chunks'])} chunks ({meta['mode']} mode, "
        f"dropped pages={meta['dropped_pages']}) in {args.work_dir}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
