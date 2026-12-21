#!/usr/bin/env python3
"""Helium Gatekeeper Mode 4 helper: build zoomed ruler re-cut cards and apply exact 0-1000 re-cuts."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFont

Image.MAX_IMAGE_PIXELS = None

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_contact_sheets import _build_source_reader, resolve_panel_source_box  # noqa: E402
from cli_log import emit_cli_result  # noqa: E402
from crop_and_prep_16x9 import _owning_page  # noqa: E402
from schemas import PanelsManifest  # noqa: E402

DEFAULT_RECUT_PAD_PX = 350
DEFAULT_CARD_QUALITY = 85
MIN_RECUT_DIM_PX = 24

RULER_MARGIN_LR = 62
RULER_MARGIN_TB = 40
OLD_BOX_COLOR = (255, 132, 24)
GRID_COLOR_MAJOR = (255, 255, 255, 110)
GRID_COLOR_MINOR = (255, 255, 255, 55)
RULER_BG = (18, 20, 26)
RULER_FG = (238, 242, 248)
RULER_TICK_COLOR = (130, 142, 165)


def _load_font(size: int = 18) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for candidate in ("arialbd.ttf", "DejaVuSans-Bold.ttf", "segoeuib.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(candidate, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def _parse_recuts(curation_data: Any) -> list[dict[str, str]]:
    """Extract normalized [{'panel_id': ..., 'reason': ...}] from curation.json['recuts']."""
    if not isinstance(curation_data, dict):
        return []
    raw_recuts = curation_data.get("recuts") or []
    if not isinstance(raw_recuts, list):
        raise ValueError("curation.json 'recuts' field must be a list")
    drops = set()
    for d in curation_data.get("drops", curation_data.get("drop", [])) or []:
        if isinstance(d, str):
            drops.add(d.strip())
        elif isinstance(d, dict) and d.get("panel_id"):
            drops.add(str(d["panel_id"]).strip())

    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for entry in raw_recuts:
        if isinstance(entry, str):
            pid, reason = entry.strip(), "flagged for recut"
        elif isinstance(entry, dict) and entry.get("panel_id"):
            pid = str(entry["panel_id"]).strip()
            reason = str(entry.get("reason", "flagged for recut")).strip() or "flagged for recut"
        else:
            raise ValueError(f"Invalid recut entry: {entry!r}")
        if not pid or pid in seen or pid in drops:
            continue
        seen.add(pid)
        out.append({"panel_id": pid, "reason": reason})
    return out


def _draw_ruler_card(
    context_img: Image.Image,
    old_local_xyxy: tuple[int, int, int, int],
    panel_id: str,
) -> Image.Image:
    """Wrap context_img in 0-1000 numbered rulers on both sides + subtle gridlines + orange old cut box."""
    iw, ih = context_img.size
    canvas_w = iw + 2 * RULER_MARGIN_LR
    canvas_h = ih + 2 * RULER_MARGIN_TB
    ox, oy = RULER_MARGIN_LR, RULER_MARGIN_TB

    # Draw subtle translucent gridlines onto the source image itself
    overlay = Image.new("RGBA", (iw, ih), (0, 0, 0, 0))
    odraw = ImageDraw.Draw(overlay)
    for t in range(100, 1000, 100):
        gy = round(t / 1000.0 * ih)
        gx = round(t / 1000.0 * iw)
        col = GRID_COLOR_MAJOR if (t % 200 == 0) else GRID_COLOR_MINOR
        odraw.line([(0, gy), (iw, gy)], fill=col, width=2 if (t % 200 == 0) else 1)
        odraw.line([(gx, 0), (gx, ih)], fill=col, width=2 if (t % 200 == 0) else 1)

    art = Image.alpha_composite(context_img.convert("RGBA"), overlay).convert("RGB")
    adraw = ImageDraw.Draw(art)

    # Draw old cut box in orange with dark halo for universal contrast
    bx1, by1, bx2, by2 = old_local_xyxy
    adraw.rectangle([bx1, by1, max(bx1 + 1, bx2 - 1), max(by1 + 1, by2 - 1)], outline=(0, 0, 0), width=7)
    adraw.rectangle([bx1, by1, max(bx1 + 1, bx2 - 1), max(by1 + 1, by2 - 1)], outline=OLD_BOX_COLOR, width=4)

    canvas = Image.new("RGB", (canvas_w, canvas_h), RULER_BG)
    canvas.paste(art, (ox, oy))
    art.close()

    cdraw = ImageDraw.Draw(canvas)
    font_size = max(14, min(22, round(ih * 0.015)))
    font = _load_font(font_size)
    font_sm = _load_font(max(12, font_size - 4))

    # Border separating artwork (0..1000 exact) from rulers
    cdraw.rectangle([ox - 1, oy - 1, ox + iw, oy + ih], outline=RULER_TICK_COLOR, width=1)

    # Vertical 0-1000 rulers on BOTH left and right sides
    for t in range(0, 1001, 50):
        gy = oy + round(t / 1000.0 * ih)
        is_major = (t % 100 == 0)
        tick_len = 12 if is_major else 6
        cdraw.line([(ox - tick_len, gy), (ox - 1, gy)], fill=RULER_FG if is_major else RULER_TICK_COLOR, width=2 if is_major else 1)
        cdraw.line([(ox + iw, gy), (ox + iw + tick_len - 1, gy)], fill=RULER_FG if is_major else RULER_TICK_COLOR, width=2 if is_major else 1)
        if is_major:
            txt = str(t)
            tb = cdraw.textbbox((0, 0), txt, font=font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            ty = max(2, min(canvas_h - th - 4, gy - th // 2 - tb[1]))
            cdraw.text((ox - tick_len - tw - 5, ty), txt, fill=RULER_FG, font=font)
            cdraw.text((ox + iw + tick_len + 5, ty), txt, fill=RULER_FG, font=font)

    # Horizontal 0-1000 rulers along top & bottom margins
    for t in range(0, 1001, 100):
        gx = ox + round(t / 1000.0 * iw)
        cdraw.line([(gx, oy - 8), (gx, oy - 1)], fill=RULER_FG, width=2)
        cdraw.line([(gx, oy + ih), (gx, oy + ih + 7)], fill=RULER_FG, width=2)
        if t in (0, 200, 400, 600, 800, 1000):
            txt = str(t)
            tb = cdraw.textbbox((0, 0), txt, font=font_sm)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            tx = max(ox, min(ox + iw - tw, gx - tw // 2))
            cdraw.text((tx, max(4, oy - 10 - th)), txt, fill=RULER_FG, font=font_sm)
            cdraw.text((tx, min(canvas_h - th - 4, oy + ih + 10)), txt, fill=RULER_FG, font=font_sm)

    # Tiny panel ID tag at top-left corner of ruler margin
    cdraw.text((6, 6), panel_id, fill=OLD_BOX_COLOR, font=font_sm)
    return canvas


def build_recut_cards(
    work_dir: Path,
    curation_path: Path,
    pad_px: int = DEFAULT_RECUT_PAD_PX,
    out_dir: Path | None = None,
    quality: int = DEFAULT_CARD_QUALITY,
) -> dict[str, Any]:
    """Build +pad_px zoomed ruler cards for every panel_id in curation.json['recuts']."""
    panels_path = work_dir / "panels.json"
    if not panels_path.is_file():
        raise FileNotFoundError(f"panels.json not found in {work_dir}")
    if not curation_path.is_file():
        raise FileNotFoundError(f"curation.json not found: {curation_path}")

    manifest = json.loads(panels_path.read_text(encoding="utf-8-sig"))
    PanelsManifest.model_validate(manifest)
    panels_by_id = {p["panel_id"]: p for p in manifest["panels"]}

    recuts = _parse_recuts(json.loads(curation_path.read_text(encoding="utf-8-sig")))
    cards_dir = out_dir if out_dir is not None else (work_dir / "recut_cards")
    cards_dir.mkdir(parents=True, exist_ok=True)
    for old_card in cards_dir.glob("recut_*.jpg"):
        old_card.unlink()

    cards_meta: dict[str, dict[str, Any]] = {}
    if not recuts:
        meta = {"schema_version": 1, "pad_px": pad_px, "cards": cards_meta}
        (work_dir / "recut_cards_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        return meta

    reader, chunks_meta = _build_source_reader(work_dir)
    if reader is None or chunks_meta is None:
        raise FileNotFoundError(f"Source pages or chunks are required in {work_dir} to build re-cut cards")

    mode = chunks_meta["mode"]
    try:
        for item in recuts:
            pid = item["panel_id"]
            if pid not in panels_by_id:
                raise KeyError(f"Recut panel_id {pid!r} not found in panels.json")
            p = panels_by_id[pid]
            img_path = work_dir / p["image_path"]
            with Image.open(img_path) as pim:
                p_rgb = pim.convert("RGB")
                old_box, ref_w, ref_h, fb_chunk = resolve_panel_source_box(p, p_rgb, reader, chunks_meta)
                p_rgb.close()

            ox1, oy1, ox2, oy2 = old_box
            cx1 = max(0, ox1 - pad_px)
            cy1 = max(0, oy1 - pad_px)
            cx2 = min(ref_w, ox2 + pad_px)
            cy2 = min(ref_h, oy2 + pad_px)
            cw = max(1, cx2 - cx1)
            ch = max(1, cy2 - cy1)

            ctx_img = reader.crop_global_box((cx1, cy1, cx2, cy2), fb_chunk).convert("RGB")
            old_local = (ox1 - cx1, oy1 - cy1, ox2 - cx1, oy2 - cy1)
            card_img = _draw_ruler_card(ctx_img, old_local, pid)
            ctx_img.close()

            card_file = cards_dir / f"recut_{pid}.jpg"
            card_img.save(card_file, format="JPEG", quality=quality, optimize=True)
            card_img.close()

            try:
                rel_card = str(card_file.relative_to(work_dir)).replace("\\", "/")
            except ValueError:
                rel_card = str(card_file)

            old_card_bbox = [
                max(0, min(999, round(old_local[1] / ch * 1000))),
                max(0, min(999, round(old_local[0] / cw * 1000))),
                max(1, min(1000, round(old_local[3] / ch * 1000))),
                max(1, min(1000, round(old_local[2] / cw * 1000))),
            ]
            cards_meta[pid] = {
                "panel_id": pid,
                "card_path": rel_card,
                "reason": item["reason"],
                "page_scope": "strip" if mode == "manhwa" else f"page_{int(p['chunk_or_page'])}",
                "page_number": int(p["chunk_or_page"]),
                "ref_width": ref_w,
                "ref_height": ref_h,
                "context_xyxy": [cx1, cy1, cx2, cy2],
                "old_xyxy": [ox1, oy1, ox2, oy2],
                "old_card_bbox": old_card_bbox,
                "card_margin_left": RULER_MARGIN_LR,
                "card_margin_top": RULER_MARGIN_TB,
                "card_image_width": cw,
                "card_image_height": ch,
            }
    finally:
        reader.close()

    meta = {"schema_version": 1, "pad_px": pad_px, "cards": cards_meta}
    (work_dir / "recut_cards_meta.json").write_text(
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return meta


def card_bbox_to_source_xyxy(
    card_bbox: list[float] | tuple[float, ...],
    card_meta: dict[str, Any],
) -> tuple[int, int, int, int]:
    """Map Mode 4 card 0-1000 bbox [y_min, x_min, y_max, x_max] back to exact source pixel (x1, y1, x2, y2)."""
    if not isinstance(card_bbox, (list, tuple)) or len(card_bbox) != 4:
        raise ValueError(f"bbox must be [y_min, x_min, y_max, x_max], got {card_bbox!r}")
    y_min, x_min, y_max, x_max = [float(v) for v in card_bbox]
    if not (0.0 <= y_min < y_max <= 1000.0 and 0.0 <= x_min < x_max <= 1000.0):
        raise ValueError(
            f"bbox values must satisfy 0 <= y_min < y_max <= 1000 and 0 <= x_min < x_max <= 1000, got {card_bbox!r}"
        )

    cx1, cy1, cx2, cy2 = [int(v) for v in card_meta["context_xyxy"]]
    ref_w = int(card_meta["ref_width"])
    ref_h = int(card_meta["ref_height"])
    cw = max(1, cx2 - cx1)
    ch = max(1, cy2 - cy1)

    sx1 = max(0, min(ref_w - 1, cx1 + round(x_min / 1000.0 * cw)))
    sx2 = max(sx1 + 1, min(ref_w, cx1 + round(x_max / 1000.0 * cw)))
    sy1 = max(0, min(ref_h - 1, cy1 + round(y_min / 1000.0 * ch)))
    sy2 = max(sy1 + 1, min(ref_h, cy1 + round(y_max / 1000.0 * ch)))
    return (sx1, sy1, sx2, sy2)


def validate_recuts_fixed(data: Any) -> list[dict[str, Any]]:
    """Validate Mode 4 recuts_fixed.json schema: {'fixes': [{'panel_id': str, 'bbox': [y1, x1, y2, x2]}]}."""
    if not isinstance(data, dict) or not isinstance(data.get("fixes"), list):
        raise ValueError("recuts_fixed.json must be a JSON object with a 'fixes' list")
    validated: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, item in enumerate(data["fixes"]):
        if not isinstance(item, dict):
            raise ValueError(f"fixes[{idx}] must be an object, got {item!r}")
        pid = str(item.get("panel_id", "")).strip()
        if not pid:
            raise ValueError(f"fixes[{idx}] missing non-empty 'panel_id'")
        if pid in seen:
            raise ValueError(f"duplicate panel_id {pid!r} in recuts_fixed.json")
        bbox = item.get("bbox")
        if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
            raise ValueError(f"fixes[{idx}] ({pid}) invalid bbox {bbox!r}; expected [y_min, x_min, y_max, x_max]")
        try:
            y_min, x_min, y_max, x_max = [int(round(float(v))) for v in bbox]
        except (TypeError, ValueError) as exc:
            raise ValueError(f"fixes[{idx}] ({pid}) non-numeric bbox {bbox!r}") from exc
        if not (0 <= y_min < y_max <= 1000 and 0 <= x_min < x_max <= 1000):
            raise ValueError(
                f"fixes[{idx}] ({pid}) bbox out of bounds or inverted: {[y_min, x_min, y_max, x_max]}"
            )
        seen.add(pid)
        validated.append({"panel_id": pid, "bbox": [y_min, x_min, y_max, x_max]})
    return validated


def trim_blank_outer_slivers(
    img: Image.Image,
    white_min: int = 245,
    black_max: int = 10,
    min_dim: int = MIN_RECUT_DIM_PX,
) -> tuple[Image.Image, tuple[int, int, int, int]]:
    """Strip completely blank uniform pure-white (>=245) or pure-black (<=10) outer border strips on all 4 edges.

    Strictly checks ALL pixels on each outer row/column so artwork, text, borders, or gradients are never trimmed.
    Returns (trimmed_img, (dl, dt, dr, db)) pixel insets removed from left/top/right/bottom.
    """
    arr = np.asarray(img.convert("RGB") if img.mode != "RGB" else img, dtype=np.uint8)
    h, w = arr.shape[:2]
    if h <= min_dim and w <= min_dim:
        return img, (0, 0, 0, 0)

    row_blank = (arr.min(axis=(1, 2)) >= white_min) | (arr.max(axis=(1, 2)) <= black_max)
    col_blank = (arr.min(axis=(0, 2)) >= white_min) | (arr.max(axis=(0, 2)) <= black_max)

    top = 0
    bottom = h
    while (bottom - top) > min_dim and row_blank[top]:
        top += 1
    while (bottom - top) > min_dim and row_blank[bottom - 1]:
        bottom -= 1

    left = 0
    right = w
    while (right - left) > min_dim and col_blank[left]:
        left += 1
    while (right - left) > min_dim and col_blank[right - 1]:
        right -= 1

    dl, dt, dr, db = left, top, w - right, h - bottom
    if dl == 0 and dt == 0 and dr == 0 and db == 0:
        return img, (0, 0, 0, 0)
    return img.crop((left, top, right, bottom)), (dl, dt, dr, db)


def apply_recuts(
    work_dir: Path,
    fixes_path: Path,
    meta_path: Path | None = None,
) -> dict[str, Any]:
    """Apply Mode 4 fixes: map card 0-1000 coords -> source px, re-crop PNGs, update & validate panels.json."""
    panels_path = work_dir / "panels.json"
    if not panels_path.is_file():
        raise FileNotFoundError(f"panels.json not found in {work_dir}")
    if not fixes_path.is_file():
        raise FileNotFoundError(f"recuts_fixed.json not found: {fixes_path}")
    actual_meta = meta_path if meta_path is not None else (work_dir / "recut_cards_meta.json")
    if not actual_meta.is_file():
        raise FileNotFoundError(f"recut_cards_meta.json not found: {actual_meta}")

    manifest = json.loads(panels_path.read_text(encoding="utf-8-sig"))
    PanelsManifest.model_validate(manifest)
    panels_by_id = {p["panel_id"]: p for p in manifest["panels"]}

    cards_meta = json.loads(actual_meta.read_text(encoding="utf-8-sig")).get("cards", {})
    fixes = validate_recuts_fixed(json.loads(fixes_path.read_text(encoding="utf-8-sig")))

    applied: list[dict[str, Any]] = []
    if fixes:
        reader, chunks_meta = _build_source_reader(work_dir)
        if reader is None or chunks_meta is None:
            raise FileNotFoundError(f"Source pages or chunks are required in {work_dir} to apply re-cuts")
        mode = chunks_meta["mode"]
        page_spans = chunks_meta["page_spans"]
        chunk_list = chunks_meta["chunks"]
        try:
            for fix in fixes:
                pid = fix["panel_id"]
                if pid not in panels_by_id:
                    raise KeyError(f"Fix panel_id {pid!r} not found in panels.json")
                if pid not in cards_meta:
                    raise KeyError(f"Fix panel_id {pid!r} not found in recut_cards_meta.json")
                cmeta = cards_meta[pid]
                new_xyxy = card_bbox_to_source_xyxy(fix["bbox"], cmeta)
                nw, nh = new_xyxy[2] - new_xyxy[0], new_xyxy[3] - new_xyxy[1]
                if nw < MIN_RECUT_DIM_PX or nh < MIN_RECUT_DIM_PX:
                    raise ValueError(f"Recut for {pid} too small: {nw}x{nh} px (min {MIN_RECUT_DIM_PX})")

                p = panels_by_id[pid]
                fb_chunk = (
                    next((c for c in chunk_list if int(c.get("page_number", -1)) == int(cmeta["page_number"])), chunk_list[0])
                    if mode == "manga"
                    else chunk_list[0]
                )
                crop = reader.crop_global_box(new_xyxy, fb_chunk).convert("RGB")
                trimmed_crop, (dl, dt, dr, db) = trim_blank_outer_slivers(crop)
                if trimmed_crop is not crop:
                    crop.close()
                    crop = trimmed_crop
                    new_xyxy = (
                        new_xyxy[0] + dl,
                        new_xyxy[1] + dt,
                        new_xyxy[2] - dr,
                        new_xyxy[3] - db,
                    )
                out_img_path = work_dir / p["image_path"]
                out_img_path.parent.mkdir(parents=True, exist_ok=True)
                crop.save(out_img_path, format="PNG")
                old_size = list(p.get("source_size") or [0, 0])
                new_size = [crop.width, crop.height]
                crop.close()

                ref_w = int(cmeta["ref_width"])
                ref_h = int(cmeta["ref_height"])
                ny1 = max(0, min(999, round(new_xyxy[1] / ref_h * 1000)))
                nx1 = max(0, min(999, round(new_xyxy[0] / ref_w * 1000)))
                ny2 = max(ny1 + 1, min(1000, round(new_xyxy[3] / ref_h * 1000)))
                nx2 = max(nx1 + 1, min(1000, round(new_xyxy[2] / ref_w * 1000)))
                p["bbox"] = [ny1, nx1, ny2, nx2]
                p["source_size"] = new_size
                if mode == "manhwa" and page_spans:
                    p["chunk_or_page"] = _owning_page(new_xyxy[1], new_xyxy[3], page_spans)

                applied.append(
                    {
                        "panel_id": pid,
                        "card_bbox": fix["bbox"],
                        "old_xyxy": cmeta["old_xyxy"],
                        "new_xyxy": list(new_xyxy),
                        "old_size": old_size,
                        "new_size": new_size,
                        "sliver_trim": [dl, dt, dr, db],
                    }
                )
        finally:
            reader.close()

    PanelsManifest.model_validate(manifest)
    panels_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    report = {
        "schema_version": 1,
        "applied_count": len(applied),
        "applied": applied,
    }
    (work_dir / "recut_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    val = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_DIR / "validate_stage.py"),
            "--stage",
            "panels",
            "--file",
            str(panels_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if val.returncode != 0:
        raise RuntimeError(f"validate_stage.py failed after apply-recuts: {val.stderr or val.stdout}")

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="recut_panels.py",
        description="Build +350px zoomed 0-1000 ruler cards and apply Mode 4 exact panel re-cuts before apply_curation.py.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build-cards", help="Generate zoomed ruler cards for curation.json['recuts'].")
    p_build.add_argument("--work-dir", required=True, type=Path, help="Chapter directory with panels.json + source pages.")
    p_build.add_argument("--curation", required=True, type=Path, help="curation.json containing 'recuts'.")
    p_build.add_argument("--pad", type=int, default=DEFAULT_RECUT_PAD_PX, help="Context padding in px (default: 350).")
    p_build.add_argument("--out-dir", type=Path, default=None, help="Output folder (default: <work-dir>/recut_cards).")
    p_build.add_argument("--quality", type=int, default=DEFAULT_CARD_QUALITY, help="JPEG quality (default: 85).")
    p_build.add_argument("--verbose", action="store_true", help="Print full JSON to stdout.")

    p_apply = sub.add_parser("apply-recuts", help="Apply Mode 4 recuts_fixed.json and validate panels.json.")
    p_apply.add_argument("--work-dir", required=True, type=Path, help="Chapter directory with panels.json + source pages.")
    p_apply.add_argument("--fixes", required=True, type=Path, help="Mode 4 recuts_fixed.json path.")
    p_apply.add_argument("--meta", type=Path, default=None, help="recut_cards_meta.json override path.")
    p_apply.add_argument("--verbose", action="store_true", help="Print full JSON to stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "build-cards":
            meta = build_recut_cards(args.work_dir, args.curation, pad_px=args.pad, out_dir=args.out_dir, quality=args.quality)
            summary = [
                f"OK: Built {len(meta['cards'])} zoomed re-cut card(s) (pad={meta['pad_px']}px) -> {args.work_dir / 'recut_cards_meta.json'}"
            ]
            emit_cli_result(args.work_dir, "recut_build_cards", meta, summary, verbose=args.verbose)
        else:
            rep = apply_recuts(args.work_dir, args.fixes, meta_path=args.meta)
            summary = [f"OK: Applied {rep['applied_count']} panel re-cut(s) and validated panels.json"]
            emit_cli_result(args.work_dir, "recut_apply", rep, summary, verbose=args.verbose)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
