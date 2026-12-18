"""Phase 5B: CPU-Only Audio Mix + 1080p FFmpeg Render Template for manga-editor.

Reads raw cropped panels (`panels/p_NNNN.png`), `panels.json`, `storyboard.json`,
`timeline.json`, `voice.wav`, and `shared_assets/` (from `/kaggle/input/**`, `job.tar`,
or local `--job-dir`), and runs either:
- `MODE="chunk"`: renders beat slice `CHUNK_INDEX` of `NUM_CHUNKS` across all CPU
  cores (`ProcessPoolExecutor`) into `/kaggle/working/chunk_<CHUNK_INDEX>.mp4`.
- `MODE="join"`: mixes mastered audio (`voice.wav` + continuous BGM with 1-3 kHz EQ
  pocket + sidechain ducking + `lead_s` SFX triggers -> `-15 LUFS / -1 dBTP` 2-pass
  `loudnorm`), losslessly concats `chunk_*.mp4`, and muxes `final.mp4`.
- `MODE="all"` (default when `NUM_CHUNKS=1`): runs all beats + audio mix + `final.mp4`
  in a single CPU job.
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

# ---------------------------------------------------------------------------
# Configuration & Constants (Phase 1 visual-style-guide + audio-sfx-guide)
# ---------------------------------------------------------------------------

CANVAS_W = 1920
CANVAS_H = 1080
FPS = 30
BG_HEX = (11, 11, 16)  # #0b0b10 obsidian base
SAFE_MARGIN = 0.0  # Flush full-height upright framing (-WvA5a9AtP8 baseline)
OVERSCAN = 0.02
MAX_UPSCALE = 2.0
HOLD_PUSH_PER_S = 0.03
MULTI_GUTTER_X = int(round(CANVAS_W * 0.025))
MULTI_GUTTER_Y = int(round(CANVAS_H * 0.025))
MAX_SFX_PREROLL_S = 0.12
LONG_PANEL_THRESHOLD_S = 5.5

TARGET_LUFS = float(os.environ.get("MANGA_TARGET_LUFS", "-15.0"))
TARGET_TP = float(os.environ.get("MANGA_TARGET_TP", "-1.0"))
BGM_GAIN_DB = float(os.environ.get("MANGA_BGM_GAIN_DB", "-10.5"))  # -4.5 dB quieter so female voice leads cleanly

WATCHDOG_MINUTES = int(os.environ.get("MANGA_RENDER_WATCHDOG_MIN", "80"))
MODE = os.environ.get("MANGA_RENDER_MODE", "all").strip().lower()  # all | chunk | join
CHUNK_INDEX = int(os.environ.get("CHUNK_INDEX", "1"))
NUM_CHUNKS = int(os.environ.get("NUM_CHUNKS", "1"))
EXPECTED_STAMP = os.environ.get("MANGA_JOB_STAMP", "").strip()
AUDIO_RATE = 48000

T0 = time.time()


def log(msg: str) -> None:
    print(f"[{time.time() - T0:7.1f}s] {msg}", flush=True)


def start_watchdog() -> None:
    def _watch() -> None:
        while time.time() - T0 < WATCHDOG_MINUTES * 60:
            time.sleep(10)
        log(f"watchdog_stop at {WATCHDOG_MINUTES}m")
        os._exit(1)

    threading.Thread(target=_watch, daemon=True).start()


def find_ffmpeg() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "imageio-ffmpeg"], check=True)
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    return ffmpeg, ffprobe or ""


def _find_input_file(name: str, job_dir: Path, chapter_id: str = "") -> Path | None:
    cand = job_dir / name
    if cand.is_file():
        return cand
    if os.path.isdir("/kaggle/input"):
        if chapter_id:
            ch_matches = sorted(glob.glob(f"/kaggle/input/**/{chapter_id}/{name}", recursive=True))
            if ch_matches and Path(ch_matches[0]).is_file():
                return Path(ch_matches[0])
        matches = sorted(glob.glob(f"/kaggle/input/**/{name}", recursive=True))
        if matches and Path(matches[0]).is_file():
            return Path(matches[0])
    return None


def _resolve_shared_audio_file(rel: str, job_dir: Path) -> Path | None:
    clean = rel.replace("\\", "/").lstrip("/")
    stripped = clean.removeprefix("shared_assets/")
    shared_root = Path("/tmp/phase5b_shared") if os.path.isdir("/tmp") else (job_dir / "_shared")
    for base in (job_dir, job_dir / "shared_assets", shared_root, shared_root / "shared_assets"):
        for sub in (clean, stripped):
            p = base / sub
            if p.is_file():
                return p
    if os.path.isdir("/kaggle/input"):
        for root_str in glob.glob("/kaggle/input/*"):
            root = Path(root_str)
            for sub in (clean, stripped, f"shared_assets/{stripped}"):
                p = root / sub
                if p.is_file():
                    return p
        # Fallback match by basename/tail inside /kaggle/input/**
        tail = Path(stripped).name
        matches = sorted(glob.glob(f"/kaggle/input/**/{tail}", recursive=True))
        if matches and Path(matches[0]).is_file():
            return Path(matches[0])
    return None


def unpack_or_locate_job(job_dir: Path | None = None) -> Path:
    """Resolve unpacked job, cloud-to-cloud shared_assets.tar, and cloud voice kernel inputs."""
    if job_dir and job_dir.is_dir():
        target = job_dir
    else:
        target = Path("/tmp/phase5b_job") if os.path.isdir("/tmp") else Path("./render_job_unpacked")
        already = (target / "storyboard.json").is_file() and (
            not EXPECTED_STAMP or ((target / "STAMP").is_file() and (target / "STAMP").read_text().strip() == EXPECTED_STAMP)
        )
        if not already:
            stamp_matches = sorted(glob.glob("/kaggle/input/**/STAMP", recursive=True))
            # Prefer job.tar's STAMP over shared-assets ASSETS_STAMP
            job_stamps = [s for s in stamp_matches if (Path(s).parent / "storyboard.json").is_file()]
            tar_matches = sorted(glob.glob("/kaggle/input/**/job.tar*", recursive=True))
            if not job_stamps and not tar_matches:
                raise FileNotFoundError("Render job not found in /kaggle/input/** (expected STAMP+storyboard or job.tar)")

            if job_stamps:
                src_dir = Path(job_stamps[0]).parent
                target.mkdir(parents=True, exist_ok=True)
                for item in src_dir.iterdir():
                    dst_item = target / item.name
                    if not dst_item.exists():
                        dst_item.symlink_to(item, target_is_directory=item.is_dir())
            else:
                target.mkdir(parents=True, exist_ok=True)
                tar_path = tar_matches[0]
                mode = "r:gz" if tar_path.endswith(".gz") else "r:"
                with tarfile.open(tar_path, mode) as tar:
                    tar.extractall(target, filter="data")

            if EXPECTED_STAMP:
                found = (target / "STAMP").read_text(encoding="utf-8").strip() if (target / "STAMP").is_file() else ""
                if found != EXPECTED_STAMP:
                    log(f"stale render job stamp: found={found!r}, expected={EXPECTED_STAMP!r}")
                    sys.exit(3)

    # Extract cached shared_assets.tar once if attached via oceanhave/manga-editor-shared-assets
    if os.path.isdir("/kaggle/input"):
        shared_tars = sorted(glob.glob("/kaggle/input/**/shared_assets.tar*", recursive=True))
        shared_root = Path("/tmp/phase5b_shared") if os.path.isdir("/tmp") else (target / "_shared")
        if shared_tars and not (shared_root / "ASSETS_STAMP").is_file():
            shared_root.mkdir(parents=True, exist_ok=True)
            mode = "r:gz" if shared_tars[0].endswith(".gz") else "r:"
            with tarfile.open(shared_tars[0], mode) as tar:
                tar.extractall(shared_root, filter="data")
            log(f"extracted cached shared_assets from {shared_tars[0]}")

        # Cloud-to-cloud handoff: ensure voice.wav & timeline.json exist in target when attached via kernelDataSources
        sb_path = target / "storyboard.json"
        ch_id = ""
        if sb_path.is_file():
            try:
                ch_id = str(json.loads(sb_path.read_text(encoding="utf-8-sig")).get("chapter_id") or "")
            except Exception:
                ch_id = ""
        for needed in ("voice.wav", "timeline.json"):
            dst = target / needed
            if not dst.is_file():
                src = _find_input_file(needed, target, chapter_id=ch_id)
                if src is not None:
                    try:
                        dst.symlink_to(src)
                    except OSError:
                        shutil.copy2(src, dst)
                    log(f"cloud-to-cloud linked {needed} <- {src}")
    return target


# ---------------------------------------------------------------------------
# Audio Mastering Engine (Voice + EQ-Pocket Sidechain BGM + Pre-Rolled SFX)
# ---------------------------------------------------------------------------


def _run_ffmpeg(ffmpeg: str, args: list[str], capture: bool = False) -> subprocess.CompletedProcess:
    cmd = [ffmpeg, "-y", "-hide_banner", "-v", "error", *args]
    return subprocess.run(cmd, check=True, text=True, capture_output=capture)


def _merge_continuous_bgm_segments(segments: list[dict], total_ms: int, job_dir: Path) -> list[dict]:
    """Merge adjacent BGM segments sharing the exact same underlying audio file."""
    merged: list[dict] = []
    for seg in segments:
        rel = seg["file_path"]
        cand = _resolve_shared_audio_file(rel, job_dir)
        resolved = str(cand) if cand and cand.is_file() else ""
        if not resolved:
            continue
        start_ms = max(0, int(seg["start_ms"]))
        end_ms = min(total_ms, int(seg["end_ms"]))
        if end_ms <= start_ms:
            continue
        if merged and merged[-1]["resolved_path"] == resolved and abs(merged[-1]["end_ms"] - start_ms) <= 50:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], end_ms)
        else:
            merged.append({"resolved_path": resolved, "start_ms": start_ms, "end_ms": end_ms, "mood": seg.get("mood", "")})
    if merged:
        merged[0]["start_ms"] = 0
        merged[-1]["end_ms"] = max(merged[-1]["end_ms"], total_ms)
    return merged


def _build_bgm_bed(ffmpeg: str, merged: list[dict], total_s: float, tmp_dir: Path) -> Path:
    """Loop each continuous BGM file cleanly with 1s loop crossfades and 1.5s crossfades on file switches."""
    bgm_raw = tmp_dir / "bgm_raw.wav"
    if not merged:
        _run_ffmpeg(ffmpeg, ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo", "-t", f"{total_s:.3f}", str(bgm_raw)])
        return bgm_raw

    seg_files: list[tuple[Path, float]] = []
    for idx, seg in enumerate(merged):
        dur_s = max(0.2, (seg["end_ms"] - seg["start_ms"]) / 1000.0)
        pad_s = dur_s + (1.5 if idx < len(merged) - 1 else 0.0)
        out_seg = tmp_dir / f"bgm_seg_{idx}.wav"
        # Seamless loop using aloop or stream_loop + 1.0s smooth edge overlap is handled cleanly via -stream_loop -1
        _run_ffmpeg(
            ffmpeg,
            [
                "-stream_loop", "-1",
                "-i", seg["resolved_path"],
                "-t", f"{pad_s:.3f}",
                "-af", f"aresample={AUDIO_RATE},aformat=sample_fmts=fltp:channel_layouts=stereo,afade=t=in:d=0.6",
                "-c:a", "pcm_s16le",
                str(out_seg),
            ],
        )
        seg_files.append((out_seg, pad_s))

    if len(seg_files) == 1:
        _run_ffmpeg(
            ffmpeg,
            [
                "-i", str(seg_files[0][0]),
                "-t", f"{total_s:.3f}",
                "-af", f"afade=t=out:st={max(0.0, total_s - 1.5):.3f}:d=1.5",
                "-c:a", "pcm_s16le",
                str(bgm_raw),
            ],
        )
        return bgm_raw

    # Crossfade between real BGM track changes over 1.5s
    inputs = []
    for p, _ in seg_files:
        inputs.extend(["-i", str(p)])
    filter_parts = []
    cur_label = "[0:a]"
    for i in range(1, len(seg_files)):
        nxt = f"[{i}:a]"
        out_lbl = f"[xf{i}]"
        filter_parts.append(f"{cur_label}{nxt}acrossfade=d=1.5:c1=tri:c2=tri{out_lbl}")
        cur_label = out_lbl
    filter_parts.append(f"{cur_label}atrim=0:{total_s:.3f},afade=t=out:st={max(0.0, total_s - 1.5):.3f}:d=1.5[out]")
    _run_ffmpeg(
        ffmpeg,
        [*inputs, "-filter_complex", ";".join(filter_parts), "-map", "[out]", "-c:a", "pcm_s16le", str(bgm_raw)],
    )
    return bgm_raw


def _effective_sfx_trigger_ms(
    trig: dict,
    cat_entry: dict,
    beat_start_ms: int | None = None,
    max_preroll_s: float = MAX_SFX_PREROLL_S,
) -> int:
    """Clamp SFX lead_s pre-roll to <= 0.12s so SFX hit cleanly on visual cuts/beats."""
    orig_ms = max(0, int(trig.get("trigger_ms", 0)))
    lead_s = max(0.0, float(cat_entry.get("lead_s", trig.get("lead_s", 0.0))))
    max_pre_ms = max(0, int(round(max_preroll_s * 1000.0)))
    if lead_s <= max_preroll_s:
        if beat_start_ms is not None and orig_ms < beat_start_ms:
            return max(orig_ms, max(0, int(beat_start_ms) - max_pre_ms))
        return orig_ms
    if orig_ms == 0 and beat_start_ms is not None:
        return max(0, int(beat_start_ms) - max_pre_ms)
    shift_ms = int(round((lead_s - max_preroll_s) * 1000.0))
    adjusted = orig_ms + shift_ms
    if beat_start_ms is not None and adjusted < beat_start_ms:
        adjusted = max(adjusted, max(0, int(beat_start_ms) - max_pre_ms))
    return max(0, adjusted)


def _build_sfx_bus(
    ffmpeg: str,
    triggers: list[dict],
    catalog_by_path: dict[str, dict],
    job_dir: Path,
    total_s: float,
    tmp_dir: Path,
) -> Path:
    """Place SFX triggers at exact pre-rolled timestamps, applying tail echo and phone_layer where flagged."""
    sfx_bus = tmp_dir / "sfx_bus.wav"
    valid: list[tuple[dict, Path]] = []
    for trig in triggers:
        rel = trig["file_path"]
        cand = _resolve_shared_audio_file(rel, job_dir)
        if cand and cand.is_file():
            valid.append((trig, cand))

    if not valid:
        _run_ffmpeg(ffmpeg, ["-f", "lavfi", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo", "-t", f"{total_s:.3f}", str(sfx_bus)])
        return sfx_bus

    # Mix in batches of 20 so filter_complex stays fast regardless of chapter length
    batch_files: list[Path] = []
    for b_idx in range(0, len(valid), 20):
        batch = valid[b_idx : b_idx + 20]
        inputs = ["-f", "lavfi", "-t", f"{total_s:.3f}", "-i", f"anullsrc=r={AUDIO_RATE}:cl=stereo"]
        filter_lines = []
        mix_labels = ["[0:a]"]
        for k, (trig, path) in enumerate(batch, start=1):
            inputs.extend(["-i", str(path)])
            cat_entry = catalog_by_path.get(trig["file_path"], {})
            gain_db = float(trig.get("gain_db", cat_entry.get("gain_db", 0.0)))
            delay_ms = _effective_sfx_trigger_ms(trig, cat_entry, trig.get("_beat_start_ms"))
            chain = [
                f"aresample={AUDIO_RATE}",
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
                f"volume={gain_db:.2f}dB",
            ]
            if cat_entry.get("phone_layer"):
                chain.append("equalizer=f=440:t=q:w=1.2:g=3.0")
            if cat_entry.get("tail"):
                chain.append("aecho=0.8:0.75:260:0.28")
            if delay_ms > 0:
                chain.append(f"adelay={delay_ms}|{delay_ms}")
            lbl = f"[s{k}]"
            filter_lines.append(f"[{k}:a]{','.join(chain)}{lbl}")
            mix_labels.append(lbl)
        filter_lines.append(
            f"{''.join(mix_labels)}amix=inputs={len(mix_labels)}:normalize=0:dropout_transition=0,"
            f"atrim=0:{total_s:.3f}[out]"
        )
        b_out = tmp_dir / f"sfx_batch_{b_idx}.wav"
        _run_ffmpeg(
            ffmpeg,
            [*inputs, "-filter_complex", ";".join(filter_lines), "-map", "[out]", "-c:a", "pcm_s16le", str(b_out)],
        )
        batch_files.append(b_out)

    if len(batch_files) == 1:
        shutil.move(str(batch_files[0]), str(sfx_bus))
    else:
        inputs = []
        for p in batch_files:
            inputs.extend(["-i", str(p)])
        lbls = "".join(f"[{i}:a]" for i in range(len(batch_files)))
        _run_ffmpeg(
            ffmpeg,
            [*inputs, "-filter_complex", f"{lbls}amix=inputs={len(batch_files)}:normalize=0[out]", "-map", "[out]", "-c:a", "pcm_s16le", str(sfx_bus)],
        )
    return sfx_bus


def mix_audio(
    ffmpeg: str,
    voice_wav: Path,
    timeline: dict,
    catalog: dict,
    job_dir: Path,
    out_wav: Path,
    tmp_dir: Path,
) -> dict:
    """Mix lead voice, EQ-pocket sidechained BGM, and pre-rolled SFX into -15 LUFS master_audio.wav."""
    total_ms = int(timeline["total_duration_ms"])
    total_s = total_ms / 1000.0
    tmp_dir.mkdir(parents=True, exist_ok=True)

    # Prepare padded 48 kHz stereo voice bus
    voice_bus = tmp_dir / "voice_bus.wav"
    _run_ffmpeg(
        ffmpeg,
        [
            "-i", str(voice_wav),
            "-af", f"aresample={AUDIO_RATE},pan=stereo|c0=c0|c1=c0,highpass=f=80,apad,atrim=0:{total_s:.3f}",
            "-c:a", "pcm_s16le",
            str(voice_bus),
        ],
    )

    merged_bgm = _merge_continuous_bgm_segments(timeline.get("bgm_segments", []), total_ms, job_dir)
    bgm_raw = _build_bgm_bed(ffmpeg, merged_bgm, total_s, tmp_dir)

    cat_by_path = {e["path"]: e for e in catalog.get("sfx", [])}
    all_triggers = [
        {**trig, "_beat_start_ms": int(b.get("start_ms", 0))}
        for b in timeline.get("beats", [])
        for trig in b.get("sfx_triggers", [])
    ]
    sfx_bus = _build_sfx_bus(ffmpeg, all_triggers, cat_by_path, job_dir, total_s, tmp_dir)

    # Combine voice + EQ-pocket sidechain-ducked BGM + SFX into prenorm mix
    prenorm = tmp_dir / "master_prenorm.wav"
    filter_mix = (
        f"[1:a]volume={BGM_GAIN_DB:.1f}dB,equalizer=f=2000:t=q:w=1.0:g=-3.0[bgm_eq];"
        "[0:a]asplit=2[v_main][v_key];"
        "[bgm_eq][v_key]sidechaincompress=threshold=0.04:ratio=4:attack=40:release=350:makeup=1[bgm_ducked];"
        f"[v_main][bgm_ducked][2:a]amix=inputs=3:weights=1 1 1:normalize=0:dropout_transition=0,atrim=0:{total_s:.3f}[mix]"
    )
    _run_ffmpeg(
        ffmpeg,
        [
            "-i", str(voice_bus),
            "-i", str(bgm_raw),
            "-i", str(sfx_bus),
            "-filter_complex", filter_mix,
            "-map", "[mix]",
            "-c:a", "pcm_s16le",
            str(prenorm),
        ],
    )

    # 2-pass loudnorm toward TARGET_LUFS (-15 LUFS) and TARGET_TP (-1.0 dBTP)
    pass1 = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostats", "-i", str(prenorm),
            "-af", f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=7:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"\{\s*\"input_i\".*?\}", pass1.stderr, re.S)
    loud_stats = json.loads(m.group(0)) if m else {}

    if loud_stats and loud_stats.get("input_i") not in (None, "-inf"):
        ln_filter = (
            f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=7:"
            f"measured_I={loud_stats['input_i']}:measured_LRA={loud_stats['input_lra']}:"
            f"measured_TP={loud_stats['input_tp']}:measured_thresh={loud_stats['input_thresh']}:"
            f"offset={loud_stats['target_offset']}:linear=true"
        )
    else:
        ln_filter = f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=7"

    _run_ffmpeg(ffmpeg, ["-i", str(prenorm), "-af", ln_filter, "-ar", str(AUDIO_RATE), "-c:a", "pcm_s16le", str(out_wav)])
    log(f"audio mixed: {out_wav.name} ({total_s:.2f}s, {len(merged_bgm)} bgm segs, {len(all_triggers)} sfx)")
    return {
        "total_duration_s": round(total_s, 3),
        "bgm_segments_merged": len(merged_bgm),
        "sfx_count": len(all_triggers),
        "loudnorm_pass1": loud_stats,
        "target_lufs": TARGET_LUFS,
        "target_tp": TARGET_TP,
    }


# ---------------------------------------------------------------------------
# Dynamic 1920x1080 Compositor (Presets, Blurred Backdrop, Drop Shadow, Ambient)
# ---------------------------------------------------------------------------


def _build_radial_vignette(w: int = CANVAS_W, h: int = CANVAS_H, strength: float = 0.22) -> np.ndarray:
    """Return float32 multiplicative vignette mask shape (H, W, 1) darkening edges by ~18-22%."""
    yy = np.linspace(-1.0, 1.0, h, dtype=np.float32)[:, None]
    xx = np.linspace(-1.0, 1.0, w, dtype=np.float32)[None, :]
    r2 = xx * xx + yy * yy
    mask = 1.0 - strength * np.clip((r2 - 0.35) / 1.45, 0.0, 1.0)
    return mask[:, :, None]


_VIGNETTE_MASK = _build_radial_vignette()
_FONT_CACHE: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if size not in _FONT_CACHE:
        for cand in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
        ):
            if os.path.isfile(cand):
                _FONT_CACHE[size] = ImageFont.truetype(cand, size=size)
                break
        else:
            _FONT_CACHE[size] = ImageFont.load_default()
    return _FONT_CACHE[size]


def _ease_in_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 4 * t * t * t if t < 0.5 else 1 - ((-2 * t + 2) ** 3) / 2


def _ease_out_cubic(t: float) -> float:
    t = max(0.0, min(1.0, t))
    return 1.0 - (1.0 - t) ** 3


_VIGNETTE_CACHE: dict[tuple[int, int], np.ndarray] = {(CANVAS_W, CANVAS_H): _VIGNETTE_MASK}


def _make_blurred_backdrop(panel_rgb: Image.Image, overscan_pad: int = 0) -> Image.Image:
    """120% cover backdrop blurred proportionally with 0.52 brightness, 1.12 saturation, and optional drift padding."""
    out_w = CANVAS_W + 2 * overscan_pad
    out_h = CANVAS_H + 2 * overscan_pad
    bw = int(round(480 * out_w / CANVAS_W))
    bh = int(round(bw * out_h / out_w))
    cov_w = int(round(bw * 1.20))
    cov_h = int(round(bh * 1.20))
    pw, ph = panel_rgb.size
    scale = max(cov_w / pw, cov_h / ph)
    sw, sh = max(bw, int(round(pw * scale))), max(bh, int(round(ph * scale)))
    small = panel_rgb.resize((sw, sh), Image.Resampling.BILINEAR)
    x0 = max(0, (sw - bw) // 2)
    y0 = max(0, (sh - bh) // 2)
    small = small.crop((x0, y0, x0 + bw, y0 + bh))
    small = small.filter(ImageFilter.GaussianBlur(radius=11.0))
    small = ImageEnhance.Brightness(small).enhance(0.52)
    small = ImageEnhance.Color(small).enhance(1.12)
    up = small.resize((out_w, out_h), Image.Resampling.BILINEAR)
    vig = _VIGNETTE_CACHE.get((out_w, out_h))
    if vig is None:
        vig = _build_radial_vignette(out_w, out_h)
        _VIGNETTE_CACHE[(out_w, out_h)] = vig
    arr = (np.asarray(up, dtype=np.float32) * vig).clip(0, 255).astype(np.uint8)
    base = np.array(BG_HEX, dtype=np.uint8)[None, None, :]
    arr = ((arr.astype(np.uint16) * 242 + base.astype(np.uint16) * 13) // 255).astype(np.uint8)
    return Image.fromarray(arr, mode="RGB")


def _trim_white_gutter_overhang(img: Image.Image) -> Image.Image:
    """Trim outer white hairline edges first, then overhanging top/bottom white or black empty gutter bars."""
    arr = np.asarray(img)
    h, w = arr.shape[:2]
    if h < 80 or w < 80:
        return img

    white = np.min(arr, axis=2) >= 242
    col_white = white.mean(axis=0)
    max_x_trim = int(w * 0.12)
    left = 0
    while left < max_x_trim and col_white[left] >= 0.94:
        left += 1
    right = w - 1
    while right > w - max_x_trim and col_white[right] >= 0.94:
        right -= 1

    # Remove 1-4px PDF render bright hairline edges on dark interior panels BEFORE row-std gutter scan
    if (right + 1 - left) >= 160 and float(arr[:, left + 16 : right - 15, :].mean()) < 75.0:
        col_bright = (np.min(arr, axis=2) >= 225).mean(axis=0)
        el = 0
        while el < 4 and left + el < right and col_bright[left + el] >= 0.65:
            el += 1
        er = 0
        while er < 4 and right - er > left and col_bright[right - er] >= 0.65:
            er += 1
        left += el
        right -= er

    sub = arr[:, left : right + 1, :]
    sub_w = sub.shape[1]
    margin_ignore = max(6, int(round(sub_w * 0.015))) if sub_w >= 120 else 0
    core = sub[:, margin_ignore : sub_w - margin_ignore, :] if margin_ignore > 0 else sub

    core_white = (np.min(core, axis=2) >= 242).mean(axis=1)
    core_black = (np.max(core, axis=2) <= 20).mean(axis=1)
    core_std = core.std(axis=(1, 2))
    is_empty = (core_white >= 0.65) | ((core_black >= 0.97) & (core_std < 8.0))
    row_luma = core.mean(axis=(1, 2))
    max_y_trim = int(h * 0.65)

    top = 0
    while top < max_y_trim and is_empty[top]:
        top += 1
    if 0 < top < max_y_trim:
        # Skip thin isolated outer border line (<= 8 px) followed by more blank gutter, else keep panel border
        b = top
        while b < min(h, top + 8) and not is_empty[b] and row_luma[b] < 135:
            b += 1
        if b > top and b < min(h, top + 10) and is_empty[b]:
            g = b
            while g < max_y_trim and is_empty[g]:
                g += 1
            if (g - b) >= 20:
                top = g
        elif core_white[top - 1] >= 0.65:
            top = b

    bottom = h - 1
    min_y_bottom = h - max_y_trim
    while bottom > min_y_bottom and is_empty[bottom]:
        bottom -= 1
    if min_y_bottom < bottom < h - 1:
        b = bottom
        while b > max(0, bottom - 8) and not is_empty[b] and row_luma[b] < 135:
            b -= 1
        if b < bottom and b > max(0, bottom - 10) and is_empty[b]:
            g = b
            while g > min_y_bottom and is_empty[g]:
                g -= 1
            if (b - g) >= 20:
                bottom = g
        elif core_white[bottom + 1] >= 0.65:
            bottom = b

    new_h = (bottom + 1) - top
    new_w = (right + 1) - left
    if new_h >= max(48, int(h * 0.20)) and new_w >= max(48, int(w * 0.60)) and (top > 0 or bottom < h - 1 or left > 0 or right < w - 1):
        return img.crop((left, top, right + 1, bottom + 1))
    return img


def _build_panel_shadow_only(target_w: int, target_h: int, pad: int = 28, radius: int = 12) -> Image.Image:
    """Create only the centered soft drop-shadow RGBA layer for a dead-center locked panel viewport."""
    shadow = Image.new("RGBA", (target_w + 2 * pad, target_h + 2 * pad), (0, 0, 0, 0))
    draw = ImageDraw.Draw(shadow)
    draw.rectangle([pad - 4, pad + 6, pad + target_w + 4, pad + target_h + 14], fill=(0, 0, 0, 195))
    return shadow.filter(ImageFilter.GaussianBlur(radius=radius))


def _panel_with_shadow(img: Image.Image, target_w: int, target_h: int, pad: int = 28, radius: int = 12) -> Image.Image:
    """Resize raw panel cleanly with an enhanced soft dark drop shadow baked onto padded RGBA sprite."""
    fg = img.resize((target_w, target_h), Image.Resampling.LANCZOS).convert("RGBA")
    sprite = _build_panel_shadow_only(target_w, target_h, pad=pad, radius=radius)
    sprite.paste(fg, (pad, pad))
    return sprite


def _fit_contain_size(src_w: int, src_h: int, max_w: int, max_h: int) -> tuple[int, int]:
    scale = min(max_w / src_w, max_h / src_h, MAX_UPSCALE)
    return max(2, int(round(src_w * scale))), max(2, int(round(src_h * scale)))


def _paste_transformed_sprite(
    canvas: Image.Image,
    sprite: Image.Image,
    center_x: float,
    center_y: float,
    scale: float = 1.0,
    angle_deg: float = 0.0,
    opacity: float = 1.0,
    src_focus: tuple[float, float] = (0.5, 0.5),
) -> None:
    """Affine-transform sprite around its focus anchor and alpha-composite onto 1920x1080 canvas."""
    if opacity <= 0.01:
        return
    sw, sh = sprite.size
    fx, fy = sw * src_focus[0], sh * src_focus[1]
    theta = math.radians(-angle_deg)
    inv_s = 1.0 / max(1e-4, scale)
    cos_t = math.cos(theta) * inv_s
    sin_t = math.sin(theta) * inv_s
    # Map destination (X, Y) -> source (x, y) such that destination anchor (center_x, center_y) hits (fx, fy)
    a = cos_t
    b = sin_t
    c = fx - a * center_x - b * center_y
    d = -sin_t
    e = cos_t
    f = fy - d * center_x - e * center_y
    warped = sprite.transform(
        (CANVAS_W, CANVAS_H),
        Image.Transform.AFFINE,
        (a, b, c, d, e, f),
        resample=Image.Resampling.BILINEAR,
    )
    if opacity < 0.999:
        alpha = warped.getchannel("A").point(lambda v: int(v * opacity))
        warped.putalpha(alpha)
    canvas.alpha_composite(warped)


def _draw_hud_popup(canvas: Image.Image, text: str, position: str, accent_hex: str, t_norm: float) -> None:
    """Render glowing RPG system-window HUD popup onto a small ROI (supports RGB & RGBA canvases)."""
    alpha_env = min(1.0, t_norm / 0.12) * min(1.0, (1.0 - t_norm) / 0.12) if t_norm < 1.0 else 0.0
    if alpha_env <= 0.02:
        return
    r = int(accent_hex[1:3], 16)
    g = int(accent_hex[3:5], 16)
    b = int(accent_hex[5:7], 16)
    font = _load_font(30)
    box_w = min(1160, max(540, len(text) * 20 + 96))
    box_h = 84
    bx0 = (CANVAS_W - box_w) // 2
    by0 = 64 if position == "top" else (CANVAS_H - box_h - 64 if position == "bottom" else (CANVAS_H - box_h) // 2)
    rx0 = max(0, bx0 - 4)
    ry0 = max(0, by0 - 4)
    rx1 = min(CANVAS_W, bx0 + box_w + 4)
    ry1 = min(CANVAS_H, by0 + box_h + 4)
    roi = canvas.crop((rx0, ry0, rx1, ry1))
    roi_rgba = roi if roi.mode == "RGBA" else roi.convert("RGBA")
    overlay = Image.new("RGBA", roi_rgba.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    lx0 = bx0 - rx0
    ly0 = by0 - ry0
    draw.rounded_rectangle(
        [lx0, ly0, lx0 + box_w, ly0 + box_h],
        radius=10,
        fill=(10, 16, 26, int(215 * alpha_env)),
        outline=(r, g, b, int(240 * alpha_env)),
        width=3,
    )
    draw.text(
        (lx0 + box_w // 2, ly0 + box_h // 2),
        text,
        fill=(242, 248, 255, int(255 * alpha_env)),
        font=font,
        anchor="mm",
    )
    roi_rgba.alpha_composite(overlay)
    if canvas.mode == "RGBA":
        canvas.paste(roi_rgba, (rx0, ry0))
    else:
        canvas.paste(roi_rgba.convert(canvas.mode), (rx0, ry0))


# Precomputed deterministic ambient particle seeds
_RNG = np.random.default_rng(42)
_DUST_X0 = _RNG.uniform(0.0, CANVAS_W, 42)
_DUST_Y0 = _RNG.uniform(0.0, CANVAS_H, 42)
_DUST_VX = _RNG.uniform(14.0, 34.0, 42)
_DUST_VY = _RNG.uniform(-22.0, -8.0, 42)
_DUST_R = _RNG.uniform(1.6, 3.8, 42)
_DUST_A = _RNG.uniform(38, 86, 42).astype(int)


def _apply_continuous_ambient(frame_rgb: Image.Image, ambient: str, global_t: float) -> Image.Image:
    """Draw continuous episode-clock ambient motes/smoke/bokeh/rain directly in-place onto RGB canvas."""
    if ambient == "none":
        return frame_rgb
    canvas = frame_rgb if frame_rgb.mode == "RGB" else frame_rgb.convert("RGB")
    draw = ImageDraw.Draw(canvas, "RGBA")
    if ambient == "rain":
        for i in range(42):
            x = int((_DUST_X0[i] + global_t * 240.0) % CANVAS_W)
            y = int((_DUST_Y0[i] + global_t * 920.0) % CANVAS_H)
            draw.line([(x, y), (x + 12, y + 46)], fill=(210, 225, 255, 75), width=2)
    elif ambient == "city_bokeh":
        for i in range(18):
            x = int((_DUST_X0[i] + global_t * _DUST_VX[i] * 0.6) % CANVAS_W)
            y = int((_DUST_Y0[i] + global_t * _DUST_VY[i] * 0.5) % CANVAS_H)
            rad = int(_DUST_R[i] * 5.5)
            color = (255, 210, 145, 36) if i % 2 == 0 else (120, 200, 255, 34)
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=color)
    elif ambient == "smoke":
        for i in range(14):
            x = int((_DUST_X0[i] + global_t * _DUST_VX[i] * 0.4) % CANVAS_W)
            y = int((_DUST_Y0[i] + global_t * _DUST_VY[i] * 0.3) % CANVAS_H)
            rad = int(_DUST_R[i] * 14.0)
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=(195, 205, 225, 18))
    else:  # default: dust
        for i in range(36):
            x = (_DUST_X0[i] + global_t * _DUST_VX[i]) % CANVAS_W
            y = (_DUST_Y0[i] + global_t * _DUST_VY[i]) % CANVAS_H
            rad = float(_DUST_R[i])
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=(245, 240, 225, int(_DUST_A[i])))
    return canvas


def _compute_panel_pose(
    sp: dict,
    t_s: float,
    dur_s: float,
    preset: dict,
    is_multi_sub: bool = False,
) -> tuple[float, float, float, float, tuple[float, float]]:
    """Return upright (dx, dy, scale, opacity, focus) per beat preset with >5.5s gentle anti-stretch and zero shake."""
    t_norm = min(1.0, max(0.0, t_s / max(0.05, dur_s)))
    eased = _ease_in_out_cubic(t_norm)
    pname = str(preset.get("name", "zoom"))
    params = preset.get("params") or {}
    max_sc = float(sp["max_scale"])
    dx, dy = 0.0, 0.0
    scale = 1.0
    opacity = 1.0
    focus = tuple(params.get("focus") or (0.5, 0.5))

    if is_multi_sub or pname == "hold":
        if dur_s > LONG_PANEL_THRESHOLD_S:
            p1 = _ease_in_out_cubic(min(1.0, t_norm * 2.0))
            p2 = _ease_in_out_cubic(max(0.0, (t_norm - 0.5) * 2.0))
            scale = min(max_sc, 1.0 + min(0.075, max(0.0, max_sc - 1.0)) * p1)
            dx = math.sin(p2 * math.pi) * min(18.0, sp["draw_w"] * 0.015)
        else:
            scale = min(max_sc, 1.0 + min(0.08, HOLD_PUSH_PER_S * min(dur_s, 5.5)) * eased)
    elif pname == "zoom":
        f0 = min(max_sc, float(params.get("from", 1.0)))
        f1 = min(max_sc, float(params.get("to", 1.09)))
        if dur_s > LONG_PANEL_THRESHOLD_S:
            p1 = _ease_in_out_cubic(min(1.0, t_norm * 2.0))
            p2 = _ease_in_out_cubic(max(0.0, (t_norm - 0.5) * 2.0))
            scale = f0 + (f1 - f0) * p1
            dx = math.sin(p2 * math.pi) * min(18.0, sp["draw_w"] * 0.015)
        else:
            scale = f0 + (f1 - f0) * eased
    elif pname in ("pan", "panoramic_fade"):
        direction = params.get("direction", "right")
        dist = min(0.18, float(params.get("distance", 0.08)))
        scale = min(max_sc, max(1.06, 1.0 + dist * 0.65))
        shift_x = sp["draw_w"] * dist * (eased - 0.5)
        shift_y = sp["draw_h"] * dist * (eased - 0.5)
        if direction == "left":
            dx = shift_x
        elif direction == "right":
            dx = -shift_x
        elif direction == "up":
            dy = shift_y
        else:
            dy = -shift_y
        if pname == "panoramic_fade":
            fade_frac = max(0.05, min(0.25, float(params.get("fade", 0.18))))
            opacity = min(1.0, t_norm / fade_frac) * min(1.0, (1.0 - t_norm) / fade_frac)
    elif pname in ("shake", "action_tilt", "kinetic_jitter"):
        # Clean upright 0-deg emphasis push without any camera shake or jitter
        scale = min(max_sc, 1.0 + 0.05 * _ease_out_cubic(min(1.0, t_s / 0.28)))
        if dur_s > LONG_PANEL_THRESHOLD_S:
            p2 = _ease_in_out_cubic(max(0.0, (t_norm - 0.5) * 2.0))
            dx = math.sin(p2 * math.pi) * min(14.0, sp["draw_w"] * 0.012)
    elif pname == "hud_popup":
        scale = min(max_sc, 1.0 + 0.05 * eased)

    max_dx = CANVAS_W * OVERSCAN + max(0.0, (sp["draw_w"] * scale - CANVAS_W) * 0.45)
    max_dy = CANVAS_H * OVERSCAN + max(0.0, (sp["draw_h"] * scale - CANVAS_H) * 0.45)
    dx = max(-max_dx, min(max_dx, dx))
    dy = max(-max_dy, min(max_dy, dy))
    return dx, dy, scale, opacity, focus


def _render_panel_locked_dead_center(
    canvas: Image.Image,
    sp: dict,
    dx: float,
    dy: float,
    scale: float,
    opacity: float,
    focus: tuple[float, float],
    shadow_baked: bool = False,
) -> None:
    """Lock the outer panel viewport dead-center on 1920x1080 (+/-0px) and clamp zoom/pan strictly inside."""
    if opacity <= 0.01:
        return

    dw = int(sp["draw_w"])
    dh = int(sp["draw_h"])
    pad = int(sp.get("shadow_pad", 28))
    box_x = (CANVAS_W - dw) // 2
    box_y = (CANVAS_H - dh) // 2

    eff_scale = max(1.0, float(scale))
    max_ix = max(0.0, (eff_scale - 1.0) * dw * 0.5)
    max_iy = max(0.0, (eff_scale - 1.0) * dh * 0.5)
    # Only offset toward focus proportionally to zoom margin so scale=1.0 stays dead-center without exposing gaps
    fx_shift = (0.5 - float(focus[0])) * max_ix * 2.0
    fy_shift = (0.5 - float(focus[1])) * max_iy * 2.0
    inner_dx = max(-max_ix, min(max_ix, float(dx) + fx_shift))
    inner_dy = max(-max_iy, min(max_iy, float(dy) + fy_shift))
    is_identity = eff_scale <= 1.0005 and abs(inner_dx) < 0.25 and abs(inner_dy) < 0.25

    shadow_card = sp.get("shadow_card")
    # Fast RGB path when fully opaque (eliminates full-1080p RGB<->RGBA conversion)
    if opacity >= 0.999 and canvas.mode == "RGB":
        if shadow_card is not None and not shadow_baked:
            sx0 = max(0, box_x - pad)
            sy0 = max(0, box_y - pad)
            sx1 = min(CANVAS_W, box_x - pad + shadow_card.width)
            sy1 = min(CANVAS_H, box_y - pad + shadow_card.height)
            if sx1 > sx0 and sy1 > sy0:
                s_roi = canvas.crop((sx0, sy0, sx1, sy1)).convert("RGBA")
                sh_src = shadow_card.crop((sx0 - (box_x - pad), sy0 - (box_y - pad), sx1 - (box_x - pad), sy1 - (box_y - pad)))
                s_roi.alpha_composite(sh_src)
                canvas.paste(s_roi.convert("RGB"), (sx0, sy0))

        fg_rgb = sp.get("fg_rgb")
        if fg_rgb is None:
            fg_rgb = sp["fg"].convert("RGB") if sp["fg"].mode != "RGB" else sp["fg"]
        if is_identity:
            warped_rgb = fg_rgb
        else:
            inv_s = 1.0 / eff_scale
            cx_dst = dw * 0.5 + inner_dx
            cy_dst = dh * 0.5 + inner_dy
            c = (dw * 0.5) - inv_s * cx_dst
            f = (dh * 0.5) - inv_s * cy_dst
            warped_rgb = fg_rgb.transform(
                (dw, dh),
                Image.Transform.AFFINE,
                (inv_s, 0.0, c, 0.0, inv_s, f),
                resample=Image.Resampling.BILINEAR,
            )
        canvas.paste(warped_rgb, (box_x, box_y))
        return

    # Fade / RGBA fallback path (opacity < 0.999 or RGBA canvas)
    if shadow_card is not None and not shadow_baked:
        if opacity < 0.999:
            sh_copy = shadow_card.copy()
            sh_copy.putalpha(sh_copy.getchannel("A").point(lambda v: int(v * opacity)))
            canvas.alpha_composite(sh_copy, (box_x - pad, box_y - pad))
        else:
            canvas.alpha_composite(shadow_card, (box_x - pad, box_y - pad))

    fg: Image.Image = sp["fg"]
    if is_identity:
        warped = fg.copy() if opacity < 0.999 else fg
    else:
        inv_s = 1.0 / eff_scale
        cx_dst = dw * 0.5 + inner_dx
        cy_dst = dh * 0.5 + inner_dy
        c = (dw * 0.5) - inv_s * cx_dst
        f = (dh * 0.5) - inv_s * cy_dst
        warped = fg.transform(
            (dw, dh),
            Image.Transform.AFFINE,
            (inv_s, 0.0, c, 0.0, inv_s, f),
            resample=Image.Resampling.BILINEAR,
        )

    if opacity < 0.999:
        if warped is fg:
            warped = fg.copy()
        warped.putalpha(warped.getchannel("A").point(lambda v: int(v * opacity)))
    canvas.alpha_composite(warped, (box_x, box_y))


def _resolve_panel_weights(raw_weights: Any, count: int) -> list[float]:
    """Return normalized positive weights summing to 1.0, or equal weights if omitted/invalid."""
    if count <= 0:
        return []
    if isinstance(raw_weights, (list, tuple)) and len(raw_weights) == count:
        parsed: list[float] = []
        valid = True
        for val in raw_weights:
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                valid = False
                break
            fval = float(val)
            if not math.isfinite(fval) or fval <= 0.0:
                valid = False
                break
            parsed.append(fval)
        if valid:
            total = sum(parsed)
            if total > 0.0:
                return [w / total for w in parsed]
    return [1.0 / count] * count


def _pick_weighted_sprite(
    sprites: list[dict],
    t_s: float,
    dur_s: float,
    panel_weights: list[float] | None = None,
) -> tuple[int, dict, float, float]:
    """Pick `(idx, sprite, sub_t, sub_dur)` along cumulative normalized `panel_weights`."""
    total_dur = max(0.05, dur_s)
    weights = _resolve_panel_weights(panel_weights, len(sprites))
    t_clamped = min(max(0.0, t_s), total_dur)
    elapsed = 0.0
    for idx, w in enumerate(weights):
        slot_dur = max(0.05, w * total_dur)
        slot_end = total_dur if idx == len(weights) - 1 else elapsed + slot_dur
        if t_clamped < slot_end or idx == len(weights) - 1:
            return idx, sprites[idx], max(0.0, t_clamped - elapsed), slot_dur
        elapsed = slot_end
    return len(sprites) - 1, sprites[-1], 0.0, max(0.05, weights[-1] * total_dur)


def _render_single_beat_frame(
    backdrop: Image.Image,
    sprites: list[dict],
    preset: dict,
    t_s: float,
    dur_s: float,
    ambient: str,
    global_t: float,
    panel_weights: list[float] | None = None,
) -> Image.Image:
    """Render one clean upright (0-deg) dead-center locked 1920x1080 RGB frame with pre-baked drop shadow."""
    t_norm = min(1.0, max(0.0, t_s / max(0.05, dur_s)))
    pname = preset["name"]
    params = preset.get("params") or {}

    if len(sprites) >= 2:
        _, sp, sub_t, sub_dur = _pick_weighted_sprite(sprites, t_s, dur_s, panel_weights)
        dx, dy, scale, opacity, focus = _compute_panel_pose(sp, sub_t, sub_dur, preset, is_multi_sub=True)
        is_multi_sub_flag = True
    else:
        sp = sprites[0]
        dx, dy, scale, opacity, focus = _compute_panel_pose(sp, t_s, dur_s, preset, is_multi_sub=False)
        is_multi_sub_flag = False

    if opacity >= 0.999 and "backdrop_with_shadow" in sp:
        canvas = sp["backdrop_with_shadow"].copy()
        _render_panel_locked_dead_center(canvas, sp, dx, dy, scale, opacity, focus, shadow_baked=True)
        if not is_multi_sub_flag and pname == "hud_popup":
            _draw_hud_popup(
                canvas,
                params.get("text", "SYSTEM ALERT"),
                params.get("position", "top"),
                params.get("accent", "#3ad6ff"),
                t_norm,
            )
        return _apply_continuous_ambient(canvas, ambient, global_t)

    bd = sp.get("backdrop", backdrop)
    canvas = bd.convert("RGBA") if bd.size == (CANVAS_W, CANVAS_H) else bd.resize(
        (CANVAS_W, CANVAS_H), Image.Resampling.BILINEAR
    ).convert("RGBA")
    _render_panel_locked_dead_center(canvas, sp, dx, dy, scale, opacity, focus, shadow_baked=False)
    if not is_multi_sub_flag and pname == "hud_popup":
        _draw_hud_popup(
            canvas,
            params.get("text", "SYSTEM ALERT"),
            params.get("position", "top"),
            params.get("accent", "#3ad6ff"),
            t_norm,
        )

    return _apply_continuous_ambient(canvas.convert("RGB"), ambient, global_t)


def _prepare_beat_assets(
    beat: dict,
    panels_by_id: dict[str, dict],
    job_dir: Path,
) -> tuple[Image.Image, list[dict]]:
    """Precompute blurred backdrops, pre-baked backdrop+shadow RGB cards, and foregrounds once per beat."""
    pids = beat["panel_ids"]
    raw_imgs = [
        _trim_white_gutter_overhang(Image.open(job_dir / panels_by_id[pid]["image_path"]).convert("RGB"))
        for pid in pids
    ]
    sprites: list[dict] = []

    for im in raw_imgs:
        dw, dh = _fit_contain_size(im.width, im.height, CANVAS_W, CANVAS_H)
        max_sc = min(MAX_UPSCALE, max(1.0, (im.width * MAX_UPSCALE) / max(1, dw)))
        fg_rgb = im.resize((dw, dh), Image.Resampling.LANCZOS)
        fg = fg_rgb.convert("RGBA")
        shadow_pad = 28
        shadow_card = _build_panel_shadow_only(dw, dh, pad=shadow_pad, radius=12)
        sprite_compat = shadow_card.copy()
        sprite_compat.paste(fg, (shadow_pad, shadow_pad))
        backdrop = _make_blurred_backdrop(im)
        box_x = (CANVAS_W - dw) // 2
        box_y = (CANVAS_H - dh) // 2
        bd_rgba = backdrop.convert("RGBA")
        bd_rgba.alpha_composite(shadow_card, (box_x - shadow_pad, box_y - shadow_pad))
        backdrop_with_shadow = bd_rgba.convert("RGB")
        sprites.append({
            "fg": fg,
            "fg_rgb": fg_rgb,
            "shadow_card": shadow_card,
            "shadow_pad": shadow_pad,
            "sprite": sprite_compat,
            "backdrop": backdrop,
            "backdrop_with_shadow": backdrop_with_shadow,
            "cx": CANVAS_W / 2,
            "cy": CANVAS_H / 2,
            "draw_w": dw,
            "draw_h": dh,
            "max_scale": max_sc,
            "tall_strip": False,
        })
    return sprites[0]["backdrop"], sprites


def _horizontal_motion_blur(img: Image.Image, strength: float) -> Image.Image:
    """Fast O(W*H) 1D horizontal box blur for smooth whip-pan slide transitions."""
    radius = int(round(strength * 16))
    if radius < 1:
        return img
    arr = np.asarray(img, dtype=np.float32)
    k = 2 * radius + 1
    padded = np.pad(arr, ((0, 0), (radius, radius), (0, 0)), mode="edge")
    csum = np.cumsum(padded, axis=1, dtype=np.float32)
    zero_col = np.zeros((arr.shape[0], 1, arr.shape[2]), dtype=np.float32)
    csum = np.concatenate([zero_col, csum], axis=1)
    blurred = (csum[:, k:, :] - csum[:, :-k, :]) / float(k)
    return Image.fromarray(blurred.clip(0, 255).astype(np.uint8), mode="RGB")


def _blend_transition(prev_img: Image.Image, cur_img: Image.Image, trans_name: str, alpha: float) -> Image.Image:
    """Apply smooth cut/fade/whip-slide/wipe blend between prev_img and cur_img."""
    alpha = max(0.0, min(1.0, alpha))
    if trans_name == "fade":
        return Image.blend(prev_img, cur_img, _ease_in_out_cubic(alpha))
    if trans_name == "slide":
        eased = _ease_in_out_cubic(alpha)
        dx = int(round((1.0 - eased) * CANVAS_W))
        out = prev_img.copy()
        out.paste(cur_img, (dx, 0))
        whip_strength = math.sin(math.pi * alpha)
        return _horizontal_motion_blur(out, whip_strength)
    if trans_name == "wipe":
        eased = _ease_out_cubic(alpha)
        cut_x = max(1, min(CANVAS_W, int(round(eased * CANVAS_W))))
        out = prev_img.copy()
        out.paste(cur_img.crop((0, 0, cut_x, CANVAS_H)), (0, 0))
        return out
    return cur_img


# Worker globals for ProcessPoolExecutor
_W_CTX: dict = {}


def _init_worker(ctx: dict) -> None:
    global _W_CTX
    _W_CTX = ctx


def _stylize_watermark_with_dark_stroke(wm: Image.Image) -> Image.Image:
    """Ensure top-right 'え' watermark carries a dark outer stroke + shadow so it stays legible on white & black."""
    rgba = wm.convert("RGBA")
    arr = np.asarray(rgba, dtype=np.uint8)
    # Extract crisp bright glyph pixels (white foreground) regardless of prior faint blur halo
    luma = arr[:, :, :3].mean(axis=2)
    alpha = arr[:, :, 3]
    glyph_a = np.where((luma >= 180) & (alpha >= 28), np.clip(alpha.astype(np.float32) * 2.1, 0, 240), 0).astype(np.uint8)
    if glyph_a.max() == 0:
        return rgba

    fg_mask = Image.fromarray(glyph_a, mode="L")
    fg_white = Image.new("RGBA", rgba.size, (255, 255, 255, 0))
    fg_white.putalpha(fg_mask)

    # Crisp dark outline + soft drop shadow behind white glyph
    stroke_mask = fg_mask.filter(ImageFilter.MaxFilter(5))
    stroke_layer = Image.new("RGBA", rgba.size, (8, 10, 16, 0))
    stroke_layer.putalpha(stroke_mask.point(lambda v: int(min(220, v * 0.90))))

    shadow_mask = fg_mask.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(radius=3.0))
    shadow_layer = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    shadow_layer.putalpha(shadow_mask.point(lambda v: int(min(185, v * 0.78))))

    out = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    out.alpha_composite(shadow_layer, (1, 2))
    out.alpha_composite(stroke_layer, (0, 0))
    out.alpha_composite(fg_white, (0, 0))
    return out


def _load_watermark(job_dir: Path) -> Image.Image | None:
    """Locate bundled transparent top-right 'え' watermark PNG and ensure high contrast on white & black."""
    shared_root = Path("/tmp/phase5b_shared") if os.path.isdir("/tmp") else (job_dir / "_shared")
    candidates = [
        job_dir / "assets" / "watermark_e.png",
        shared_root / "assets" / "watermark_e.png",
        shared_root / "watermark_e.png",
        Path(__file__).resolve().parents[1] / "assets" / "watermark_e.png",
    ]
    if os.path.isdir("/kaggle/input"):
        candidates.extend(Path(p) for p in sorted(glob.glob("/kaggle/input/**/watermark_e.png", recursive=True)))
    for cand in candidates:
        if cand.is_file():
            with Image.open(cand) as im:
                return _stylize_watermark_with_dark_stroke(im)
    return None


def _apply_top_right_watermark(frame_rgb: Image.Image, wm: Image.Image | None) -> Image.Image:
    """Composite crisp translucent 'え' watermark on only the top-right ROI (zero full-frame RGBA conversion)."""
    if wm is None:
        return frame_rgb
    x = max(0, CANVAS_W - wm.width - 36)
    y = 26
    x2 = min(frame_rgb.width, x + wm.width)
    y2 = min(frame_rgb.height, y + wm.height)
    if x2 <= x or y2 <= y:
        return frame_rgb
    out = frame_rgb.copy() if frame_rgb.mode == "RGB" else frame_rgb.convert("RGB")
    roi_rgba = out.crop((x, y, x2, y2)).convert("RGBA")
    wm_crop = wm if (x2 - x, y2 - y) == wm.size else wm.crop((0, 0, x2 - x, y2 - y))
    roi_rgba.alpha_composite(wm_crop)
    out.paste(roi_rgba.convert("RGB"), (x, y))
    return out


def _render_beat_range_worker(task: tuple[int, int, str]) -> str:
    """Render contiguous beat indices [start_idx, end_idx) directly into a sub-chunk lossless/x264 MP4."""
    start_idx, end_idx, out_mp4 = task
    storyboard = _W_CTX["storyboard"]
    timeline_beats = _W_CTX["timeline_beats"]
    panels_by_id = _W_CTX["panels_by_id"]
    job_dir = Path(_W_CTX["job_dir"])
    ambient = storyboard.get("ambient_effect") or storyboard.get("ambient") or "dust"
    ffmpeg = _W_CTX["ffmpeg"]
    total_beats = len(storyboard["beats"])
    total_frames = _W_CTX["total_frames"]
    watermark = _load_watermark(job_dir)

    proc = subprocess.Popen(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-f", "rawvideo", "-vcodec", "rawvideo",
            "-pix_fmt", "rgb24", "-s", f"{CANVAS_W}x{CANVAS_H}", "-r", str(FPS),
            "-i", "pipe:0",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
            "-pix_fmt", "yuv420p", "-g", str(FPS), "-bf", "0",
            "-video_track_timescale", "30000",
            out_mp4,
        ],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None

    prev_tail_img: Image.Image | None = None
    if start_idx > 0:
        b_prev = storyboard["beats"][start_idx - 1]
        tb_prev = timeline_beats[start_idx - 1]
        f0_p = round(tb_prev["start_ms"] * FPS / 1000.0)
        f1_p = round(tb_prev["end_ms"] * FPS / 1000.0)
        dur_p = max(0.05, (f1_p - f0_p) / FPS)
        bd_p, sp_p = _prepare_beat_assets(b_prev, panels_by_id, job_dir)
        prev_tail_img = _render_single_beat_frame(
            bd_p, sp_p, b_prev["preset"], dur_p, dur_p, ambient, f1_p / FPS,
            panel_weights=b_prev.get("panel_weights"),
        )

    for b_idx in range(start_idx, end_idx):
        beat = storyboard["beats"][b_idx]
        tb = timeline_beats[b_idx]
        f_start = round(tb["start_ms"] * FPS / 1000.0)
        f_end = total_frames if b_idx == total_beats - 1 else round(tb["end_ms"] * FPS / 1000.0)
        n_frames = max(1, f_end - f_start)
        dur_s = n_frames / FPS

        bd, sp = _prepare_beat_assets(beat, panels_by_id, job_dir)
        trans = beat.get("transition_in") or {"name": "cut", "duration": 0.0}
        trans_name = trans.get("name", "cut")
        trans_frames = min(n_frames // 2, max(0, round(float(trans.get("duration", 0.0)) * FPS)))
        if b_idx == 0 or prev_tail_img is None or trans_name == "cut":
            trans_frames = 0

        last_img: Image.Image | None = None
        for f_local in range(n_frames):
            t_local = f_local / FPS
            global_t = (f_start + f_local) / FPS
            cur_img = _render_single_beat_frame(
                bd, sp, beat["preset"], t_local, dur_s, ambient, global_t,
                panel_weights=beat.get("panel_weights"),
            )
            if f_local < trans_frames and prev_tail_img is not None:
                out_img = _blend_transition(prev_tail_img, cur_img, trans_name, (f_local + 1) / trans_frames)
            else:
                out_img = cur_img
            out_img = _apply_top_right_watermark(out_img, watermark)
            proc.stdin.write(out_img.tobytes())
            last_img = cur_img

        prev_tail_img = last_img

    proc.stdin.close()
    rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg worker failed with code {rc} for {out_mp4}")
    return out_mp4


def render_chunk(
    ffmpeg: str,
    job_dir: Path,
    storyboard: dict,
    timeline: dict,
    panels_manifest: dict,
    chunk_index: int,
    num_chunks: int,
    out_mp4: Path,
    tmp_dir: Path,
) -> Path:
    """Render beat chunk `chunk_index` of `num_chunks` using all local CPU cores."""
    beats = storyboard["beats"]
    tl_beats = timeline["beats"]
    n_beats = len(beats)
    if len(tl_beats) != n_beats:
        raise ValueError(f"Storyboard beat count ({n_beats}) != timeline beat count ({len(tl_beats)})")

    c_start = (chunk_index - 1) * n_beats // num_chunks
    c_end = chunk_index * n_beats // num_chunks
    if c_end <= c_start:
        raise ValueError(f"Empty beat range for chunk {chunk_index}/{num_chunks}")

    total_frames = max(1, round(int(timeline["total_duration_ms"]) * FPS / 1000.0))
    panels_by_id = {p["panel_id"]: p for p in panels_manifest["panels"]}
    workers = min(os.cpu_count() or 4, max(1, c_end - c_start))

    ctx = {
        "storyboard": storyboard,
        "timeline_beats": tl_beats,
        "panels_by_id": panels_by_id,
        "job_dir": str(job_dir),
        "ffmpeg": ffmpeg,
        "total_frames": total_frames,
    }

    tmp_dir.mkdir(parents=True, exist_ok=True)
    sub_tasks = []
    chunk_len = c_end - c_start
    for w in range(workers):
        s_i = c_start + (w * chunk_len) // workers
        e_i = c_start + ((w + 1) * chunk_len) // workers
        if e_i > s_i:
            sub_tasks.append((s_i, e_i, str(tmp_dir / f"sub_c{chunk_index}_{w}.mp4")))

    log(f"render_chunk {chunk_index}/{num_chunks}: beats [{c_start}..{c_end}) across {len(sub_tasks)} CPU workers")
    with ProcessPoolExecutor(max_workers=len(sub_tasks), initializer=_init_worker, initargs=(ctx,)) as pool:
        sub_mp4s = list(pool.map(_render_beat_range_worker, sub_tasks))

    if len(sub_mp4s) == 1:
        shutil.move(sub_mp4s[0], str(out_mp4))
    else:
        concat_txt = tmp_dir / f"concat_c{chunk_index}.txt"
        concat_txt.write_text("".join(f"file '{Path(p).resolve()}'\n" for p in sub_mp4s), encoding="utf-8")
        _run_ffmpeg(ffmpeg, ["-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c:v", "copy", str(out_mp4)])
        for p in sub_mp4s:
            Path(p).unlink(missing_ok=True)

    log(f"chunk {chunk_index}/{num_chunks} written: {out_mp4.name} ({out_mp4.stat().st_size / 1e6:.2f} MB)")
    return out_mp4


def join_chunks_and_mux(
    ffmpeg: str,
    chunk_mp4s: list[Path],
    master_wav: Path,
    out_mp4: Path,
    tmp_dir: Path,
) -> Path:
    """Losslessly concat video chunks and mux mastered 48 kHz AAC audio into final.mp4."""
    tmp_dir.mkdir(parents=True, exist_ok=True)
    concat_txt = tmp_dir / "join_chunks.txt"
    concat_txt.write_text("".join(f"file '{p.resolve()}'\n" for p in chunk_mp4s), encoding="utf-8")
    _run_ffmpeg(
        ffmpeg,
        [
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-i", str(master_wav),
            "-map", "0:v", "-map", "1:a",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
            "-shortest", "-movflags", "+faststart",
            str(out_mp4),
        ],
    )
    log(f"final video muxed: {out_mp4.name} ({out_mp4.stat().st_size / 1e6:.2f} MB)")
    return out_mp4


def _find_chunk_outputs(num_chunks: int) -> list[Path]:
    out: list[Path] = []
    for idx in range(1, num_chunks + 1):
        cands = sorted(glob.glob(f"/kaggle/input/**/chunk_{idx}.mp4", recursive=True))
        if not cands:
            cands = sorted(glob.glob(f"/kaggle/working/chunk_{idx}.mp4"))
        if not cands:
            raise FileNotFoundError(f"Missing rendered chunk_{idx}.mp4 in /kaggle/input/**")
        out.append(Path(cands[0]))
    return out


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="Phase 5B CPU Audio Mix & 1080p Render")
    parser.add_argument("--job-dir", type=Path, default=None, help="Optional unpacked local job directory")
    parser.add_argument("--out-dir", type=Path, default=None, help="Output directory (defaults to /kaggle/working)")
    parser.add_argument("--mode", choices=("all", "chunk", "join"), default=MODE)
    parser.add_argument("--chunk-index", type=int, default=CHUNK_INDEX)
    parser.add_argument("--num-chunks", type=int, default=NUM_CHUNKS)
    args = parser.parse_args()

    work_dir = args.out_dir or (Path("/kaggle/working") if os.path.isdir("/kaggle/working") else Path("./render_out"))
    work_dir.mkdir(parents=True, exist_ok=True)
    tmp_base = Path("/tmp") if os.path.isdir("/tmp") else work_dir
    tmp_dir = tmp_base / f"phase5b_tmp_{args.mode}_{args.chunk_index}"
    tmp_dir.mkdir(parents=True, exist_ok=True)

    start_watchdog()
    ffmpeg, _ = find_ffmpeg()
    job_dir = unpack_or_locate_job(args.job_dir)

    storyboard = json.loads((job_dir / "storyboard.json").read_text(encoding="utf-8-sig"))
    timeline = json.loads((job_dir / "timeline.json").read_text(encoding="utf-8-sig"))
    panels_manifest = json.loads((job_dir / "panels.json").read_text(encoding="utf-8-sig"))
    catalog_path = job_dir / "audio-catalog.json"
    catalog = json.loads(catalog_path.read_text(encoding="utf-8-sig")) if catalog_path.is_file() else {"sfx": [], "bgm": []}

    if args.mode == "chunk":
        out_chunk = work_dir / f"chunk_{args.chunk_index}.mp4"
        render_chunk(ffmpeg, job_dir, storyboard, timeline, panels_manifest, args.chunk_index, args.num_chunks, out_chunk, tmp_dir)
    elif args.mode == "join":
        master_wav = work_dir / "master_audio.wav"
        mix_stats = mix_audio(ffmpeg, job_dir / "voice.wav", timeline, catalog, job_dir, master_wav, tmp_dir)
        chunks = _find_chunk_outputs(args.num_chunks)
        final_mp4 = work_dir / "final.mp4"
        join_chunks_and_mux(ffmpeg, chunks, master_wav, final_mp4, tmp_dir)
        report = {"mode": "join", "num_chunks": args.num_chunks, "elapsed_s": round(time.time() - T0, 2), **mix_stats}
        (work_dir / "render_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    else:
        master_wav = work_dir / "master_audio.wav"
        mix_stats = mix_audio(ffmpeg, job_dir / "voice.wav", timeline, catalog, job_dir, master_wav, tmp_dir)
        chunk_mp4 = tmp_dir / "chunk_1.mp4"
        render_chunk(ffmpeg, job_dir, storyboard, timeline, panels_manifest, 1, 1, chunk_mp4, tmp_dir)
        final_mp4 = work_dir / "final.mp4"
        join_chunks_and_mux(ffmpeg, [chunk_mp4], master_wav, final_mp4, tmp_dir)
        report = {"mode": "all", "elapsed_s": round(time.time() - T0, 2), **mix_stats}
        (work_dir / "render_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
