#!/usr/bin/env python3
"""Validate pipeline stage JSON files and run the Pre-Voiceover Sync Audit gate."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import sys
import textwrap
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont
from pydantic import ValidationError

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from cli_log import emit_cli_result  # noqa: E402
from schemas import STAGE_MODELS, normalize_panel_weights  # noqa: E402


def compute_storyboard_sha256(sb_data: dict[str, Any]) -> str:
    """Return canonical SHA256 digest of storyboard content for audit stamp matching."""
    canonical = json.dumps(sb_data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_audit_font(size: int = 18, bold: bool = False) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    """Load Devanagari-capable UI font (Nirmala/Noto) with clean Pillow fallback."""
    candidates = (
        [
            r"C:\Windows\Fonts\NirmalaB.ttf",
            r"C:\Windows\Fonts\Nirmala.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
            "arialbd.ttf",
            "DejaVuSans-Bold.ttf",
        ]
        if bold
        else [
            r"C:\Windows\Fonts\Nirmala.ttf",
            r"C:\Windows\Fonts\Mangal.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
            "arial.ttf",
            "DejaVuSans.ttf",
        ]
    )
    for cand in candidates:
        try:
            return ImageFont.truetype(cand, size=size)
        except OSError:
            continue
    return ImageFont.load_default()


def audit_storyboard_sync(
    sb_data: dict[str, Any],
    panels_data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run structural Pre-Voiceover Sync Audit checks on a storyboard (+ optional panels.json)."""
    beats = sb_data.get("beats") or []
    errors: list[str] = []
    warnings: list[str] = []

    covered: list[str] = []
    seen_set: set[str] = set()
    prev_idx = 0

    for beat in beats:
        bid = str(beat.get("beat_id", "?"))
        pids = beat.get("panel_ids") or []
        weights = beat.get("panel_weights")

        if not (1 <= len(pids) <= 3):
            errors.append(f"{bid}: panel_ids count {len(pids)} outside allowed [1..3]")

        if weights is not None:
            try:
                norm_w = normalize_panel_weights(weights, len(pids))
            except ValueError as exc:
                errors.append(f"{bid}: {exc}")
                norm_w = None
            if norm_w is not None and abs(sum(norm_w) - 1.0) > 1e-4:
                errors.append(f"{bid}: normalized panel_weights sum {sum(norm_w):.6f} != 1.0")
        elif len(pids) == 3:
            warnings.append(
                f"{bid}: uses 3 panels without panel_weights (equal 1/3 split; set panel_weights if a setup shot precedes a reveal)"
            )

        for pid in pids:
            if pid in seen_set:
                errors.append(f"{bid}: duplicate panel_id {pid!r} already used in an earlier beat")
            seen_set.add(pid)
            covered.append(pid)
            try:
                idx = int(str(pid).split("_")[1])
            except (IndexError, ValueError):
                errors.append(f"{bid}: invalid panel_id format {pid!r}")
                continue
            if idx <= prev_idx:
                errors.append(f"{bid}: non-monotonic panel order {pid} after p_{prev_idx:04d}")
            elif prev_idx > 0 and idx != prev_idx + 1:
                errors.append(f"{bid}: accidental panel gap between p_{prev_idx:04d} and {pid}")
            elif prev_idx == 0 and idx != 1:
                errors.append(f"{bid}: first covered panel is {pid}, expected p_0001")
            prev_idx = max(prev_idx, idx)

    expected_panels: list[str] = []
    if panels_data is not None:
        expected_panels = [str(p["panel_id"]) for p in panels_data.get("panels", [])]
        expected_set = set(expected_panels)
        unknown = [pid for pid in covered if pid not in expected_set]
        missing = [pid for pid in expected_panels if pid not in seen_set]
        if unknown:
            errors.append(f"unknown panel_ids not in panels.json: {unknown}")
        if missing:
            errors.append(f"uncovered panels missing from storyboard: {missing}")

    return {
        "schema_version": 1,
        "status": "PASS" if not errors else "FAIL",
        "chapter_id": sb_data.get("chapter_id", ""),
        "chapter_number": sb_data.get("chapter_number"),
        "storyboard_sha256": compute_storyboard_sha256(sb_data),
        "total_beats": len(beats),
        "total_covered_panels": len(covered),
        "expected_panels": len(expected_panels) if panels_data is not None else len(covered),
        "errors": errors,
        "warnings": warnings,
    }


def _resolve_panel_image_map(work_dir: Path, panels_data: dict[str, Any] | None) -> dict[str, Path]:
    mapping: dict[str, Path] = {}
    if panels_data is not None:
        for p in panels_data.get("panels", []):
            rel = p.get("image_path")
            if rel:
                cand = work_dir / rel
                if cand.is_file():
                    mapping[str(p["panel_id"])] = cand
    panels_dir = work_dir / "panels"
    if panels_dir.is_dir():
        for png in sorted(panels_dir.glob("p_*.png")):
            mapping.setdefault(png.stem, png)
    return mapping


def generate_sync_audit_sheets(
    sb_data: dict[str, Any],
    work_dir: Path,
    out_dir: Path,
    panels_data: dict[str, Any] | None = None,
    beat_ids: list[str] | None = None,
    beats_per_sheet: int = 4,
    quality: int = 85,
) -> dict[str, Any]:
    """Build compact Beat-vs-Panel Sync Audit sheets pairing each beat's panels with its Hindi narration."""
    audit_report = audit_storyboard_sync(sb_data, panels_data=panels_data)
    panel_imgs = _resolve_panel_image_map(work_dir, panels_data)

    beats = list(sb_data.get("beats") or [])
    if beat_ids:
        want = set(beat_ids)
        beats = [b for b in beats if b.get("beat_id") in want]

    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("sync_audit_*.jpg"):
        old.unlink()

    sheet_w = 1600
    row_h = 300
    header_h = 38
    panel_area_w = 720
    pad = 10

    f_hdr = _load_audit_font(17, bold=True)
    f_lbl = _load_audit_font(14, bold=True)
    f_nar = _load_audit_font(18, bold=False)

    num_sheets = max(1, math.ceil(len(beats) / max(1, beats_per_sheet)))
    sheet_paths: list[str] = []

    for s_idx in range(num_sheets):
        batch = beats[s_idx * beats_per_sheet : (s_idx + 1) * beats_per_sheet]
        sheet_h = max(row_h, len(batch) * row_h)
        canvas = Image.new("RGB", (sheet_w, sheet_h), (16, 18, 24))
        draw = ImageDraw.Draw(canvas)

        for r_idx, beat in enumerate(batch):
            y0 = r_idx * row_h
            bid = str(beat.get("beat_id", "?"))
            pids = list(beat.get("panel_ids") or [])
            raw_w = beat.get("panel_weights")
            if raw_w and len(raw_w) == len(pids):
                w_tot = sum(float(x) for x in raw_w) or 1.0
                weights = [float(x) / w_tot for x in raw_w]
                w_str = "[" + ", ".join(f"{w:.0%}" for w in weights) + "]"
            else:
                weights = [1.0 / max(1, len(pids))] * len(pids)
                w_str = f"equal ({1.0 / max(1, len(pids)):.0%} each)"

            emo = beat.get("emotion", "")
            preset = (beat.get("preset") or {}).get("name", "")
            hdr_bg = (36, 44, 64) if audit_report["status"] == "PASS" else (78, 28, 32)
            draw.rectangle([2, y0 + 2, sheet_w - 3, y0 + row_h - 3], fill=(24, 26, 34), outline=(70, 76, 94), width=2)
            draw.rectangle([2, y0 + 2, sheet_w - 3, y0 + header_h], fill=hdr_bg)
            hdr_txt = f"{bid} | panels={pids} | weights={w_str} | {emo}/{preset}"
            draw.text((12, y0 + 8), hdr_txt, fill=(245, 248, 255), font=f_hdr)

            # Left: beat panels side-by-side
            slot_w = max(40, (panel_area_w - pad * (len(pids) + 1)) // max(1, len(pids)))
            slot_h = row_h - header_h - 2 * pad
            for p_i, pid in enumerate(pids):
                sx0 = pad + p_i * (slot_w + pad)
                sy0 = y0 + header_h + pad
                draw.rectangle([sx0, sy0, sx0 + slot_w, sy0 + slot_h], fill=(12, 12, 16), outline=(55, 60, 76), width=1)
                p_path = panel_imgs.get(pid)
                if p_path and p_path.is_file():
                    with Image.open(p_path) as pim:
                        rgb = pim.convert("RGB")
                        sc = min(slot_w / rgb.width, slot_h / rgb.height)
                        tw, th = max(1, round(rgb.width * sc)), max(1, round(rgb.height * sc))
                        thumb = rgb.resize((tw, th), Image.Resampling.LANCZOS)
                        canvas.paste(thumb, (sx0 + (slot_w - tw) // 2, sy0 + (slot_h - th) // 2))
                else:
                    draw.text((sx0 + 8, sy0 + slot_h // 2 - 10), f"MISSING\n{pid}", fill=(255, 110, 110), font=f_lbl)
                pill_txt = f"{pid} ({weights[p_i]:.0%})"
                draw.rectangle([sx0 + 2, sy0 + 2, sx0 + 118, sy0 + 24], fill=(12, 14, 20))
                draw.text((sx0 + 6, sy0 + 4), pill_txt, fill=(255, 225, 130), font=f_lbl)

            # Right: Hindi narration line wrapped cleanly
            tx0 = panel_area_w + 14
            ty0 = y0 + header_h + 12
            draw.line([(panel_area_w + 2, y0 + header_h + 6), (panel_area_w + 2, y0 + row_h - 8)], fill=(65, 72, 92), width=2)
            nar = str(beat.get("narration", "")).strip()
            wrapped = textwrap.wrap(nar, width=62)[:9]
            for l_i, line in enumerate(wrapped):
                draw.text((tx0, ty0 + l_i * 26), line, fill=(238, 242, 248), font=f_nar)

        out_jpg = out_dir / f"sync_audit_{s_idx + 1:04d}.jpg"
        canvas.save(out_jpg, format="JPEG", quality=quality, optimize=True)
        sheet_paths.append(str(out_jpg))

    audit_report["sheets"] = sheet_paths
    audit_report["vision_sync_approved"] = False
    audit_report["approved_notes"] = ""
    if not audit_report["errors"]:
        audit_report["status"] = "PENDING_VISION_REVIEW"
    report_path = out_dir / "sync_audit_report.json"
    report_path.write_text(json.dumps(audit_report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    audit_report["report_path"] = str(report_path)
    return audit_report


def approve_sync_audit(
    sb_data: dict[str, Any],
    out_dir: Path,
    panels_data: dict[str, Any] | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Flip PENDING_VISION_REVIEW -> PASS after human/agent visual inspection of sync_audit_*.jpg."""
    report_path = out_dir / "sync_audit_report.json"
    if not report_path.is_file():
        raise FileNotFoundError(
            f"sync_audit_report.json not found in {out_dir}; run --sync-audit and inspect sync_audit_*.jpg first."
        )
    rep = json.loads(report_path.read_text(encoding="utf-8-sig"))
    fresh_audit = audit_storyboard_sync(sb_data, panels_data=panels_data)
    if fresh_audit["errors"]:
        raise ValueError("Cannot approve sync audit with structural errors: " + "; ".join(fresh_audit["errors"]))
    expected_sha = fresh_audit["storyboard_sha256"]
    if rep.get("storyboard_sha256") != expected_sha:
        raise ValueError(
            "storyboard.json changed since --sync-audit sheets were generated; re-run --sync-audit and inspect the refreshed sheets before approving."
        )
    sheets = rep.get("sheets") or []
    if not sheets or not any(Path(s).is_file() for s in sheets):
        raise FileNotFoundError(f"No sync_audit_*.jpg sheets found for {report_path}; re-run --sync-audit first.")

    rep["vision_sync_approved"] = True
    rep["status"] = "PASS"
    rep["approved_notes"] = notes.strip()
    rep["approved_at"] = datetime.now(timezone.utc).isoformat()
    rep["report_path"] = str(report_path)
    report_path.write_text(json.dumps(rep, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return rep


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="validate_stage.py",
        description="Validate a manga-editor pipeline JSON artifact against schemas.py and run Pre-Voiceover Sync Audit.",
    )
    parser.add_argument(
        "--stage",
        required=True,
        choices=sorted(STAGE_MODELS.keys()),
        help="Pipeline stage contract to validate against.",
    )
    parser.add_argument(
        "--file",
        required=True,
        type=Path,
        help="Path to the JSON file to validate.",
    )
    parser.add_argument(
        "--panels",
        type=Path,
        default=None,
        help="Optional path to panels.json (defaults to <file.parent>/panels.json when --sync-audit is set).",
    )
    parser.add_argument(
        "--sync-audit",
        action="store_true",
        help="Run structural sync checks + generate compact Beat-vs-Panel Sync Audit sheets (sets status=PENDING_VISION_REVIEW).",
    )
    parser.add_argument(
        "--approve-sync-audit",
        action="store_true",
        help="Confirm visual sync inspection of sync_audit_*.jpg and flip status to PASS (requires matching storyboard SHA256).",
    )
    parser.add_argument(
        "--notes",
        default="",
        help="Optional visual review notes recorded by --approve-sync-audit.",
    )
    parser.add_argument(
        "--audit-dir",
        type=Path,
        default=None,
        help="Output directory for sync_audit_*.jpg and sync_audit_report.json (default: <file.parent>/sync_audit).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Print full JSON validation/audit payload to stdout instead of compact summary.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    file_path: Path = args.file
    if not file_path.is_file():
        print(f"ERROR: File not found: {file_path}", file=sys.stderr)
        return 1

    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        print(f"ERROR: Invalid JSON in {file_path}: {exc}", file=sys.stderr)
        return 1

    model_cls = STAGE_MODELS[args.stage]
    try:
        model_cls.model_validate(raw)
    except ValidationError as exc:
        print(f"VALIDATION FAILED for stage '{args.stage}' ({file_path}):", file=sys.stderr)
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            print(f"  - {loc}: {err.get('msg')}", file=sys.stderr)
        return 1

    payload: dict[str, Any] = {
        "schema_version": 1,
        "status": "PASS",
        "stage": args.stage,
        "model": model_cls.__name__,
        "file": str(file_path),
    }
    summary_lines: list[str] = [f"OK: {file_path} passed '{args.stage}' validation ({model_cls.__name__})."]

    if args.stage == "storyboard":
        if args.sync_audit and args.approve_sync_audit:
            print(
                "ERROR: Cannot combine --sync-audit and --approve-sync-audit; generate sheets first, visually inspect every sheet, then approve.",
                file=sys.stderr,
            )
            return 1

        panels_path: Path | None = args.panels
        if panels_path is None and (args.sync_audit or args.approve_sync_audit or args.audit_dir is not None):
            auto_panels = file_path.parent / "panels.json"
            if auto_panels.is_file():
                panels_path = auto_panels
        panels_data = None
        if panels_path is not None:
            if not panels_path.is_file():
                print(f"ERROR: panels.json not found: {panels_path}", file=sys.stderr)
                return 1
            panels_data = json.loads(panels_path.read_text(encoding="utf-8-sig"))

        out_dir = args.audit_dir or (file_path.parent / "sync_audit")
        if args.approve_sync_audit:
            try:
                approved = approve_sync_audit(raw, out_dir, panels_data=panels_data, notes=args.notes)
            except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
                print(f"SYNC AUDIT APPROVAL FAILED for {file_path}: {exc}", file=sys.stderr)
                return 1
            payload = {**payload, **approved}
            summary_lines = [
                (
                    f"SYNC AUDIT APPROVED: {approved['report_path']} flipped to PASS "
                    f"({approved['total_beats']} beats, {approved['total_covered_panels']} panels)."
                ),
                summary_lines[0],
            ]
        elif args.sync_audit or args.audit_dir is not None:
            audit_res = generate_sync_audit_sheets(raw, file_path.parent, out_dir, panels_data=panels_data)
            if audit_res["errors"]:
                print(f"SYNC AUDIT FAILED for {file_path}:", file=sys.stderr)
                for err in audit_res["errors"]:
                    print(f"  - {err}", file=sys.stderr)
                return 1
            payload = {**payload, **audit_res, "status": audit_res["status"]}
            summary_lines = [
                (
                    f"SYNC AUDIT PENDING_VISION_REVIEW: {len(audit_res['sheets'])} sheet(s) written to {audit_res['report_path']} "
                    f"({audit_res['total_beats']} beats, {audit_res['total_covered_panels']} panels). "
                    "Inspect sync_audit_*.jpg via read_file before running --approve-sync-audit."
                ),
                summary_lines[0],
            ]
        else:
            audit_res = audit_storyboard_sync(raw, panels_data=panels_data)
            if audit_res["errors"]:
                print(f"SYNC AUDIT FAILED for {file_path}:", file=sys.stderr)
                for err in audit_res["errors"]:
                    print(f"  - {err}", file=sys.stderr)
                return 1
            payload = {**payload, **audit_res}

    emit_cli_result(file_path.parent, "validate_stage", payload, summary_lines, verbose=args.verbose)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
