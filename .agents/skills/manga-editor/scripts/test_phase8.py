#!/usr/bin/env python3
"""Phase 8 & 8.5 unit & integration tests: top-right え watermark, clean chapters -> Episode 1/2/Mega Compilation (single dynamic color-matched outro), CH 1-6 badge, Romcom check."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = SCRIPT_DIR.parent / "resources" / "kaggle_templates"
for p in (SCRIPT_DIR, TEMPLATES_DIR):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import assemble_episode  # noqa: E402
import build_thumbnail  # noqa: E402
import phase5b_render_cpu  # noqa: E402
import prepare_kaggle_render_job  # noqa: E402
import prepare_kaggle_voice_job  # noqa: E402
from init_series import init_series  # noqa: E402
from schemas import SeriesBible  # noqa: E402


def _make_clean_chapter_clip(
    ffmpeg: str,
    out_mp4: Path,
    color_hex: str,
    freq_hz: int,
    duration_s: float = 2.0,
    with_watermark: bool = True,
) -> Path:
    """Create a matching 1920x1080 @ 30fps H.264 + 48kHz AAC clean chapter MP4."""
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    # Build a vibrant still frame (mimicking full-height upright panel + dark blurred margins)
    tmp_png = out_mp4.with_suffix(".frame.png")
    bg = tuple(int(color_hex.lstrip("#")[i : i + 2], 16) for i in (0, 2, 4))
    frame = Image.new("RGB", (1920, 1080), (14, 18, 28))
    draw = ImageDraw.Draw(frame)
    draw.rectangle((620, 40, 1300, 1040), fill=bg)
    draw.ellipse((760, 220, 1160, 620), fill=(min(255, bg[0] + 70), min(255, bg[1] + 50), min(255, bg[2] + 90)))
    if with_watermark:
        wm = phase5b_render_cpu._load_watermark(out_mp4.parent)
        assert wm is not None, "Bundled watermark_e.png must exist"
        frame = phase5b_render_cpu._apply_top_right_watermark(frame, wm)
    frame.save(tmp_png, format="PNG")

    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-loop", "1", "-t", f"{duration_s:.2f}", "-i", str(tmp_png),
            "-f", "lavfi", "-t", f"{duration_s:.2f}", "-i", f"sine=frequency={freq_hz}:sample_rate=48000",
            "-af", "volume=-16dB,pan=stereo|c0=c0|c1=c0",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "22", "-pix_fmt", "yuv420p",
            "-r", "30", "-g", "30", "-bf", "0", "-video_track_timescale", "30000",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-shortest", str(out_mp4),
        ],
        check=True,
    )
    tmp_png.unlink(missing_ok=True)
    return out_mp4


def _probe_stream_info(ffprobe: str, mp4_path: Path) -> dict:
    res = subprocess.run(
        [
            ffprobe, "-v", "error", "-show_streams", "-show_format",
            "-of", "json", str(mp4_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(res.stdout)


def _test_watermark_placement() -> None:
    base = Image.new("RGB", (1920, 1080), (16, 20, 30))
    wm = phase5b_render_cpu._load_watermark(Path("."))
    assert wm is not None and wm.mode == "RGBA"
    marked = phase5b_render_cpu._apply_top_right_watermark(base, wm)
    b_arr = np.asarray(base, dtype=np.int16)
    m_arr = np.asarray(marked, dtype=np.int16)
    # Top-right corner must show watermark delta, while center & bottom-right stay untouched
    top_right_diff = float(np.abs(m_arr[20:130, 1780:1900] - b_arr[20:130, 1780:1900]).max())
    center_diff = float(np.abs(m_arr[300:780, 600:1320] - b_arr[300:780, 600:1320]).max())
    bot_right_diff = float(np.abs(m_arr[900:1080, 1600:1920] - b_arr[900:1080, 1600:1920]).max())
    assert top_right_diff > 25.0, f"Top-right watermark invisible: diff={top_right_diff}"
    assert center_diff == 0.0 and bot_right_diff == 0.0


def _test_romcom_genre_adaptation() -> None:
    theme = build_thumbnail.infer_series_theme("My Office Crush Secret")
    assert theme["primary"] == "#1E1024" and theme["accent"] == "#F472B6"
    assert build_thumbnail.infer_easter_egg("My Office Crush Secret") == "OBSESSIVE"


def _test_kaggle_token_fallback(tmp: Path) -> None:
    """Verify 4-tier Kaggle token fallback: --token > KAGGLE_API_TOKEN > access_token > mcp_config.json."""
    missing_tok = tmp / "no_access_token"
    empty_cfg = tmp / "empty_mcp_config.json"
    empty_cfg.write_text("", encoding="utf-8")
    fake_cfg = tmp / "mcp_config.json"
    fake_cfg.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "kaggle": {
                        "serverUrl": "https://www.kaggle.com/mcp",
                        "headers": {"Authorization": "Bearer KGAT_dummy_mcp_token_for_test"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    with patch.dict(os.environ, {"KAGGLE_API_TOKEN": ""}, clear=False):
        # 4th fallback: mcp_config.json (shared between voice & render helpers)
        t_mcp = prepare_kaggle_voice_job.resolve_kaggle_token(
            cli_token=None, access_token_path=missing_tok, mcp_config_paths=[empty_cfg, fake_cfg]
        )
        assert t_mcp == "KGAT_dummy_mcp_token_for_test"
        # Verify prepare_kaggle_render_job delegates cleanly to the same shared resolver
        assert prepare_kaggle_render_job._resolve_kaggle_token() if False else (
            prepare_kaggle_render_job.resolve_kaggle_token(
                cli_token=None, access_token_path=missing_tok, mcp_config_paths=[fake_cfg]
            )
            == "KGAT_dummy_mcp_token_for_test"
        )

        # 3rd fallback: ~/.kaggle/access_token beats mcp_config.json
        acc = tmp / "access_token"
        acc.write_text("KGAT_dummy_file_token\n", encoding="utf-8")
        assert prepare_kaggle_voice_job.resolve_kaggle_token(
            cli_token=None, access_token_path=acc, mcp_config_paths=[fake_cfg]
        ) == "KGAT_dummy_file_token"

        # 2nd fallback: KAGGLE_API_TOKEN env beats access_token
        with patch.dict(os.environ, {"KAGGLE_API_TOKEN": "KGAT_dummy_env_token"}, clear=False):
            assert prepare_kaggle_voice_job.resolve_kaggle_token(
                cli_token=None, access_token_path=acc, mcp_config_paths=[fake_cfg]
            ) == "KGAT_dummy_env_token"

            # 1st fallback: --token CLI beats everything
            assert prepare_kaggle_voice_job.resolve_kaggle_token(
                cli_token="KGAT_dummy_cli_token", access_token_path=acc, mcp_config_paths=[fake_cfg]
            ) == "KGAT_dummy_cli_token"

        # Missing everywhere raises cleanly without leaking tokens
        try:
            prepare_kaggle_voice_job.resolve_kaggle_token(
                cli_token=None, access_token_path=missing_tok, mcp_config_paths=[empty_cfg]
            )
            raise AssertionError("Expected RuntimeError when no token is configured")
        except RuntimeError as exc:
            assert "KGAT_" not in str(exc)


def _test_episodes_and_mega_compilation(tmp: Path) -> None:
    ffmpeg, ffprobe = assemble_episode._find_ffmpeg()
    subprocess.run([sys.executable, str(SCRIPT_DIR / "assemble_episode.py"), "--help"], check=True, stdout=subprocess.DEVNULL)

    series_dir = init_series("romcom-test", "My Office Crush Secret", series_root=tmp / "series")
    # Lock a master thumbnail first so series_bible.json carries thumbnail_theme
    left = tmp / "left.png"
    right = tmp / "right.png"
    for p, col in ((left, (35, 25, 48)), (right, (190, 60, 120))):
        im = Image.new("RGB", (900, 1200), col)
        d = ImageDraw.Draw(im)
        d.ellipse((220, 180, 680, 640), fill=(245, 210, 225))
        im.save(p, format="PNG")
    m_res = build_thumbnail.build_master(
        series_dir=series_dir,
        left_panel=left,
        right_art=right,
        easter_egg="CONFESSED",
        episode=1,
        prefer_chromium=False,
    )
    assert m_res["status"] == "PASS"

    # Build 6 clean chapters (NO baked-in outro)
    colors = ["#2A4D8F", "#3D3175", "#9B2C5D", "#1E6B52", "#8A4B16", "#5E2B97"]
    ch_durations: list[float] = []
    for i, col in enumerate(colors, start=1):
        ch_vid = series_dir / "chapters" / f"ch_{i:04d}" / "chapter_clean.mp4"
        _make_clean_chapter_clip(ffmpeg, ch_vid, col, freq_hz=260 + i * 35, duration_s=2.0)
        ch_durations.append(assemble_episode._probe_duration(ffmpeg, ffprobe, ch_vid))

    # Day 1: Episode 1 (ch_0001..ch_0003 + 1 dynamic color-matched outro)
    (tmp / "out").mkdir(parents=True, exist_ok=True)
    ep1_mp4 = tmp / "out" / "episode_1.mp4"
    ep1_pkg = tmp / "out" / "ep1_youtube_package.md"
    ep1_pkg.write_text("# YouTube Package Ep 1\n", encoding="utf-8")
    rep1 = assemble_episode.assemble_episode(
        series_dir=series_dir,
        chapter_nums=[1, 2, 3],
        out_mp4=ep1_mp4,
        episode_number=1,
        prefer_chromium=False,
        youtube_package=ep1_pkg,
    )
    assert ep1_mp4.is_file()
    assert rep1["outro_count"] == 1
    assert rep1["duration_diff_s"] <= 0.25
    assert [t["timestamp"] for t in rep1["timestamps"]] == ["00:00", "00:02", "00:04"]
    assert "## Chapter Timestamps" in ep1_pkg.read_text(encoding="utf-8")

    # Day 2: Episode 2 (ch_0004..ch_0006 + 1 dynamic outro) + #2 thumbnail bump
    ep2_mp4 = tmp / "out" / "episode_2.mp4"
    rep2 = assemble_episode.assemble_episode(
        series_dir=series_dir,
        chapter_nums=[4, 5, 6],
        out_mp4=ep2_mp4,
        episode_number=2,
        prefer_chromium=False,
    )
    assert rep2["outro_count"] == 1 and rep2["duration_diff_s"] <= 0.25
    t2 = build_thumbnail.bump_episode(series_dir, episode=2, prefer_chromium=False)
    assert t2["status"] == "PASS" and t2["badge"] == "#2"

    # Day 3: Mega Compilation (ch_0001..ch_0006 + SINGLE outro) + CH 1-6 thumbnail badge
    mega_mp4 = tmp / "out" / "mega_ch1_6.mp4"
    outro_frame_png = tmp / "out" / "sample_outro_card.png"
    rep_mega = assemble_episode.assemble_episode(
        series_dir=series_dir,
        chapter_nums=[1, 2, 3, 4, 5, 6],
        out_mp4=mega_mp4,
        episode_number=None,
        badge_label="CH 1-6",
        prefer_chromium=False,
        sample_outro_frame=outro_frame_png,
    )
    assert rep_mega["outro_count"] == 1
    assert rep_mega["badge"] == "CH 1-6"
    assert len(rep_mega["timestamps"]) == 6
    assert [t["timestamp"] for t in rep_mega["timestamps"]] == ["00:00", "00:02", "00:04", "00:06", "00:08", "00:10"]
    expected_total = sum(ch_durations) + rep_mega["outro_duration_s"]
    assert abs(rep_mega["total_duration_s"] - expected_total) <= 0.25
    # Verify NOT duplicated outro (single outro ~3.6s, never 2x or 6x outro)
    assert rep_mega["total_duration_s"] < sum(ch_durations) + 5.0

    # Verify outro card is dynamic color-matched (not all-black) and rendered cleanly
    assert outro_frame_png.is_file()
    outro_arr = np.asarray(Image.open(outro_frame_png).convert("RGB"), dtype=np.float32)
    assert float(outro_arr.mean()) > 16.0 and float(outro_arr.std()) > 15.0

    # Verify final Mega Compilation frame & streams via ffprobe
    if ffprobe:
        info = _probe_stream_info(ffprobe, mega_mp4)
        v_streams = [s for s in info["streams"] if s["codec_type"] == "video"]
        a_streams = [s for s in info["streams"] if s["codec_type"] == "audio"]
        assert v_streams and v_streams[0]["width"] == 1920 and v_streams[0]["height"] == 1080
        assert a_streams and int(a_streams[0]["sample_rate"]) == 48000

    # Verify CH 1-6 thumbnail badge bump works cleanly < 1s
    tmega = build_thumbnail.bump_episode(series_dir, badge="CH 1-6", prefer_chromium=False)
    assert tmega["status"] == "PASS" and tmega["badge"] == "CH 1-6" and tmega["elapsed_ms"] < 1000.0

    # Validate SeriesBible schema holds both episodes and compilation cleanly
    bible_raw = json.loads((series_dir / "series_bible.json").read_text(encoding="utf-8"))
    bible_obj = SeriesBible.model_validate(bible_raw)
    assert {"ep_0001", "ep_0002", "comp_ch_0001_0006"}.issubset(set(bible_obj.episodes.keys()))


def main() -> int:
    _test_watermark_placement()
    _test_romcom_genre_adaptation()
    with tempfile.TemporaryDirectory(prefix="manga_phase8_") as td:
        tmp = Path(td)
        _test_kaggle_token_fallback(tmp)
        _test_episodes_and_mega_compilation(tmp)
    print("ALL PHASE 8 TESTS PASSED: top-right watermark, Ep1/Ep2/Mega single color-matched outro, CH 1-6 badge, timestamps, and Romcom theme.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
