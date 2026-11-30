#!/usr/bin/env python3
"""Package a chapter's assets for Phase 5B Kaggle CPU FFmpeg render and verify final.mp4."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
REPO_ROOT = SKILL_DIR.parent.parent.parent
DEFAULT_TEMPLATE = SKILL_DIR / "resources" / "kaggle_templates" / "phase5b_render_cpu.py"
DEFAULT_CATALOG = SKILL_DIR / "resources" / "audio-catalog.json"
DEFAULT_ASSETS = REPO_ROOT / "shared_assets"
WATERMARK_ASSET = Path(__file__).resolve().parents[1] / "resources" / "assets" / "watermark_e.png"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from prepare_kaggle_voice_job import resolve_kaggle_token  # noqa: E402
from schemas import PanelsManifest, StoryboardDoc, TimelineDoc  # noqa: E402


def _resolve_kaggle_token(cli_token: str | None = None) -> str:
    """Resolve Kaggle Bearer token via --token > KAGGLE_API_TOKEN > ~/.kaggle/access_token > mcp_config.json."""
    return resolve_kaggle_token(cli_token)


def _add_bytes(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    info.mtime = int(time.time())
    info.mode = 0o644
    tar.addfile(info, io.BytesIO(data))


def _resolve_asset(rel_path: str, assets_dir: Path) -> Path:
    clean = rel_path.replace("\\", "/").lstrip("/")
    candidates = [
        assets_dir.parent / clean,
        assets_dir / clean.removeprefix("shared_assets/"),
    ]
    for cand in candidates:
        if cand.is_file():
            return cand
    raise FileNotFoundError(f"Missing audio asset {rel_path!r}; checked {[str(c) for c in candidates]}")


def _patch_template(src: str, mode: str, chunk_index: int, num_chunks: int, stamp: str) -> str:
    out = src.replace(
        'MODE = os.environ.get("MANGA_RENDER_MODE", "all").strip().lower()',
        f'MODE = os.environ.get("MANGA_RENDER_MODE", "{mode}").strip().lower()',
    )
    out = out.replace(
        'CHUNK_INDEX = int(os.environ.get("CHUNK_INDEX", "1"))',
        f'CHUNK_INDEX = int(os.environ.get("CHUNK_INDEX", "{chunk_index}"))',
    )
    out = out.replace(
        'NUM_CHUNKS = int(os.environ.get("NUM_CHUNKS", "1"))',
        f'NUM_CHUNKS = int(os.environ.get("NUM_CHUNKS", "{num_chunks}"))',
    )
    out = out.replace(
        'EXPECTED_STAMP = os.environ.get("MANGA_JOB_STAMP", "").strip()',
        f'EXPECTED_STAMP = os.environ.get("MANGA_JOB_STAMP", "{stamp}").strip()',
    )
    return out


def cmd_package(args: argparse.Namespace) -> int:
    if not (1 <= args.num_chunks <= 5):
        print("ERROR: --num-chunks must be between 1 and 5", file=sys.stderr)
        return 1

    for label, p in (
        ("panels-manifest", args.panels_manifest),
        ("storyboard", args.storyboard),
        ("timeline", args.timeline),
        ("voice-wav", args.voice_wav),
        ("template", args.template),
        ("catalog", args.catalog),
    ):
        if not p.is_file():
            print(f"ERROR: {label} not found: {p}", file=sys.stderr)
            return 1

    panels_data = json.loads(args.panels_manifest.read_text(encoding="utf-8-sig"))
    sb_data = json.loads(args.storyboard.read_text(encoding="utf-8-sig"))
    tl_data = json.loads(args.timeline.read_text(encoding="utf-8-sig"))
    cat_data = json.loads(args.catalog.read_text(encoding="utf-8-sig"))

    pm = PanelsManifest.model_validate(panels_data)
    sb = StoryboardDoc.model_validate(sb_data)
    tl = TimelineDoc.model_validate(tl_data)

    if len(sb.beats) != len(tl.beats):
        print(f"ERROR: storyboard beats ({len(sb.beats)}) != timeline beats ({len(tl.beats)})", file=sys.stderr)
        return 1

    panels_root = args.panels_manifest.parent
    referenced_pids = {pid for b in sb.beats for pid in b.panel_ids}
    panel_files: dict[str, Path] = {}
    for p in pm.panels:
        if p.panel_id in referenced_pids:
            img = panels_root / p.image_path
            if not img.is_file():
                print(f"ERROR: missing panel image {img}", file=sys.stderr)
                return 1
            panel_files[p.image_path] = img

    audio_files: dict[str, Path] = {}
    for seg in tl.bgm_segments:
        audio_files[seg.file_path] = _resolve_asset(seg.file_path, args.assets_dir)
    for b in tl.beats:
        for sfx in b.sfx_triggers:
            audio_files[sfx.file_path] = _resolve_asset(sfx.file_path, args.assets_dir)

    stamp_src = f"{sb.chapter_id}:{tl.total_duration_ms}:{len(sb.beats)}:{args.voice_wav.stat().st_size}"
    stamp = args.stamp.strip() if args.stamp else hashlib.sha1(stamp_src.encode("utf-8")).hexdigest()[:12]

    out_dir: Path = args.out_dir
    ds_dir = out_dir / "dataset"
    scripts_dir = out_dir / "scripts"
    ds_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir.mkdir(parents=True, exist_ok=True)

    tar_path = ds_dir / "job.tar"
    with tarfile.open(tar_path, "w") as tar:
        _add_bytes(tar, "STAMP", (stamp + "\n").encode("utf-8"))
        _add_bytes(tar, "panels.json", json.dumps(panels_data, ensure_ascii=False, indent=2).encode("utf-8"))
        _add_bytes(tar, "storyboard.json", json.dumps(sb_data, ensure_ascii=False, indent=2).encode("utf-8"))
        _add_bytes(tar, "timeline.json", json.dumps(tl_data, ensure_ascii=False, indent=2).encode("utf-8"))
        _add_bytes(tar, "audio-catalog.json", json.dumps(cat_data, ensure_ascii=False, indent=2).encode("utf-8"))
        tar.add(args.voice_wav, arcname="voice.wav")
        for rel, src_path in sorted(panel_files.items()):
            tar.add(src_path, arcname=rel.replace("\\", "/"))
        for rel, src_path in sorted(audio_files.items()):
            tar.add(src_path, arcname=rel.replace("\\", "/"))
        if WATERMARK_ASSET.is_file():
            tar.add(WATERMARK_ASSET, arcname="assets/watermark_e.png")

    ds_ref = f"{args.kaggle_user}/{args.dataset_slug}" if args.kaggle_user else args.dataset_slug
    (ds_dir / "dataset-metadata.json").write_text(
        json.dumps({"title": args.dataset_slug, "id": ds_ref, "licenses": [{"name": "CC0-1.0"}]}, indent=2),
        encoding="utf-8",
    )

    tpl_src = args.template.read_text(encoding="utf-8")
    emitted_scripts: list[str] = []
    if args.num_chunks > 1:
        for idx in range(1, args.num_chunks + 1):
            p = scripts_dir / f"chunk_{idx}_of_{args.num_chunks}.py"
            p.write_text(_patch_template(tpl_src, "chunk", idx, args.num_chunks, stamp), encoding="utf-8")
            emitted_scripts.append(str(p))
        join_p = scripts_dir / "join_job.py"
        join_p.write_text(_patch_template(tpl_src, "join", 1, args.num_chunks, stamp), encoding="utf-8")
        emitted_scripts.append(str(join_p))
    else:
        all_p = scripts_dir / "all_in_one.py"
        all_p.write_text(_patch_template(tpl_src, "all", 1, 1, stamp), encoding="utf-8")
        emitted_scripts.append(str(all_p))

    print(
        json.dumps(
            {
                "status": "packaged",
                "chapter_id": sb.chapter_id,
                "beats": len(sb.beats),
                "panels": len(panel_files),
                "audio_assets": len(audio_files),
                "stamp": stamp,
                "job_tar": str(tar_path),
                "tar_size_mb": round(tar_path.stat().st_size / (1024 * 1024), 2),
                "dataset_ref": ds_ref,
                "num_chunks": args.num_chunks,
                "scripts": emitted_scripts,
            },
            indent=2,
        )
    )
    return 0


def cmd_verify(args: argparse.Namespace) -> int:
    video_path: Path = args.video
    tl_path: Path = args.timeline
    if not video_path.is_file() or video_path.stat().st_size == 0:
        print(f"ERROR: video missing or empty: {video_path}", file=sys.stderr)
        return 1
    if not tl_path.is_file():
        print(f"ERROR: timeline not found: {tl_path}", file=sys.stderr)
        return 1

    tl = TimelineDoc.model_validate(json.loads(tl_path.read_text(encoding="utf-8-sig")))
    expected_s = tl.total_duration_ms / 1000.0

    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    if not ffprobe:
        cand = Path(ffmpeg).with_name("ffprobe.exe" if sys.platform == "win32" else "ffprobe")
        if cand.is_file():
            ffprobe = str(cand)

    probe_data: dict = {}
    if ffprobe:
        out = subprocess.check_output(
            [ffprobe, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(video_path)],
            text=True,
        )
        probe_data = json.loads(out)
    else:
        print("ERROR: ffprobe is required to verify rendered streams", file=sys.stderr)
        return 1

    streams = probe_data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream or not a_stream:
        print("ERROR: final.mp4 must contain both video and audio streams", file=sys.stderr)
        return 1

    width = int(v_stream["width"])
    height = int(v_stream["height"])
    if (width, height) != (1920, 1080):
        print(f"ERROR: expected 1920x1080 video, got {width}x{height}", file=sys.stderr)
        return 1

    dur_s = float(probe_data["format"]["duration"])
    dur_diff = abs(dur_s - expected_s)
    if dur_diff > args.max_dur_diff:
        print(f"ERROR: duration mismatch (video={dur_s:.3f}s, timeline={expected_s:.3f}s, diff={dur_diff:.3f}s)", file=sys.stderr)
        return 1

    num, den = v_stream.get("avg_frame_rate", "30/1").split("/")
    fps = round(float(num) / max(1.0, float(den)), 2)

    # Measure integrated LUFS and true peak via ffmpeg loudnorm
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
    stats = json.loads(m.group(0)) if m else {}

    print(
        json.dumps(
            {
                "status": "verified",
                "video": str(video_path),
                "size_mb": round(video_path.stat().st_size / (1024 * 1024), 2),
                "resolution": f"{width}x{height}",
                "fps": fps,
                "video_codec": v_stream.get("codec_name"),
                "audio_codec": a_stream.get("codec_name"),
                "audio_sample_rate": int(a_stream.get("sample_rate", 0)),
                "duration_s": round(dur_s, 3),
                "timeline_duration_s": round(expected_s, 3),
                "duration_diff_s": round(dur_diff, 3),
                "integrated_lufs": stats.get("input_i"),
                "true_peak_dbtp": stats.get("input_tp"),
                "lra": stats.get("input_lra"),
            },
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="prepare_kaggle_render_job.py",
        description="Package Phase 5B Kaggle CPU render jobs and verify final.mp4 outputs.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    pkg = sub.add_parser("package", help="Bundle panels, storyboard, timeline, voice.wav, and audio assets into job.tar + CPU scripts.")
    pkg.add_argument("--panels-manifest", required=True, type=Path)
    pkg.add_argument("--storyboard", required=True, type=Path)
    pkg.add_argument("--timeline", required=True, type=Path)
    pkg.add_argument("--voice-wav", required=True, type=Path)
    pkg.add_argument("--out-dir", required=True, type=Path)
    pkg.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS)
    pkg.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    pkg.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    pkg.add_argument("--kaggle-user", default="oceanhave")
    pkg.add_argument("--dataset-slug", default="manga-editor-render-job")
    pkg.add_argument("--kernel-prefix", default="manga-editor-render")
    pkg.add_argument("--num-chunks", type=int, default=5)
    pkg.add_argument("--stamp", default="", help="Optional explicit job STAMP override")
    pkg.add_argument("--token", default=None, help="Optional Kaggle API token (auto-resolves from env, ~/.kaggle/access_token, or mcp_config.json).")
    pkg.set_defaults(func=cmd_package)

    ver = sub.add_parser("verify", help="Verify final.mp4 resolution, fps, duration vs timeline.json, and LUFS loudness.")
    ver.add_argument("--video", required=True, type=Path)
    ver.add_argument("--timeline", required=True, type=Path)
    ver.add_argument("--max-dur-diff", type=float, default=0.5)
    ver.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
