#!/usr/bin/env python3
"""Phase 8 & 8.5 unit & integration tests: top-right え watermark, clean chapters -> Episode 1/2/Mega Compilation (single dynamic color-matched outro), CH 1-6 badge, Romcom check."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import wave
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
import cache_drama3_model_cpu  # noqa: E402
import phase5a_voiceover  # noqa: E402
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
    wm = phase5b_render_cpu._load_watermark(Path("."))
    assert wm is not None and wm.mode == "RGBA"

    # Dark background legibility
    base_dark = Image.new("RGB", (1920, 1080), (16, 20, 30))
    marked_dark = phase5b_render_cpu._apply_top_right_watermark(base_dark, wm)
    b_arr = np.asarray(base_dark, dtype=np.int16)
    m_arr = np.asarray(marked_dark, dtype=np.int16)
    top_right_diff = float(np.abs(m_arr[20:130, 1780:1900] - b_arr[20:130, 1780:1900]).max())
    center_diff = float(np.abs(m_arr[300:780, 600:1320] - b_arr[300:780, 600:1320]).max())
    bot_right_diff = float(np.abs(m_arr[900:1080, 1600:1920] - b_arr[900:1080, 1600:1920]).max())
    assert top_right_diff > 150.0, f"Top-right watermark too faint on dark bg: diff={top_right_diff}"
    assert center_diff == 0.0 and bot_right_diff == 0.0

    # Pure white background legibility (Fix #4: dark outer stroke/shadow behind white glyph)
    base_white = Image.new("RGB", (1920, 1080), (255, 255, 255))
    marked_white = phase5b_render_cpu._apply_top_right_watermark(base_white, wm)
    w_arr = np.asarray(base_white, dtype=np.int16)
    mw_arr = np.asarray(marked_white, dtype=np.int16)
    white_diff = float(np.abs(mw_arr[20:130, 1780:1900] - w_arr[20:130, 1780:1900]).max())
    assert white_diff > 120.0, f"Top-right watermark invisible on pure white bg: diff={white_diff}"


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


def _test_internal_phase_a_packaging(tmp: Path) -> None:
    """Verify sync-assets staging, lossless WebP panel compression, cloud-to-cloud tar omission, and Drama3 cache flag."""
    import tarfile

    # 1. Stage shared assets tarball (SFX/BGM + watermark_e.png)
    stage_dir = tmp / "shared_stage"
    sa = prepare_kaggle_render_job.sync_shared_assets(out_dir=stage_dir, stage_only=True)
    assert sa["status"] == "staged" and (stage_dir / "shared_assets.tar").is_file()
    with tarfile.open(stage_dir / "shared_assets.tar") as t:
        names = set(t.getnames())
    assert "ASSETS_STAMP" in names and "assets/watermark_e.png" in names
    assert any(n.startswith("shared_assets/") for n in names)

    # 2. Build synthetic panels + storyboard + timeline and package with --voice-kernel & lossless WebP
    ch_dir = tmp / "pkg_ch"
    panels_dir = ch_dir / "panels"
    panels_dir.mkdir(parents=True, exist_ok=True)
    src_png = panels_dir / "p_0001.png"
    im = Image.new("RGB", (800, 1200), (24, 38, 66))
    d = ImageDraw.Draw(im)
    d.ellipse((150, 200, 650, 700), fill=(220, 160, 90))
    im.save(src_png, format="PNG")

    pm = ch_dir / "panels.json"
    pm.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "series_slug": "demo",
                "panels": [
                    {
                        "panel_id": "p_0001",
                        "order": 1,
                        "chunk_or_page": 1,
                        "bbox": [0, 0, 1000, 1000],
                        "image_path": "panels/p_0001.png",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sb = ch_dir / "storyboard.json"
    sb.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "beats": [
                    {
                        "beat_id": "b_0001",
                        "panel_ids": ["p_0001"],
                        "narration": "यह कहानी काफी दिलचस्प है और यहीं से scene बदल जाता है।",
                        "emotion": "calm",
                        "voice": {"tone": "neutral", "pace": "normal", "intensity": 0.5},
                        "preset": {"name": "hold", "params": {}},
                        "transition_in": {"name": "cut", "duration": 0.0},
                        "sfx": [],
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    tl = ch_dir / "timeline.json"
    tl.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "chapter_number": 1,
                "chapter_id": "ch_0001",
                "fps": 30,
                "total_duration_ms": 2000,
                "bgm_segments": [],
                "beats": [
                    {
                        "beat_id": "b_0001",
                        "start_ms": 0,
                        "end_ms": 2000,
                        "duration_s": 2.0,
                        "audio_clip_path": "beats/b_0001.wav",
                        "audio_duration_s": 1.7,
                        "sfx_triggers": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    out_pkg = tmp / "render_pkg"
    rc = prepare_kaggle_render_job.main(
        [
            "package",
            "--panels-manifest", str(pm),
            "--storyboard", str(sb),
            "--timeline", str(tl),
            "--out-dir", str(out_pkg),
            "--voice-kernel", "oceanhave/demo-voice",
            "--shared-assets-dataset", "oceanhave/manga-editor-shared-assets",
            "--panel-codec", "webp",
            "--num-chunks", "2",
        ]
    )
    assert rc == 0
    tar_path = out_pkg / "dataset" / "job.tar"
    assert tar_path.is_file()
    with tarfile.open(tar_path) as t:
        t_names = set(t.getnames())
        assert "panels/p_0001.webp" in t_names
        assert "panels/p_0001.png" not in t_names
        assert "voice.wav" not in t_names
        assert not any(n.startswith("shared_assets/") for n in t_names)
        # Bit-for-bit lossless WebP verification
        webp_bytes = t.extractfile("panels/p_0001.webp").read()
        import io as _io

        dec = Image.open(_io.BytesIO(webp_bytes)).convert("RGB")
        diff = int(np.abs(np.asarray(im, np.int16) - np.asarray(dec, np.int16)).max())
        assert diff == 0, f"Expected bit-for-bit lossless WebP, got max diff={diff}"

    c1_meta = json.loads((out_pkg / "scripts" / "chunk_1_of_2_meta.json").read_text(encoding="utf-8"))
    j_meta = json.loads((out_pkg / "scripts" / "join_job_meta.json").read_text(encoding="utf-8"))
    assert "oceanhave/manga-editor-shared-assets" in c1_meta["dataset_sources"]
    assert c1_meta["kernel_sources"] == ["oceanhave/demo-voice"]
    assert "oceanhave/demo-voice" in j_meta["kernel_sources"]
    assert "oceanhave/manga-editor-render-c1" in j_meta["kernel_sources"]

    # 3. Voice packager --cache-dataset attaches Drama 3 + voice cache dataset (after 2-step Pre-Voiceover Sync Audit)
    import validate_stage as _vs_gate

    assert _vs_gate.main(["--stage", "storyboard", "--file", str(sb), "--sync-audit"]) == 0
    assert _vs_gate.main(["--stage", "storyboard", "--file", str(sb), "--approve-sync-audit"]) == 0
    v_pkg = tmp / "voice_pkg"
    v_rc = prepare_kaggle_voice_job.main(
        [
            "package",
            "--storyboard", str(sb),
            "--out-dir", str(v_pkg),
            "--kaggle-user", "oceanhave",
            "--cache-dataset", "oceanhave/manga-editor-drama3-cache",
        ]
    )
    assert v_rc == 0
    v_meta = json.loads((v_pkg / "kernel-metadata.json").read_text(encoding="utf-8"))
    assert "oceanhave/manga-editor-drama3-cache" in v_meta["dataset_sources"]

    # 4. Offline phase5b_render_cpu end-to-end verification on lossless WebP job.tar + shared_assets.tar + voice.wav
    import tarfile as _tarfile

    shared_stage = tmp / "shared_stage_verify"
    assert (
        prepare_kaggle_render_job.main(["sync-assets", "--stage-only", "--out-dir", str(shared_stage)])
        == 0
    )
    shared_tar = shared_stage / "shared_assets.tar"
    assert shared_tar.is_file()

    unpacked = tmp / "phase5b_unpacked"
    unpacked.mkdir(parents=True, exist_ok=True)
    with _tarfile.open(tar_path, "r:") as t:
        t.extractall(unpacked, filter="data")
    with _tarfile.open(shared_tar, "r:") as t:
        t.extractall(unpacked, filter="data")
    assert (unpacked / "panels" / "p_0001.webp").is_file()
    assert (unpacked / "assets" / "watermark_e.png").is_file()

    # Stage cloud-to-cloud voice.wav & timeline.json into unpacked dir (simulating Kaggle kernelDataSources copy)
    ffmpeg, _ = assemble_episode._find_ffmpeg()
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "sine=frequency=300:duration=2.0", "-ar", "24000", "-ac", "1", str(unpacked / "voice.wav")],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    shutil.copy2(tl, unpacked / "timeline.json")

    render_out = tmp / "phase5b_out"
    with patch.object(
        sys,
        "argv",
        ["phase5b_render_cpu.py", "--job-dir", str(unpacked), "--out-dir", str(render_out), "--mode", "all"],
    ):
        assert phase5b_render_cpu.main() == 0
    assert (render_out / "final.mp4").is_file()
    assert (render_out / "final.mp4").stat().st_size > 10_000
    assert (render_out / "render_report.json").is_file()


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


def _test_problem1_batching_auth_and_option_a(tmp: Path) -> None:
    """Verify multi-storyboard batching, priority private auth dataset lookup, and Option A lightweight status."""
    # 1. Priority auth resolution: /kaggle/input/manga-editor-kaggle-auth/access_token beats env & generic inputs
    k_in = tmp / "kaggle_input"
    auth_dir = k_in / "manga-editor-kaggle-auth"
    other_dir = k_in / "other-ds"
    auth_dir.mkdir(parents=True, exist_ok=True)
    other_dir.mkdir(parents=True, exist_ok=True)
    (other_dir / "access_token").write_text("KGAT_dummy_other\n", encoding="utf-8")
    (auth_dir / "access_token").write_text("KGAT_dummy_auth_ds\n", encoding="utf-8")

    with patch.dict(os.environ, {"KAGGLE_API_TOKEN": "KGAT_dummy_env_should_lose"}, clear=False):
        assert phase5a_voiceover.resolve_worker_kaggle_token(input_root=k_in) == "KGAT_dummy_auth_ds"
        cred_tok, _, _, _ = cache_drama3_model_cpu.resolve_kaggle_creds(input_root=k_in)
        assert cred_tok == "KGAT_dummy_auth_ds"

        # Without priority dir, falls back cleanly to generic input token before env
        (auth_dir / "access_token").unlink()
        assert phase5a_voiceover.resolve_worker_kaggle_token(input_root=k_in) == "KGAT_dummy_other"
        cred_tok2, _, _, _ = cache_drama3_model_cpu.resolve_kaggle_creds(input_root=k_in)
        assert cred_tok2 == "KGAT_dummy_other"

    # 2. Multi-storyboard packaging (--storyboards ch0.json ch1.json) + explicit auth/cache dataset attach
    sb_list_paths: list[Path] = []
    for ch_num in (0, 1):
        p = tmp / f"sb_ch{ch_num}.json"
        p.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "chapter_number": ch_num,
                    "chapter_id": f"ch_{ch_num:04d}",
                    "beats": [
                        {
                            "beat_id": "b_0001",
                            "panel_ids": ["p_0001"],
                            "narration": "यह कहानी काफी दिलचस्प है और यहीं से scene बदल जाता है।",
                            "emotion": "calm",
                            "voice": {"tone": "neutral", "pace": "normal", "intensity": 0.5},
                            "preset": {"name": "hold", "params": {}},
                            "transition_in": {"name": "cut", "duration": 0.0},
                            "sfx": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        sb_list_paths.append(p)

    batch_pkg = tmp / "batch_voice_pkg"
    rc = prepare_kaggle_voice_job.main(
        [
            "package",
            "--storyboards", str(sb_list_paths[0]), str(sb_list_paths[1]),
            "--out-dir", str(batch_pkg),
            "--kaggle-user", "oceanhave",
            "--cache-dataset", "oceanhave/manga-editor-drama3-cache",
            "--auth-dataset", "oceanhave/manga-editor-kaggle-auth",
            "--hold-seconds", "300",
        ]
    )
    assert rc == 0
    b_meta = json.loads((batch_pkg / "kernel-metadata.json").read_text(encoding="utf-8"))
    assert "oceanhave/manga-editor-drama3-cache" in b_meta["dataset_sources"]
    assert "oceanhave/manga-editor-kaggle-auth" in b_meta["dataset_sources"]
    assert (batch_pkg / "storyboards" / "ch_0000_storyboard.json").is_file()
    assert (batch_pkg / "storyboards" / "ch_0001_storyboard.json").is_file()
    script_txt = (batch_pkg / "phase5a_voiceover_job.py").read_text(encoding="utf-8")
    assert "__INLINE_STORYBOARDS_B64__" not in script_txt
    assert 'HOLD_IDLE_SECONDS = int(os.environ.get("HOLD_IDLE_SECONDS", "300"))' in script_txt

    # 3. Option A TwoWayExchange: status upload MUST contain ONLY status.json + timeline.json + report.json (zero .wav/.gguf)
    fake_ch_dir = tmp / "work_out" / "outputs" / "ch_0000"
    fake_ch_dir.mkdir(parents=True, exist_ok=True)
    (fake_ch_dir / "voice.wav").write_bytes(b"RIFF_HEAVY_WAV_BYTES")
    (fake_ch_dir / "timeline.json").write_text('{"chapter_id": "ch_0000"}', encoding="utf-8")
    (fake_ch_dir / "report.json").write_text('{"chapter_id": "ch_0000"}', encoding="utf-8")
    fake_voice_gguf = tmp / "narrator_female.voice.gguf"
    fake_voice_gguf.write_bytes(b"GGUF_VOICE")

    uploaded_payloads: list[dict[str, bytes]] = []
    ex = phase5a_voiceover.TwoWayExchange(
        queue_ref="oceanhave/q-test",
        status_ref="oceanhave/s-test",
        transport_dir="",
        token="KGAT_dummy_upload_test",
    )
    old_work = phase5a_voiceover.WORK_DIR
    try:
        phase5a_voiceover.WORK_DIR = tmp / "work_out"
        with patch.object(ex, "_upload_kaggle_status", side_effect=lambda fm: uploaded_payloads.append(dict(fm))):
            ex.mark_completed(
                "ch_0000",
                duration_s=12.3,
                retries=0,
                plain_fallbacks=0,
                warnings_count=0,
                ch_dir=fake_ch_dir,
                voice_path=fake_voice_gguf,
            )
    finally:
        phase5a_voiceover.WORK_DIR = old_work

    assert len(uploaded_payloads) == 1
    keys = set(uploaded_payloads[0].keys())
    assert keys == {"status.json", "ch_0000_timeline.json", "ch_0000_report.json"}, f"Unexpected status keys: {keys}"
    assert not any(k.endswith((".wav", ".gguf")) for k in keys)


def _test_fixes_2_to_7(tmp: Path) -> None:
    """Verify calibration-leak guards, densest span cut, ambient_effect lookup, curl upload, and title normalization."""
    # --- Fix #2A: Clean prefix calibration leak slices strictly AFTER leak_end_s ---
    rate = 24000
    t_arr = np.linspace(0.0, 5.0, rate * 5, endpoint=False)
    pcm = (9000.0 * np.sin(2.0 * np.pi * 300.0 * t_arr)).astype("<i2")
    beat_text = "अंधेरी सुरंग में एक डरावनी परछाई तेजी से आगे बढ़ती है।"
    clean_words = [
        [0.05, 0.45, "नमस्ते"],
        [0.46, 0.72, "आज"],
        [0.73, 0.98, "हम"],
        [0.99, 1.25, "एक"],
        [1.26, 1.55, "नई"],
        [1.56, 1.95, "कहानी"],
        [2.05, 2.35, "अंधेरी"],
        [2.36, 2.70, "सुरंग"],
        [2.71, 2.95, "में"],
        [2.96, 3.20, "एक"],
        [3.21, 3.55, "डरावनी"],
        [3.56, 3.95, "परछाई"],
        [3.96, 4.25, "तेजी"],
        [4.26, 4.50, "से"],
        [4.51, 4.75, "आगे"],
        [4.76, 4.95, "बढ़ती"],
        [4.96, 5.05, "है"],
    ]
    sliced_pcm, post_words, slice_s, leak_err = phase5a_voiceover.resolve_calibration_leak(
        beat_text, pcm, rate, clean_words
    )
    assert leak_err is None, f"Prefix leak should slice cleanly, got error: {leak_err}"
    assert slice_s >= 1.95, f"Expected slice strictly after calibration phrase (1.95s), got {slice_s}"
    assert len(post_words) == 11 and post_words[0][2] == "अंधेरी"
    assert len(sliced_pcm) <= int((5.0 - 1.95) * rate) + 10

    # --- Fix #2B: Tangled calibration leak (no remaining target beat / intertwined) rejects immediately ---
    tangled_words = [
        [0.10, 0.45, "अंधेरी"],
        [0.46, 0.80, "सुरंग"],
        [0.85, 1.15, "नमस्ते"],
        [1.16, 1.45, "आज"],
        [1.46, 1.75, "हम"],
        [1.76, 2.05, "नई"],
        [2.06, 2.35, "कहानी"],
    ]
    _, _, _, tangled_err = phase5a_voiceover.resolve_calibration_leak(beat_text, pcm, rate, tangled_words)
    assert tangled_err is not None and "tangled" in tangled_err, f"Expected tangled leak rejection, got {tangled_err}"

    # --- Fix #2C: cut_to_line() / hearing_match() ignores stray single word in leaked prefix ---
    stray_prefix_words = [
        [0.05, 0.30, "गलत"],
        [0.31, 0.65, "अंधेरी"],  # stray matching word inside leaked prefix!
        [0.66, 0.95, "फालतू"],
        [0.96, 1.25, "बकवास"],
        [1.26, 1.55, "शुरू"],
        [1.56, 1.85, "इधर"],
        [2.10, 2.40, "अंधेरी"],
        [2.41, 2.75, "सुरंग"],
        [2.76, 3.00, "में"],
        [3.01, 3.25, "एक"],
        [3.26, 3.60, "डरावनी"],
        [3.61, 4.00, "परछाई"],
        [4.01, 4.30, "तेजी"],
        [4.31, 4.55, "से"],
        [4.56, 4.80, "आगे"],
        [4.81, 4.98, "बढ़ती"],
    ]
    hm = phase5a_voiceover.hearing_match(beat_text, stray_prefix_words)
    assert hm["start"] >= 2.05, f"Stray prefix word must not pull start backward! got {hm['start']}"
    trimmed_line, line_cut = phase5a_voiceover.cut_to_line(pcm, rate, hm, text=beat_text, words=stray_prefix_words)
    assert line_cut >= 1.5 and len(trimmed_line) < len(pcm)

    # --- Fix #2D: Sanity retry guard for excessive prefix cut or abnormal kept duration ---
    assert phase5a_voiceover.trim_sanity_problem(beat_text, sliced_pcm, rate, prefix_cut_s=12.0) is not None
    short_pcm = pcm[: int(0.4 * rate)]
    assert phase5a_voiceover.trim_sanity_problem(beat_text, short_pcm, rate, prefix_cut_s=0.0) is not None
    assert phase5a_voiceover.trim_sanity_problem(beat_text, pcm, rate, prefix_cut_s=0.5) is None

    # --- Fix #3: ambient_effect key lookup in phase5b_render_cpu.py ---
    seen_ambients: list[str] = []
    img_path = tmp / "p_0001.png"
    from PIL import Image  # noqa: E402
    Image.new("RGB", (600, 900), (40, 80, 120)).save(img_path)
    sb_rain = {
        "chapter_number": 1,
        "chapter_id": "ch_0001",
        "ambient_effect": "rain",
        "beats": [
            {
                "beat_id": "b_0001",
                "panel_ids": ["p_0001"],
                "narration": "बारिश में वह अकेला खड़ा है।",
                "emotion": "calm",
                "preset": {"name": "hold", "params": {}},
                "transition_in": {"name": "cut", "duration": 0.0},
            }
        ],
    }
    tl_rain = [{"beat_id": "b_0001", "duration_ms": 200, "start_ms": 0}]
    orig_ambient = phase5b_render_cpu._apply_continuous_ambient
    old_ctx = dict(phase5b_render_cpu._W_CTX)
    fake_ffmpeg = tmp / "fake_ffmpeg.py"
    with patch.object(
        phase5b_render_cpu,
        "_apply_continuous_ambient",
        side_effect=lambda frame_rgb, amb, gt: (seen_ambients.append(amb), orig_ambient(frame_rgb, amb, gt))[1],
    ):
        class _FakeProc:
            def __init__(self):
                self.stdin = io.BytesIO()
                self.returncode = 0
            def wait(self):
                return 0
        phase5b_render_cpu._W_CTX = {
            "storyboard": sb_rain,
            "timeline_beats": tl_rain,
            "panels_by_id": {"p_0001": {"image_path": "p_0001.png"}},
            "job_dir": str(tmp),
            "ffmpeg": str(fake_ffmpeg),
            "total_frames": 6,
        }
        try:
            with patch.object(phase5b_render_cpu.subprocess, "Popen", return_value=_FakeProc()):
                phase5b_render_cpu._render_beat_range_worker((0, 1, str(tmp / "c1.mp4")))
        finally:
            phase5b_render_cpu._W_CTX = old_ctx
    assert seen_ambients and all(a == "rain" for a in seen_ambients), f"Expected 'rain' ambient, got {seen_ambients}"

    # --- Fix #4: Default streaming curl.exe -T upload + urllib fallback ---
    job_tar = tmp / "job.tar"
    job_tar.write_bytes(b"FAKE_TAR_BYTES")
    curl_cmds: list[list[str]] = []

    def _fake_post(svc, method, payload, tok):
        if method == "StartBlobUpload":
            return {"createUrl": "https://upload.example/blob", "token": "blobtok"}
        return {"ok": True}

    def _fake_subproc_run(cmd, **kwargs):
        curl_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="\n200\n", stderr="")

    with patch.object(prepare_kaggle_voice_job, "_kaggle_post", side_effect=_fake_post), \
         patch.object(prepare_kaggle_voice_job.shutil, "which", return_value="C:\\Windows\\System32\\curl.exe"), \
         patch.object(prepare_kaggle_voice_job.subprocess, "run", side_effect=_fake_subproc_run):
        res_curl = prepare_kaggle_render_job.push_render_dataset(job_tar, "oceanhave/demo-render", token="KGAT_dummy")
    assert res_curl["status"] == "uploaded"
    assert curl_cmds and "-T" in curl_cmds[0] and "--max-time" in curl_cmds[0] and "600" in curl_cmds[0] and "--retry" in curl_cmds[0]

    urllib_calls: list[str] = []
    with patch.object(prepare_kaggle_voice_job, "_kaggle_post", side_effect=_fake_post), \
         patch.object(prepare_kaggle_voice_job.shutil, "which", return_value=None), \
         patch.object(prepare_kaggle_voice_job, "_upload_blob_urllib", side_effect=lambda url, d, fn: urllib_calls.append(fn)):
        prepare_kaggle_voice_job._kaggle_push_dataset_files("oceanhave", "demo", {"job.tar": job_tar}, "KGAT_dummy", "n")
    assert urllib_calls == ["job.tar"], f"Expected urllib fallback when curl missing, got {urllib_calls}"

    # --- Fix #5: Duplicate 'Chapter N -' prefix stripping in assemble_episode.py ---
    assert assemble_episode.normalize_chapter_title("Chapter 1 - The Beginning of the Paywall (Part 1)") == "The Beginning of the Paywall (Part 1)"
    assert assemble_episode.normalize_chapter_title("Chapter 2 - Chapter 1 - Test") == "Test"
    assert assemble_episode.normalize_chapter_title("Ch. 3: Subway Chaos") == "Subway Chaos"
    assert assemble_episode.normalize_chapter_title("Chapter 2") == ""
    assert assemble_episode.normalize_chapter_title("Prologue - Three Ways") == "Prologue - Three Ways"


def _test_visual_pacing_v3(tmp: Path) -> None:
    """Verify cleaned upright full-height framing, soft drop shadow, >5.5s anti-stretch, zero shake, whip-slide, and <=0.12s SFX clamp."""
    # 1. SFX pre-roll clamp
    riser_cat = {"lead_s": 1.82}
    whoosh_cat = {"lead_s": 0.72}
    slash_cat = {"lead_s": 0.0}
    assert phase5b_render_cpu._effective_sfx_trigger_ms(
        {"trigger_ms": 3180}, riser_cat, beat_start_ms=5000
    ) == 4880, "08_riser should clamp to <=120ms pre-roll before beat cut"
    assert phase5b_render_cpu._effective_sfx_trigger_ms(
        {"trigger_ms": 9280}, whoosh_cat, beat_start_ms=10000
    ) == 9880, "01_whoosh should clamp to <=120ms pre-roll before beat cut"
    assert phase5b_render_cpu._effective_sfx_trigger_ms(
        {"trigger_ms": 0}, riser_cat, beat_start_ms=1200
    ) == 1080, "Early-beat clamped trigger_ms=0 should re-anchor 120ms before beat_start_ms"
    assert phase5b_render_cpu._effective_sfx_trigger_ms(
        {"trigger_ms": 5400}, slash_cat, beat_start_ms=5000
    ) == 5400

    # 2. Full-height upright 0-deg framing even on tall panels + soft drop shadow
    panels_by_id = {
        "p_tall": {"width": 520, "height": 1200, "image_path": "panels/p_tall.png"},
        "p_wide": {"width": 1100, "height": 820, "image_path": "panels/p_wide.png"},
    }
    v3_dir = tmp / "v3_dry"
    (v3_dir / "panels").mkdir(parents=True, exist_ok=True)
    tall_im = Image.new("RGB", (520, 1200), (220, 230, 245))
    ImageDraw.Draw(tall_im).rectangle((40, 40, 480, 320), fill=(210, 60, 70))
    tall_im.save(v3_dir / "panels" / "p_tall.png")

    wide_im = Image.new("RGB", (1100, 820), (235, 240, 245))
    ImageDraw.Draw(wide_im).ellipse((350, 180, 750, 580), fill=(230, 130, 50))
    wide_im.save(v3_dir / "panels" / "p_wide.png")

    beat_tall = {"beat_id": "b_0001", "panel_ids": ["p_tall"], "emotion": "shock", "preset": {"name": "hold", "params": {}}}
    bd_tall, sp_tall = phase5b_render_cpu._prepare_beat_assets(beat_tall, panels_by_id, v3_dir)
    assert sp_tall[0]["tall_strip"] is False, "Tall panel must stay full-height upright without vertical cropping/scrolling"
    assert sp_tall[0]["draw_h"] == phase5b_render_cpu.CANVAS_H and bd_tall.size == (phase5b_render_cpu.CANVAS_W, phase5b_render_cpu.CANVAS_H)

    # 3. >5.5s gentle anti-stretch upright motion (subtle scale + tiny centered breath without aggressive cropping)
    dx_q1, dy_q1, sc_q1, _, _ = phase5b_render_cpu._compute_panel_pose(sp_tall[0], 1.5, 7.0, {"name": "hold"})
    dx_q3, dy_q3, sc_q3, _, _ = phase5b_render_cpu._compute_panel_pose(sp_tall[0], 5.6, 7.0, {"name": "hold"})
    assert abs(dx_q1) < 1e-6 and abs(dy_q1) < 1e-6 and sc_q1 > 1.0
    assert abs(dx_q3) > 1.0 and abs(dx_q3) <= 18.0 and abs(dy_q3) < 1e-6 and sc_q3 >= sc_q1

    # 4. Zero camera shake / micro-shake on shock/shake/kinetic_jitter presets
    for pname in ("shake", "kinetic_jitter", "action_tilt"):
        dx_s, dy_s, sc_s, _, _ = phase5b_render_cpu._compute_panel_pose(sp_tall[0], 0.12, 3.0, {"name": pname})
        assert abs(dx_s) < 1e-6 and abs(dy_s) < 1e-6 and sc_s >= 1.0, f"Unexpected shake displacement on {pname}: {(dx_s, dy_s)}"

    # 5. Whip-pan directional blur in slide transitions only
    img_a = Image.new("RGB", (phase5b_render_cpu.CANVAS_W, phase5b_render_cpu.CANVAS_H), (10, 10, 16))
    img_b = Image.new("RGB", (phase5b_render_cpu.CANVAS_W, phase5b_render_cpu.CANVAS_H), (10, 10, 16))
    ImageDraw.Draw(img_b).rectangle((400, 200, 420, 880), fill=(250, 250, 250))
    slid_mid = phase5b_render_cpu._blend_transition(img_a, img_b, "slide", 0.5)
    assert np.asarray(slid_mid).max() < 250, "Mid-slide whip-pan should horizontally blur crisp high-contrast edge"

    # 6. Fix #3 + #1: Portrait/square panel dead-center lock (+/-2px) even under extreme pan or off-center focus
    bright_port = Image.new("RGB", (600, 900), (245, 220, 140))
    ImageDraw.Draw(bright_port).rectangle((60, 60, 540, 840), fill=(210, 90, 60))
    bright_port.save(v3_dir / "panels" / "p_port.png")
    panels_by_id["p_port"] = {"width": 600, "height": 900, "image_path": "panels/p_port.png"}

    dark_bd = Image.new("RGB", (phase5b_render_cpu.CANVAS_W, phase5b_render_cpu.CANVAS_H), (11, 11, 16))
    for bad_preset in (
        {"name": "pan", "params": {"direction": "down", "distance": 0.35}},
        {"name": "zoom", "params": {"from": 1.0, "to": 1.15, "focus": [0.5, 0.8]}},
        {"name": "hold", "params": {}},
    ):
        beat_p = {"beat_id": "b_port", "panel_ids": ["p_port"], "emotion": "calm", "preset": bad_preset}
        _, sp_p = phase5b_render_cpu._prepare_beat_assets(beat_p, panels_by_id, v3_dir)
        dw, dh = sp_p[0]["draw_w"], sp_p[0]["draw_h"]
        expected_x0 = (phase5b_render_cpu.CANVAS_W - dw) // 2
        expected_y0 = (phase5b_render_cpu.CANVAS_H - dh) // 2
        for t_probe in (0.0, 3.0, 6.2):
            frame = phase5b_render_cpu._render_single_beat_frame(dark_bd, sp_p, bad_preset, t_probe, 7.0, "none", t_probe)
            f_arr = np.asarray(frame)
            # Bright orange/peach foreground panel pixels (luma > 100) must stay tightly locked inside dead-center box
            fg_mask = f_arr.mean(axis=2) > 95
            ys, xs = np.where(fg_mask)
            assert abs(int(xs.min()) - expected_x0) <= 2 and abs(int(xs.max()) - (expected_x0 + dw - 1)) <= 2, (
                f"Portrait panel X shifted off dead-center on {bad_preset}: ({xs.min()}, {xs.max()}) vs ({expected_x0}, {expected_x0 + dw - 1})"
            )
            assert abs(int(ys.min()) - expected_y0) <= 2 and abs(int(ys.max()) - (expected_y0 + dh - 1)) <= 2, (
                f"Portrait panel Y shifted off dead-center on {bad_preset}: ({ys.min()}, {ys.max()}) vs ({expected_y0}, {expected_y0 + dh - 1})"
            )

    # 7. Fix #1 + #5 render-time fallback: Black + white empty gutters + bright white side hairlines trimmed
    raw_black_pad = Image.new("RGB", (400, 500), (6, 6, 8))
    ImageDraw.Draw(raw_black_pad).rectangle((20, 190, 380, 360), fill=(90, 140, 210))
    ImageDraw.Draw(raw_black_pad).rectangle((0, 0, 2, 499), fill=(252, 252, 252))
    ImageDraw.Draw(raw_black_pad).rectangle((397, 0, 399, 499), fill=(252, 252, 252))
    trimmed_r = phase5b_render_cpu._trim_white_gutter_overhang(raw_black_pad)
    tr_arr = np.asarray(trimmed_r)
    assert 160 <= trimmed_r.height <= 190, f"Render-time black gutter trim failed: h={trimmed_r.height}"
    assert tr_arr[:, 0].mean() < 80 and tr_arr[:, -1].mean() < 80, "Render-time hairline trim failed"


def _test_panel_weights_render_and_gpu_gate(tmp: Path) -> None:
    """Verify panel_weights rendering timing in phase5b_render_cpu and Pre-Voiceover Sync Audit GPU blocking."""
    import validate_stage

    w_dir = tmp / "weighted_render"
    (w_dir / "panels").mkdir(parents=True, exist_ok=True)
    colors = [("red", (220, 40, 40)), ("green", (40, 200, 70)), ("blue", (40, 90, 220))]
    panels_list = []
    panels_by_id = {}
    for idx, (cname, rgb) in enumerate(colors, start=1):
        pid = f"p_{idx:04d}"
        rel = f"panels/{pid}.png"
        Image.new("RGB", (600, 900), rgb).save(w_dir / rel)
        panels_list.append({
            "panel_id": pid, "image_path": rel, "source_size": [600, 900],
            "chunk_id": "chunk_0001", "bbox": [10, 10, 900, 900],
        })
        panels_by_id[pid] = {"width": 600, "height": 900, "image_path": rel}

    beat = {"beat_id": "b_0001", "panel_ids": ["p_0001", "p_0002", "p_0003"], "emotion": "shock", "preset": {"name": "hold", "params": {}}}
    bd, sp = phase5b_render_cpu._prepare_beat_assets(beat, panels_by_id, w_dir)
    # Center pixel check on rendered 1080p frame: equal split at t=1.8s of 10s stays on p_0001 (red);
    # weighted [0.15, 0.35, 0.50] switches at 1.5s so t=1.8s renders p_0002 (green) and t=5.5s renders p_0003 (blue)!
    cx, cy = phase5b_render_cpu.CANVAS_W // 2, phase5b_render_cpu.CANVAS_H // 2
    fr_eq = phase5b_render_cpu._render_single_beat_frame(bd, sp, {"name": "hold", "params": {}}, 1.8, 10.0, "none", 1.8, panel_weights=None)
    px_eq = fr_eq.getpixel((cx, cy))
    assert px_eq[0] > 180 and px_eq[1] < 90, f"Equal split at 1.8s should stay on p_0001 (red), got {px_eq}"

    weights = [0.15, 0.35, 0.50]
    fr_w1 = phase5b_render_cpu._render_single_beat_frame(bd, sp, {"name": "hold", "params": {}}, 1.0, 10.0, "none", 1.0, panel_weights=weights)
    px_w1 = fr_w1.getpixel((cx, cy))
    assert px_w1[0] > 180 and px_w1[1] < 90, f"Weighted at 1.0s (<1.5s) should show p_0001 (red), got {px_w1}"

    fr_w2 = phase5b_render_cpu._render_single_beat_frame(bd, sp, {"name": "hold", "params": {}}, 1.8, 10.0, "none", 1.8, panel_weights=weights)
    px_w2 = fr_w2.getpixel((cx, cy))
    assert px_w2[1] > 170 and px_w2[0] < 90, f"Weighted at 1.8s (1.5..5.0s) should show p_0002 (green), got {px_w2}"

    fr_w3 = phase5b_render_cpu._render_single_beat_frame(bd, sp, {"name": "hold", "params": {}}, 5.5, 10.0, "none", 5.5, panel_weights=weights)
    px_w3 = fr_w3.getpixel((cx, cy))
    assert px_w3[2] > 180 and px_w3[0] < 90, f"Weighted at 5.5s (>=5.0s) should show p_0003 (blue), got {px_w3}"

    # Pre-Voiceover Sync Audit GPU gate: prepare_kaggle_voice_job package blocks if panels.json exists without matching audit
    (w_dir / "panels.json").write_text(json.dumps({
        "schema_version": 1, "series_slug": "w-test", "chapter_number": 1, "chapter_id": "ch_0001",
        "title": "W Test", "layout": "manhwa", "source_pdf": "ch1.pdf", "dropped_pages": [], "panels": panels_list,
    }, indent=2), encoding="utf-8")
    sb_doc = {
        "schema_version": 1, "chapter_number": 1, "chapter_id": "ch_0001", "title": "W Test", "ambient_effect": "dust",
        "beats": [{
            "beat_id": "b_0001", "panel_ids": ["p_0001", "p_0002", "p_0003"], "panel_weights": weights,
            "narration": "[shocked] पहले कदम के बाद पूरा राक्षस सामने आ खड़ा होता है!", "emotion": "shock",
            "preset": {"name": "hold", "params": {}}, "transition_in": {"name": "cut", "duration": 0.0},
            "bgm_mood": "action_hype", "sfx": [],
        }],
    }
    sb_path = w_dir / "storyboard.json"
    sb_path.write_text(json.dumps(sb_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    pkg_dir = tmp / "blocked_voice_pkg"
    rc_blocked = prepare_kaggle_voice_job.main([
        "package", "--storyboard", str(sb_path), "--out-dir", str(pkg_dir),
        "--kaggle-user", "oceanhave", "--no-cache", "--no-auth",
    ])
    assert rc_blocked != 0, "Kaggle GPU packaging MUST block when panels.json exists without sync_audit_report.json"

    # Step 1: --sync-audit writes PENDING_VISION_REVIEW -> GPU gate STILL BLOCKS until visually approved!
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"]) == 0
    rep_pending = json.loads((w_dir / "sync_audit" / "sync_audit_report.json").read_text(encoding="utf-8"))
    assert rep_pending["status"] == "PENDING_VISION_REVIEW" and rep_pending["vision_sync_approved"] is False
    rc_pending = prepare_kaggle_voice_job.main([
        "package", "--storyboard", str(sb_path), "--out-dir", str(pkg_dir),
        "--kaggle-user", "oceanhave", "--no-cache", "--no-auth",
    ])
    assert rc_pending != 0, "Kaggle GPU packaging MUST block while status is PENDING_VISION_REVIEW"

    # Step 2: --approve-sync-audit -> flips to PASS -> GPU packaging UNBLOCKS!
    assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"]) == 0
    rc_ok = prepare_kaggle_voice_job.main([
        "package", "--storyboard", str(sb_path), "--out-dir", str(pkg_dir),
        "--kaggle-user", "oceanhave", "--no-cache", "--no-auth",
    ])
    assert rc_ok == 0, "Kaggle GPU packaging should succeed after --approve-sync-audit"

    # Step 3: Editing storyboard.json after approval -> GPU gate RE-BLOCKS!
    sb_doc["beats"][0]["narration"] = "[shocked] पहले कदम के ठीक बाद पूरा राक्षस सामने आ खड़ा होता है!"
    sb_path.write_text(json.dumps(sb_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    rc_reblocked = prepare_kaggle_voice_job.main([
        "package", "--storyboard", str(sb_path), "--out-dir", str(pkg_dir),
        "--kaggle-user", "oceanhave", "--no-cache", "--no-auth",
    ])
    assert rc_reblocked != 0, "Kaggle GPU packaging MUST re-block after storyboard.json changes post-approval"


def _test_cat3_asr_wav_and_fade_fixes(tmp: Path) -> None:
    """Verify calibrated ASR thresholds, double-speech guard, onset pad/18ms crossfade, and WAV byte integrity."""
    assert abs(phase5a_voiceover.RELAXED_MIN_HEARD - 0.86) < 1e-6
    assert abs(phase5a_voiceover.RELAXED_MIN_HEARD_SHORT - 0.70) < 1e-6
    assert abs(phase5a_voiceover.RELAXED_MAX_EXTRA - 0.085) < 1e-6
    assert abs(phase5a_voiceover.RELAXED_MAX_EXTRA_SHORT - 0.15) < 1e-6
    assert abs(phase5a_voiceover.ONSET_PAD_S - 0.025) < 1e-6
    assert abs(phase5a_voiceover._FADE_S - 0.018) < 1e-6

    # 1. ASR calibrated thresholds (normal vs short beats)
    long_line = "अंधेरी सुरंग में एक डरावनी परछाई तेजी से आगे बढ़ती है।"
    assert phase5a_voiceover.relaxed_heard_problem(long_line, {"start": 0.0, "heard": 0.76, "extra": 0.0}) is not None
    assert phase5a_voiceover.relaxed_heard_problem(long_line, {"start": 0.0, "heard": 0.92, "extra": 0.09}) is not None
    assert phase5a_voiceover.relaxed_heard_problem(long_line, {"start": 0.0, "heard": 0.90, "extra": 0.06}) is None

    short_line = "लेकिन वो रुक गया।"  # <= 5 words -> relaxed short-beat grace
    assert phase5a_voiceover.relaxed_heard_problem(short_line, {"start": 0.0, "heard": 0.75, "extra": 0.12}) is None
    assert phase5a_voiceover.relaxed_heard_problem(short_line, {"start": 0.0, "heard": 0.65, "extra": 0.05}) is not None
    assert phase5a_voiceover.relaxed_heard_problem(short_line, {"start": 0.0, "heard": 0.95, "extra": 0.18}) is not None

    # 2. Double-speech / duplication guard (>1.35x length caught even when extra == 0.0)
    words_once = [
        [round(i * 0.35, 2), round(i * 0.35 + 0.30, 2), w]
        for i, w in enumerate(phase5a_voiceover.spoken_words(long_line))
    ]
    hm_once = phase5a_voiceover.hearing_match(long_line, words_once)
    assert not hm_once["double_speech"] and hm_once["dup_ratio"] <= 1.1
    words_twice = words_once + [
        [round(5.0 + w[0], 2), round(5.0 + w[1], 2), w[2]] for w in words_once
    ]
    hm_twice = phase5a_voiceover.hearing_match(long_line, words_twice)
    assert hm_twice["double_speech"] and hm_twice["dup_ratio"] > 1.35, f"Expected double_speech=True, got {hm_twice}"
    prob_dup = phase5a_voiceover.relaxed_heard_problem(long_line, hm_twice)
    assert prob_dup is not None and "double-speech" in prob_dup

    # 3. 25ms onset pad + 18ms tighten_pauses crossfade
    rate = 24000
    t_sig = np.linspace(0.0, 1.0, rate, endpoint=False)
    sig_at_zero = (9000.0 * np.sin(2.0 * np.pi * 400.0 * t_sig)).astype("<i2")
    padded, _, _ = phase5a_voiceover.trim_silence(sig_at_zero, rate)
    assert len(padded) >= len(sig_at_zero) + int(0.024 * rate), "Expected >=25ms pre-onset safety pad when TTS begins at sample 0"

    paused = np.concatenate([sig_at_zero[: rate // 3], np.zeros(int(0.8 * rate), dtype="<i2"), sig_at_zero[: rate // 3]])
    tightened, removed_s = phase5a_voiceover.tighten_pauses(paused, rate)
    assert removed_s > 0.3 and len(tightened) < len(paused)

    # 4. Strict WAV byte-integrity verification catches truncated downloads
    good_wav = tmp / "good_voice.wav"
    with wave.open(str(good_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(sig_at_zero.tobytes())
    dur_ok, sr_ok = prepare_kaggle_voice_job.verify_wav_byte_integrity(good_wav)
    assert abs(dur_ok - 1.0) < 1e-4 and sr_ok == 24000

    trunc_wav = tmp / "trunc_voice.wav"
    raw_bytes = good_wav.read_bytes()
    trunc_wav.write_bytes(raw_bytes[:-1000])  # keep valid 44-byte RIFF header, drop trailing PCM!
    try:
        prepare_kaggle_voice_job.verify_wav_byte_integrity(trunc_wav)
        raise AssertionError("Truncated WAV file must raise ValueError!")
    except ValueError as exc:
        assert "Truncated WAV" in str(exc)


def main() -> int:
    _test_watermark_placement()
    _test_romcom_genre_adaptation()
    with tempfile.TemporaryDirectory(prefix="manga_phase8_") as td:
        tmp = Path(td)
        _test_kaggle_token_fallback(tmp)
        _test_internal_phase_a_packaging(tmp)
        _test_episodes_and_mega_compilation(tmp)
        _test_problem1_batching_auth_and_option_a(tmp)
        _test_fixes_2_to_7(tmp)
        _test_visual_pacing_v3(tmp)
        _test_panel_weights_render_and_gpu_gate(tmp)
        _test_cat3_asr_wav_and_fade_fixes(tmp)
    print(
        "ALL PHASE 8 TESTS PASSED: top-right watermark, Ep1/Ep2/Mega single color-matched outro, CH 1-6 badge, "
        "timestamps, duplicate Chapter prefix strip, batching, auth dataset, Option A status, calibration leak guards, "
        "ambient_effect, curl streaming upload, panel_weights render timing, sync-audit GPU gate, and Romcom theme."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
