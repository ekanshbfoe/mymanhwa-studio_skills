#!/usr/bin/env python3
"""Offline unit tests for merge_panel_parts.py (promo, detect, curate + downstream compatibility)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import apply_curation  # noqa: E402
import crop_and_prep_16x9  # noqa: E402
import merge_panel_parts as mpp  # noqa: E402
import stitch_and_chunk  # noqa: E402


def test_promo_merge_and_stitch_compat(tmp: Path) -> None:
    parts_dir = tmp / "promo_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    # Create 10 parts to exercise natural numeric sorting (1..10) + duplicate & out-of-order pages
    for i in range(1, 11):
        payload = {"dropped_pages": [], "reasons": {}}
        if i == 1:
            payload = {"dropped_pages": [1, 194, 1], "reasons": {"1": "Discord banner", "194": "Credits"}}
        elif i == 2:
            payload = {"dropped_pages": [30], "reasons": {"30": "Scanlation splash"}}
        elif i == 10:
            payload = {"dropped_pages": [158, 118], "reasons": {"118": "Blank spacer", "158": "Donate card"}}
        (parts_dir / f"promo_part_{i}.json").write_text(json.dumps(payload), encoding="utf-8")

    out_path = tmp / "dropped.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT_DIR / "merge_panel_parts.py"),
            "--mode", "promo",
            "--parts-dir", str(parts_dir),
            "--out", str(out_path),
            "--cleanup",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    lines = [ln for ln in proc.stdout.strip().splitlines() if ln.strip()]
    assert len(lines) == 2, f"Expected compact 2-line summary, got {len(lines)} lines: {lines}"
    assert not list(parts_dir.glob("promo_part_*.json")), "--cleanup should remove merged promo parts"

    merged = json.loads(out_path.read_text(encoding="utf-8"))
    assert merged["dropped_pages"] == [1, 30, 118, 158, 194]
    assert merged["reasons"]["1"] == "Discord banner"
    assert merged["reasons"]["158"] == "Donate card"
    # Downstream stitch_and_chunk.parse_dropped_pages compatibility
    assert stitch_and_chunk.parse_dropped_pages(str(out_path)) == [1, 30, 118, 158, 194]


def test_detect_merge_and_crop_compat(tmp: Path) -> None:
    parts_dir = tmp / "detect_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    (parts_dir / "detect_part_1.json").write_text(
        json.dumps(
            {
                "chunks": [
                    {
                        "chunk_id": "chunk_0002",
                        "panels": [[500, 10, 900, 990]],
                        "gutter_texts": [{"y_center": 420, "text": "WHO IS THERE?"}],
                    },
                    {
                        "chunk_id": "chunk_0001",
                        "panels": [[20, 40, 450, 960], [500, 50, 880, 950]],
                        "gutter_texts": [{"y_center": 470, "text": "LATER THAT NIGHT."}],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    # Part 2 includes chunk_0010 + duplicate box/gutter on chunk_0001 (must dedup cleanly)
    (parts_dir / "detect_part_2.json").write_text(
        json.dumps(
            {
                "chunks": [
                    {
                        "chunk_id": "chunk_0001",
                        "panels": [[20, 40, 450, 960], [890, 50, 980, 950]],
                        "gutter_texts": [{"y_center": 470, "text": "LATER THAT NIGHT."}],
                    },
                    {
                        "chunk_id": "chunk_0010",
                        "panels": [[10, 20, 600, 980]],
                        "gutter_texts": [],
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    out_path = tmp / "detections.json"
    res = mpp.merge_parts("detect", parts_dir, out_path, cleanup=False)
    chunks = res["merged"]["chunks"]
    assert [c["chunk_id"] for c in chunks] == ["chunk_0001", "chunk_0002", "chunk_0010"]
    assert chunks[0]["panels"] == [[20, 40, 450, 960], [500, 50, 880, 950], [890, 50, 980, 950]]
    assert len(chunks[0]["gutter_texts"]) == 1

    # Downstream crop_and_prep_16x9 compatibility
    p_by_c, g_by_c = crop_and_prep_16x9._extract_chunk_detections(res["merged"])
    assert len(p_by_c["chunk_0001"]) == 3
    assert g_by_c["chunk_0002"][0]["text"] == "WHO IS THERE?"


def test_curate_merge_and_apply_curation_compat(tmp: Path) -> None:
    parts_dir = tmp / "curate_parts"
    parts_dir.mkdir(parents=True, exist_ok=True)
    (parts_dir / "curate_part_1.json").write_text(
        json.dumps(
            {
                "drops": [
                    {"panel_id": "p_0002", "reason": "Blank transition sliver", "transfer_text_to": "p_0003"},
                ],
                "keeps": ["p_0001", "p_0003"],
            }
        ),
        encoding="utf-8",
    )
    (parts_dir / "curate_part_2.json").write_text(
        json.dumps(
            {
                "drops": [
                    {"panel_id": "p_0002", "reason": "Blank transition sliver", "transfer_text_to": "p_0003"},
                    {"panel_id": "p_0004", "reason": "Seam duplicate", "transfer_text_to": "p_0003"},
                ],
                "splits": [{"panel_id": "p_0001", "note": "already split"}],
            }
        ),
        encoding="utf-8",
    )
    out_cur = tmp / "curation.json"
    res = mpp.merge_parts("curate", parts_dir, out_cur, cleanup=True)
    drops = res["merged"]["drops"]
    assert [d["panel_id"] for d in drops] == ["p_0002", "p_0004"]
    assert res["merged"]["keeps"] == ["p_0001", "p_0003"]
    assert res["merged"]["splits"][0]["panel_id"] == "p_0001"
    assert not list(parts_dir.glob("curate_part_*.json"))

    # End-to-end apply_curation compatibility check
    work = tmp / "work_curate"
    (work / "panels").mkdir(parents=True, exist_ok=True)
    panels = []
    for idx in range(1, 5):
        pid = f"p_{idx:04d}"
        Image.new("RGB", (400, 500), (20 * idx, 50, 90)).save(work / "panels" / f"{pid}.png", format="PNG")
        panels.append(
            {
                "panel_id": pid,
                "order": idx,
                "chunk_or_page": idx,
                "bbox": [0, 0, 1000, 1000],
                "image_path": f"panels/{pid}.png",
                "source_size": [400, 500],
                "ocr_text": "",
                "gutter_text_before": ["Before line"] if idx == 2 else [],
                "gutter_text_after": [],
            }
        )
    (work / "panels.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "series_slug": "demo",
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "panels": panels,
            }
        ),
        encoding="utf-8",
    )
    rep = apply_curation.apply_curation(work, out_cur)
    assert rep["original_count"] == 4 and rep["final_count"] == 2


def test_error_guards(tmp: Path) -> None:
    # 1. Missing parts dir
    assert subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "merge_panel_parts.py"), "--mode", "promo", "--parts-dir", str(tmp / "nope"), "--out", str(tmp / "o.json")],
        capture_output=True, text=True,
    ).returncode != 0

    # 2. Malformed JSON part file
    bad_dir = tmp / "bad_json"
    bad_dir.mkdir(parents=True, exist_ok=True)
    (bad_dir / "promo_part_1.json").write_text("{not valid json", encoding="utf-8")
    proc_bad = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "merge_panel_parts.py"), "--mode", "promo", "--parts-dir", str(bad_dir), "--out", str(tmp / "o2.json")],
        capture_output=True, text=True,
    )
    assert proc_bad.returncode != 0 and "Malformed JSON" in proc_bad.stderr

    # 3. Missing numbered gap (part_1 + part_3, missing part_2)
    gap_dir = tmp / "gap_parts"
    gap_dir.mkdir(parents=True, exist_ok=True)
    (gap_dir / "promo_part_1.json").write_text('{"dropped_pages": [1]}', encoding="utf-8")
    (gap_dir / "promo_part_3.json").write_text('{"dropped_pages": [9]}', encoding="utf-8")
    proc_gap = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "merge_panel_parts.py"), "--mode", "promo", "--parts-dir", str(gap_dir), "--out", str(tmp / "o3.json")],
        capture_output=True, text=True,
    )
    assert proc_gap.returncode != 0 and "Missing part index" in proc_gap.stderr


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="merge_parts_test_") as td:
        tmp = Path(td)
        test_promo_merge_and_stitch_compat(tmp / "t1")
        test_detect_merge_and_crop_compat(tmp / "t2")
        test_curate_merge_and_apply_curation_compat(tmp / "t3")
        test_error_guards(tmp / "t4")
    print(
        "ALL MERGE_PANEL_PARTS TESTS PASSED: promo, detect, curate, downstream compat, "
        "cleanup, malformed JSON & missing part error guards."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
