#!/usr/bin/env python3
"""Automated smoke tests for Phase 3/3.6 PDF extraction, seam union, gutter text, contact sheets, and curation."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path

import fitz  # PyMuPDF
from PIL import Image

SCRIPTS_DIR = Path(__file__).resolve().parent


def _run_cli(script_name: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPTS_DIR / script_name), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def _make_synthetic_pdf(pdf_path: Path) -> None:
    """Create a 3-page PDF: promo page 1 + story pages 2-3 with a split panel across the break."""
    doc = fitz.open()
    # Page 1: fake promo page
    p1 = doc.new_page(width=400, height=500)
    p1.draw_rect(fitz.Rect(20, 20, 380, 480), color=(0.8, 0.2, 0.2), fill=(0.95, 0.9, 0.9))
    p1.insert_text((70, 240), "SCANLATION CREDITS\nJOIN DISCORD", fontsize=22, color=(0.1, 0.1, 0.1))

    # Page 2: Panel A (top) + top half of split Panel B (bottom)
    p2 = doc.new_page(width=400, height=500)
    p2.draw_rect(fitz.Rect(25, 25, 375, 220), color=(0, 0, 0), fill=(0.2, 0.45, 0.8), width=2)
    p2.draw_rect(fitz.Rect(25, 300, 375, 500), color=(0, 0, 0), fill=(0.85, 0.55, 0.2), width=2)

    # Page 3: bottom half of split Panel B (top) + Panel C (bottom)
    p3 = doc.new_page(width=400, height=500)
    p3.draw_rect(fitz.Rect(25, 0, 375, 220), color=(0, 0, 0), fill=(0.85, 0.55, 0.2), width=2)
    p3.draw_rect(fitz.Rect(25, 280, 375, 470), color=(0, 0, 0), fill=(0.25, 0.7, 0.4), width=2)

    doc.save(pdf_path)
    doc.close()


def test_help_flags() -> None:
    for script in (
        "extract_pdf.py",
        "stitch_and_chunk.py",
        "crop_and_prep_16x9.py",
        "build_contact_sheets.py",
        "apply_curation.py",
    ):
        res = _run_cli(script, ["--help"])
        assert res.returncode == 0, f"{script} --help failed: {res.stderr}"
        assert "usage:" in res.stdout.lower(), f"{script} --help missing usage"


def test_manhwa_seam_union_gutters_and_curation(tmp: Path) -> None:
    work_dir = tmp / "ch_0001_manhwa"
    pdf_path = tmp / "chapter_01.pdf"
    _make_synthetic_pdf(pdf_path)

    # 1. Extract PDF at 144 DPI -> 800x1000 px per page, stitched 800x2000
    res = _run_cli(
        "extract_pdf.py",
        ["--pdf", str(pdf_path), "--out-dir", str(work_dir), "--dpi", "144", "--thumb-width", "400"],
    )
    assert res.returncode == 0, f"extract_pdf failed: {res.stderr}"

    # 2. Stitch & chunk dropping page 1
    res = _run_cli(
        "stitch_and_chunk.py",
        [
            "--work-dir", str(work_dir),
            "--mode", "manhwa",
            "--dropped-pages", "1",
            "--chunk-height", "1100",
            "--overlap", "500",
            "--preview-width", "500",
        ],
    )
    assert res.returncode == 0, f"stitch_and_chunk failed: {res.stderr}"
    chunks_meta = json.loads((work_dir / "chunks_meta.json").read_text(encoding="utf-8"))
    assert len(chunks_meta["chunks"]) == 3  # [0..1100], [600..1700], [900..2000]
    assert chunks_meta["keep_full_chunks"] is False
    assert not list((work_dir / "chunks").glob("*.png")) if (work_dir / "chunks").exists() else True

    # Build detections testing:
    # - Panel A: [50..440] in chunk 1
    # - Panel B (split across seam!): global [600..1440] (840px tall)
    #   * Chunk 1 (0..1100) sees clipped top half [545..995] (global 600..1095)
    #   * Chunk 2 (600..1700) sees clipped bottom half / full lower body [0..764] (global 600..1440)
    #     OR chunk 2 starts at y=10 (global 610..1440) so seam union must merge [600..1095] + [700..1440] -> [600..1440]!
    # - Panel C: [1560..1940] in chunk 3
    # - Gutter texts with an overlap duplicate between chunk 1 and chunk 2!
    c1, c2, c3 = chunks_meta["chunks"]
    c1_y0, c1_h = int(c1["y_offset"]), int(c1["height"])
    c2_y0, c2_h = int(c2["y_offset"]), int(c2["height"])
    c3_y0, c3_h = int(c3["y_offset"]), int(c3["height"])

    detections = {
        "chunks": [
            {
                "chunk_id": "chunk_0001",
                "panels": [
                    [round((50 - c1_y0) / c1_h * 1000), 62, round((440 - c1_y0) / c1_h * 1000), 938],   # Panel A
                    [round((600 - c1_y0) / c1_h * 1000), 62, round((1095 - c1_y0) / c1_h * 1000), 938], # Panel B upper half (edge clipped)
                ],
                "gutter_texts": [
                    {"y_center": round((528 - c1_y0) / c1_h * 1000), "text": "SOMEONE ONCE SAID THIS."},
                ],
            },
            {
                "chunk_id": "chunk_0002",
                "panels": [
                    [round((700 - c2_y0) / c2_h * 1000), 62, round((1440 - c2_y0) / c2_h * 1000), 938], # Panel B lower extension -> global 700..1440
                ],
                "gutter_texts": [
                    {"y_center": 10, "text": "Someone once said this."},  # Duplicate in overlap zone
                    {"y_center": round((1480 - c2_y0) / c2_h * 1000), "text": "THOSE WHO ARE WEAK."},
                ],
            },
            {
                "chunk_id": "chunk_0003",
                "panels": [
                    [round((1560 - c3_y0) / c3_h * 1000), 62, round((1940 - c3_y0) / c3_h * 1000), 938], # Panel C (global 1560..1940)
                ],
                "gutter_texts": [
                    {"y_center": round((1480 - c3_y0) / c3_h * 1000), "text": "THOSE WHO ARE WEAK."}, # Duplicate in overlap zone
                    {"y_center": round((1967 - c3_y0) / c3_h * 1000), "text": "AND SO THE HUNT BEGINS."},
                ],
            },
        ]
    }
    det_path = work_dir / "detections.json"
    det_path.write_text(json.dumps(detections, indent=2), encoding="utf-8")

    # 3. Run crop_and_prep_16x9.py -> should union Panel B into 1 unbroken ~840px crop and dedup 5 gutter texts -> 3!
    res = _run_cli(
        "crop_and_prep_16x9.py",
        [
            "--work-dir", str(work_dir),
            "--detections", str(det_path),
            "--chapter-number", "1",
            "--series-slug", "test-series",
            "--title", "Seam Union Test",
        ],
    )
    assert res.returncode == 0, f"crop_and_prep_16x9 failed: {res.stderr}"

    manifest = json.loads((work_dir / "panels.json").read_text(encoding="utf-8"))
    assert len(manifest["panels"]) == 3, f"Expected 3 panels after seam union, got {len(manifest['panels'])}"
    # Panel B should cover ~840px height (global 600..1440)
    assert manifest["panels"][1]["source_size"][1] >= 820, (
        f"Seam union should merge upper+lower halves into >=820px, got {manifest['panels'][1]['source_size']}"
    )

    all_gutters = [
        t
        for p in manifest["panels"]
        for t in (p["gutter_text_before"] + p["gutter_text_after"])
    ]
    assert len(all_gutters) == 3, f"Expected 3 deduped gutter texts, got {all_gutters}"
    assert any("SOMEONE ONCE SAID THIS" in t.upper() for t in all_gutters)
    assert any("THOSE WHO ARE WEAK" in t.upper() for t in all_gutters)
    assert any("AND SO THE HUNT BEGINS" in t.upper() for t in all_gutters)

    # 4. Build 4x4 contact sheets (curate preset) AND 3x2 compressed story reading sheets (story preset)
    res = _run_cli("build_contact_sheets.py", ["--work-dir", str(work_dir)])
    assert res.returncode == 0, f"build_contact_sheets curate failed: {res.stderr}"
    sheets_meta = json.loads((work_dir / "contact_sheets_meta.json").read_text(encoding="utf-8"))
    assert sheets_meta["preset"] == "curate"
    assert sheets_meta["grid"] == "4x4"
    assert len(sheets_meta["sheets"]) == 1
    assert (work_dir / sheets_meta["sheets"][0]["image_path"]).is_file()

    res = _run_cli("build_contact_sheets.py", ["--work-dir", str(work_dir), "--preset", "story"])
    assert res.returncode == 0, f"build_contact_sheets story failed: {res.stderr}"
    story_meta = json.loads((work_dir / "story_sheets_meta.json").read_text(encoding="utf-8"))
    assert story_meta["preset"] == "story"
    assert story_meta["grid"] == "3x2"
    assert 1550 <= story_meta["sheet_width"] <= 1650
    assert story_meta["quality"] == 70
    assert len(story_meta["sheets"]) == 1
    assert (work_dir / story_meta["sheets"][0]["image_path"]).is_file()

    # 5. Apply curation: drop p_0002 (which carries gutter text) and verify text transfers cleanly!
    # First attach an explicit gutter_text_before on p_0002 if it went to p_0001/p_0003, so transfer is guaranteed tested
    curation_path = work_dir / "curation.json"
    curation_path.write_text(
        json.dumps(
            {
                "drops": [
                    {
                        "panel_id": "p_0001",
                        "reason": "Simulated blank transition frame",
                        "transfer_text_to": "p_0002",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    res = _run_cli("apply_curation.py", ["--work-dir", str(work_dir), "--curation", str(curation_path)])
    assert res.returncode == 0, f"apply_curation failed: {res.stderr}"

    curated = json.loads((work_dir / "panels.json").read_text(encoding="utf-8"))
    assert [p["panel_id"] for p in curated["panels"]] == ["p_0001", "p_0002"]
    assert [p["order"] for p in curated["panels"]] == [1, 2]
    assert not (work_dir / "panels" / "p_0003.png").exists(), "Stale p_0003.png should be removed after renumbering"
    curated_gutters = [
        t
        for p in curated["panels"]
        for t in (p["gutter_text_before"] + p["gutter_text_after"])
    ]
    assert len(curated_gutters) == 3, f"Zero gutter text may be lost after curation! Got {curated_gutters}"


def test_manga_reading_order(tmp: Path) -> None:
    work_dir = tmp / "ch_0002_manga"
    pdf_path = tmp / "manga.pdf"
    doc = fitz.open()
    page = doc.new_page(width=400, height=500)
    page.draw_rect(fitz.Rect(20, 20, 380, 480), color=(0, 0, 0))
    # Populate the 3 panel regions with real panel artwork so content-floor keeps them
    page.draw_rect(fitz.Rect(210, 30, 375, 220), color=(0, 0, 0), fill=(0.25, 0.45, 0.75))
    page.draw_rect(fitz.Rect(25, 30, 180, 220), color=(0, 0, 0), fill=(0.75, 0.35, 0.35))
    page.draw_rect(fitz.Rect(40, 260, 360, 455), color=(0, 0, 0), fill=(0.30, 0.65, 0.45))
    doc.save(pdf_path)
    doc.close()

    res = _run_cli("extract_pdf.py", ["--pdf", str(pdf_path), "--out-dir", str(work_dir), "--dpi", "144"])
    assert res.returncode == 0, res.stderr
    res = _run_cli("stitch_and_chunk.py", ["--work-dir", str(work_dir), "--mode", "manga"])
    assert res.returncode == 0, res.stderr

    det_path = work_dir / "detections.json"
    det_path.write_text(
        json.dumps(
            {
                "chunks": [
                    {
                        "chunk_id": "chunk_0001",
                        "panels": [
                            {"bbox": [50, 50, 450, 450], "ocr_text": "top-left (2nd)"},
                            {"bbox": [50, 520, 450, 950], "ocr_text": "top-right (1st)"},
                            {"bbox": [520, 100, 920, 900], "ocr_text": "bottom (3rd)"},
                        ],
                        "gutter_texts": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    res = _run_cli(
        "crop_and_prep_16x9.py",
        ["--work-dir", str(work_dir), "--detections", str(det_path), "--chapter-number", "2"],
    )
    assert res.returncode == 0, res.stderr
    manifest = json.loads((work_dir / "panels.json").read_text(encoding="utf-8"))
    assert [p["ocr_text"] for p in manifest["panels"]] == [
        "top-right (1st)",
        "top-left (2nd)",
        "bottom (3rd)",
    ]


def test_blank_chunk_filter_and_keep_full_chunks(tmp: Path) -> None:
    """Verify blank spacer chunks (>98.5% solid white/black, zero text/art) are skipped while sparse text chunks survive."""
    work_dir = tmp / "ch_0003_blank"
    pdf_path = tmp / "blank_spacer.pdf"
    doc = fitz.open()
    # Page 1: Colored panel at top (~800px height at 144 DPI -> 800x1000)
    p1 = doc.new_page(width=400, height=500)
    p1.draw_rect(fitz.Rect(30, 30, 370, 460), color=(0, 0, 0), fill=(0.25, 0.55, 0.8), width=2)
    # Pages 2-4: Huge solid white spacer (3000px tall -> produces an isolated 100% blank chunk!)
    for _ in range(3):
        doc.new_page(width=400, height=500)
    # Page 5: Sparse white page with ONLY small black narration text (~99% white, but real text ink!)
    p5 = doc.new_page(width=400, height=500)
    p5.insert_text((90, 250), "SOMEONE ONCE SAID THIS.", fontsize=18, color=(0, 0, 0))
    doc.save(pdf_path)
    doc.close()

    res = _run_cli("extract_pdf.py", ["--pdf", str(pdf_path), "--out-dir", str(work_dir), "--dpi", "144"])
    assert res.returncode == 0, res.stderr

    # Default run: skips blank spacer chunk AND omits chunks/*.png
    res = _run_cli(
        "stitch_and_chunk.py",
        ["--work-dir", str(work_dir), "--mode", "manhwa", "--chunk-height", "1200", "--overlap", "200"],
    )
    assert res.returncode == 0, res.stderr
    meta = json.loads((work_dir / "chunks_meta.json").read_text(encoding="utf-8"))
    assert meta["skipped_blank_count"] >= 1, f"Expected >=1 blank chunk skipped, got {meta['skipped_blank_count']}"
    assert not (work_dir / "chunks").exists() or not list((work_dir / "chunks").glob("*.png"))
    # Verify the sparse text chunk on Page 5 was NOT dropped!
    kept_pages = {p for c in meta["chunks"] for p in c["source_pages"]}
    assert 5 in kept_pages, f"Sparse narration text page 5 must NOT be skipped! kept={kept_pages}"

    # Debug flag --keep-full-chunks writes chunks/*.png when explicitly requested
    res = _run_cli(
        "stitch_and_chunk.py",
        ["--work-dir", str(work_dir), "--mode", "manhwa", "--chunk-height", "1200", "--overlap", "200", "--keep-full-chunks"],
    )
    assert res.returncode == 0, res.stderr
    meta_dbg = json.loads((work_dir / "chunks_meta.json").read_text(encoding="utf-8"))
    assert meta_dbg["keep_full_chunks"] is True
    assert len(list((work_dir / "chunks").glob("*.png"))) == len(meta_dbg["chunks"])


def test_gutter_coordinate_normalization_and_validation(tmp: Path) -> None:
    """Verify _normalize_gutter_list accepts y_center, y, and bbox, and fails loudly on missing coords."""
    sys.path.insert(0, str(SCRIPTS_DIR))
    import crop_and_prep_16x9  # noqa: E402

    norm = crop_and_prep_16x9._normalize_gutter_list(
        [
            {"y_center": 120, "text": "FIRST BOX"},
            {"y": 340.4, "text": "SECOND Y BOX"},
            {"bbox": [500, 100, 620, 900], "text": "THIRD BBOX"},
        ],
        chunk_id="chunk_0001",
    )
    assert norm == [
        {"y_center": 120, "text": "FIRST BOX"},
        {"y_center": 340, "text": "SECOND Y BOX"},
        {"y_center": 560, "text": "THIRD BBOX"},
    ], f"Unexpected normalized gutters: {norm}"

    try:
        crop_and_prep_16x9._normalize_gutter_list([{"text": "NO COORDS"}], chunk_id="chunk_0002")
    except ValueError as exc:
        assert "chunk_0002" in str(exc) and "NO COORDS" in str(exc)
    else:
        raise AssertionError("Expected ValueError when gutter_texts item lacks usable vertical coordinates")


def test_global_horizontal_white_margin_autotrim(tmp: Path) -> None:
    """Verify global horizontal white-margin auto-trim on letterboxed + white-void PDFs and full-bleed no-op."""
    import numpy as np

    # 1. Letterboxed PDF (~25% white side margins) + pure white-void page + speech bubble + edge banners
    lb_pdf = tmp / "letterboxed_white_void.pdf"
    doc = fitz.open()
    # Page 1: top scanlation banner + story panel inside [100, 300]
    p1 = doc.new_page(width=400, height=500)
    p1.draw_rect(fitz.Rect(0, 0, 400, 110), color=None, fill=(0.08, 0.08, 0.08))
    p1.draw_rect(fitz.Rect(100, 200, 300, 480), color=None, fill=(0.15, 0.35, 0.7))
    # Page 2: standard letterboxed story panel [100, 300] (~25% white margin each side)
    p2 = doc.new_page(width=400, height=500)
    p2.draw_rect(fitz.Rect(100, 30, 300, 470), color=None, fill=(0.2, 0.6, 0.4))
    # Page 3: pure white-void scene (must keep exact same global trimmed width!)
    doc.new_page(width=400, height=500)
    # Page 4: narrower interior scene [130, 270] (must NOT over-trim Page 2/5)
    p4 = doc.new_page(width=400, height=500)
    p4.draw_rect(fitz.Rect(130, 50, 270, 450), color=None, fill=(0.7, 0.3, 0.3))
    # Page 5: story panel [100, 300] + speech bubble extending slightly left to x=90
    p5 = doc.new_page(width=400, height=500)
    p5.draw_rect(fitz.Rect(100, 40, 300, 460), color=None, fill=(0.25, 0.4, 0.75))
    p5.draw_rect(fitz.Rect(90, 120, 120, 180), color=(0, 0, 0), fill=(0.95, 0.95, 0.95), width=2)
    # Page 6: story panel [100, 300] + bottom recruitment banner
    p6 = doc.new_page(width=400, height=500)
    p6.draw_rect(fitz.Rect(100, 20, 300, 220), color=None, fill=(0.45, 0.3, 0.65))
    p6.draw_rect(fitz.Rect(20, 340, 380, 490), color=None, fill=(0.1, 0.1, 0.1))
    doc.save(lb_pdf)
    doc.close()

    lb_dir = tmp / "out_letterboxed"
    res = _run_cli(
        "extract_pdf.py",
        ["--pdf", str(lb_pdf), "--out-dir", str(lb_dir), "--dpi", "144", "--thumb-width", "300"],
    )
    assert res.returncode == 0, f"extract_pdf failed on letterboxed PDF: {res.stderr}"
    assert "Auto-trim: width 800px ->" in res.stdout, f"Expected auto-trim log in stdout, got:\n{res.stdout}"

    lb_meta = json.loads((lb_dir / "pages_meta.json").read_text(encoding="utf-8"))
    trim = lb_meta["horizontal_trim"]
    assert trim["applied"] is True, f"Expected trim applied, got {trim}"
    assert trim["original_width"] == 800
    # At 144 DPI (2x), x=[90..300]pt -> [180..600]px (allow <=2px AA tolerance around vector stroke)
    assert 178 <= trim["x_min"] <= 181, f"Speech bubble left edge clipped or missed: {trim}"
    assert 599 <= trim["x_max"] <= 602, f"Unexpected x_max: {trim}"
    expected_w = trim["trimmed_width"]
    assert trim["excluded_banner_pages"] == [1, 6], f"Expected [1, 6] banners excluded, got {trim}"

    # Verify all 6 pages (including Page 3 pure white void) have exact same trimmed width & zero white pillars
    for p in lb_meta["pages"]:
        assert p["width"] == expected_w, f"Page {p['page_number']} width mismatch: {p['width']} != {expected_w}"
        with Image.open(lb_dir / p["image_path"]) as im:
            assert im.width == expected_w, f"On-disk PNG width mismatch for page {p['page_number']}"
            if p["page_number"] == 2:
                arr = np.asarray(im.convert("L"))
                # Page 2's panel starts ~20px inward from Page 5's speech bubble, with zero right white pillar
                assert arr[:, 0:15].min() >= 245, "Page 2 should preserve space for Page 5's speech bubble"
                assert arr[:, 20:25].min() < 245
                assert arr[:, -1].min() < 245 or arr[:, -2].min() < 245
            if p["page_number"] == 5:
                arr = np.asarray(im.convert("L"))
                # Speech bubble border at left edge & panel at right edge must survive with zero white pillars
                assert arr[:, 0].min() < 245 or arr[:, 1].min() < 245
                assert arr[:, -1].min() < 245 or arr[:, -2].min() < 245
                assert arr[240:360, 0:4].min() < 100, "Speech bubble border on Page 5 was clipped!"

    # 2. Normal full-bleed PDF (<=4% total margin) -> must remain 100% untouched
    fb_pdf = tmp / "full_bleed.pdf"
    doc = fitz.open()
    for color in ((0.2, 0.4, 0.7), (0.6, 0.3, 0.3), (0.3, 0.6, 0.4)):
        page = doc.new_page(width=400, height=500)
        # 5pt margin each side = 10/400 = 2.5% total <= 4% guard -> must NOT crop
        page.draw_rect(fitz.Rect(5, 10, 395, 490), color=None, fill=color)
    doc.save(fb_pdf)
    doc.close()

    fb_dir = tmp / "out_fullbleed"
    res = _run_cli(
        "extract_pdf.py",
        ["--pdf", str(fb_pdf), "--out-dir", str(fb_dir), "--dpi", "144"],
    )
    assert res.returncode == 0, f"extract_pdf failed on full-bleed PDF: {res.stderr}"
    assert "Auto-trim: skipped" in res.stdout, f"Expected skip log in stdout, got:\n{res.stdout}"

    fb_meta = json.loads((fb_dir / "pages_meta.json").read_text(encoding="utf-8"))
    assert fb_meta["horizontal_trim"]["applied"] is False
    for p in fb_meta["pages"]:
        assert p["width"] == 800, f"Full-bleed page {p['page_number']} was cropped to {p['width']}"
        with Image.open(fb_dir / p["image_path"]) as im:
            assert im.width == 800


def test_visual_hygiene_6_fixes_ingest_and_crop(tmp: Path) -> None:
    """Verify Fix #1 (white/black gutter trim), Fix #2 (gutter-snapped chunking + double-panel split), Fix #5 (edge shave), Fix #6 (filler drop)."""
    import numpy as np
    from PIL import ImageDraw

    sys.path.insert(0, str(SCRIPTS_DIR))
    import crop_and_prep_16x9  # noqa: E402
    import stitch_and_chunk  # noqa: E402

    # 1. Fix #2 (part 1): Gutter-aware chunk splitting avoids slicing through a face band
    strip = Image.new("RGB", (400, 3000), (255, 255, 255))
    sdraw = ImageDraw.Draw(strip)
    # Face/artwork block spanning y=850..1380 (nominal chunk_height=1200 would cut through y=1200!)
    sdraw.rectangle((40, 850, 360, 1380), fill=(180, 120, 90), outline=(20, 20, 20), width=3)
    sdraw.ellipse((140, 960, 260, 1280), fill=(240, 200, 175))
    # Lower block spanning y=1600..2800
    sdraw.rectangle((40, 1600, 360, 2800), fill=(60, 90, 140), outline=(20, 20, 20), width=3)
    windows, stats = stitch_and_chunk._compute_gutter_aware_chunk_windows(strip, chunk_height=1200, overlap=300)
    assert stats["snapped_cuts"] >= 1, f"Expected gutter-snapped cut, got {stats}"
    for w0, w1 in windows:
        # Neither start nor end may slice inside [855..1375] face/artwork block
        assert not (855 < w0 < 1375), f"Chunk start {w0} sliced through face block!"
        assert not (855 < w1 < 1375), f"Chunk end {w1} sliced through face block!"

    # 2. Fix #1 + #5: Trim both white AND black top/bottom gutters + stray <=6px border sliver + 4px left/right hairline shave
    dark_panel = Image.new("RGB", (400, 500), (10, 12, 16))
    # Add 2px bright white PDF hairline edges on left & right + stray 3px top dark border above 35px white gutter + 140px black top gutter
    ddraw = ImageDraw.Draw(dark_panel)
    ddraw.rectangle((0, 0, 399, 2), fill=(20, 20, 20))
    ddraw.rectangle((0, 3, 399, 38), fill=(255, 255, 255))
    ddraw.rectangle((0, 39, 399, 175), fill=(8, 8, 8))
    # Actual rich character artwork at y=180..390
    ddraw.rectangle((30, 180, 370, 390), fill=(45, 75, 130), outline=(210, 190, 140), width=4)
    ddraw.ellipse((130, 210, 270, 350), fill=(235, 190, 155))
    # 110px black bottom gutter
    ddraw.rectangle((0, 391, 399, 499), fill=(5, 5, 5))
    # 2px white hairlines along full height
    ddraw.rectangle((0, 0, 1, 499), fill=(252, 252, 252))
    ddraw.rectangle((398, 0, 399, 499), fill=(252, 252, 252))

    shaved, dl, dr = crop_and_prep_16x9._shave_horizontal_edges(dark_panel)
    assert dl >= 4 and dr >= 4
    s_arr = np.asarray(shaved)
    assert s_arr[:, 0].mean() < 80 and s_arr[:, -1].mean() < 80, "Outer white PDF hairline must be shaved cleanly"
    trimmed, ty1, ty2 = crop_and_prep_16x9._trim_empty_vertical_gutters(shaved)
    assert ty1 >= 175 and ty2 <= 395, f"Expected top/bottom white+black gutters trimmed, got {(ty1, ty2)}"

    # 3. Fix #2 (part 2): Substantial double-panel split (>=12% & >=120px gutter, >=450px sub-panels)
    # AND cohesive multi-bar montage (<450px bar or thin gutter) stays whole as 1 panel
    dbl = Image.new("RGB", (600, 1400), (10, 10, 12))
    dbld = ImageDraw.Draw(dbl)
    dbld.rectangle((20, 10, 580, 560), fill=(190, 110, 80))      # 550px >= 450px
    # Solid black gutter 561..779 (219px >= max(120, 12% of 1400 = 168px))
    dbld.rectangle((20, 780, 580, 1380), fill=(70, 140, 210))    # 600px >= 450px
    splits = crop_and_prep_16x9._split_double_panel_crop(dbl)
    assert len(splits) == 2, f"Expected substantial double panel split into 2, got {len(splits)}"
    assert splits[0][2] <= 565 and splits[1][1] >= 775

    montage = Image.new("RGB", (600, 1400), (10, 10, 12))
    mdraw = ImageDraw.Draw(montage)
    mdraw.rectangle((20, 10, 580, 380), fill=(40, 110, 165))      # 370px SFX rain bar (<450px -> keep cohesive!)
    mdraw.rectangle((20, 560, 580, 1380), fill=(50, 135, 190))    # 820px trees/rain below 180px black bar
    m_splits = crop_and_prep_16x9._split_double_panel_crop(montage)
    assert len(m_splits) == 1, f"Cohesive multi-bar montage (<450px strip) must stay 1 panel, got {len(m_splits)}"

    # 4. Fix #6: Void filler + flat grey cloud filler drop + colorful night sky preserve + raw pre-trim filler drop
    blank_filler = Image.new("RGB", (400, 400), (255, 255, 255))
    ImageDraw.Draw(blank_filler).text((160, 200), "......???", fill=(20, 20, 20))
    is_f, reason = crop_and_prep_16x9._is_zero_value_filler_panel(blank_filler)
    assert is_f, f"Empty void filler should be flagged: {reason}"

    from PIL import ImageFilter
    flat_cloud = Image.new("RGB", (1800, 600), (245, 245, 245))
    cdraw = ImageDraw.Draw(flat_cloud)
    # Soft pale grey cloud gradients (low chroma ~0, edge < 0.75%, white ~65%)
    cdraw.ellipse((140, 140, 680, 420), fill=(218, 218, 218))
    cdraw.ellipse((900, 130, 1480, 440), fill=(224, 224, 224))
    flat_cloud = flat_cloud.filter(ImageFilter.GaussianBlur(radius=14))
    cdraw = ImageDraw.Draw(flat_cloud)
    cdraw.rectangle((10, 10, 1790, 590), outline=(40, 40, 40), width=2)
    is_cf, cf_reason = crop_and_prep_16x9._is_zero_value_filler_panel(flat_cloud)
    assert is_cf, f"Flat low-detail grey cloud box should be dropped: {cf_reason}"

    night_moon = Image.new("RGB", (800, 400), (22, 54, 128))
    ImageDraw.Draw(night_moon).ellipse((90, 70, 210, 190), fill=(248, 248, 252))
    is_nm, nm_reason = crop_and_prep_16x9._is_zero_value_filler_panel(night_moon)
    assert not is_nm, f"Colorful night moon sky must NOT be dropped: {nm_reason}"

    real_art = Image.new("RGB", (400, 400), (255, 255, 255))
    rdraw = ImageDraw.Draw(real_art)
    # Dramatic dark silhouette spanning center (~18% ink)
    rdraw.ellipse((110, 80, 290, 320), fill=(25, 28, 38))
    rdraw.rectangle((140, 220, 260, 380), fill=(35, 40, 55))
    is_art_f, _ = crop_and_prep_16x9._is_zero_value_filler_panel(real_art)
    assert not is_art_f, "Real dramatic minimal artwork must NOT be dropped!"

    # 5. Refinement #3 end-to-end: pre-trim filler check drops 95%+ blank box with tiny sliver before trim can rescue it
    pre_dir = tmp / "pre_trim_filler"
    (pre_dir / "pages").mkdir(parents=True, exist_ok=True)
    pg = Image.new("RGB", (800, 1200), (255, 255, 255))
    pdraw = ImageDraw.Draw(pg)
    pdraw.rectangle((40, 40, 760, 420), fill=(50, 100, 170))        # Real Panel 1
    pdraw.text((340, 820), "......???", fill=(20, 20, 20))          # Filler box y=480..1180 (>95% white!)
    pdraw.rectangle((360, 1080, 420, 1140), fill=(40, 40, 45))      # Tiny chibi feet sliver inside huge white void
    pg.save(pre_dir / "pages" / "page_0001.png")
    (pre_dir / "pages_meta.json").write_text(json.dumps({
        "schema_version": 1, "source_pdf": "pre.pdf", "page_count": 1, "dpi": 144,
        "pages": [{"page_number": 1, "image_path": "pages/page_0001.png", "width": 800, "height": 1200}],
    }), encoding="utf-8")
    stitch_and_chunk.stitch_and_chunk(pre_dir, mode="manhwa", chunk_height=1200, overlap=200)
    pre_det = pre_dir / "det.json"
    pre_det.write_text(json.dumps({"chunks": [{"chunk_id": "chunk_0001", "panels": [[30, 50, 355, 950], [400, 50, 990, 950]], "gutter_texts": []}]}), encoding="utf-8")
    pre_man = crop_and_prep_16x9.crop_and_prep(pre_dir, pre_det, chapter_number=1, series_slug="pre-test")
    assert len(pre_man["panels"]) == 1 and pre_man["_stats"]["dropped_filler_count"] == 1, f"Expected pre-trim filler dropped, got {pre_man['_stats']}"


def test_ram_guard_os_lock_crash_recovery_and_streaming_parity(tmp: Path) -> None:
    """Verify OS-level lock serialization, crash-safe release, RAM backpressure, and streaming stitch parity."""
    import os
    import time
    import numpy as np
    from PIL import Image, ImageDraw
    import ram_guard
    import stitch_and_chunk as sc

    lock_file = tmp / "pipeline.lock"

    # 1a. Cross-process serialization proof
    t_log = tmp / "lock_events.jsonl"
    holder_code = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
        "from ram_guard import acquire_pipeline_lock\n"
        "lp, out, tag, hold = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], float(sys.argv[4])\n"
        "with acquire_pipeline_lock(lock_path=lp, poll_interval_s=0.05, job_label=tag):\n"
        "    t0 = time.monotonic()\n"
        "    time.sleep(hold)\n"
        "    t1 = time.monotonic()\n"
        "    with open(out, 'a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps({'tag': tag, 't0': t0, 't1': t1}) + '\\n')\n"
    )
    p1 = subprocess.Popen([sys.executable, "-c", holder_code, str(lock_file), str(t_log), "job1", "0.7"])
    time.sleep(0.15)
    p2 = subprocess.Popen([sys.executable, "-c", holder_code, str(lock_file), str(t_log), "job2", "0.2"])
    assert p1.wait(timeout=15) == 0, "job1 failed"
    assert p2.wait(timeout=15) == 0, "job2 failed"
    events = [json.loads(line) for line in t_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(events) == 2, f"expected 2 lock events, got {events}"
    ev1, ev2 = sorted(events, key=lambda item: item["t0"])
    assert ev2["t0"] >= ev1["t1"] - 0.02, f"Lock overlapped across processes: {ev1} vs {ev2}"

    # 1b. Crash-safe OS lock release when holder terminates abruptly via os._exit(1)
    crash_code = (
        "import os, sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent)!r})\n"
        "from ram_guard import acquire_pipeline_lock\n"
        "cm = acquire_pipeline_lock(lock_path=Path(sys.argv[1]), poll_interval_s=0.05, job_label='crash_holder')\n"
        "cm.__enter__()\n"
        "Path(sys.argv[2]).write_text('LOCKED', encoding='utf-8')\n"
        "time.sleep(0.3)\n"
        "os._exit(1)\n"
    )
    ready_flag = tmp / "crashed_locked.flag"
    pc = subprocess.Popen([sys.executable, "-c", crash_code, str(lock_file), str(ready_flag)])
    deadline = time.monotonic() + 10.0
    while not ready_flag.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert ready_flag.exists(), "Crash-test holder never acquired lock"
    # Second process should wait while holder sleeps, then acquire immediately when OS reaps crashed process
    p_after = subprocess.Popen([sys.executable, "-c", holder_code, str(lock_file), str(t_log), "after_crash", "0.05"])
    rc_crash = pc.wait(timeout=10)
    assert rc_crash == 1
    assert p_after.wait(timeout=10) == 0, "Lock was not released after abrupt holder crash"

    # 2. Pre-start RAM backpressure wait & timeout fallback
    readings = iter([91.2, 87.4, 82.0])
    logs: list[str] = []
    status_ok = ram_guard.wait_for_ram_headroom(
        max_ram_pct=85.0,
        poll_interval_s=0.02,
        timeout_s=2.0,
        job_label="unit_ram_ok",
        ram_reader=lambda: {"used_pct": next(readings), "total_mb": 8192.0, "avail_mb": 1200.0},
        log_fn=logs.append,
    )
    assert status_ok["used_pct"] == 82.0
    assert any("85.0% limit" in line and "waiting for headroom" in line for line in logs), f"Expected wait log, got {logs}"

    timeout_logs: list[str] = []
    status_to = ram_guard.wait_for_ram_headroom(
        max_ram_pct=85.0,
        poll_interval_s=0.03,
        timeout_s=0.12,
        job_label="unit_ram_timeout",
        ram_reader=lambda: {"used_pct": 94.5, "total_mb": 8192.0, "avail_mb": 450.0},
        log_fn=timeout_logs.append,
    )
    assert status_to["used_pct"] == 94.5, f"Expected returned info, got {status_to}"
    assert any("RAM wait timeout" in line and "proceeding" in line.lower() for line in timeout_logs), (
        f"Expected timeout log, got {timeout_logs}"
    )

    # 3. Exact streaming gutter-snapped chunk parity vs. full-strip baseline
    stream_dir = tmp / "stream_parity"
    pages_dir = stream_dir / "pages"
    thumbs_dir = pages_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    w, h = 360, 1400
    full_strip = Image.new("RGB", (w, h * 4), (255, 255, 255))
    pages_meta = []
    rng = np.random.default_rng(42)
    for p_idx in range(1, 5):
        page_img = Image.new("RGB", (w, h), (255, 255, 255))
        draw = ImageDraw.Draw(page_img)
        # Draw textured art bands separated by uniform gutters at consistent rows
        for box_y0, box_y1, color in [(60, 560, (220, 80, 70)), (620, 1280, (60, 130, 210))]:
            noise = rng.integers(0, 40, size=(box_y1 - box_y0, w - 40, 3), dtype=np.uint8)
            base = np.full_like(noise, color, dtype=np.uint8)
            patch = Image.fromarray(np.clip(base.astype(np.int16) + noise - 20, 0, 255).astype(np.uint8))
            page_img.paste(patch, (20, box_y0))
            draw.rectangle([20, box_y0, w - 21, box_y1 - 1], outline=(10, 10, 10), width=3)
        rel = f"pages/page_{p_idx:04d}.png"
        page_img.save(stream_dir / rel, format="PNG")
        full_strip.paste(page_img, (0, (p_idx - 1) * h))
        page_img.close()
        pages_meta.append(
            {
                "page_number": p_idx,
                "image_path": rel,
                "thumb_path": rel,
                "width": w,
                "height": h,
                "thumb_width": w,
                "thumb_height": h,
            }
        )
    (stream_dir / "pages_meta.json").write_text(
        json.dumps({"schema_version": 1, "source_pdf": "synthetic.pdf", "pages": pages_meta}),
        encoding="utf-8",
    )

    prev_lock_env = os.environ.get("MANGA_PIPELINE_LOCK_PATH")
    os.environ["MANGA_PIPELINE_LOCK_PATH"] = str(tmp / "parity_test.lock")
    try:
        out_meta = sc.stitch_and_chunk(
            work_dir=stream_dir,
            mode="manhwa",
            chunk_height=2000,
            overlap=500,
            keep_full_chunks=True,
        )
    finally:
        if prev_lock_env is None:
            os.environ.pop("MANGA_PIPELINE_LOCK_PATH", None)
        else:
            os.environ["MANGA_PIPELINE_LOCK_PATH"] = prev_lock_env

    expected_windows, expected_stats = sc._compute_gutter_aware_chunk_windows(full_strip, 2000, 500)
    assert out_meta["gutter_cut_stats"] == expected_stats, (
        f"Stats mismatch: {out_meta['gutter_cut_stats']} vs {expected_stats}"
    )
    actual_windows = [(int(c["y_offset"]), int(c["y_offset"]) + int(c["height"])) for c in out_meta["chunks"]]
    assert actual_windows == expected_windows, f"Window mismatch: {actual_windows} vs {expected_windows}"
    for c, (ey0, ey1) in zip(out_meta["chunks"], expected_windows):
        with Image.open(stream_dir / c["image_path"]) as actual_chunk:
            ref_crop = full_strip.crop((0, ey0, w, ey1))
            assert np.array_equal(np.asarray(actual_chunk), np.asarray(ref_crop)), (
                f"Pixel mismatch in {c['chunk_id']}"
            )
            ref_crop.close()
    full_strip.close()


def test_helium_gatekeeper_peek_and_recut(tmp: Path) -> None:
    """Verify Peek-Window curate sheets (+fallback), Mode 4 ruler cards, 0-1000 round-trip, and apply-recuts validation."""
    import numpy as np
    from PIL import Image, ImageDraw
    import build_contact_sheets as bcs
    import recut_panels as rp
    from schemas import PanelsManifest

    gk_dir = tmp / "gatekeeper"
    pages_dir = gk_dir / "pages"
    panels_dir = gk_dir / "panels"
    pages_dir.mkdir(parents=True, exist_ok=True)
    panels_dir.mkdir(parents=True, exist_ok=True)

    # Synthetic 1080x1600 page with bright art spanning y=250..1250 and a chopped panel cut y=450..1100
    pg = Image.new("RGB", (1080, 1600), (200, 200, 200))
    d = ImageDraw.Draw(pg)
    d.rectangle((100, 250, 980, 1250), fill=(220, 120, 90), outline=(25, 25, 25), width=4)
    # Distinct head ellipse in the top peek region y=280..460
    d.ellipse((420, 280, 660, 500), fill=(240, 210, 180), outline=(10, 10, 10), width=3)
    pg.save(pages_dir / "page_0001.png")

    old_box = (100, 450, 980, 1100)  # intentionally chops top 200px off!
    pg.crop(old_box).save(panels_dir / "p_0001.png")

    (gk_dir / "chunks_meta.json").write_text(json.dumps({
        "schema_version": 1,
        "mode": "manhwa",
        "source_pdf": "gk.pdf",
        "dropped_pages": [],
        "kept_pages": [1],
        "keep_full_chunks": False,
        "blank_threshold": 0.985,
        "skipped_blank_count": 0,
        "skipped_blank_chunks": [],
        "strip_width": 1080,
        "strip_height": 1600,
        "chunk_height": 1600,
        "overlap": 400,
        "preview_max_width": 720,
        "page_spans": [{"page_number": 1, "image_path": "pages/page_0001.png", "y_start": 0, "y_end": 1600, "width": 1080, "height": 1600}],
        "chunks": [{"chunk_id": "chunk_0001", "index": 1, "image_path": None, "preview_path": "pages/page_0001.png", "y_offset": 0, "width": 1080, "height": 1600, "preview_width": 1080, "preview_height": 1600, "source_pages": [1]}],
    }), encoding="utf-8")

    panels_manifest = {
        "schema_version": 1,
        "series_slug": "gk-test",
        "chapter_number": 1,
        "chapter_id": "ch_0001",
        "title": "GK",
        "layout": "strip",
        "source_pdf": "gk.pdf",
        "dropped_pages": [],
        "panels": [{
            "panel_id": "p_0001",
            "order": 1,
            "chunk_or_page": 1,
            "bbox": [round(450 / 1600 * 1000), round(100 / 1080 * 1000), round(1100 / 1600 * 1000), round(980 / 1080 * 1000)],
            "image_path": "panels/p_0001.png",
            "source_size": [880, 650],
            "ocr_text": "",
            "gutter_text_before": [],
            "gutter_text_after": [],
        }],
    }
    (gk_dir / "panels.json").write_text(json.dumps(panels_manifest, indent=2), encoding="utf-8")

    # 1. Peek-Window rendering: full brightness inside, ~45% dimmed outside, green border present
    meta = bcs.build_contact_sheets(gk_dir, preset="curate")
    assert meta["peek_panels"] == 1 and meta["peek_fallbacks"] == 0, f"Expected peek window used, got {meta}"
    reader, cm = bcs._build_source_reader(gk_dir)
    assert reader is not None and cm is not None
    try:
        with Image.open(panels_dir / "p_0001.png") as pim:
            exact_box, rw, rh, fbc = bcs.resolve_panel_source_box(panels_manifest["panels"][0], pim, reader, cm)
            assert abs(exact_box[0] - 100) <= 2 and abs(exact_box[1] - 450) <= 2, f"Bad exact box: {exact_box}"
            peek_im, (ix1, iy1, ix2, iy2) = bcs.render_peek_window(reader, exact_box, rw, rh, fbc, peek_pad_px=200)
            parr = np.asarray(peek_im, dtype=np.float32)
            # Inside (center of panel fill 220,120,90) must remain full brightness
            assert abs(parr[iy1 + 200, ix1 + 200, 0] - 220.0) <= 2.0
            # Outside peek (top art region above cut y=350) must be ~45% brightness (~99)
            out_y = max(0, iy1 - 60)
            ratio = parr[out_y, ix1 + 100, 0] / 220.0
            assert 0.40 <= ratio <= 0.50, f"Expected ~0.45 dimmed peek outside cut, got {ratio:.3f}"
    finally:
        reader.close()

    # Check green border actually rendered onto sheet_0001.jpg
    with Image.open(gk_dir / meta["sheets"][0]["image_path"]) as sh_im:
        sh_arr = np.asarray(sh_im)
        green_mask = (sh_arr[:, :, 1] > 180) & (sh_arr[:, :, 0] < 90) & (sh_arr[:, :, 2] < 140)
        assert int(green_mask.sum()) >= 200, f"Expected bright green peek border on sheet, found {int(green_mask.sum())} px"

    # 2. Fallback when source chunk/pages unavailable
    fb_dir = tmp / "gatekeeper_fallback"
    (fb_dir / "panels").mkdir(parents=True, exist_ok=True)
    pg.crop(old_box).save(fb_dir / "panels" / "p_0001.png")
    (fb_dir / "panels.json").write_text(json.dumps(panels_manifest, indent=2), encoding="utf-8")
    fb_meta = bcs.build_contact_sheets(fb_dir, preset="curate")
    assert fb_meta["peek_panels"] == 0 and fb_meta["peek_fallbacks"] == 1, f"Expected clean fallback, got {fb_meta}"
    assert (fb_dir / fb_meta["sheets"][0]["image_path"]).is_file()

    # 3. Re-Cut Card generation + 0-1000 coordinate round-trip mapping
    cur_path = gk_dir / "curation.json"
    cur_path.write_text(json.dumps({
        "drops": [],
        "recuts": [{"panel_id": "p_0001", "reason": "Top border slices through head"}],
    }), encoding="utf-8")
    rc_meta = rp.build_recut_cards(gk_dir, cur_path, pad_px=350)
    assert "p_0001" in rc_meta["cards"]
    cmeta = rc_meta["cards"]["p_0001"]
    assert (gk_dir / cmeta["card_path"]).is_file()
    # Context around (100,450,980,1100) + 350 clamped to (0,100,1080,1450)
    assert cmeta["context_xyxy"] == [0, 100, 1080, 1450], f"Unexpected context_xyxy: {cmeta['context_xyxy']}"
    # Round-trip the old box through card_bbox_to_source_xyxy (within 2px rounding)
    rt = rp.card_bbox_to_source_xyxy(cmeta["old_card_bbox"], cmeta)
    for got, exp in zip(rt, cmeta["old_xyxy"]):
        assert abs(got - exp) <= 2, f"Round-trip drift: {rt} vs {cmeta['old_xyxy']}"

    # 4. Schema validation (reject invalid/inverted/out-of-range boxes)
    for bad in (
        {"wrong": []},
        {"fixes": [{"panel_id": "p_0001", "bbox": [500, 100, 200, 900]}]},
        {"fixes": [{"panel_id": "p_0001", "bbox": [0, 0, 1200, 900]}]},
        {"fixes": [{"panel_id": "", "bbox": [10, 10, 500, 500]}]},
    ):
        try:
            rp.validate_recuts_fixed(bad)
            raise AssertionError(f"Expected validation failure for {bad}")
        except ValueError:
            pass

    # 5. apply-recuts re-crops full panel [y=250..1250, x=100..980] from context [0,100,1080,1450]
    cx1, cy1, cx2, cy2 = cmeta["context_xyxy"]
    target_card_bbox = [
        round((250 - cy1) / (cy2 - cy1) * 1000),
        round((100 - cx1) / (cx2 - cx1) * 1000),
        round((1250 - cy1) / (cy2 - cy1) * 1000),
        round((980 - cx1) / (cx2 - cx1) * 1000),
    ]
    fixes_path = gk_dir / "recuts_fixed.json"
    fixes_path.write_text(json.dumps({"fixes": [{"panel_id": "p_0001", "bbox": target_card_bbox}]}), encoding="utf-8")
    rep = rp.apply_recuts(gk_dir, fixes_path)
    assert rep["applied_count"] == 1
    updated = json.loads((gk_dir / "panels.json").read_text(encoding="utf-8"))
    PanelsManifest.model_validate(updated)
    new_w, new_h = updated["panels"][0]["source_size"]
    assert abs(new_w - 880) <= 3 and abs(new_h - 1000) <= 3, f"Expected ~880x1000 recut, got {new_w}x{new_h}"
    with Image.open(gk_dir / "panels" / "p_0001.png") as fixed_im:
        assert fixed_im.size == (new_w, new_h)

    # 6. Confirm merge_panel_parts.py --mode curate preserves recuts (drops still win over recuts)
    import merge_panel_parts as mpp
    parts_dir = gk_dir / "tmp_parts"
    parts_dir.mkdir(exist_ok=True)
    (parts_dir / "curate_part_1.json").write_text(json.dumps({
        "drops": [{"panel_id": "p_0002", "reason": "blank"}],
        "recuts": [{"panel_id": "p_0001", "reason": "chopped head"}, {"panel_id": "p_0002", "reason": "dup"}],
    }), encoding="utf-8")
    mres = mpp.merge_parts("curate", parts_dir, gk_dir / "merged_cur.json", cleanup=False)
    assert [r["panel_id"] for r in mres["merged"]["recuts"]] == ["p_0001"]

    # 7. Auto-trim completely blank pure-white (>=245) / pure-black (<=10) outer slivers without clipping artwork/text
    sliver_w = Image.new("RGB", (400, 300), (252, 252, 252))
    ImageDraw.Draw(sliver_w).rectangle((18, 22, 375, 280), fill=(90, 140, 200))
    # Single faint anti-aliased text/art dot at x=12 must stop left trim cleanly!
    sliver_w.putpixel((12, 150), (200, 200, 200))
    tw_im, tw_insets = rp.trim_blank_outer_slivers(sliver_w)
    assert tw_insets == (12, 22, 24, 19), f"White sliver trim wrong: {tw_insets} size={tw_im.size}"
    assert tw_im.size == (400 - 12 - 24, 300 - 22 - 19)

    sliver_b = Image.new("RGB", (360, 280), (4, 4, 4))
    ImageDraw.Draw(sliver_b).rectangle((30, 15, 340, 255), fill=(220, 80, 60))
    tb_im, tb_insets = rp.trim_blank_outer_slivers(sliver_b)
    assert tb_insets == (30, 15, 19, 24), f"Black sliver trim wrong: {tb_insets} size={tb_im.size}"
    assert tb_im.size == (360 - 30 - 19, 280 - 15 - 24)


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="test_phase3.py",
        description="Run Phase 3/3.6 seam union, gutter text, contact sheet, and curation tests.",
    )
    parser.parse_args()

    test_help_flags()
    with tempfile.TemporaryDirectory(prefix="manga_editor_phase3_") as tmp_dir:
        tmp = Path(tmp_dir)
        test_manhwa_seam_union_gutters_and_curation(tmp)
        test_manga_reading_order(tmp)
        test_blank_chunk_filter_and_keep_full_chunks(tmp)
        test_gutter_coordinate_normalization_and_validation(tmp)
        test_global_horizontal_white_margin_autotrim(tmp)
        test_visual_hygiene_6_fixes_ingest_and_crop(tmp)
        test_ram_guard_os_lock_crash_recovery_and_streaming_parity(tmp)
        test_helium_gatekeeper_peek_and_recut(tmp)

    print(
        "ALL PHASE 3 TESTS PASSED: --help, global horizontal white-margin auto-trim, "
        "gutter-snapped chunking, double-panel split, edge shave, blank filler drop, "
        "seam overlap union, gutter-text dedup/attach, y/bbox gutter normalization, "
        "4x4 contact sheets, blank-chunk filter + zero-temp-PNG, curation text preservation, and manga RTL."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
