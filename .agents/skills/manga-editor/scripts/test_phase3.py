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
    detections = {
        "chunks": [
            {
                "chunk_id": "chunk_0001",
                "panels": [
                    [45, 62, 400, 938],   # Panel A
                    [545, 62, 995, 938],  # Panel B upper half (edge clipped at bottom of chunk 1 -> global 600..1095)
                ],
                "gutter_texts": [
                    {"y_center": 480, "text": "SOMEONE ONCE SAID THIS."},
                ],
            },
            {
                "chunk_id": "chunk_0002",
                "panels": [
                    [91, 62, 764, 938],   # Panel B lower extension (global 700..1440 -> >25% overlap, extends 345px below!)
                ],
                "gutter_texts": [
                    {"y_center": 10, "text": "Someone once said this."},  # Duplicate in overlap zone
                    {"y_center": 850, "text": "THOSE WHO ARE WEAK."},
                ],
            },
            {
                "chunk_id": "chunk_0003",
                "panels": [
                    [600, 62, 945, 938],  # Panel C (global 1560..1940)
                ],
                "gutter_texts": [
                    {"y_center": 560, "text": "THOSE WHO ARE WEAK."},  # Duplicate in overlap zone
                    {"y_center": 970, "text": "AND SO THE HUNT BEGINS."},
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

    print(
        "ALL PHASE 3 TESTS PASSED: --help, global horizontal white-margin auto-trim, "
        "seam overlap union, gutter-text dedup/attach, y/bbox gutter normalization, "
        "4x4 contact sheets, blank-chunk filter + zero-temp-PNG, curation text preservation, and manga RTL."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
