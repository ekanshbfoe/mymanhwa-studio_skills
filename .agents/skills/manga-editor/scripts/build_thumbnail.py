#!/usr/bin/env python3
"""Master Series Thumbnail Engine (Zero AI Image Generation).

Composites real manhwa Chapter 1 ("Before / Underdog") + Peak Form ("After") artwork
with an adaptive per-series theme, angled glowing seam, razor-sharp HTML/CSS typesetting
via headless Chromium (with automatic Pillow fallback), a 168px mobile Feed Test,
and a 1280x720 < 2 MB Quality Gate.

Subcommands:
  build-master  Lock master composition + series_bible theme and build thumb_ep1.jpg
  bump-episode  Reuse locked master_base.png and swap ONLY the #N badge in < 1 second
  gate          Run the 1280x720 < 2 MB + 168px readability Quality Gate on an image
  feed          Render a dark/light 168px mobile + grid preview (thumb_feed_test.jpg)
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

WIDTH = 1280
HEIGHT = 720
MAX_JPEG_BYTES = 2_000_000
SMALL_TEST_WIDTH = 168

THEME_PRESETS: dict[str, dict[str, str]] = {
    "dragonslayer": {"primary": "#0F172A", "accent": "#38BDF8", "glow": "#E11D48"},
    "shadow": {"primary": "#140B29", "accent": "#A855F7", "glow": "#22D3EE"},
    "crimson": {"primary": "#1F0910", "accent": "#F97316", "glow": "#EF4444"},
    "system": {"primary": "#071A17", "accent": "#10B981", "glow": "#A3E635"},
    "romcom": {"primary": "#1E1024", "accent": "#F472B6", "glow": "#FB7185"},
    "thriller": {"primary": "#0B0F17", "accent": "#EAB308", "glow": "#EF4444"},
}


# ---------------------------------------------------------------------------
# Color & theme helpers
# ---------------------------------------------------------------------------

def _hex_to_rgb(value: str, fallback: tuple[int, int, int] = (56, 189, 248)) -> tuple[int, int, int]:
    cleaned = (value or "").strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(c * 2 for c in cleaned)
    if len(cleaned) != 6:
        return fallback
    try:
        return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
    except ValueError:
        return fallback


def infer_series_theme(
    title: str,
    theme_hint_hex: str | None = None,
    primary: str | None = None,
    accent: str | None = None,
    glow: str | None = None,
) -> dict[str, str]:
    """Select an adaptive per-series color palette from title mood or AniList hint."""
    low = title.lower()
    tokens = set(re.findall(r"[a-z0-9]+", low))
    if tokens & {"dragon", "dragonslayer", "frost", "ice", "regression", "knight", "sword"} or "dragonslayer" in low:
        base = dict(THEME_PRESETS["dragonslayer"])
    elif tokens & {"shadow", "necromancer", "monarch", "solo", "abyss", "dark"}:
        base = dict(THEME_PRESETS["shadow"])
    elif tokens & {"murim", "demon", "blood", "hell", "martial"}:
        base = dict(THEME_PRESETS["crimson"])
    elif tokens & {"love", "crush", "romance", "romcom", "marriage", "marry", "campus", "office", "date", "senpai"}:
        base = dict(THEME_PRESETS["romcom"])
    elif tokens & {"thriller", "mystery", "murder", "stalker", "secret", "lie", "psycho"}:
        base = dict(THEME_PRESETS["thriller"])
    else:
        base = dict(THEME_PRESETS["system"])

    if theme_hint_hex and re.fullmatch(r"#?[0-9a-fA-F]{6}", theme_hint_hex.strip()):
        hint = "#" + theme_hint_hex.strip().lstrip("#").lower()
        base["glow"] = hint

    if primary:
        base["primary"] = primary
    if accent:
        base["accent"] = accent
    if glow:
        base["glow"] = glow
    return base


def infer_easter_egg(title: str, terms: dict[str, Any] | None = None) -> str:
    """Pick 1 punchy foreshadowing Easter-egg word without spoiling how."""
    low = title.lower()
    if "dragonslayer" in low or "dragon slayer" in low:
        return "DRAGONSLAYER"
    if "monarch" in low:
        return "MONARCH"
    if "level" in low:
        return "LEVEL 999+"
    if "god" in low:
        return "GOD"
    if "king" in low or "emperor" in low:
        return "EMPEROR"
    if any(k in low for k in ("love", "crush", "romance", "romcom", "marry", "marriage", "date")):
        return "OBSESSIVE"
    if any(k in low for k in ("thriller", "mystery", "murder", "stalker", "secret")):
        return "EXPOSED"
    if terms:
        for k in terms:
            tok = re.sub(r"[^A-Za-z0-9+ ]+", "", k).strip().upper()
            if 3 <= len(tok) <= 14 and " " not in tok:
                return tok
    return "MONSTER"


# ---------------------------------------------------------------------------
# Image cropping, grading, and split composition
# ---------------------------------------------------------------------------

def _trim_white_gutters(im: Image.Image) -> Image.Image:
    """Trim outer near-white vertical/horizontal scanlation gutter margins."""
    rgb = im.convert("RGB")
    arr = np.asarray(rgb, dtype=np.uint8)
    h, w, _ = arr.shape
    row_bright = arr.mean(axis=(1, 2))
    row_std = arr.std(axis=(1, 2))
    non_blank_rows = np.where((row_bright < 246.0) | (row_std > 12.0))[0]
    col_bright = arr.mean(axis=(0, 2))
    col_std = arr.std(axis=(0, 2))
    non_blank_cols = np.where((col_bright < 246.0) | (col_std > 12.0))[0]
    if len(non_blank_rows) == 0 or len(non_blank_cols) == 0:
        return rgb
    y0, y1 = int(non_blank_rows[0]), int(non_blank_rows[-1]) + 1
    x0, x1 = int(non_blank_cols[0]), int(non_blank_cols[-1]) + 1
    if (y1 - y0) < int(h * 0.15) or (x1 - x0) < int(w * 0.15):
        return rgb
    return rgb.crop((x0, y0, x1, y1))


def _apply_crop_spec(im: Image.Image, crop_spec: str) -> Image.Image:
    """Apply normalized crop hint ('upper', 'top', 'center', 'lower', or 'x0,y0,x1,y1')."""
    w, h = im.size
    spec = (crop_spec or "auto").strip().lower()
    if "," in spec:
        parts = [float(p.strip()) for p in spec.split(",")]
        if len(parts) == 4:
            x0, y0, x1, y1 = parts
            bx0 = max(0, min(w - 10, int(w * x0)))
            by0 = max(0, min(h - 10, int(h * y0)))
            bx1 = max(bx0 + 10, min(w, int(w * x1)))
            by1 = max(by0 + 10, min(h, int(h * y1)))
            return im.crop((bx0, by0, bx1, by1))
    if spec == "upper":
        # Trim lower 37% (removes bottom Korean/English cover title logos while keeping upper portrait)
        return im.crop((0, 0, w, max(100, int(h * 0.63))))
    if spec == "top":
        return im.crop((0, 0, w, max(100, int(h * 0.58))))
    if spec == "center":
        return im.crop((0, int(h * 0.15), w, int(h * 0.85)))
    if spec == "lower":
        return im.crop((0, int(h * 0.35), w, h))
    # Auto: if tall vertical webtoon strip (h > w * 1.45), focus on rich upper-mid window
    if h > w * 1.45:
        arr = np.asarray(im.convert("L"), dtype=np.float32)
        win_h = max(int(w * 1.05), int(h * 0.45))
        step = max(8, (h - win_h) // 16)
        best_y, best_score = 0, -1.0
        for y in range(0, max(1, h - win_h + 1), step):
            patch = arr[y : y + win_h]
            # Prefer richly detailed dark/midtone artwork over plain white speech-bubble sky
            white_frac = float((patch > 244).mean())
            detail = float(patch.std())
            score = detail * (1.0 - min(0.85, white_frac * 1.4))
            # Mild preference for upper half where faces sit
            score *= 1.08 - 0.16 * (y / max(h, 1))
            if score > best_score:
                best_score = score
                best_y = y
        return im.crop((0, best_y, w, min(h, best_y + win_h)))
    return im


def _fit_cover(im: Image.Image, target_w: int, target_h: int, center_y: float = 0.28) -> Image.Image:
    """Resize/crop keeping aspect ratio without squishing faces."""
    return ImageOps.fit(im, (target_w, target_h), method=Image.Resampling.LANCZOS, centering=(0.5, center_y))


def _grade_underdog(im: Image.Image, primary_rgb: tuple[int, int, int]) -> Image.Image:
    """Cooler, slightly darker dramatic grade for Left ('Before / Underdog') panel."""
    out = ImageEnhance.Color(im).enhance(0.82)
    out = ImageEnhance.Contrast(out).enhance(1.16)
    out = ImageEnhance.Brightness(out).enhance(0.90)
    tint = Image.new("RGB", out.size, primary_rgb)
    return Image.blend(out, tint, 0.14)


def _grade_peak(im: Image.Image) -> Image.Image:
    """Crisp, vibrant high-contrast grade for Right ('After / Peak Form') art."""
    out = ImageEnhance.Color(im).enhance(1.22)
    out = ImageEnhance.Contrast(out).enhance(1.14)
    out = ImageEnhance.Brightness(out).enhance(1.04)
    return out.filter(ImageFilter.UnsharpMask(radius=1.4, percent=135, threshold=2))


def _select_underdog_panel(panels_dir: Path) -> Path:
    """Select a high-contrast dark/dramatic early Chapter 1 panel for Left side."""
    pngs = sorted(panels_dir.glob("*.png"))
    if not pngs:
        raise FileNotFoundError(f"No PNG panels found in {panels_dir}")
    pool = pngs[: max(6, min(20, len(pngs) // 3))]
    best_p, best_score = pool[0], -1.0
    for p in pool:
        try:
            with Image.open(p) as im:
                cropped = _apply_crop_spec(_trim_white_gutters(im), "auto")
                arr = np.asarray(cropped.resize((128, 128)).convert("RGB"), dtype=np.float32)
                white_frac = float((arr.mean(axis=2) > 240).mean())
                score = float(arr.std()) * (1.0 - white_frac)
                if score > best_score:
                    best_score = score
                    best_p = p
        except Exception:
            continue
    return best_p


def compose_split_base(
    left_panel_path: Path,
    right_art_path: Path,
    theme: dict[str, str],
    left_crop: str = "auto",
    right_crop: str = "upper",
    seam_top_x: int = 670,
    seam_bot_x: int = 590,
) -> Image.Image:
    """Compose the 1280x720 split base canvas with angled glowing seam (no text overlays)."""
    primary_rgb = _hex_to_rgb(theme["primary"], (15, 23, 42))
    accent_rgb = _hex_to_rgb(theme["accent"], (56, 189, 248))
    glow_rgb = _hex_to_rgb(theme["glow"], (225, 29, 72))

    left_raw = _apply_crop_spec(_trim_white_gutters(Image.open(left_panel_path)), left_crop)
    right_raw = _apply_crop_spec(_trim_white_gutters(Image.open(right_art_path)), right_crop)

    left_w = max(seam_top_x, seam_bot_x) + 30
    right_x = min(seam_top_x, seam_bot_x) - 30
    right_w = WIDTH - right_x

    left_center_y = 0.50 if "," in (left_crop or "") else 0.28
    right_center_y = 0.50 if "," in (right_crop or "") else 0.28
    left_img = _grade_underdog(_fit_cover(left_raw, left_w, HEIGHT, center_y=left_center_y), primary_rgb)
    right_img = _grade_peak(_fit_cover(right_raw, right_w, HEIGHT, center_y=right_center_y))

    canvas = Image.new("RGBA", (WIDTH, HEIGHT), primary_rgb + (255,))
    canvas.paste(left_img.convert("RGBA"), (0, 0))

    # Diagonal polygon mask for Right side
    mask = Image.new("L", (WIDTH, HEIGHT), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.polygon([(seam_top_x, 0), (WIDTH, 0), (WIDTH, HEIGHT), (seam_bot_x, HEIGHT)], fill=255)

    right_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    right_layer.paste(right_img.convert("RGBA"), (right_x, 0))
    canvas = Image.composite(right_layer, canvas, mask)

    # Subtle bottom-left scrim for Easter-egg legibility (keeps bottom-right clear)
    scrim = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(scrim)
    for dy in range(210):
        alpha = int(175 * ((dy / 209.0) ** 1.5))
        sdraw.line([(0, HEIGHT - 210 + dy), (seam_bot_x + 40, HEIGHT - 210 + dy)], fill=(6, 9, 18, alpha))
    canvas = Image.alpha_composite(canvas, scrim)

    # Outer glowing beam along diagonal seam
    glow_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow_layer)
    gdraw.line([(seam_top_x, -10), (seam_bot_x, HEIGHT + 10)], fill=glow_rgb + (210,), width=26)
    glow_layer = glow_layer.filter(ImageFilter.GaussianBlur(radius=14))
    canvas = Image.alpha_composite(canvas, glow_layer)

    accent_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    adraw = ImageDraw.Draw(accent_layer)
    adraw.line([(seam_top_x, -10), (seam_bot_x, HEIGHT + 10)], fill=accent_rgb + (235,), width=11)
    accent_layer = accent_layer.filter(ImageFilter.GaussianBlur(radius=3))
    canvas = Image.alpha_composite(canvas, accent_layer)

    core_layer = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
    cdraw = ImageDraw.Draw(core_layer)
    cdraw.line([(seam_top_x, -10), (seam_bot_x, HEIGHT + 10)], fill=(255, 255, 255, 245), width=4)
    canvas = Image.alpha_composite(canvas, core_layer)

    return canvas.convert("RGB")


# ---------------------------------------------------------------------------
# Razor-sharp Chromium typesetting (with automatic Pillow fallback)
# ---------------------------------------------------------------------------

def find_chromium() -> str | None:
    """Locate Chrome / Chromium / Edge executable across Linux, macOS, and Windows."""
    env_bin = os.environ.get("CHROME_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome", "msedge"):
        found = shutil.which(name)
        if found:
            return found
    pf = os.environ.get("PROGRAMFILES", "")
    pf86 = os.environ.get("PROGRAMFILES(X86)", "")
    cands = [
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
    ]
    for base in (pf, pf86):
        if base:
            cands.extend([
                os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
            ])
    for cand in cands:
        if Path(cand).is_file():
            return cand
    return None


def _find_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    names = (
        ["impact.ttf", "ariblk.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf", "Arial Bold.ttf"]
        if bold
        else ["arial.ttf", "DejaVuSans.ttf", "Arial.ttf"]
    )
    windir = os.environ.get("WINDIR", "")
    folders = [
        "/usr/share/fonts/truetype/dejavu",
        "/usr/share/fonts/truetype/liberation",
        "/System/Library/Fonts/Supplemental",
    ]
    if windir:
        folders.append(os.path.join(windir, "Fonts"))
    for folder in folders:
        for name in names:
            p = Path(folder) / name
            if p.is_file():
                try:
                    return ImageFont.truetype(str(p), size)
                except OSError:
                    continue
    return ImageFont.load_default()


def _save_under_2mb_jpeg(rgb: Image.Image, dest: Path, max_bytes: int = MAX_JPEG_BYTES) -> int:
    """Export 1280x720 RGB image as JPEG strictly below max_bytes."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for q in (94, 90, 86, 82, 76):
        rgb.save(dest, format="JPEG", quality=q, optimize=True, progressive=True)
        size = dest.stat().st_size
        if size <= max_bytes:
            return size
    return dest.stat().st_size


def _resolve_badge_text(episode: int | None, badge: str | None) -> str | None:
    if badge and badge.strip():
        return badge.strip().upper()
    if episode is not None:
        return f"#{episode}"
    return None


def _build_overlay_html(
    base_name: str,
    episode: int | None,
    easter_egg: str,
    theme: dict[str, str],
    badge: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Build deterministic 1280x720 HTML/CSS overlay for episode badge (optional) + 1 Easter-egg word."""
    accent = html.escape(theme["accent"], quote=True)
    glow = html.escape(theme["glow"], quote=True)
    primary = html.escape(theme["primary"], quote=True)
    badge_text = _resolve_badge_text(episode, badge)
    egg_text = html.escape(easter_egg.strip().upper(), quote=False)

    # Dynamic condensed size so longer words like DRAGONSLAYER fit comfortably in Left half
    egg_size = 64 if len(easter_egg) >= 11 else (74 if len(easter_egg) >= 8 else 86)
    egg_top = 588
    egg_left = 34

    boxes: list[dict[str, Any]] = []
    if badge_text is not None:
        badge_font_px = 58 if len(badge_text) >= 5 else 78
        badge_w = min(480, 120 + len(badge_text) * (36 if badge_font_px == 58 else 46))
        boxes.append({"id": "episode_badge", "text": badge_text, "box": [32, 26, badge_w, 108]})
    else:
        badge_font_px = 78
    boxes.append({"id": "easter_egg", "text": easter_egg.strip().upper(), "box": [egg_left, egg_top, 515, 96]})

    badge_html = (
        f'<div class="badge"><span style="font-size:{badge_font_px}px">{html.escape(badge_text)}</span></div>'
        if badge_text is not None
        else ""
    )

    html_doc = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<style>
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  html, body {{
    width: {WIDTH}px;
    height: {HEIGHT}px;
    overflow: hidden;
    background: {primary};
    position: relative;
    font-family: "Impact", "Bahnschrift", "Arial Black", "DejaVu Sans", sans-serif;
  }}
  img.base {{
    position: absolute;
    inset: 0;
    width: 100%;
    height: 100%;
    object-fit: cover;
  }}
  .badge {{
    position: absolute;
    left: 32px;
    top: 26px;
    padding: 8px 26px 10px 22px;
    background: rgba(10, 14, 26, 0.92);
    border: 4px solid {accent};
    border-left: 11px solid {glow};
    border-radius: 10px;
    transform: skewX(-8deg);
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.72), 0 0 22px {accent}66;
    display: inline-flex;
    align-items: center;
  }}
  .badge span {{
    display: inline-block;
    transform: skewX(8deg);
    font-size: 78px;
    font-weight: 900;
    line-height: 1.0;
    letter-spacing: 1px;
    color: #FFFFFF;
    text-shadow: 0 3px 0 #000000, 0 0 16px {accent};
  }}
  .egg-wrap {{
    position: absolute;
    left: {egg_left}px;
    top: {egg_top}px;
    display: inline-flex;
    align-items: center;
    gap: 14px;
    padding: 8px 22px 10px 18px;
    background: linear-gradient(90deg, rgba(8, 12, 22, 0.90) 0%, rgba(8, 12, 22, 0.62) 100%);
    border-bottom: 5px solid {glow};
    border-radius: 8px;
    box-shadow: 0 12px 30px rgba(0, 0, 0, 0.78);
  }}
  .egg-word {{
    font-size: {egg_size}px;
    font-weight: 900;
    line-height: 1.0;
    letter-spacing: 2px;
    color: #FFFFFF;
    text-transform: uppercase;
    -webkit-text-stroke: 2px #05070D;
    text-shadow: 0 4px 0 #000000, 0 0 22px {glow}, 0 0 10px {accent};
  }}
  .pointer-svg {{
    width: 62px;
    height: 44px;
    filter: drop-shadow(0 0 8px {glow}) drop-shadow(0 2px 2px #000000);
    flex-shrink: 0;
  }}
</style>
</head>
<body>
  <img class="base" src="{html.escape(base_name, quote=True)}" alt="">
  {badge_html}
  <div class="egg-wrap">
    <div class="egg-word">{egg_text}</div>
    <svg class="pointer-svg" viewBox="0 0 64 44" xmlns="http://www.w3.org/2000/svg">
      <path d="M4 22 H42 M30 8 L54 22 L30 36" fill="none" stroke="{accent}" stroke-width="7" stroke-linecap="round" stroke-linejoin="round"/>
      <path d="M12 22 H44 M32 10 L54 22 L32 34" fill="none" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>
  </div>
</body>
</html>
"""
    return html_doc, boxes


def _render_typeset_chromium(
    base_path: Path,
    out_img: Path,
    episode: int | None,
    easter_egg: str,
    theme: dict[str, str],
    chrome_exe: str,
    badge: str | None = None,
) -> tuple[bool, str, list[dict[str, Any]]]:
    """Render composite + typography via headless Chromium screenshot (JPG or PNG)."""
    with tempfile.TemporaryDirectory(prefix="thumb_typeset_") as tmp_str:
        tmp_dir = Path(tmp_str)
        base_copy = tmp_dir / "base.png"
        shutil.copyfile(base_path, base_copy)
        html_doc, boxes = _build_overlay_html("base.png", episode, easter_egg, theme, badge=badge)
        html_path = tmp_dir / "thumb.html"
        html_path.write_text(html_doc, encoding="utf-8")
        shot_png = tmp_dir / "shot.png"

        cmd = [
            chrome_exe,
            "--headless=new",
            "--disable-gpu",
            "--no-sandbox",
            "--hide-scrollbars",
            "--force-device-scale-factor=1",
            f"--window-size={WIDTH},{HEIGHT}",
            "--virtual-time-budget=200",
            f"--screenshot={shot_png}",
            html_path.resolve().as_uri(),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=30)
            if not shot_png.is_file():
                return False, "screenshot missing", boxes
            with Image.open(shot_png) as im:
                rgb = im.convert("RGB")
                if rgb.size != (WIDTH, HEIGHT):
                    rgb = rgb.resize((WIDTH, HEIGHT), Image.Resampling.LANCZOS)
                out_img.parent.mkdir(parents=True, exist_ok=True)
                if out_img.suffix.lower() == ".png":
                    rgb.save(out_img, format="PNG")
                else:
                    _save_under_2mb_jpeg(rgb, out_img)
            return True, "chromium", boxes
        except Exception as exc:
            return False, f"chromium failed: {exc}", boxes


def _draw_skewed_badge(canvas_rgba: Image.Image, badge_text: str, theme: dict[str, str]) -> dict[str, Any]:
    """Draw a 3x-supersampled skewed badge matching Chromium CSS styling in ~25ms."""
    accent_rgb = _hex_to_rgb(theme["accent"], (56, 189, 248))
    glow_rgb = _hex_to_rgb(theme["glow"], (225, 29, 72))
    s = 3  # 3x supersampling for crisp anti-aliased skewed edges
    font_px = 58 if len(badge_text) >= 5 else 78
    badge_font = _find_font(font_px * s, bold=True)
    tmp_draw = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    tb = tmp_draw.textbbox((0, 0), badge_text, font=badge_font)
    tw, th = tb[2] - tb[0], tb[3] - tb[1]

    pad_x, pad_y = 26 * s, 16 * s
    bw_s = tw + pad_x * 2 + 12 * s
    bh_s = max(98 * s, th + pad_y * 2)
    skew_dx = int(round(bh_s * 0.14))  # ~8 deg slant

    card_w = bw_s + skew_dx + 24 * s
    card_h = bh_s + 24 * s
    ox, oy = 12 * s, 10 * s
    patch = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    pdraw = ImageDraw.Draw(patch)
    poly = [
        (ox + skew_dx, oy),
        (ox + skew_dx + bw_s, oy),
        (ox + bw_s, oy + bh_s),
        (ox, oy + bh_s),
    ]
    # Drop shadow
    shadow_poly = [(x, y + 6 * s) for (x, y) in poly]
    shadow_layer = Image.new("RGBA", (card_w, card_h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow_layer).polygon(shadow_poly, fill=(0, 0, 0, 175))
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(radius=6 * s))
    patch = Image.alpha_composite(patch, shadow_layer)

    pdraw = ImageDraw.Draw(patch)
    pdraw.polygon(poly, fill=(10, 14, 26, 238), outline=accent_rgb + (255,), width=4 * s)
    stripe = [
        (ox + skew_dx, oy + 2 * s),
        (ox + skew_dx + 11 * s, oy + 2 * s),
        (ox + 11 * s, oy + bh_s - 2 * s),
        (ox, oy + bh_s - 2 * s),
    ]
    pdraw.polygon(stripe, fill=glow_rgb + (255,))
    tx = ox + skew_dx // 2 + (bw_s - tw) // 2 - tb[0] + 4 * s
    ty = oy + (bh_s - th) // 2 - tb[1]
    pdraw.text((tx, ty), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    down = patch.resize((card_w // s, card_h // s), Image.Resampling.LANCZOS)
    bx, by = 24, 18
    canvas_rgba.alpha_composite(down, (bx, by))
    return {"id": "episode_badge", "text": badge_text, "box": [32, 26, bw_s // s + 8, bh_s // s]}


def _render_typeset_pillow(
    base_path: Path,
    out_img: Path,
    episode: int | None,
    easter_egg: str,
    theme: dict[str, str],
    draw_egg: bool = True,
    badge: str | None = None,
) -> list[dict[str, Any]]:
    """Deterministic Pillow renderer / fallback."""
    accent_rgb = _hex_to_rgb(theme["accent"], (56, 189, 248))
    glow_rgb = _hex_to_rgb(theme["glow"], (225, 29, 72))

    canvas = Image.open(base_path).convert("RGBA")
    boxes: list[dict[str, Any]] = []
    badge_text = _resolve_badge_text(episode, badge)
    if badge_text is not None:
        boxes.append(_draw_skewed_badge(canvas, badge_text, theme))

    if draw_egg:
        overlay = Image.new("RGBA", (WIDTH, HEIGHT), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        egg = easter_egg.strip().upper()
        egg_size = 62 if len(egg) >= 11 else (72 if len(egg) >= 8 else 84)
        egg_font = _find_font(egg_size, bold=True)
        eb = draw.textbbox((0, 0), egg, font=egg_font)
        ew, eh = eb[2] - eb[0], eb[3] - eb[1]
        ex, ey = 34, 588
        pad_w, pad_h = ew + 96, max(88, eh + 24)
        draw.rounded_rectangle((ex, ey, ex + pad_w, ey + pad_h), radius=8, fill=(8, 12, 22, 224))
        draw.rectangle((ex, ey + pad_h - 6, ex + pad_w, ey + pad_h), fill=glow_rgb + (255,))
        draw.text((ex + 18, ey + 10 - eb[1]), egg, font=egg_font, fill=(255, 255, 255, 255), stroke_width=3, stroke_fill=(5, 7, 13, 255))

        ax0 = ex + ew + 30
        ay = ey + pad_h // 2
        draw.line([(ax0, ay), (ax0 + 42, ay)], fill=accent_rgb + (255,), width=7)
        draw.line([(ax0 + 26, ay - 16), (ax0 + 46, ay), (ax0 + 26, ay + 16)], fill=accent_rgb + (255,), width=7)
        draw.line([(ax0 + 4, ay), (ax0 + 42, ay)], fill=(255, 255, 255, 255), width=3)
        canvas = Image.alpha_composite(canvas, overlay)
        boxes.append({"id": "easter_egg", "text": egg, "box": [ex, ey, pad_w, pad_h]})

    final = canvas.convert("RGB")
    out_img.parent.mkdir(parents=True, exist_ok=True)
    if out_img.suffix.lower() == ".png":
        final.save(out_img, format="PNG")
    else:
        _save_under_2mb_jpeg(final, out_img)
    return boxes


def render_thumbnail_with_overlay(
    base_path: Path,
    out_img: Path,
    episode: int | None,
    easter_egg: str,
    theme: dict[str, str],
    prefer_chromium: bool = True,
    draw_egg: bool = True,
    badge: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Composite crisp episode badge + Easter-egg overlay using Chromium or Pillow fallback."""
    chrome = find_chromium() if prefer_chromium else None
    if chrome and draw_egg:
        ok, engine, boxes = _render_typeset_chromium(base_path, out_img, episode, easter_egg, theme, chrome, badge=badge)
        if ok:
            return engine, boxes
    boxes = _render_typeset_pillow(base_path, out_img, episode, easter_egg, theme, draw_egg=draw_egg, badge=badge)
    return "pillow", boxes


# ---------------------------------------------------------------------------
# 168px Mobile Feed Test (Dark + Light) & Quality Gate
# ---------------------------------------------------------------------------

def render_feed_test(
    thumb_path: Path,
    out_path: Path,
    title: str,
    channel: str = "Manhwa Recap Studio",
    duration: str = "8:18",
) -> Path:
    """Render thumb_feed_test.jpg showing 168px mobile/sidebar + 400px feed in dark and light themes."""
    cand = Image.open(thumb_path).convert("RGB")
    canvas = Image.new("RGB", (1340, 760), (22, 22, 26))
    draw = ImageDraw.Draw(canvas)
    hfont = _find_font(20, bold=True)
    mfont = _find_font(14, bold=False)

    # Dark (left panel) & Light (right panel) halves
    draw.rectangle((0, 0, 669, 760), fill=(15, 15, 15))
    draw.rectangle((670, 0, 1340, 760), fill=(255, 255, 255))

    def _draw_card(x: int, y: int, w: int, h: int, text_col: tuple[int, int, int], muted_col: tuple[int, int, int], show_meta: bool = True) -> None:
        thumb = ImageOps.fit(cand, (w, h), method=Image.Resampling.LANCZOS)
        canvas.paste(thumb, (x, y))
        pill_f = _find_font(max(10, h // 14), bold=True)
        pb = draw.textbbox((0, 0), duration, font=pill_f)
        pw, ph = pb[2] - pb[0], pb[3] - pb[1]
        pad = max(4, h // 42)
        px0, py0 = x + w - pw - pad * 3, y + h - ph - pad * 3
        px1, py1 = x + w - pad, y + h - pad
        draw.rounded_rectangle((px0, py0, px1, py1), radius=4, fill=(0, 0, 0))
        draw.text((px0 + pad, py0 + pad // 2 - pb[1]), duration, font=pill_f, fill=(255, 255, 255))
        if show_meta:
            tfont = _find_font(16 if w >= 320 else 13, bold=True)
            draw.text((x, y + h + 10), title[:54], font=tfont, fill=text_col)
            draw.text((x, y + h + 32), f"{channel} • 128K views • 2 hours ago", font=mfont, fill=muted_col)

    # Dark half
    draw.text((28, 22), "DARK FEED TEST — 400px PHONE & 168px SIDEBAR", font=hfont, fill=(185, 185, 195))
    _draw_card(28, 66, 400, 225, (241, 241, 241), (155, 155, 165), show_meta=True)
    draw.text((28, 360), f"168px ACTUAL MOBILE / SIDEBAR ({SMALL_TEST_WIDTH}x94)", font=_find_font(15, bold=True), fill=(185, 185, 195))
    _draw_card(28, 392, SMALL_TEST_WIDTH, 94, (241, 241, 241), (155, 155, 165), show_meta=False)
    _draw_card(224, 392, 295, 166, (241, 241, 241), (155, 155, 165), show_meta=True)

    # Light half
    draw.text((698, 22), "LIGHT FEED TEST — 400px PHONE & 168px SIDEBAR", font=hfont, fill=(45, 45, 55))
    _draw_card(698, 66, 400, 225, (15, 15, 15), (96, 96, 96), show_meta=True)
    draw.text((698, 360), f"168px ACTUAL MOBILE / SIDEBAR ({SMALL_TEST_WIDTH}x94)", font=_find_font(15, bold=True), fill=(45, 45, 55))
    _draw_card(698, 392, SMALL_TEST_WIDTH, 94, (15, 15, 15), (96, 96, 96), show_meta=False)
    _draw_card(894, 392, 295, 166, (15, 15, 15), (96, 96, 96), show_meta=True)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, format="JPEG", quality=92, optimize=True)
    return out_path


def _relative_luminance(rgb: np.ndarray) -> np.ndarray:
    lin = rgb / 255.0
    lin = np.where(lin <= 0.03928, lin / 12.92, ((lin + 0.055) / 1.055) ** 2.4)
    return 0.2126 * lin[..., 0] + 0.7152 * lin[..., 1] + 0.0722 * lin[..., 2]


def run_quality_gate(
    image_path: Path,
    boxes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run 1280x720, < 2 MB, duration overlay safety, squint spread, and 168px contrast checks."""
    im = Image.open(image_path).convert("RGB")
    byte_size = image_path.stat().st_size
    checks: list[dict[str, Any]] = []

    def add_check(name: str, state: str, detail: str, **extra: Any) -> None:
        checks.append({"check": name, "state": state, "detail": detail, **extra})

    # 1. Exact resolution & 16:9 ratio
    if im.size == (WIDTH, HEIGHT):
        add_check("resolution", "pass", f"{im.width}x{im.height} (16:9)")
    else:
        add_check("resolution", "fail", f"Expected {WIDTH}x{HEIGHT}, got {im.width}x{im.height}")

    # 2. File size < 2 MB
    if byte_size <= MAX_JPEG_BYTES:
        add_check("file_size", "pass", f"{byte_size:,} bytes (< 2 MB)", bytes=byte_size)
    else:
        add_check("file_size", "fail", f"{byte_size:,} bytes exceeds 2 MB limit", bytes=byte_size)

    # 3. Squint contrast, focal concentration & edge density at 168px
    small = im.resize((SMALL_TEST_WIDTH, int(round(SMALL_TEST_WIDTH * HEIGHT / WIDTH))), Image.Resampling.BILINEAR)
    s_arr = np.asarray(small, dtype=np.float32)
    blurred = np.asarray(small.filter(ImageFilter.GaussianBlur(radius=6)), dtype=np.float32)
    blum = _relative_luminance(blurred)
    tonal_spread = float(np.percentile(blum, 95) - np.percentile(blum, 5))
    top_weight = float((blum >= np.percentile(blum, 75)).mean())
    gx = np.abs(np.diff(s_arr.mean(axis=2), axis=1)).mean() / 255.0
    gy = np.abs(np.diff(s_arr.mean(axis=2), axis=0)).mean() / 255.0
    edge_density = round(float(gx + gy), 3)

    add_check(
        "squint_contrast",
        "pass" if tonal_spread >= 0.15 else "review",
        f"Tonal spread at 168px: {tonal_spread:.2f}",
        tonal_spread=round(tonal_spread, 3),
        focus_share=round(top_weight, 3),
    )
    add_check(
        "clutter_168px",
        "pass" if edge_density <= 0.30 else "review",
        f"Edge density at 168px: {edge_density:.3f}",
        edge_density=edge_density,
    )

    # 4. 168px readability + duration overlay clearance
    if boxes:
        scale = SMALL_TEST_WIDTH / WIDTH
        contrasts, heights = [], []
        dur_zone = (WIDTH * 0.84, HEIGHT * 0.84, WIDTH, HEIGHT)
        dur_collision = False
        for b in boxes:
            bx, by, bw, bh = b["box"]
            if (bx < dur_zone[2] and bx + bw > dur_zone[0] and by < dur_zone[3] and by + bh > dur_zone[1]):
                dur_collision = True
            crop = small.crop((
                max(0, int(bx * scale)),
                max(0, int(by * scale)),
                min(small.width, max(1, int((bx + bw) * scale))),
                min(small.height, max(1, int((by + bh) * scale))),
            ))
            lum = _relative_luminance(np.asarray(crop, dtype=np.float32)).ravel()
            hi = float(np.percentile(lum, 95))
            lo = float(np.percentile(lum, 5))
            contrasts.append((hi + 0.05) / (lo + 0.05))
            heights.append(bh * scale)
        worst_c = round(min(contrasts), 2)
        min_h = round(min(heights), 2)
        add_check(
            "phone_contrast",
            "pass" if worst_c >= 4.5 else ("review" if worst_c >= 3.0 else "fail"),
            f"Min contrast at 168px: {worst_c}:1",
            worst_contrast=worst_c,
        )
        add_check(
            "phone_text_size",
            "pass" if min_h >= 10.0 else ("review" if min_h >= 7.0 else "fail"),
            f"Smallest overlay box at 168px: {min_h}px tall",
            smallest_px=min_h,
        )
        add_check(
            "overlay_zone",
            "fail" if dur_collision else "pass",
            "Bottom-right duration pill zone clear" if not dur_collision else "Overlay overlaps duration pill zone",
        )

    states = {c["state"] for c in checks}
    status = "FAIL" if "fail" in states else "PASS"
    return {
        "schema_version": 1,
        "status": status,
        "image": str(image_path),
        "width": im.width,
        "height": im.height,
        "bytes": byte_size,
        "checks": checks,
    }


# ---------------------------------------------------------------------------
# Commands: build-master, bump-episode, gate, feed
# ---------------------------------------------------------------------------

def _update_series_bible(
    series_dir: Path,
    theme: dict[str, str],
    master_info: dict[str, Any],
) -> None:
    bible_path = series_dir / "series_bible.json"
    if not bible_path.is_file():
        return
    bible = json.loads(bible_path.read_text(encoding="utf-8"))
    bible["thumbnail_theme"] = theme
    bible["thumbnail_master"] = master_info
    bible["updated_at"] = datetime.now(timezone.utc).isoformat()
    bible_path.write_text(json.dumps(bible, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def build_master(
    series_dir: Path,
    right_art: Path,
    left_panel: Path | None = None,
    panels_dir: Path | None = None,
    out_dir: Path | None = None,
    easter_egg: str | None = None,
    episode: int = 1,
    duration: str = "8:18",
    left_crop: str = "auto",
    right_crop: str = "upper",
    primary: str | None = None,
    accent: str | None = None,
    glow: str | None = None,
    theme_hint_hex: str | None = None,
    prefer_chromium: bool = True,
) -> dict[str, Any]:
    """Build and lock the series master thumbnail specification, thumb_ep1.jpg, and feed test."""
    bible_path = series_dir / "series_bible.json"
    bible = json.loads(bible_path.read_text(encoding="utf-8")) if bible_path.is_file() else {}
    title = bible.get("title") or series_dir.name

    if left_panel is None:
        if panels_dir is None:
            raise ValueError("Either --left-panel or --panels-dir must be provided.")
        left_panel = _select_underdog_panel(panels_dir)

    existing_theme = bible.get("thumbnail_theme") or {}
    theme = infer_series_theme(
        title,
        theme_hint_hex=theme_hint_hex,
        primary=primary or existing_theme.get("primary"),
        accent=accent or existing_theme.get("accent"),
        glow=glow or existing_theme.get("glow"),
    )
    egg_word = (easter_egg or infer_easter_egg(title, bible.get("terms"))).strip().upper()

    master_dir = series_dir / "thumbnail_master"
    assets_dir = master_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # Archive clean source assets inside series/<slug>/thumbnail_master/assets/
    left_stored = assets_dir / f"left_underdog{left_panel.suffix.lower() or '.png'}"
    right_stored = assets_dir / f"right_peak{right_art.suffix.lower() or '.png'}"
    if left_panel.resolve() != left_stored.resolve():
        shutil.copyfile(left_panel, left_stored)
    if right_art.resolve() != right_stored.resolve():
        shutil.copyfile(right_art, right_stored)

    base_img = compose_split_base(left_stored, right_stored, theme, left_crop=left_crop, right_crop=right_crop)
    base_path = master_dir / "master_base.png"
    base_img.save(base_path, format="PNG")

    # Save locked base WITH Chromium-rendered Easter egg (no #N badge yet) for < 1s bump-episode
    egg_base_path = master_dir / "master_egg_base.png"
    render_thumbnail_with_overlay(
        base_path, egg_base_path, episode=None, easter_egg=egg_word, theme=theme, prefer_chromium=prefer_chromium
    )

    ep_name = f"thumb_ep{episode}.jpg"
    master_ep_jpg = master_dir / ep_name
    engine, boxes = render_thumbnail_with_overlay(
        base_path, master_ep_jpg, episode=episode, easter_egg=egg_word, theme=theme, prefer_chromium=prefer_chromium
    )
    master_feed_jpg = master_dir / "thumb_feed_test.jpg"
    render_feed_test(master_ep_jpg, master_feed_jpg, title=f"{title} Ep.{episode} | Manhwa Recap in Hindi", duration=duration)
    gate = run_quality_gate(master_ep_jpg, boxes=boxes)
    (master_dir / "thumb_gate_report.json").write_text(json.dumps(gate, indent=2), encoding="utf-8")

    spec = {
        "schema_version": 1,
        "series_slug": bible.get("series_slug") or series_dir.name,
        "title": title,
        "theme": theme,
        "easter_egg": egg_word,
        "left_crop": left_crop,
        "right_crop": right_crop,
        "left_asset": str(left_stored),
        "right_asset": str(right_stored),
        "master_base": str(base_path),
        "render_engine": engine,
        "last_episode": episode,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    spec_path = master_dir / "master_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _update_series_bible(
        series_dir,
        theme=theme,
        master_info={
            "spec_path": str(spec_path),
            "easter_egg": egg_word,
            "last_episode": episode,
            "render_engine": engine,
        },
    )

    out_ep_jpg = master_ep_jpg
    out_feed_jpg = master_feed_jpg
    if out_dir is not None and out_dir.resolve() != master_dir.resolve():
        out_dir.mkdir(parents=True, exist_ok=True)
        out_ep_jpg = out_dir / ep_name
        out_feed_jpg = out_dir / "thumb_feed_test.jpg"
        shutil.copyfile(master_ep_jpg, out_ep_jpg)
        shutil.copyfile(master_feed_jpg, out_feed_jpg)
        (out_dir / "thumb_gate_report.json").write_text(json.dumps(gate, indent=2), encoding="utf-8")

    return {
        "status": gate["status"],
        "render_engine": engine,
        "theme": theme,
        "easter_egg": egg_word,
        "thumb_path": str(out_ep_jpg),
        "feed_test_path": str(out_feed_jpg),
        "master_spec_path": str(spec_path),
        "gate": gate,
    }


def bump_episode(
    series_dir: Path,
    episode: int | None = None,
    badge: str | None = None,
    out_dir: Path | None = None,
    duration: str = "10:15",
    feed_test: bool = False,
    prefer_chromium: bool = True,
) -> dict[str, Any]:
    """Reuse locked master_base.png and swap ONLY the #N / compilation badge in < 1 second."""
    t0 = time.perf_counter()
    badge_text = _resolve_badge_text(episode, badge)
    if badge_text is None:
        raise ValueError("Provide either --episode N or --badge LABEL.")
    master_dir = series_dir / "thumbnail_master"
    spec_path = master_dir / "master_spec.json"
    base_path = master_dir / "master_base.png"
    if not spec_path.is_file() or not base_path.is_file():
        raise FileNotFoundError(f"Master thumbnail not locked at {master_dir}. Run build-master first.")

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    if episode is not None:
        ep_name = f"thumb_ep{episode}.jpg"
    else:
        slug_badge = re.sub(r"[^a-z0-9]+", "_", badge_text.lower()).strip("_") or "badge"
        ep_name = f"thumb_{slug_badge}.jpg"
    master_ep_jpg = master_dir / ep_name
    egg_base_path = master_dir / "master_egg_base.png"
    if egg_base_path.is_file():
        # Fast-path (< 1s): swap ONLY badge onto Chromium-typeset master_egg_base.png
        engine_badge, badge_boxes = render_thumbnail_with_overlay(
            egg_base_path,
            master_ep_jpg,
            episode=episode,
            easter_egg=spec["easter_egg"],
            theme=spec["theme"],
            prefer_chromium=False,
            draw_egg=False,
            badge=badge_text,
        )
        engine = f"fast_{engine_badge}"
        boxes = badge_boxes + [{"id": "easter_egg", "text": spec["easter_egg"], "box": [34, 588, 515, 96]}]
    else:
        engine, boxes = render_thumbnail_with_overlay(
            base_path,
            master_ep_jpg,
            episode=episode,
            easter_egg=spec["easter_egg"],
            theme=spec["theme"],
            prefer_chromium=prefer_chromium,
            badge=badge_text,
        )
    gate = run_quality_gate(master_ep_jpg, boxes=boxes)

    feed_path: Path | None = None
    if feed_test:
        feed_path = master_dir / f"{master_ep_jpg.stem}_feed_test.jpg"
        label_part = f"Ep.{episode}" if episode is not None else badge_text
        render_feed_test(
            master_ep_jpg,
            feed_path,
            title=f"{spec['title']} {label_part} | Manhwa Recap in Hindi",
            duration=duration,
        )

    if episode is not None:
        spec["last_episode"] = episode
    spec["last_badge"] = badge_text
    spec["updated_at"] = datetime.now(timezone.utc).isoformat()
    spec_path.write_text(json.dumps(spec, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    _update_series_bible(
        series_dir,
        theme=spec["theme"],
        master_info={
            "spec_path": str(spec_path),
            "easter_egg": spec["easter_egg"],
            "last_episode": spec.get("last_episode", 1),
            "last_badge": badge_text,
            "render_engine": engine,
        },
    )

    out_ep_jpg = master_ep_jpg
    out_feed_jpg = feed_path
    if out_dir is not None and out_dir.resolve() != master_dir.resolve():
        out_dir.mkdir(parents=True, exist_ok=True)
        out_ep_jpg = out_dir / ep_name
        shutil.copyfile(master_ep_jpg, out_ep_jpg)
        if feed_path is not None:
            out_feed_jpg = out_dir / feed_path.name
            shutil.copyfile(feed_path, out_feed_jpg)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return {
        "status": gate["status"],
        "episode": episode,
        "badge": badge_text,
        "elapsed_ms": elapsed_ms,
        "render_engine": engine,
        "thumb_path": str(out_ep_jpg),
        "feed_test_path": str(out_feed_jpg) if out_feed_jpg else None,
        "gate": gate,
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="build_thumbnail.py",
        description="Manhwa series split-thumbnail master builder & instant episode bumper (zero AI generation).",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    bm = sub.add_parser("build-master", help="Lock Chapter 1 master composition and render thumb_ep1.jpg + feed test.")
    bm.add_argument("--series-dir", type=Path, required=True, help="Series memory folder (contains series_bible.json).")
    bm.add_argument("--right-art", type=Path, required=True, help="Peak/cover art path from fetch_series_art.py.")
    bm.add_argument("--left-panel", type=Path, default=None, help="Chapter 1 underdog panel PNG.")
    bm.add_argument("--panels-dir", type=Path, default=None, help="Chapter 1 panels/ dir (used if --left-panel omitted).")
    bm.add_argument("--out-dir", type=Path, default=None, help="Optional extra output copy directory.")
    bm.add_argument("--easter-egg", default=None, help="1 punchy endgame foreshadowing word (e.g. DRAGONSLAYER, MONARCH).")
    bm.add_argument("--episode", type=int, default=1, help="Episode number badge (default: 1).")
    bm.add_argument("--duration", default="8:18", help="Duration string for 168px feed test pill.")
    bm.add_argument("--left-crop", default="auto", help="Left crop preset ('auto', 'top', 'upper', 'center', or 'x0,y0,x1,y1').")
    bm.add_argument("--right-crop", default="upper", help="Right crop preset ('upper', 'top', 'center', or 'x0,y0,x1,y1').")
    bm.add_argument("--primary", default=None, help="Override theme primary hex color.")
    bm.add_argument("--accent", default=None, help="Override theme accent hex color.")
    bm.add_argument("--glow", default=None, help="Override theme glow hex color.")
    bm.add_argument("--theme-hint", default=None, help="Optional AniList cover color hex hint.")
    bm.add_argument("--no-chromium", action="store_true", help="Force Pillow fallback instead of headless Chromium.")

    be = sub.add_parser("bump-episode", help="Reuse locked master canvas and swap ONLY #N or compilation badge.")
    be.add_argument("--series-dir", type=Path, required=True, help="Series memory folder.")
    be.add_argument("--episode", type=int, default=None, help="New episode number (#2, #3, ..., #104).")
    be.add_argument("--badge", default=None, help="Custom badge label override (e.g. 'CH 1-6', 'FULL').")
    be.add_argument("--out-dir", type=Path, default=None, help="Optional extra output copy directory.")
    be.add_argument("--duration", default="10:15", help="Duration string if --feed-test is enabled.")
    be.add_argument("--feed-test", action="store_true", help="Also emit 168px feed test for bumped episode.")
    be.add_argument("--no-chromium", action="store_true", help="Force Pillow fallback instead of headless Chromium.")

    gt = sub.add_parser("gate", help="Run 1280x720 < 2 MB + 168px readability Quality Gate.")
    gt.add_argument("--image", type=Path, required=True, help="Thumbnail JPG/PNG to validate.")
    gt.add_argument("--out", type=Path, default=None, help="Optional JSON report output path.")

    fd = sub.add_parser("feed", help="Render 168px dark/light mobile & grid Feed Test.")
    fd.add_argument("--image", type=Path, required=True, help="Thumbnail JPG/PNG.")
    fd.add_argument("--title", required=True, help="Simulated YouTube video title.")
    fd.add_argument("--out", type=Path, required=True, help="Output JPEG path (thumb_feed_test.jpg).")
    fd.add_argument("--duration", default="8:18", help="Simulated YouTube duration badge.")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "build-master":
        res = build_master(
            series_dir=args.series_dir,
            right_art=args.right_art,
            left_panel=args.left_panel,
            panels_dir=args.panels_dir,
            out_dir=args.out_dir,
            easter_egg=args.easter_egg,
            episode=args.episode,
            duration=args.duration,
            left_crop=args.left_crop,
            right_crop=args.right_crop,
            primary=args.primary,
            accent=args.accent,
            glow=args.glow,
            theme_hint_hex=args.theme_hint,
            prefer_chromium=not args.no_chromium,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "PASS" else 1

    if args.cmd == "bump-episode":
        res = bump_episode(
            series_dir=args.series_dir,
            episode=args.episode,
            badge=args.badge,
            out_dir=args.out_dir,
            duration=args.duration,
            feed_test=args.feed_test,
            prefer_chromium=not args.no_chromium,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["status"] == "PASS" else 1

    if args.cmd == "gate":
        rep = run_quality_gate(args.image)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(rep, indent=2), encoding="utf-8")
        print(json.dumps(rep, indent=2))
        return 0 if rep["status"] == "PASS" else 1

    if args.cmd == "feed":
        out = render_feed_test(args.image, args.out, title=args.title, duration=args.duration)
        print(json.dumps({"feed_test": str(out)}, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
