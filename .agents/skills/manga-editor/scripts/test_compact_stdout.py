#!/usr/bin/env python3
"""Offline unit tests verifying compact stdout, full disk JSON logs, --verbose, and error surfacing across 6 CLIs."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import fitz
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent


def _run(script_name: str, args: list[str], expect_ok: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / script_name), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if expect_ok and proc.returncode != 0:
        raise AssertionError(
            f"{script_name} unexpectedly failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    if not expect_ok and proc.returncode == 0:
        raise AssertionError(f"{script_name} expected non-zero exit, got 0:\nSTDOUT:\n{proc.stdout}")
    return proc


def _assert_compact(proc: subprocess.CompletedProcess, expected_log: Path) -> None:
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert 1 <= len(lines) <= 5, f"Expected <=5 lines in compact stdout, got {len(lines)}: {lines}"
    assert any("LOG:" in ln for ln in lines), f"Expected 'LOG:' path in compact stdout: {lines}"
    assert expected_log.is_file(), f"Expected full JSON log file at {expected_log}"
    parsed = json.loads(expected_log.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)


def _assert_verbose_json(proc: subprocess.CompletedProcess, expected_key: str) -> dict:
    parsed = json.loads(proc.stdout)
    assert isinstance(parsed, dict) and expected_key in parsed, (
        f"Expected JSON key {expected_key!r} in --verbose stdout, got keys={list(parsed.keys()) if isinstance(parsed, dict) else type(parsed)}"
    )
    return parsed


def _make_sample_pdf(pdf_path: Path) -> None:
    doc = fitz.open()
    for i in range(2):
        img = Image.new("RGB", (600, 900), (255, 255, 255))
        d = ImageDraw.Draw(img)
        d.rectangle((40, 40, 560, 420), fill=(40 + i * 30, 80, 140), outline=(10, 10, 10), width=4)
        d.ellipse((150, 100, 450, 360), fill=(220, 170, 90))
        d.rectangle((40, 480, 560, 860), fill=(30, 110, 70 + i * 40), outline=(10, 10, 10), width=4)
        d.rectangle((180, 540, 420, 800), fill=(235, 190, 130))
        png_p = pdf_path.with_name(f"p_{i}.png")
        img.save(png_p, format="PNG")
        page = doc.new_page(width=600, height=900)
        page.insert_image(fitz.Rect(0, 0, 600, 900), filename=str(png_p))
        png_p.unlink(missing_ok=True)
    doc.save(pdf_path)
    doc.close()


def test_all_six_scripts(tmp: Path) -> None:
    pdf_path = tmp / "sample.pdf"
    _make_sample_pdf(pdf_path)

    work = tmp / "ch_0001"
    work.mkdir(parents=True, exist_ok=True)

    # 1. extract_pdf.py (compact + --verbose)
    r_ext = _run("extract_pdf.py", ["--pdf", str(pdf_path), "--out-dir", str(work), "--dpi", "100"])
    _assert_compact(r_ext, work / "logs" / "extract_pdf.json")
    r_ext_v = _run("extract_pdf.py", ["--pdf", str(pdf_path), "--out-dir", str(work), "--dpi", "100", "--verbose"])
    assert _assert_verbose_json(r_ext_v, "pages")["page_count"] == 2

    # 2. stitch_and_chunk.py (compact + --verbose)
    r_st = _run("stitch_and_chunk.py", ["--work-dir", str(work), "--mode", "manhwa"])
    _assert_compact(r_st, work / "logs" / "stitch_and_chunk.json")
    r_st_v = _run("stitch_and_chunk.py", ["--work-dir", str(work), "--mode", "manhwa", "--verbose"])
    assert len(_assert_verbose_json(r_st_v, "chunks")["chunks"]) >= 1

    # 3. crop_and_prep_16x9.py (compact + --verbose)
    det_path = work / "detections.json"
    det_path.write_text(
        json.dumps(
            {
                "chunks": [
                    {
                        "chunk_id": "chunk_0001",
                        "panels": [[20, 40, 230, 960], [260, 40, 480, 960], [520, 40, 740, 960]],
                        "gutter_texts": [],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    r_cr = _run(
        "crop_and_prep_16x9.py",
        ["--work-dir", str(work), "--detections", str(det_path), "--chapter-number", "1", "--series-slug", "demo"],
    )
    _assert_compact(r_cr, work / "logs" / "crop_and_prep_16x9.json")
    r_cr_v = _run(
        "crop_and_prep_16x9.py",
        ["--work-dir", str(work), "--detections", str(det_path), "--chapter-number", "1", "--series-slug", "demo", "--verbose"],
    )
    assert len(_assert_verbose_json(r_cr_v, "panels")["panels"]) >= 2

    # 4. build_contact_sheets.py (compact + --verbose)
    r_sh = _run("build_contact_sheets.py", ["--work-dir", str(work), "--preset", "curate"])
    _assert_compact(r_sh, work / "logs" / "build_contact_sheets.json")
    r_sh_v = _run("build_contact_sheets.py", ["--work-dir", str(work), "--preset", "story", "--verbose"])
    assert _assert_verbose_json(r_sh_v, "sheets")["preset"] == "story"

    # 5. apply_curation.py (compact + --verbose)
    cur_path = work / "curation.json"
    cur_path.write_text(json.dumps({"drops": []}), encoding="utf-8")
    r_cur = _run("apply_curation.py", ["--work-dir", str(work), "--curation", str(cur_path)])
    _assert_compact(r_cur, work / "logs" / "apply_curation.json")
    r_cur_v = _run("apply_curation.py", ["--work-dir", str(work), "--curation", str(cur_path), "--verbose"])
    assert _assert_verbose_json(r_cur_v, "final_count")["dropped_count"] == 0

    # 6. validate_stage.py (compact + --verbose, including --sync-audit + --approve-sync-audit)
    panels_json = json.loads((work / "panels.json").read_text(encoding="utf-8"))
    pids = [p["panel_id"] for p in panels_json["panels"]]
    sb_path = work / "storyboard.json"
    sb_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "title": "Demo",
                "ambient_effect": "dust",
                "beats": [
                    {
                        "beat_id": "b_0001",
                        "panel_ids": pids[:3],
                        "narration": "अचानक कमरा रोशन हो गया और सामने सारा नज़ारा बदल गया।",
                        "emotion": "calm",
                        "voice": {"tone": "neutral", "pace": "normal", "intensity": 0.5},
                        "preset": {"name": "hold", "params": {}},
                        "transition_in": {"name": "cut", "duration": 0.0},
                        "bgm_mood": "action_hype",
                        "sfx": [],
                    }
                ],
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    r_vs1 = _run("validate_stage.py", ["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"])
    _assert_compact(r_vs1, work / "logs" / "validate_stage.json")
    r_vs2 = _run("validate_stage.py", ["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"])
    _assert_compact(r_vs2, work / "logs" / "validate_stage.json")
    r_vs_v = _run("validate_stage.py", ["--stage", "storyboard", "--file", str(sb_path), "--verbose"])
    assert _assert_verbose_json(r_vs_v, "status")["status"] == "PASS"

    # Error path verification: failures surface full error text on stderr
    bad_ext = _run("extract_pdf.py", ["--pdf", str(tmp / "missing.pdf"), "--out-dir", str(work)], expect_ok=False)
    assert "ERROR:" in bad_ext.stderr and "missing.pdf" in bad_ext.stderr
    bad_st = _run("stitch_and_chunk.py", ["--work-dir", str(tmp / "no_work")], expect_ok=False)
    assert "ERROR:" in bad_st.stderr
    bad_cr = _run("crop_and_prep_16x9.py", ["--work-dir", str(work), "--detections", str(tmp / "no_det.json")], expect_ok=False)
    assert "ERROR:" in bad_cr.stderr
    bad_sh = _run("build_contact_sheets.py", ["--work-dir", str(tmp / "no_work")], expect_ok=False)
    assert "ERROR:" in bad_sh.stderr
    bad_cur = _run("apply_curation.py", ["--work-dir", str(work), "--curation", str(tmp / "no_cur.json")], expect_ok=False)
    assert "ERROR:" in bad_cur.stderr
    bad_vs = _run("validate_stage.py", ["--stage", "storyboard", "--file", str(tmp / "no_sb.json")], expect_ok=False)
    assert "ERROR:" in bad_vs.stderr


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="compact_stdout_test_") as td:
        test_all_six_scripts(Path(td))
    print(
        "ALL COMPACT STDOUT TESTS PASSED: all 6 scripts emit <=5 compact lines + full JSON in logs/, "
        "--verbose emits pure JSON, and errors surface cleanly."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
