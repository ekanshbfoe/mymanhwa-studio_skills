#!/usr/bin/env python3
"""Offline tests for S1 (--num-chunks auto) and S2 (phase5b_render_cpu.py pixel-parity + FPS speedup)."""

from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import tempfile
import time

import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
TEMPLATES_DIR = SKILL_DIR / "resources" / "kaggle_templates"
for p in (str(SCRIPT_DIR), str(TEMPLATES_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import phase5b_render_cpu as p5b  # noqa: E402
import run_kaggle_episode as rke  # noqa: E402
import validate_stage  # noqa: E402
from init_series import init_series  # noqa: E402


def _make_approved_series(root: Path, count: int) -> Path:
    sdir = init_series("s1-auto-series", "S1 Auto Series", series_root=root)
    for n in range(1, count + 1):
        ch_id = f"ch_{n:04d}"
        ch_dir = sdir / "chapters" / ch_id
        (ch_dir / "panels").mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (600, 900), (40 + n * 5, 70, 120)).save(ch_dir / "panels" / "p_0001.png", format="PNG")
        (ch_dir / "panels.json").write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "series_slug": "s1-auto-series",
                    "chapter_number": n,
                    "chapter_id": ch_id,
                    "panels": [
                        {
                            "panel_id": "p_0001",
                            "order": 1,
                            "chunk_or_page": 1,
                            "bbox": [0, 0, 1000, 1000],
                            "image_path": "panels/p_0001.png",
                            "source_size": [600, 900],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        sb_path = ch_dir / "storyboard.json"
        sb_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "chapter_number": n,
                    "chapter_id": ch_id,
                    "title": f"Ch {n}",
                    "ambient_effect": "dust",
                    "beats": [
                        {
                            "beat_id": "b_0001",
                            "panel_ids": ["p_0001"],
                            "narration": "अचानक दरवाज़ा खुला और तेज़ रोशनी आई।",
                            "emotion": "mysterious",
                            "voice": {"tone": "neutral", "pace": "normal", "intensity": 0.6},
                            "preset": {"name": "hold", "params": {}},
                            "transition_in": {"name": "cut", "duration": 0.0},
                            "bgm_mood": "action_hype",
                            "sfx": [],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--sync-audit"]) == 0
        assert validate_stage.main(["--stage", "storyboard", "--file", str(sb_path), "--approve-sync-audit"]) == 0
    return sdir


def test_num_chunks_auto_mapping() -> None:
    assert rke.resolve_num_chunks("auto", 1) == 5
    assert rke.resolve_num_chunks("auto", 2) == 2
    assert rke.resolve_num_chunks("auto", 3) == 1
    assert rke.resolve_num_chunks("auto", 12) == 1
    assert rke.resolve_num_chunks("3", 12) == 3
    assert rke.resolve_num_chunks(4, 1) == 4
    assert rke.resolve_num_chunks("1", 1) == 1

    for bad in ("0", "6", "xyz"):
        try:
            rke.resolve_num_chunks(bad, 1)
        except ValueError:
            pass
        else:
            raise AssertionError(f"Expected ValueError for invalid num_chunks={bad!r}")

    parsed_default = rke.build_parser().parse_args(["--series-dir", ".", "--chapters", "ch_0001"])
    assert parsed_default.num_chunks == "auto"

    with tempfile.TemporaryDirectory(prefix="test_s1_auto_") as td:
        sdir = _make_approved_series(Path(td), 12)
        for ch_cnt, expected in ((1, 5), (2, 2), (3, 1), (12, 1)):
            chs = [f"ch_{i:04d}" for i in range(1, ch_cnt + 1)]
            orch = rke.EpisodeOrchestrator(
                series_dir=sdir,
                chapters=chs,
                episode_slug="S1_Auto_Test",
                client=rke.KaggleClient(token="KGAT_mock", kaggle_user="oceanhave"),
            )
            assert orch.num_chunks == expected, f"count={ch_cnt} -> {orch.num_chunks} != {expected}"
            orch._init_or_load_state()
            ds_slugs = [orch.state["chapters"][c]["render_dataset"] for c in chs]
            k_slugs = [orch.state["chapters"][c]["chunks"][0]["base_slug"] for c in chs]
            assert len(set(ds_slugs)) == ch_cnt, "Parallel MODE=all dataset slugs must never collide"
            assert len(set(k_slugs)) == ch_cnt, "Parallel MODE=all kernel slugs must never collide"
            assert all("_" not in s for s in ds_slugs + k_slugs)

        # Explicit override check on 12 chapters
        orch_ovr = rke.EpisodeOrchestrator(
            series_dir=sdir,
            chapters=[f"ch_{i:04d}" for i in range(1, 13)],
            episode_slug="S1_Override",
            num_chunks=3,
            client=rke.KaggleClient(token="KGAT_mock", kaggle_user="oceanhave"),
        )
        assert orch_ovr.num_chunks == 3


# Exact pre-S2 RGBA reference implementation for apples-to-apples visual parity & FPS benchmark
def _old_apply_ambient(frame_rgb: Image.Image, ambient: str, global_t: float) -> Image.Image:
    if ambient == "none":
        return frame_rgb
    layer = Image.new("RGBA", (p5b.CANVAS_W, p5b.CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    if ambient == "rain":
        for i in range(42):
            x = int((p5b._DUST_X0[i] + global_t * 240.0) % p5b.CANVAS_W)
            y = int((p5b._DUST_Y0[i] + global_t * 920.0) % p5b.CANVAS_H)
            draw.line([(x, y), (x + 12, y + 46)], fill=(210, 225, 255, 75), width=2)
    elif ambient == "city_bokeh":
        for i in range(18):
            x = int((p5b._DUST_X0[i] + global_t * p5b._DUST_VX[i] * 0.6) % p5b.CANVAS_W)
            y = int((p5b._DUST_Y0[i] + global_t * p5b._DUST_VY[i] * 0.5) % p5b.CANVAS_H)
            rad = int(p5b._DUST_R[i] * 5.5)
            color = (255, 210, 145, 36) if i % 2 == 0 else (120, 200, 255, 34)
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=color)
    elif ambient == "smoke":
        for i in range(14):
            x = int((p5b._DUST_X0[i] + global_t * p5b._DUST_VX[i] * 0.4) % p5b.CANVAS_W)
            y = int((p5b._DUST_Y0[i] + global_t * p5b._DUST_VY[i] * 0.3) % p5b.CANVAS_H)
            rad = int(p5b._DUST_R[i] * 14.0)
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=(195, 205, 225, 18))
    else:
        for i in range(36):
            x = (p5b._DUST_X0[i] + global_t * p5b._DUST_VX[i]) % p5b.CANVAS_W
            y = (p5b._DUST_Y0[i] + global_t * p5b._DUST_VY[i]) % p5b.CANVAS_H
            rad = float(p5b._DUST_R[i])
            draw.ellipse([x - rad, y - rad, x + rad, y + rad], fill=(245, 240, 225, int(p5b._DUST_A[i])))
    return Image.alpha_composite(frame_rgb.convert("RGBA"), layer).convert("RGB")


def _old_draw_hud(canvas: Image.Image, text: str, position: str, accent_hex: str, t_norm: float) -> None:
    alpha_env = min(1.0, t_norm / 0.12) * min(1.0, (1.0 - t_norm) / 0.12) if t_norm < 1.0 else 0.0
    if alpha_env <= 0.02:
        return
    r = int(accent_hex[1:3], 16)
    g = int(accent_hex[3:5], 16)
    b = int(accent_hex[5:7], 16)
    font = p5b._load_font(30)
    overlay = Image.new("RGBA", (p5b.CANVAS_W, p5b.CANVAS_H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    box_w = min(1160, max(540, len(text) * 20 + 96))
    box_h = 84
    bx0 = (p5b.CANVAS_W - box_w) // 2
    by0 = 64 if position == "top" else (p5b.CANVAS_H - box_h - 64 if position == "bottom" else (p5b.CANVAS_H - box_h) // 2)
    draw.rounded_rectangle(
        [bx0, by0, bx0 + box_w, by0 + box_h],
        radius=10,
        fill=(10, 16, 26, int(215 * alpha_env)),
        outline=(r, g, b, int(240 * alpha_env)),
        width=3,
    )
    draw.text((bx0 + box_w // 2, by0 + box_h // 2), text, fill=(242, 248, 255, int(255 * alpha_env)), font=font, anchor="mm")
    canvas.alpha_composite(overlay)


def _old_render_frame(
    backdrop: Image.Image,
    sprites: list[dict],
    preset: dict,
    t_s: float,
    dur_s: float,
    ambient: str,
    global_t: float,
    panel_weights: list[float] | None,
    wm: Image.Image | None,
) -> Image.Image:
    t_norm = min(1.0, max(0.0, t_s / max(0.05, dur_s)))
    pname = preset["name"]
    params = preset.get("params") or {}
    if len(sprites) >= 2:
        _, sp, sub_t, sub_dur = p5b._pick_weighted_sprite(sprites, t_s, dur_s, panel_weights)
        dx, dy, scale, opacity, focus = p5b._compute_panel_pose(sp, sub_t, sub_dur, preset, is_multi_sub=True)
        is_multi = True
    else:
        sp = sprites[0]
        dx, dy, scale, opacity, focus = p5b._compute_panel_pose(sp, t_s, dur_s, preset, is_multi_sub=False)
        is_multi = False

    bd = sp.get("backdrop", backdrop)
    canvas = bd.convert("RGBA")
    if opacity > 0.01:
        dw, dh = int(sp["draw_w"]), int(sp["draw_h"])
        pad = int(sp.get("shadow_pad", 28))
        box_x, box_y = (p5b.CANVAS_W - dw) // 2, (p5b.CANVAS_H - dh) // 2
        sh = sp.get("shadow_card")
        if sh is not None:
            if opacity < 0.999:
                shc = sh.copy()
                shc.putalpha(shc.getchannel("A").point(lambda v: int(v * opacity)))
                canvas.alpha_composite(shc, (box_x - pad, box_y - pad))
            else:
                canvas.alpha_composite(sh, (box_x - pad, box_y - pad))
        fg = sp["fg"]
        eff_s = max(1.0, float(scale))
        max_ix = max(0.0, (eff_s - 1.0) * dw * 0.5)
        max_iy = max(0.0, (eff_s - 1.0) * dh * 0.5)
        fx_s = (0.5 - float(focus[0])) * max_ix * 2.0
        fy_s = (0.5 - float(focus[1])) * max_iy * 2.0
        inx = max(-max_ix, min(max_ix, float(dx) + fx_s))
        iny = max(-max_iy, min(max_iy, float(dy) + fy_s))
        if eff_s <= 1.0005 and abs(inx) < 0.25 and abs(iny) < 0.25:
            warped = fg.copy() if opacity < 0.999 else fg
        else:
            inv_s = 1.0 / eff_s
            c = (dw * 0.5) - inv_s * (dw * 0.5 + inx)
            f = (dh * 0.5) - inv_s * (dh * 0.5 + iny)
            warped = fg.transform((dw, dh), Image.Transform.AFFINE, (inv_s, 0.0, c, 0.0, inv_s, f), resample=Image.Resampling.BILINEAR)
        if opacity < 0.999:
            if warped is fg:
                warped = fg.copy()
            warped.putalpha(warped.getchannel("A").point(lambda v: int(v * opacity)))
        canvas.alpha_composite(warped, (box_x, box_y))

    if not is_multi and pname == "hud_popup":
        _old_draw_hud(canvas, params.get("text", "SYSTEM ALERT"), params.get("position", "top"), params.get("accent", "#3ad6ff"), t_norm)
    rgb = _old_apply_ambient(canvas.convert("RGB"), ambient, global_t)
    if wm is not None:
        rgba = rgb.convert("RGBA")
        rgba.alpha_composite(wm, (max(0, p5b.CANVAS_W - wm.width - 36), 26))
        rgb = rgba.convert("RGB")
    return rgb


def test_pixel_parity_and_speed_benchmark() -> None:
    with tempfile.TemporaryDirectory(prefix="test_s2_parity_") as td:
        job_dir = Path(td)
        (job_dir / "panels").mkdir(parents=True, exist_ok=True)
        (job_dir / "assets").mkdir(parents=True, exist_ok=True)

        # Build diverse synthetic manhwa panels (portrait, wide, multi-panel)
        p1 = Image.new("RGB", (720, 1280), (220, 230, 242))
        d1 = ImageDraw.Draw(p1)
        d1.rectangle([40, 80, 680, 1180], fill=(35, 55, 95), outline=(15, 20, 30), width=6)
        d1.ellipse([180, 320, 540, 760], fill=(235, 195, 165), outline=(25, 25, 35), width=4)
        p1.save(job_dir / "panels" / "p_0001.png")

        p2 = Image.new("RGB", (1280, 720), (30, 25, 45))
        d2 = ImageDraw.Draw(p2)
        d2.polygon([(120, 620), (640, 100), (1160, 620)], fill=(210, 95, 65))
        p2.save(job_dir / "panels" / "p_0002.png")

        p3 = Image.new("RGB", (720, 960), (242, 236, 224))
        d3 = ImageDraw.Draw(p3)
        d3.rectangle([80, 120, 640, 840], fill=(70, 160, 195))
        p3.save(job_dir / "panels" / "p_0003.png")

        wm_path = SKILL_DIR / "resources" / "assets" / "watermark_e.png"
        wm = p5b._stylize_watermark_with_dark_stroke(Image.open(wm_path)) if wm_path.is_file() else None

        panels_by_id = {
            "p_0001": {"width": 720, "height": 1280, "image_path": "panels/p_0001.png"},
            "p_0002": {"width": 1280, "height": 720, "image_path": "panels/p_0002.png"},
            "p_0003": {"width": 720, "height": 960, "image_path": "panels/p_0003.png"},
        }

        cases = [
            (
                "zoom+dust",
                {"beat_id": "b_0001", "panel_ids": ["p_0001"], "preset": {"name": "zoom", "params": {"from": 1.0, "to": 1.12}}},
                "dust",
                None,
                [0.0, 1.8, 3.6],
            ),
            (
                "pan+rain",
                {"beat_id": "b_0002", "panel_ids": ["p_0002"], "preset": {"name": "pan", "params": {"direction": "left", "distance": 0.12}}},
                "rain",
                None,
                [0.5, 2.2],
            ),
            (
                "panoramic_fade",
                {"beat_id": "b_0003", "panel_ids": ["p_0001"], "preset": {"name": "panoramic_fade", "params": {"direction": "right", "distance": 0.08, "fade": 0.2}}},
                "dust",
                None,
                [0.15, 2.0, 3.85],  # exercises both fade edge (opacity < 0.999) and opaque center!
            ),
            (
                "multi_panel_weights+bokeh",
                {"beat_id": "b_0004", "panel_ids": ["p_0001", "p_0002", "p_0003"], "preset": {"name": "hold", "params": {}}},
                "city_bokeh",
                [0.15, 0.35, 0.50],
                [0.3, 1.4, 3.1],
            ),
            (
                "hud_popup+smoke",
                {"beat_id": "b_0005", "panel_ids": ["p_0003"], "preset": {"name": "hud_popup", "params": {"text": "SKILL AWAKENED", "position": "top", "accent": "#3ad6ff"}}},
                "smoke",
                None,
                [1.5],
            ),
        ]

        prepared = []
        worst_mad = 0.0
        min_psnr = float("inf")
        for label, beat, ambient, weights, sample_ts in cases:
            bd, sp = p5b._prepare_beat_assets(beat, panels_by_id, job_dir)
            prepared.append((label, bd, sp, beat["preset"], ambient, weights, sample_ts))
            for ts in sample_ts:
                old_im = _old_render_frame(bd, sp, beat["preset"], ts, 4.0, ambient, ts + 3.5, weights, wm)
                new_im = p5b._apply_top_right_watermark(
                    p5b._render_single_beat_frame(bd, sp, beat["preset"], ts, 4.0, ambient, ts + 3.5, panel_weights=weights),
                    wm,
                )
                a1 = np.asarray(old_im, dtype=np.float32)
                a2 = np.asarray(new_im, dtype=np.float32)
                mad = float(np.mean(np.abs(a1 - a2)))
                mse = float(np.mean((a1 - a2) ** 2))
                psnr = 99.99 if mse < 1e-12 else 10.0 * math.log10((255.0 * 255.0) / mse)
                worst_mad = max(worst_mad, mad)
                min_psnr = min(min_psnr, psnr)
                assert mad <= 1.5, f"{label} t={ts}: mean_abs_diff={mad:.4f} > 1.5"
                assert psnr >= 42.0, f"{label} t={ts}: PSNR={psnr:.2f} dB < 42.0 dB"

        # Benchmark 90 frames cycling across all presets + ambient + watermark
        bench_items = []
        for idx in range(90):
            _, bd, sp, preset, ambient, weights, _ = prepared[idx % len(prepared)]
            ts = (idx % 30) * 0.12 + 0.1
            bench_items.append((bd, sp, preset, ts, 4.0, ambient, ts + 1.0, weights))

        # Warm-up 1 frame each
        w_bd, w_sp, w_pr, w_t, w_d, w_amb, w_gt, w_wt = bench_items[0]
        _old_render_frame(w_bd, w_sp, w_pr, w_t, w_d, w_amb, w_gt, w_wt, wm)
        p5b._apply_top_right_watermark(p5b._render_single_beat_frame(w_bd, w_sp, w_pr, w_t, w_d, w_amb, w_gt, panel_weights=w_wt), wm)

        t0 = time.perf_counter()
        for bd, sp, preset, ts, dur_s, ambient, gt, weights in bench_items:
            _old_render_frame(bd, sp, preset, ts, dur_s, ambient, gt, weights, wm)
        old_s = time.perf_counter() - t0

        t1 = time.perf_counter()
        for bd, sp, preset, ts, dur_s, ambient, gt, weights in bench_items:
            p5b._apply_top_right_watermark(
                p5b._render_single_beat_frame(bd, sp, preset, ts, dur_s, ambient, gt, panel_weights=weights),
                wm,
            )
        new_s = time.perf_counter() - t1

        old_fps = len(bench_items) / old_s
        new_fps = len(bench_items) / new_s
        speedup = new_fps / old_fps
        print(
            f"S2 BENCHMARK (90 frames, multi-preset+ambient+wm): "
            f"old={old_fps:.2f} FPS ({old_s:.3f}s) -> new={new_fps:.2f} FPS ({new_s:.3f}s) | "
            f"speedup={speedup:.2f}x | worst_mean_abs_diff={worst_mad:.4f} | min_PSNR={min_psnr:.2f} dB"
        )
        assert new_fps > old_fps, f"Expected speedup > 1.0x, got {speedup:.2f}x"


def main() -> int:
    test_num_chunks_auto_mapping()
    test_pixel_parity_and_speed_benchmark()
    print("ALL RENDER SPEEDUP TESTS PASSED: S1 --num-chunks auto mapping & isolation + S2 pixel parity & FPS speedup.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
