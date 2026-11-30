#!/usr/bin/env python3
"""Phase 6 QA Gate: Verify rendered 1080p MP4, extract sample frames, and check 3-tier memory."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import TimelineDoc  # noqa: E402


def _resolve_ffmpeg_tools() -> tuple[str, str]:
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    if not ffprobe:
        cand = Path(ffmpeg).with_name("ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if cand.is_file():
            ffprobe = str(cand)
    if not ffprobe:
        raise RuntimeError("ffprobe is required for QA stream inspection")
    return ffmpeg, ffprobe


def check_memory_gate(
    series_dir: Path,
    chapter_id: str,
    delta_path: Path | None = None,
) -> tuple[bool, dict]:
    """Verify series_bible.json, story_memory.md, ch summary.md, and memory_log.jsonl delta_sha256."""
    errors: list[str] = []
    bible_path = series_dir / "series_bible.json"
    memory_md_path = series_dir / "story_memory.md"
    summary_path = series_dir / "chapters" / chapter_id / "summary.md"
    log_path = series_dir / "memory_log.jsonl"

    for label, p in (
        ("series_bible.json", bible_path),
        ("story_memory.md", memory_md_path),
        (f"chapters/{chapter_id}/summary.md", summary_path),
        ("memory_log.jsonl", log_path),
    ):
        if not p.is_file() or p.stat().st_size == 0:
            errors.append(f"missing or empty {label}")

    matched_entry: dict | None = None
    if log_path.is_file():
        for line in log_path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("chapter_id") == chapter_id:
                matched_entry = rec

    if matched_entry is None:
        errors.append(f"{chapter_id} not found in memory_log.jsonl")
    else:
        sha = str(matched_entry.get("delta_sha256", ""))
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            errors.append(f"invalid delta_sha256 in memory_log.jsonl for {chapter_id}: {sha!r}")
        elif delta_path is not None:
            if not delta_path.is_file():
                errors.append(f"delta file not found: {delta_path}")
            else:
                expected_sha = hashlib.sha256(delta_path.read_text(encoding="utf-8-sig").encode("utf-8")).hexdigest()
                if sha != expected_sha:
                    errors.append(f"delta_sha256 mismatch: log={sha[:12]}.. vs file={expected_sha[:12]}..")

    return len(errors) == 0, {
        "passed": len(errors) == 0,
        "series_dir": str(series_dir),
        "chapter_id": chapter_id,
        "delta_sha256": matched_entry.get("delta_sha256") if matched_entry else None,
        "errors": errors,
    }


def run_qa(
    video_path: Path,
    timeline_path: Path,
    series_dir: Path,
    out_dir: Path,
    chapter_id: str | None = None,
    delta_path: Path | None = None,
    max_dur_diff: float = 0.25,
) -> tuple[bool, dict]:
    """Run full video/audio/frame/memory QA and emit qa_frames.jpg + qa_report.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    failures: list[str] = []

    if not video_path.is_file() or video_path.stat().st_size == 0:
        raise FileNotFoundError(f"Video missing or empty: {video_path}")
    if not timeline_path.is_file():
        raise FileNotFoundError(f"Timeline missing: {timeline_path}")

    tl = TimelineDoc.model_validate(json.loads(timeline_path.read_text(encoding="utf-8-sig")))
    ch_id = chapter_id or tl.chapter_id
    expected_s = tl.total_duration_ms / 1000.0

    ffmpeg, ffprobe = _resolve_ffmpeg_tools()
    probe = json.loads(
        subprocess.check_output(
            [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(video_path)],
            text=True,
        )
    )
    streams = probe.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    if not v_stream:
        failures.append("missing video stream")
    if not a_stream:
        failures.append("missing audio stream")

    width = int(v_stream["width"]) if v_stream else 0
    height = int(v_stream["height"]) if v_stream else 0
    if (width, height) != (1920, 1080):
        failures.append(f"resolution {width}x{height} != 1920x1080")

    fps = 0.0
    if v_stream:
        num, den = v_stream.get("avg_frame_rate", "0/1").split("/")
        fps = round(float(num) / max(1.0, float(den)), 2)
        if abs(fps - 30.0) > 0.15:
            failures.append(f"fps {fps} != 30.0")

    dur_s = float(probe.get("format", {}).get("duration", 0.0))
    dur_diff = abs(dur_s - expected_s)
    if dur_diff > max_dur_diff:
        failures.append(f"duration diff {dur_diff:.3f}s > {max_dur_diff:.2f}s (video={dur_s:.3f}s, timeline={expected_s:.3f}s)")

    # Loudness & true peak via ffmpeg loudnorm measurement
    ln = subprocess.run(
        [
            ffmpeg, "-hide_banner", "-nostats", "-i", str(video_path),
            "-af", "loudnorm=I=-15:TP=-1:LRA=7:print_format=json",
            "-f", "null", "-",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    m = re.search(r"\{\s*\"input_i\".*?\}", ln.stderr, re.S)
    loud = json.loads(m.group(0)) if m else {}
    lufs = float(loud["input_i"]) if loud.get("input_i") not in (None, "-inf") else None
    tp = float(loud["input_tp"]) if loud.get("input_tp") not in (None, "-inf") else None
    if lufs is None or not (-18.5 <= lufs <= -11.5):
        failures.append(f"integrated loudness out of range (-18.5..-11.5 LUFS): {lufs}")
    if tp is None or tp > 0.0:
        failures.append(f"true peak exceeds 0.0 dBTP: {tp}")

    # Extract 6 evenly spaced sample frames -> qa_frames.jpg
    fractions = (0.10, 0.26, 0.42, 0.58, 0.74, 0.90)
    frame_stats: list[dict] = []
    tiles: list[Image.Image] = []
    frames_tmp = out_dir / "_qa_tmp_frames"
    frames_tmp.mkdir(parents=True, exist_ok=True)
    try:
        for idx, frac in enumerate(fractions, start=1):
            ts = max(0.05, min(max(0.1, dur_s - 0.1), dur_s * frac))
            f_path = frames_tmp / f"frame_{idx}.jpg"
            subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-v", "error", "-ss", f"{ts:.2f}", "-i", str(video_path), "-frames:v", "1", str(f_path)],
                check=True,
            )
            with Image.open(f_path) as im:
                rgb = im.convert("RGB")
                arr = np.asarray(rgb, dtype=np.float32)
                mean_luma = float(arr.mean())
                std_luma = float(arr.std())
                ok = mean_luma >= 4.0 and std_luma >= 2.0
                if not ok:
                    failures.append(f"sample frame {idx} at {ts:.1f}s is black/corrupt (mean={mean_luma:.1f}, std={std_luma:.1f})")
                frame_stats.append({"index": idx, "timestamp_s": round(ts, 2), "mean_luma": round(mean_luma, 1), "std_luma": round(std_luma, 1), "ok": ok})
                tiles.append(rgb.resize((640, 360), Image.Resampling.BILINEAR))
    finally:
        shutil.rmtree(frames_tmp, ignore_errors=True)

    strip_path = out_dir / "qa_frames.jpg"
    strip = Image.new("RGB", (640 * 3, 360 * 2), (12, 12, 16))
    draw = ImageDraw.Draw(strip)
    for i, (tile, st) in enumerate(zip(tiles, frame_stats)):
        x, y = (i % 3) * 640, (i // 3) * 360
        strip.paste(tile, (x, y))
        draw.rectangle([x + 8, y + 8, x + 170, y + 32], fill=(0, 0, 0))
        draw.text((x + 14, y + 14), f"F{st['index']} @ {st['timestamp_s']}s", fill=(255, 230, 110))
    strip.save(strip_path, quality=88)

    mem_ok, mem_report = check_memory_gate(series_dir, ch_id, delta_path)
    if not mem_ok:
        failures.extend(f"memory_gate: {e}" for e in mem_report["errors"])

    passed = len(failures) == 0
    report = {
        "schema_version": 1,
        "status": "PASS" if passed else "FAIL",
        "chapter_id": ch_id,
        "video": str(video_path),
        "qa_frames": str(strip_path),
        "video_checks": {
            "resolution": f"{width}x{height}",
            "fps": fps,
            "video_codec": v_stream.get("codec_name") if v_stream else None,
            "audio_codec": a_stream.get("codec_name") if a_stream else None,
            "duration_s": round(dur_s, 3),
            "timeline_duration_s": round(expected_s, 3),
            "duration_diff_s": round(dur_diff, 3),
            "integrated_lufs": lufs,
            "true_peak_dbtp": tp,
            "sample_frames": frame_stats,
        },
        "memory_gate": mem_report,
        "failures": failures,
    }
    report_path = out_dir / "qa_report.json"
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return passed, report


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="qa_video.py",
        description="Run Phase 6 video/audio/frame QA and 3-tier memory gate verification.",
    )
    p.add_argument("--video", required=True, type=Path, help="Path to rendered final.mp4.")
    p.add_argument("--timeline", required=True, type=Path, help="Path to validated timeline.json.")
    p.add_argument("--series-dir", required=True, type=Path, help="Series memory folder (contains series_bible.json, memory_log.jsonl, etc.).")
    p.add_argument("--chapter-id", default=None, help="Optional chapter_id override (defaults to timeline.json chapter_id).")
    p.add_argument("--delta", type=Path, default=None, help="Optional memory_delta.json to verify delta_sha256 match.")
    p.add_argument("--out-dir", type=Path, default=None, help="Directory for qa_frames.jpg and qa_report.json (defaults to video parent).")
    p.add_argument("--max-dur-diff", type=float, default=0.25, help="Max allowed duration diff vs timeline.json in seconds (default: 0.25).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir = args.out_dir or args.video.parent
    passed, report = run_qa(
        video_path=args.video,
        timeline_path=args.timeline,
        series_dir=args.series_dir,
        out_dir=out_dir,
        chapter_id=args.chapter_id,
        delta_path=args.delta,
        max_dur_diff=args.max_dur_diff,
    )
    print(json.dumps({"status": report["status"], "qa_report": str(out_dir / "qa_report.json"), "qa_frames": report["qa_frames"], "failures": report["failures"]}, indent=2))
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
