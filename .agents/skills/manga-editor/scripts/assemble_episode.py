#!/usr/bin/env python3
"""Lossless Episode & Compilation Assembler with Dynamic Color-Matched Outro (Phase 8 / 8.5).

Merges clean chapter videos (no baked-in outro) into multi-chapter episodes (#1, #2) or
mega-compilations (e.g., CH 1-6), extracts the very last frame of the final chapter, builds a
smooth ~0.4s dissolve into a 3.8s theme-tinted Subscribe end-card with the bundled 'え' emblem
+ female narrator sign-off audio ("I am your dost aur host, signing off."), appends that single
outro once at the end via lossless ffmpeg `-c copy`, emits exact YouTube chapter timestamps,
and updates `episodes` in series_bible.json.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_thumbnail import find_chromium  # noqa: E402

CANVAS_W = 1920
CANVAS_H = 1080
FPS = 30
AUDIO_RATE = 48000
DISSOLVE_SECONDS = 0.40
OUTRO_MIN_SECONDS = 3.60

ASSETS_DIR = SCRIPT_DIR.parent / "resources" / "assets"
WATERMARK_PNG = ASSETS_DIR / "watermark_e.png"
REPO_ROOT = SCRIPT_DIR.parents[3]
DEFAULT_OUTRO_WAV = REPO_ROOT / "shared_assets" / "outro" / "outro_signoff.wav"
DEFAULT_OUTRO_MP4 = REPO_ROOT / "shared_assets" / "outro" / "outro_signoff.mp4"


def _find_ffmpeg() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg:
        try:
            import imageio_ffmpeg

            ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        except ImportError as exc:
            raise RuntimeError("ffmpeg not found on PATH and imageio-ffmpeg is not installed.") from exc
    if not ffprobe:
        cand = Path(ffmpeg).with_name("ffprobe" + Path(ffmpeg).suffix)
        ffprobe = str(cand) if cand.is_file() else ""
    return ffmpeg, ffprobe


def _probe_duration(ffmpeg: str, ffprobe: str, media_path: Path) -> float:
    """Return exact media duration in seconds via ffprobe (or ffmpeg stderr fallback)."""
    if ffprobe:
        res = subprocess.run(
            [
                ffprobe, "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", str(media_path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        return float(res.stdout.strip())
    proc = subprocess.run([ffmpeg, "-i", str(media_path)], capture_output=True, text=True)
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not m:
        raise RuntimeError(f"Could not determine duration for {media_path}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def format_yt_timestamp(seconds: float, force_hours: bool = False) -> str:
    """Format seconds into YouTube chapter timestamp (MM:SS or H:MM:SS)."""
    whole = max(0, int(round(seconds)))
    hrs, rem = divmod(whole, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0 or force_hours:
        return f"{hrs}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _hex_to_rgb(value: str, fallback: tuple[int, int, int]) -> tuple[int, int, int]:
    cleaned = (value or "").strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return fallback


def _extract_last_frame(ffmpeg: str, video_path: Path, out_png: Path) -> Path:
    """Extract the very last rendered frame of the final chapter cleanly."""
    out_png.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-sseof", "-0.12", "-i", str(video_path),
            "-update", "1", "-frames:v", "1", str(out_png),
        ],
        check=True,
    )
    if not out_png.is_file():
        # Fallback if clip is very short
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-v", "error",
                "-i", str(video_path), "-frames:v", "1", str(out_png),
            ],
            check=True,
        )
    return out_png


def _build_blurred_themed_backdrop(last_frame_png: Path, theme: dict[str, str]) -> Image.Image:
    """Blur & softly darken the ending frame and blend subtle series theme tint (no blank black flash)."""
    primary_rgb = _hex_to_rgb(theme.get("primary", "#0F172A"), (15, 23, 42))
    glow_rgb = _hex_to_rgb(theme.get("glow", "#6B5DE4"), (107, 93, 228))

    src = Image.open(last_frame_png).convert("RGB").resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)
    # Guard against near-black source frame while still preserving frame colors
    if float(np.asarray(src, dtype=np.float32).mean()) < 14.0:
        src = Image.blend(src, Image.new("RGB", (CANVAS_W, CANVAS_H), glow_rgb), 0.35)

    blurred = src.filter(ImageFilter.GaussianBlur(radius=38))
    darkened = ImageEnhance.Brightness(blurred).enhance(0.42)
    tinted = Image.blend(darkened, Image.new("RGB", (CANVAS_W, CANVAS_H), primary_rgb), 0.28)

    # Soft center aura in theme glow color (keeps bottom-left & bottom-right end-screen slots calm)
    aura = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(aura)
    adraw.ellipse((CANVAS_W // 2 - 460, 80, CANVAS_W // 2 + 460, 620), fill=glow_rgb + (58,))
    aura = aura.filter(ImageFilter.GaussianBlur(radius=85))
    return Image.alpha_composite(tinted.convert("RGBA"), aura).convert("RGB")


def _find_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    names = (
        ["Impact", "Arial Bold.ttf", "DejaVuSans-Bold.ttf", "arialbd.ttf"]
        if bold
        else ["Arial.ttf", "DejaVuSans.ttf", "arial.ttf"]
    )
    for folder in (
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/truetype/liberation",
        "/System/Library/Fonts/Supplemental",
        os.path.join(os.environ.get("WINDIR", ""), "Fonts"),
    ):
        if not folder:
            continue
        for name in names:
            p = Path(folder) / name
            if p.is_file():
                try:
                    return ImageFont.truetype(str(p), size)
                except OSError:
                    continue
    return ImageFont.load_default()


def _watermark_data_uri() -> str:
    if not WATERMARK_PNG.is_file():
        return ""
    b64 = base64.b64encode(WATERMARK_PNG.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def _render_outro_card(
    backdrop_rgb: Image.Image,
    out_card_png: Path,
    series_title: str,
    theme: dict[str, str],
    prefer_chromium: bool = True,
) -> str:
    """Render sleek Subscribe end-card over color-matched backdrop (Chromium or Pillow fallback)."""
    accent = theme.get("accent", "#38BDF8")
    glow = theme.get("glow", "#6B5DE4")
    wm_uri = _watermark_data_uri()

    chrome = find_chromium() if prefer_chromium else None
    if chrome:
        with tempfile.TemporaryDirectory(prefix="outro_card_") as td:
            tmp_dir = Path(td)
            bg_path = tmp_dir / "bg.png"
            backdrop_rgb.save(bg_path, format="PNG")
            emblem_html = (
                f'<img class="emblem-img" src="{wm_uri}" alt="え">'
                if wm_uri
                else '<div class="emblem-glyph">え</div>'
            )
            html_doc = f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  html, body {{
    width: {CANVAS_W}px; height: {CANVAS_H}px; overflow: hidden;
    font-family: "Bahnschrift", "Impact", "Arial Black", "DejaVu Sans", sans-serif;
    position: relative; background: #0B101D;
  }}
  img.bg {{ position: absolute; inset: 0; width: 100%; height: 100%; object-fit: cover; }}
  .vignette {{
    position: absolute; inset: 0;
    background: radial-gradient(circle at 50% 34%, rgba(0,0,0,0.06) 0%, rgba(4,7,14,0.62) 100%);
  }}
  /* Top-center zone stays clear of YouTube bottom-left & bottom-right End-Screen cards */
  .center-stage {{
    position: absolute; left: 0; right: 0; top: 105px;
    display: flex; flex-direction: column; align-items: center; text-align: center;
  }}
  .emblem-ring {{
    width: 152px; height: 152px; border-radius: 50%;
    background: rgba(10, 15, 28, 0.72);
    border: 4px solid {html.escape(accent, quote=True)};
    box-shadow: 0 0 42px {html.escape(glow, quote=True)}AA, inset 0 0 24px {html.escape(accent, quote=True)}55;
    display: flex; align-items: center; justify-content: center;
    margin-bottom: 34px;
  }}
  .emblem-img {{ width: 106px; height: 106px; opacity: 0.96; filter: brightness(2.0) drop-shadow(0 0 12px {html.escape(accent, quote=True)}); }}
  .emblem-glyph {{ font-size: 86px; color: #FFFFFF; font-weight: 900; }}
  .cta-pill {{
    padding: 18px 46px; border-radius: 12px;
    background: rgba(8, 12, 24, 0.84);
    border: 3px solid {html.escape(accent, quote=True)};
    border-bottom: 7px solid {html.escape(glow, quote=True)};
    box-shadow: 0 18px 46px rgba(0,0,0,0.68), 0 0 28px {html.escape(glow, quote=True)}55;
    color: #FFFFFF; font-size: 46px; font-weight: 900; letter-spacing: 3px;
    text-transform: uppercase;
    text-shadow: 0 3px 0 #000000, 0 0 18px {html.escape(accent, quote=True)};
  }}
  .cta-accent {{ color: {html.escape(accent, quote=True)}; }}
  .series-tag {{
    margin-top: 22px; font-size: 24px; letter-spacing: 2px; font-weight: 700;
    color: rgba(235, 242, 255, 0.85); text-transform: uppercase;
    text-shadow: 0 2px 8px rgba(0,0,0,0.85);
  }}
</style></head>
<body>
  <img class="bg" src="bg.png" alt="">
  <div class="vignette"></div>
  <div class="center-stage">
    <div class="emblem-ring">{emblem_html}</div>
    <div class="cta-pill">LIKE <span class="cta-accent">•</span> SUBSCRIBE <span class="cta-accent">•</span> NEXT EPISODE SOON</div>
    <div class="series-tag">{html.escape(series_title)}</div>
  </div>
</body></html>
"""
            html_file = tmp_dir / "outro.html"
            html_file.write_text(html_doc, encoding="utf-8")
            shot = tmp_dir / "shot.png"
            cmd = [
                chrome, "--headless=new", "--disable-gpu", "--no-sandbox",
                "--hide-scrollbars", "--force-device-scale-factor=1",
                f"--window-size={CANVAS_W},{CANVAS_H}", "--virtual-time-budget=200",
                f"--screenshot={shot}", html_file.resolve().as_uri(),
            ]
            try:
                subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
                if shot.is_file():
                    with Image.open(shot) as im:
                        im.convert("RGB").resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS).save(out_card_png, format="PNG")
                    return "chromium"
            except Exception:
                pass

    # Pillow fallback
    accent_rgb = _hex_to_rgb(accent, (56, 189, 248))
    glow_rgb = _hex_to_rgb(glow, (107, 93, 228))
    rgba = backdrop_rgb.convert("RGBA")
    ov = Image.new("RGBA", (CANVAS_W, CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(ov)

    cx, cy = CANVAS_W // 2, 185
    draw.ellipse((cx - 78, cy - 78, cx + 78, cy + 78), fill=(10, 15, 28, 195), outline=accent_rgb + (255,), width=5)
    if WATERMARK_PNG.is_file():
        wm = Image.open(WATERMARK_PNG).convert("RGBA").resize((104, 104), Image.Resampling.LANCZOS)
        r, g, b, a = wm.split()
        a = a.point(lambda v: min(255, int(v * 2.3)))
        wm_bright = Image.merge("RGBA", (r, g, b, a))
        ov.alpha_composite(wm_bright, (cx - 52, cy - 52))
    else:
        draw.text((cx, cy), "え", font=_find_font(78, True), fill=(255, 255, 255, 255), anchor="mm")

    cta = "LIKE  •  SUBSCRIBE  •  NEXT EPISODE SOON"
    cfont = _find_font(44, True)
    tb = draw.textbbox((0, 0), cta, font=cfont)
    pw, ph = tb[2] - tb[0] + 92, tb[3] - tb[1] + 44
    px0, py0 = CANVAS_W // 2 - pw // 2, 304
    draw.rounded_rectangle((px0, py0, px0 + pw, py0 + ph), radius=12, fill=(8, 12, 24, 218), outline=accent_rgb + (255,), width=4)
    draw.rectangle((px0 + 4, py0 + ph - 8, px0 + pw - 4, py0 + ph), fill=glow_rgb + (255,))
    draw.text((CANVAS_W // 2, py0 + ph // 2), cta, font=cfont, fill=(255, 255, 255, 255), anchor="mm")
    draw.text((CANVAS_W // 2, py0 + ph + 34), series_title.upper(), font=_find_font(22, True), fill=(235, 242, 255, 215), anchor="mm")

    out = Image.alpha_composite(rgba, ov).convert("RGB")
    out.save(out_card_png, format="PNG")
    return "pillow"


def _ensure_outro_wav(ffmpeg: str, outro_wav: Path | None, tmp_dir: Path, allow_synthetic: bool = True) -> Path:
    """Resolve real outro_signoff.wav or generate a clean synthetic test sign-off WAV if missing."""
    if outro_wav and outro_wav.is_file():
        return outro_wav
    if DEFAULT_OUTRO_WAV.is_file():
        return DEFAULT_OUTRO_WAV
    if not allow_synthetic:
        raise FileNotFoundError(f"Outro audio not found ({outro_wav or DEFAULT_OUTRO_WAV}).")

    synth_wav = tmp_dir / "synthetic_outro_signoff.wav"
    # Soft warm 3.0s chime + speech cadence bed for offline unit tests (48 kHz stereo)
    subprocess.run(
        [
            ffmpeg, "-y", "-hide_banner", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=2.8",
            "-af", "volume=-16dB,afade=t=in:st=0:d=0.15,afade=t=out:st=2.3:d=0.5,pan=stereo|c0=c0|c1=c0",
            "-ar", str(AUDIO_RATE), "-ac", "2", str(synth_wav),
        ],
        check=True,
    )
    return synth_wav


def render_dynamic_outro_clip(
    ffmpeg: str,
    ffprobe: str,
    final_chapter_mp4: Path,
    out_mp4: Path,
    series_title: str,
    theme: dict[str, str],
    outro_wav: Path | None = None,
    prefer_chromium: bool = True,
    sample_frame_out: Path | None = None,
) -> dict[str, Any]:
    """Generate a ~3.8s color-matched Subscribe outro clip with 0.4s dissolve from the last frame."""
    with tempfile.TemporaryDirectory(prefix="dyn_outro_") as td:
        tmp_dir = Path(td)
        last_png = _extract_last_frame(ffmpeg, final_chapter_mp4, tmp_dir / "last_frame.png")
        last_img = Image.open(last_png).convert("RGB").resize((CANVAS_W, CANVAS_H), Image.Resampling.LANCZOS)

        backdrop = _build_blurred_themed_backdrop(last_png, theme)
        card_png = tmp_dir / "outro_card.png"
        engine = _render_outro_card(backdrop, card_png, series_title, theme, prefer_chromium=prefer_chromium)
        card_img = Image.open(card_png).convert("RGB")
        if sample_frame_out is not None:
            sample_frame_out.parent.mkdir(parents=True, exist_ok=True)
            card_img.save(sample_frame_out, format="PNG")

        wav_path = _ensure_outro_wav(ffmpeg, outro_wav, tmp_dir, allow_synthetic=True)
        wav_dur = _probe_duration(ffmpeg, ffprobe, wav_path)
        total_dur = max(OUTRO_MIN_SECONDS, round(wav_dur + 0.9, 2))
        total_frames = max(int(round(total_dur * FPS)), int(FPS * 3))
        dissolve_frames = max(2, int(round(DISSOLVE_SECONDS * FPS)))

        # Prepare padded & gently faded 48 kHz stereo audio matching total_dur
        outro_audio_wav = tmp_dir / "outro_audio_padded.wav"
        fade_out_st = max(0.2, total_dur - 0.35)
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-v", "error",
                "-i", str(wav_path),
                "-af", (
                    f"aresample={AUDIO_RATE},aformat=channel_layouts=stereo,"
                    f"apad=whole_dur={total_dur:.3f},afade=t=in:st=0:d=0.12,"
                    f"afade=t=out:st={fade_out_st:.3f}:d=0.35"
                ),
                "-t", f"{total_dur:.3f}", "-ar", str(AUDIO_RATE), "-ac", "2",
                str(outro_audio_wav),
            ],
            check=True,
        )

        # Pipe raw frames (0.4s dissolve last_frame -> outro_card, then static card) matching chunk encoding
        raw_vid = tmp_dir / "outro_video_only.mp4"
        proc = subprocess.Popen(
            [
                ffmpeg, "-y", "-hide_banner", "-v", "error",
                "-f", "rawvideo", "-vcodec", "rawvideo",
                "-pix_fmt", "rgb24", "-s", f"{CANVAS_W}x{CANVAS_H}", "-r", str(FPS),
                "-i", "pipe:0",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "19",
                "-pix_fmt", "yuv420p", "-g", str(FPS), "-bf", "0",
                "-video_track_timescale", "30000",
                str(raw_vid),
            ],
            stdin=subprocess.PIPE,
        )
        assert proc.stdin is not None
        card_bytes = card_img.tobytes()
        for f in range(total_frames):
            if f < dissolve_frames:
                alpha = (f + 1) / dissolve_frames
                blended = Image.blend(last_img, card_img, alpha)
                proc.stdin.write(blended.tobytes())
            else:
                proc.stdin.write(card_bytes)
        proc.stdin.close()
        rc = proc.wait()
        if rc != 0:
            raise RuntimeError(f"ffmpeg failed encoding outro video (rc={rc})")

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-v", "error",
                "-i", str(raw_vid), "-i", str(outro_audio_wav),
                "-map", "0:v", "-map", "1:a",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ar", str(AUDIO_RATE), "-ac", "2",
                "-shortest", "-movflags", "+faststart", str(out_mp4),
            ],
            check=True,
        )

    return {"render_engine": engine, "duration_s": round(total_frames / FPS, 3), "outro_mp4": str(out_mp4)}


def _parse_chapter_tokens(chapters_arg: list[str] | None, range_arg: str | None) -> list[int]:
    tokens: list[int] = []
    if range_arg:
        m = re.fullmatch(r"(\d+)\s*-\s*(\d+)", range_arg.strip())
        if not m:
            raise ValueError(f"Invalid --range {range_arg!r}; expected e.g. '1-3'.")
        lo, hi = int(m.group(1)), int(m.group(2))
        if hi < lo:
            raise ValueError(f"Invalid range {lo}-{hi}")
        tokens.extend(range(lo, hi + 1))
    for item in chapters_arg or []:
        s = item.strip()
        m_rng = re.fullmatch(r"(?:ch_)?(\d+)\.\.(?:ch_)?(\d+)|(\d+)-(\d+)", s)
        if m_rng:
            a = int(m_rng.group(1) or m_rng.group(3))
            b = int(m_rng.group(2) or m_rng.group(4))
            tokens.extend(range(a, b + 1))
        else:
            m_num = re.search(r"(\d+)", s)
            if not m_num:
                raise ValueError(f"Could not parse chapter number from {item!r}")
            tokens.append(int(m_num.group(1)))
    seen: set[int] = set()
    ordered: list[int] = []
    for n in tokens:
        if n not in seen:
            seen.add(n)
            ordered.append(n)
    if not ordered:
        raise ValueError("Provide at least one chapter via --chapters or --range.")
    return ordered


def _resolve_chapter_videos(
    series_dir: Path,
    chapter_nums: list[int],
    explicit_videos: list[str] | None,
) -> list[tuple[int, Path]]:
    explicit_map: dict[int, Path] = {}
    ordered_paths: list[Path] = []
    for raw in explicit_videos or []:
        if "=" in raw:
            k, v = raw.split("=", 1)
            explicit_map[int(re.search(r"\d+", k).group(0))] = Path(v)
        else:
            ordered_paths.append(Path(raw))

    resolved: list[tuple[int, Path]] = []
    for idx, ch_num in enumerate(chapter_nums):
        ch_id = f"ch_{ch_num:04d}"
        if ch_num in explicit_map:
            vid = explicit_map[ch_num]
        elif idx < len(ordered_paths):
            vid = ordered_paths[idx]
        else:
            vid = series_dir / "chapters" / ch_id / "chapter_clean.mp4"
        if not vid.is_file():
            raise FileNotFoundError(f"Clean chapter video not found for {ch_id}: {vid}")
        resolved.append((ch_num, vid))
    return resolved


_REDUNDANT_CH_PREFIX_RE = re.compile(r"^(?:chapter|ch\.?)\s*\d+\s*(?:[-–—:|]+\s*|$)", re.IGNORECASE)


def normalize_chapter_title(ch_title: str) -> str:
    """Strip any redundant leading 'Chapter N - ' / 'Ch. N:' prefix from chapter titles."""
    cleaned = (ch_title or "").strip()
    while cleaned:
        updated = _REDUNDANT_CH_PREFIX_RE.sub("", cleaned, count=1).strip()
        if updated == cleaned:
            break
        cleaned = updated
    return cleaned


def assemble_episode(
    series_dir: Path,
    chapter_nums: list[int],
    out_mp4: Path,
    episode_number: int | None = None,
    badge_label: str | None = None,
    explicit_videos: list[str] | None = None,
    outro_wav: Path | None = None,
    static_outro_mp4: Path | None = None,
    prefer_chromium: bool = True,
    sample_outro_frame: Path | None = None,
    youtube_package: Path | None = None,
) -> dict[str, Any]:
    """Losslessly assemble clean chapters + single dynamic color-matched outro + timestamps."""
    ffmpeg, ffprobe = _find_ffmpeg()
    bible_path = series_dir / "series_bible.json"
    bible = json.loads(bible_path.read_text(encoding="utf-8")) if bible_path.is_file() else {}
    index_path = series_dir / "chapter_index.json"
    ch_index = json.loads(index_path.read_text(encoding="utf-8")).get("chapters", {}) if index_path.is_file() else {}

    series_title = bible.get("title") or series_dir.name
    theme = bible.get("thumbnail_theme") or {"primary": "#0F172A", "accent": "#38BDF8", "glow": "#6B5DE4"}
    pairs = _resolve_chapter_videos(series_dir, chapter_nums, explicit_videos)

    # Probe exact clean chapter durations before merge
    durations = [_probe_duration(ffmpeg, ffprobe, vid) for _, vid in pairs]
    total_chapters_s = sum(durations)
    use_hours = total_chapters_s >= 3600.0

    cursor_s = 0.0
    timestamps: list[dict[str, Any]] = []
    ts_lines: list[str] = []
    for (ch_num, _), dur in zip(pairs, durations):
        ch_meta = ch_index.get(str(ch_num)) or {}
        ch_title = normalize_chapter_title(ch_meta.get("title") or "")
        ts_str = format_yt_timestamp(cursor_s, force_hours=use_hours)
        label = f"Chapter {ch_num}" + (f" - {ch_title}" if ch_title else "")
        timestamps.append({"chapter_number": ch_num, "start_s": round(cursor_s, 3), "timestamp": ts_str, "label": label})
        ts_lines.append(f"{ts_str} {label}")
        cursor_s += dur

    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="assemble_ep_") as td:
        tmp_dir = Path(td)
        if static_outro_mp4 and static_outro_mp4.is_file():
            outro_clip = static_outro_mp4
            outro_meta = {"render_engine": "static_mp4", "duration_s": round(_probe_duration(ffmpeg, ffprobe, outro_clip), 3)}
        else:
            outro_clip = tmp_dir / "dynamic_outro.mp4"
            outro_meta = render_dynamic_outro_clip(
                ffmpeg,
                ffprobe,
                pairs[-1][1],
                outro_clip,
                series_title=series_title,
                theme=theme,
                outro_wav=outro_wav,
                prefer_chromium=prefer_chromium,
                sample_frame_out=sample_outro_frame,
            )

        concat_txt = tmp_dir / "concat.txt"
        entries = [vid.resolve() for _, vid in pairs] + [outro_clip.resolve()]
        # Escape single quotes inside paths for ffmpeg concat demuxer
        concat_txt.write_text(
            "".join("file '" + str(p).replace("'", "'\\''") + "'\n" for p in entries),
            encoding="utf-8",
        )
        subprocess.run(
            [
                ffmpeg, "-y", "-hide_banner", "-v", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", "-movflags", "+faststart", str(out_mp4),
            ],
            check=True,
        )

    final_dur_s = _probe_duration(ffmpeg, ffprobe, out_mp4)
    expected_dur_s = total_chapters_s + outro_meta["duration_s"]

    if badge_label:
        badge = badge_label
    elif episode_number is not None:
        badge = f"#{episode_number}"
    else:
        badge = f"CH {chapter_nums[0]}-{chapter_nums[-1]}" if len(chapter_nums) > 1 else f"#{chapter_nums[0]}"

    ep_id = (
        f"ep_{episode_number:04d}"
        if episode_number is not None
        else f"comp_ch_{chapter_nums[0]:04d}_{chapter_nums[-1]:04d}"
    )

    ts_path = out_mp4.with_name(out_mp4.stem + "_timestamps.txt")
    ts_path.write_text("\n".join(ts_lines) + "\n", encoding="utf-8")

    if youtube_package and youtube_package.is_file():
        pkg_text = youtube_package.read_text(encoding="utf-8")
        block = "## Chapter Timestamps\n\n" + "\n".join(ts_lines) + "\n"
        if "## Chapter Timestamps" in pkg_text:
            pkg_text = re.sub(r"## Chapter Timestamps\b.*?(?=\n## |\Z)", block.strip(), pkg_text, flags=re.S)
        else:
            pkg_text = pkg_text.rstrip() + "\n\n---\n\n" + block
        youtube_package.write_text(pkg_text, encoding="utf-8")

    episode_record = {
        "episode_id": ep_id,
        "episode_number": episode_number,
        "badge": badge,
        "chapters": chapter_nums,
        "chapter_ids": [f"ch_{n:04d}" for n in chapter_nums],
        "output_path": str(out_mp4),
        "timestamps_path": str(ts_path),
        "timestamps": timestamps,
        "chapters_duration_s": round(total_chapters_s, 3),
        "outro_duration_s": outro_meta["duration_s"],
        "total_duration_s": round(final_dur_s, 3),
        "duration_diff_s": round(abs(final_dur_s - expected_dur_s), 3),
        "outro_count": 1,
        "outro_engine": outro_meta["render_engine"],
        "assembled_at": datetime.now(timezone.utc).isoformat(),
    }

    if bible_path.is_file():
        episodes: dict[str, Any] = bible.setdefault("episodes", {})
        episodes[ep_id] = episode_record
        bible["updated_at"] = datetime.now(timezone.utc).isoformat()
        bible_path.write_text(json.dumps(bible, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    report_path = out_mp4.with_name(out_mp4.stem + "_assemble_report.json")
    report_path.write_text(json.dumps(episode_record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return episode_record


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="assemble_episode.py",
        description="Lossless multi-chapter episode/compilation assembler with dynamic color-matched Subscribe outro.",
    )
    p.add_argument("--series-dir", type=Path, required=True, help="Series memory folder (contains series_bible.json).")
    p.add_argument("--chapters", nargs="*", default=None, help="Chapter numbers/ranges (e.g. 1 2 3 or 1-6 or ch_0001..ch_0003).")
    p.add_argument("--range", dest="ch_range", default=None, help="Shorthand inclusive chapter range (e.g. 1-3, 4-6, 1-6).")
    p.add_argument("--chapter-videos", nargs="*", default=None, help="Optional explicit paths or N=path.mp4 overrides.")
    p.add_argument("--episode", type=int, default=None, help="Episode number (#1, #2). Omit for compilations.")
    p.add_argument("--badge", default=None, help="Thumbnail badge label override (e.g. 'CH 1-6', 'FULL').")
    p.add_argument("--out", type=Path, required=True, help="Output episode/compilation MP4 path.")
    p.add_argument("--outro-wav", type=Path, default=None, help="Path to female narrator outro_signoff.wav.")
    p.add_argument("--static-outro-mp4", type=Path, default=None, help="Optional pre-rendered static outro MP4 override.")
    p.add_argument("--youtube-package", type=Path, default=None, help="Optional youtube_package.md to append timestamps.")
    p.add_argument("--sample-outro-frame", type=Path, default=None, help="Optional PNG path to save the rendered outro card.")
    p.add_argument("--no-chromium", action="store_true", help="Force Pillow fallback for outro end-card typesetting.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    chapter_nums = _parse_chapter_tokens(args.chapters, args.ch_range)
    report = assemble_episode(
        series_dir=args.series_dir,
        chapter_nums=chapter_nums,
        out_mp4=args.out,
        episode_number=args.episode,
        badge_label=args.badge,
        explicit_videos=args.chapter_videos,
        outro_wav=args.outro_wav,
        static_outro_mp4=args.static_outro_mp4,
        prefer_chromium=not args.no_chromium,
        sample_outro_frame=args.sample_outro_frame,
        youtube_package=args.youtube_package,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
