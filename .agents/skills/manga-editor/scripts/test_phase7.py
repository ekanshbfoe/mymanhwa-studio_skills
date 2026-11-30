#!/usr/bin/env python3
"""Phase 7 unit & integration tests: 3-tier art fetcher fallback, build-master, <1s bump-episode, 168px feed test, 1280x720 < 2 MB gate, and series_bible persistence."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import fetch_series_art  # noqa: E402
from build_thumbnail import build_master, bump_episode, run_quality_gate  # noqa: E402
from init_series import init_series  # noqa: E402
from schemas import SeriesBible  # noqa: E402


def _make_sample_art(path: Path, bg: tuple[int, int, int], accent: tuple[int, int, int], white_gutters: bool = False) -> Path:
    im = Image.new("RGB", (900, 1200), (255, 255, 255) if white_gutters else bg)
    draw = ImageDraw.Draw(im)
    top = 120 if white_gutters else 0
    bot = 1080 if white_gutters else 1200
    draw.rectangle((60 if white_gutters else 0, top, 840 if white_gutters else 900, bot), fill=bg)
    # High-contrast silhouette + glowing eyes/halo so squint tonal spread & contrast are realistic
    draw.ellipse((240, top + 140, 660, top + 580), fill=accent)
    draw.ellipse((310, top + 240, 410, top + 310), fill=(255, 255, 255))
    draw.ellipse((490, top + 240, 590, top + 310), fill=(255, 240, 90))
    draw.rectangle((200, top + 600, 700, bot - 40), fill=(20, 26, 44))
    im.save(path, format="PNG")
    return path


def _test_cli_help() -> None:
    for script in ("fetch_series_art.py", "build_thumbnail.py"):
        res = subprocess.run([sys.executable, str(SCRIPT_DIR / script), "--help"], capture_output=True, text=True, check=True)
        assert "usage:" in res.stdout.lower()


def _test_fetcher_override_and_tier3_fallback(tmp: Path) -> None:
    series_dir = init_series("test-shadow", "Shadow Monarch Regression", series_root=tmp / "series")
    panels_dir = tmp / "panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    for idx in range(1, 7):
        _make_sample_art(panels_dir / f"p_{idx:04d}.png", bg=(24, 30, 52), accent=(180, 90, 255), white_gutters=True)

    # Mock remote search empty -> must cleanly fall back to Tier 3 local climax panel
    with (
        patch.object(fetch_series_art, "search_anilist", return_value=[]),
        patch.object(fetch_series_art, "search_fandom", return_value=[]),
        patch.object(fetch_series_art, "search_web_cover_art", return_value=[]),
    ):
        rep_t3 = fetch_series_art.fetch_series_art(
            title="Shadow Monarch Regression",
            out_dir=tmp / "art_t3",
            series_dir=series_dir,
            panels_dir=panels_dir,
        )
    assert rep_t3["selected_tier"] == "tier3_local_panel"
    assert Path(rep_t3["selected_path"]).is_file()

    # Place manual override -> must take precedence without hitting Tier 1-3
    manual_dir = series_dir / "thumbnail_master" / "assets"
    manual_dir.mkdir(parents=True, exist_ok=True)
    _make_sample_art(manual_dir / "right_peak.png", bg=(40, 12, 70), accent=(56, 189, 248))
    rep_man = fetch_series_art.fetch_series_art(
        title="Shadow Monarch Regression",
        out_dir=tmp / "art_manual",
        series_dir=series_dir,
        panels_dir=panels_dir,
    )
    assert rep_man["selected_tier"] == "manual_override"


def _test_master_bump_feed_gate_and_bible(tmp: Path) -> None:
    series_dir = init_series("frost-blade", "A Frost Knight Regression", series_root=tmp / "series2")
    left_panel = _make_sample_art(tmp / "left.png", bg=(25, 34, 48), accent=(120, 145, 170), white_gutters=True)
    right_art = _make_sample_art(tmp / "right.png", bg=(48, 18, 95), accent=(250, 195, 50), white_gutters=False)

    res1 = build_master(
        series_dir=series_dir,
        left_panel=left_panel,
        right_art=right_art,
        easter_egg="MONARCH",
        episode=1,
        duration="9:42",
        prefer_chromium=False,  # fast deterministic offline render in unit test
    )
    assert res1["status"] == "PASS", f"Expected PASS, got {res1}"
    thumb1 = Path(res1["thumb_path"])
    feed1 = Path(res1["feed_test_path"])
    assert thumb1.is_file() and thumb1.stat().st_size < 2_000_000
    assert feed1.is_file()
    with Image.open(thumb1) as im1:
        assert im1.size == (1280, 720)
    with Image.open(feed1) as fim:
        assert fim.size == (1340, 760)

    # Check series_bible.json persistence & Pydantic schema validation
    bible_raw = json.loads((series_dir / "series_bible.json").read_text(encoding="utf-8"))
    bible_obj = SeriesBible.model_validate(bible_raw)
    assert bible_obj.thumbnail_theme is not None
    assert bible_obj.thumbnail_master is not None
    assert bible_obj.thumbnail_master.easter_egg == "MONARCH"
    assert bible_obj.thumbnail_master.last_episode == 1

    # Bump to #2 and #104 in < 1 second each
    res2 = bump_episode(series_dir, episode=2, prefer_chromium=False)
    res104 = bump_episode(series_dir, episode=104, feed_test=True, prefer_chromium=False)
    assert res2["status"] == "PASS" and res2["elapsed_ms"] < 1000.0, f"Slow bump2: {res2}"
    assert res104["status"] == "PASS" and res104["elapsed_ms"] < 1000.0, f"Slow bump104: {res104}"
    assert res104["feed_test_path"] and Path(res104["feed_test_path"]).is_file()

    # Verify pixel composition outside top-left badge ROI stays identical between #2 and #104
    arr2 = np.asarray(Image.open(res2["thumb_path"]).convert("RGB"), dtype=np.int16)
    arr104 = np.asarray(Image.open(res104["thumb_path"]).convert("RGB"), dtype=np.int16)
    lower_diff = float(np.abs(arr2[180:, :, :] - arr104[180:, :, :]).mean())
    badge_diff = float(np.abs(arr2[:140, :360, :] - arr104[:140, :360, :]).mean())
    assert lower_diff < 1.2, f"Expected locked composition outside badge, got lower_diff={lower_diff}"
    assert badge_diff > 2.0, f"Expected visible badge change #2 -> #104, got badge_diff={badge_diff}"

    bible_after = SeriesBible.model_validate(json.loads((series_dir / "series_bible.json").read_text(encoding="utf-8")))
    assert bible_after.thumbnail_master and bible_after.thumbnail_master.last_episode == 104

    # Quality Gate fails cleanly on undersized thumbnail
    tiny = tmp / "tiny.jpg"
    Image.new("RGB", (640, 360), (20, 20, 20)).save(tiny, format="JPEG")
    bad_gate = run_quality_gate(tiny)
    assert bad_gate["status"] == "FAIL"


def main() -> int:
    _test_cli_help()
    with tempfile.TemporaryDirectory(prefix="manga_phase7_") as tmp_str:
        tmp = Path(tmp_str)
        _test_fetcher_override_and_tier3_fallback(tmp)
        _test_master_bump_feed_gate_and_bible(tmp)
    print("ALL PHASE 7 TESTS PASSED: 3-tier fetcher, build-master, <1s bump-episode, 168px feed, 1280x720 <2MB gate, and SeriesBible persistence.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
