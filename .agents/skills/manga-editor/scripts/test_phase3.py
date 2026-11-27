"""Automated smoke tests for Phase 3 PDF extraction, stitching, overlap dedup, and 16:9 framing."""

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
    p2.draw_rect(fitz.Rect(25, 25, 375, 250), color=(0, 0, 0), fill=(0.2, 0.45, 0.8), width=2)
    p2.draw_rect(fitz.Rect(25, 300, 375, 500), color=(0, 0, 0), fill=(0.85, 0.55, 0.2), width=2)

    # Page 3: bottom half of split Panel B (top) + Panel C (bottom)
    p3 = doc.new_page(width=400, height=500)
    p3.draw_rect(fitz.Rect(25, 0, 375, 200), color=(0, 0, 0), fill=(0.85, 0.55, 0.2), width=2)
    p3.draw_rect(fitz.Rect(25, 250, 375, 470), color=(0, 0, 0), fill=(0.25, 0.7, 0.4), width=2)

    doc.save(pdf_path)
    doc.close()


def test_help_flags() -> None:
    for script in ("extract_pdf.py", "stitch_and_chunk.py", "crop_and_prep_16x9.py"):
        res = _run_cli(script, ["--help"])
        assert res.returncode == 0, f"{script} --help failed: {res.stderr}"
        assert "usage:" in res.stdout.lower(), f"{script} --help missing usage"


def test_manhwa_pipeline(tmp: Path) -> None:
    work_dir = tmp / "ch_0001_manhwa"
    pdf_path = tmp / "chapter_01.pdf"
    _make_synthetic_pdf(pdf_path)

    # 1. Extract PDF at 144 DPI (2x scale -> 800x1000 px per page, stitched 800x2000)
    res = _run_cli(
        "extract_pdf.py",
        ["--pdf", str(pdf_path), "--out-dir", str(work_dir), "--dpi", "144", "--thumb-width", "400"],
    )
    assert res.returncode == 0, f"extract_pdf failed: {res.stderr}"

    pages_meta = json.loads((work_dir / "pages_meta.json").read_text(encoding="utf-8"))
    assert pages_meta["page_count"] == 3
    for i in range(1, 4):
        assert (work_dir / "pages" / f"page_{i:04d}.png").is_file()
        thumb = work_dir / "pages" / "thumbs" / f"page_{i:04d}.jpg"
        assert thumb.is_file()
        with Image.open(thumb) as im:
            assert im.width <= 400

    # 2. Stitch & chunk dropping page 1, chunk_height=1100, overlap=500 -> chunk 1 [0..1100], chunk 2 [600..1700], chunk 3 [900..2000]
    res = _run_cli(
        "stitch_and_chunk.py",
        [
            "--work-dir", str(work_dir),
            "--mode", "manhwa",
            "--dropped-pages", "1",
            "--chunk-height", "1100",
            "--overlap", "500",
        ],
    )
    assert res.returncode == 0, f"stitch_and_chunk failed: {res.stderr}"
    chunks_meta = json.loads((work_dir / "chunks_meta.json").read_text(encoding="utf-8"))
    assert chunks_meta["dropped_pages"] == [1]
    assert chunks_meta["kept_pages"] == [2, 3]
    assert chunks_meta["strip_width"] == 800
    assert chunks_meta["strip_height"] == 2000
    assert len(chunks_meta["chunks"]) == 3

    # Build detections with deliberate overlap duplicates:
    # Panel A: global y=[50..500] -> in chunk 1 (y_off=0, h=1100): y_min=45, y_max=455
    # Panel B (split across page 2/3): global y=[600..1400]
    #   - Clipped partial in chunk 1 (y_off=0, h=1100): y=[545..998] (clipped at bottom edge!)
    #   - Complete unclipped in chunk 2 (y_off=600, h=1100): y=[0..727] -> or slightly shifted [5..727]
    #   - Also partial duplicate in chunk 3 (y_off=900, h=1100): y=[0..455]
    # Panel C: global y=[1500..1940] -> in chunk 3 (y_off=900, h=1100): y=[545..945]
    detections = {
        "chunks": [
            {
                "chunk_id": "chunk_0001",
                "boxes": [
                    [45, 62, 455, 938],   # Panel A
                    [545, 62, 998, 938],  # Panel B clipped in chunk 1
                ],
            },
            {
                "chunk_id": "chunk_0002",
                "boxes": [
                    {"bbox": [12, 62, 727, 938], "ocr_text": "Split panel"},  # Panel B full in chunk 2
                ],
            },
            {
                "chunk_id": "chunk_0003",
                "boxes": [
                    [5, 62, 455, 938],    # Panel B clipped at top of chunk 3
                    [545, 62, 945, 938],  # Panel C
                ],
            },
        ]
    }
    det_path = work_dir / "detections.json"
    det_path.write_text(json.dumps(detections, indent=2), encoding="utf-8")

    # 3. Crop, deduplicate overlaps, render 1920x1080 frames, validate panels.json
    res = _run_cli(
        "crop_and_prep_16x9.py",
        [
            "--work-dir", str(work_dir),
            "--detections", str(det_path),
            "--chapter-number", "1",
            "--series-slug", "test-series",
            "--title", "Split Panel Test",
        ],
    )
    assert res.returncode == 0, f"crop_and_prep_16x9 failed: {res.stderr}"

    manifest = json.loads((work_dir / "panels.json").read_text(encoding="utf-8"))
    assert manifest["dropped_pages"] == [1]
    assert len(manifest["panels"]) == 3, f"Expected 3 deduped panels, got {len(manifest['panels'])}"
    assert manifest["panels"][1]["ocr_text"] == "Split panel"

    for p in manifest["panels"]:
        pid = p["panel_id"]
        raw_p = work_dir / "panels_raw" / f"{pid}.png"
        framed_p = work_dir / p["image_path"]
        assert raw_p.is_file()
        assert framed_p.is_file()
        with Image.open(framed_p) as im:
            assert im.size == (1920, 1080), f"Expected 1920x1080 frame, got {im.size}"

    # Ensure unclipped Panel B (height ~786px from chunk 2) beat clipped fragment (~498px)
    assert manifest["panels"][1]["source_size"][1] > 700, (
        f"Overlap NMS should keep unclipped Panel B, got {manifest['panels'][1]['source_size']}"
    )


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

    # Provide boxes in left-to-right order; manga mode must reorder row 1 right-to-left first!
    det_path = work_dir / "detections.json"
    det_path.write_text(
        json.dumps(
            {
                "chunks": [
                    {
                        "chunk_id": "chunk_0001",
                        "boxes": [
                            {"bbox": [50, 50, 450, 450], "ocr_text": "top-left (2nd)"},
                            {"bbox": [50, 520, 450, 950], "ocr_text": "top-right (1st)"},
                            {"bbox": [520, 100, 920, 900], "ocr_text": "bottom (3rd)"},
                        ],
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


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="test_phase3.py",
        description="Run Phase 3 panel extraction, stitching, overlap NMS, and 16:9 framing tests.",
    )
    parser.parse_args()

    test_help_flags()
    with tempfile.TemporaryDirectory(prefix="manga_editor_phase3_") as tmp_dir:
        tmp = Path(tmp_dir)
        test_manhwa_pipeline(tmp)
        test_manga_reading_order(tmp)

    print("ALL PHASE 3 TESTS PASSED: --help, PDF extract, stitch/chunk, overlap dedup, manga RTL, and 1920x1080 framing.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
