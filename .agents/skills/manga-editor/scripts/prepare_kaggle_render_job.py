#!/usr/bin/env python3
"""Package Phase 5B Kaggle CPU FFmpeg render jobs, sync shared assets, and verify outputs."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
REPO_ROOT = SKILL_DIR.parent.parent.parent
DEFAULT_TEMPLATE = SKILL_DIR / "resources" / "kaggle_templates" / "phase5b_render_cpu.py"
DEFAULT_CATALOG = SKILL_DIR / "resources" / "audio-catalog.json"
DEFAULT_ASSETS = REPO_ROOT / "shared_assets"
WATERMARK_ASSET = SKILL_DIR / "resources" / "assets" / "watermark_e.png"
SHARED_ASSETS_SLUG = "manga-editor-shared-assets"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from kaggle_io import normalize_kaggle_ref, normalize_kaggle_slug  # noqa: E402
from prepare_kaggle_voice_job import (  # noqa: E402
    _kaggle_push_dataset_files,
    dataset_exists,
    resolve_kaggle_token,
)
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


def _encode_panel_lossless(item: tuple[str, Path, str]) -> tuple[str, bytes, int]:
    """Encode panel image losslessly ('webp' or 'png') and return (arcname, bytes, raw_bytes)."""
    orig_rel, src_path, codec = item
    raw_bytes = src_path.read_bytes()
    if codec == "webp":
        buf = io.BytesIO()
        with Image.open(io.BytesIO(raw_bytes)) as im:
            im.save(buf, format="WEBP", lossless=True, method=0)
        new_rel = str(Path(orig_rel).with_suffix(".webp")).replace("\\", "/")
        return new_rel, buf.getvalue(), len(raw_bytes)
    return orig_rel.replace("\\", "/"), raw_bytes, len(raw_bytes)


def sync_shared_assets(
    assets_dir: Path = DEFAULT_ASSETS,
    catalog_path: Path = DEFAULT_CATALOG,
    kaggle_user: str = "oceanhave",
    dataset_slug: str = SHARED_ASSETS_SLUG,
    out_dir: Path | None = None,
    token: str | None = None,
    stage_only: bool = False,
) -> dict:
    """Bundle shared_assets/{bgm,sfx} + watermark_e.png + audio-catalog.json into shared_assets.tar and upload."""
    if not assets_dir.is_dir():
        raise FileNotFoundError(f"shared_assets directory not found: {assets_dir}")

    collected: list[tuple[str, Path]] = []
    for folder_name in ("bgm", "sfx"):
        sub = assets_dir / folder_name
        if not sub.is_dir():
            continue
        for f in sorted(sub.rglob("*")):
            if f.is_file() and f.suffix.lower() in (".wav", ".mp3", ".flac", ".ogg", ".m4a"):
                rel = f"shared_assets/{folder_name}/{f.relative_to(sub).as_posix()}"
                collected.append((rel, f))
    if WATERMARK_ASSET.is_file():
        collected.append(("assets/watermark_e.png", WATERMARK_ASSET))
    if catalog_path.is_file():
        collected.append(("audio-catalog.json", catalog_path))

    if not collected:
        raise RuntimeError(f"No audio or watermark assets found under {assets_dir}")

    h = hashlib.sha1()
    for rel, path in collected:
        h.update(rel.encode("utf-8"))
        h.update(str(path.stat().st_size).encode("utf-8"))
    assets_stamp = h.hexdigest()[:16]

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w") as tar:
        _add_bytes(tar, "ASSETS_STAMP", (assets_stamp + "\n").encode("utf-8"))
        for rel, path in collected:
            tar.add(path, arcname=rel)
    tar_bytes = tar_buf.getvalue()

    ds_slug = normalize_kaggle_slug(dataset_slug)
    ds_ref = f"{kaggle_user.strip()}/{ds_slug}" if kaggle_user else ds_slug
    meta_bytes = json.dumps(
        {
            "title": ds_slug,
            "id": ds_ref,
            "licenses": [{"name": "CC0-1.0"}],
            "isPrivate": True,
        },
        indent=2,
    ).encode("utf-8")

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "shared_assets.tar").write_bytes(tar_bytes)
        (out_dir / "ASSETS_STAMP").write_text(assets_stamp + "\n", encoding="utf-8")
        (out_dir / "dataset-metadata.json").write_bytes(meta_bytes)

    uploaded = False
    upload_res: dict = {}
    if not stage_only:
        tok = resolve_kaggle_token(token)
        owner, slug = ds_ref.split("/", 1)
        upload_res = _kaggle_push_dataset_files(
            owner,
            slug,
            {
                "shared_assets.tar": tar_bytes,
                "ASSETS_STAMP": (assets_stamp + "\n").encode("utf-8"),
            },
            tok,
            f"sync-assets:{assets_stamp}",
        )
        uploaded = True

    return {
        "status": "synced" if uploaded else "staged",
        "dataset_ref": ds_ref,
        "files_count": len(collected),
        "tar_size_mb": round(len(tar_bytes) / (1024 * 1024), 2),
        "assets_stamp": assets_stamp,
        "uploaded": uploaded,
        "upload_result": upload_res,
        "staged_dir": str(out_dir) if out_dir else None,
    }


def cmd_sync_assets(args: argparse.Namespace) -> int:
    res = sync_shared_assets(
        assets_dir=args.assets_dir,
        catalog_path=args.catalog,
        kaggle_user=args.kaggle_user,
        dataset_slug=args.dataset_slug,
        out_dir=args.out_dir,
        token=args.token,
        stage_only=args.stage_only,
    )
    print(json.dumps(res, indent=2))
    return 0


def _auto_detect_shared_dataset(
    kaggle_user: str,
    explicit_ref: str,
    disable: bool,
    token: str | None,
) -> str:
    if disable:
        return ""
    if explicit_ref.strip():
        return normalize_kaggle_ref(explicit_ref, default_owner=kaggle_user)
    cand = normalize_kaggle_ref(f"{kaggle_user}/{SHARED_ASSETS_SLUG}") if kaggle_user else ""
    if not cand:
        return ""
    try:
        tok = resolve_kaggle_token(token)
        if dataset_exists(cand, tok):
            return cand
    except Exception:
        pass
    return ""


def cmd_package(args: argparse.Namespace) -> int:
    if not (1 <= args.num_chunks <= 5):
        print("ERROR: --num-chunks must be between 1 and 5", file=sys.stderr)
        return 1

    voice_kernel = normalize_kaggle_ref(args.voice_kernel, default_owner=args.kaggle_user) if (args.voice_kernel or "").strip() else ""
    required = [
        ("panels-manifest", args.panels_manifest),
        ("storyboard", args.storyboard),
        ("template", args.template),
        ("catalog", args.catalog),
    ]
    if not voice_kernel:
        if args.timeline is None or args.voice_wav is None:
            print("ERROR: pass both --timeline and --voice-wav, OR pass --voice-kernel <owner>/<slug>", file=sys.stderr)
            return 1
        required.extend([("timeline", args.timeline), ("voice-wav", args.voice_wav)])
    else:
        if args.timeline is not None:
            required.append(("timeline", args.timeline))
        if args.voice_wav is not None:
            required.append(("voice-wav", args.voice_wav))

    for label, p in required:
        if not p.is_file():
            print(f"ERROR: {label} not found: {p}", file=sys.stderr)
            return 1

    panels_data = json.loads(args.panels_manifest.read_text(encoding="utf-8-sig"))
    sb_data = json.loads(args.storyboard.read_text(encoding="utf-8-sig"))
    cat_data = json.loads(args.catalog.read_text(encoding="utf-8-sig"))

    pm = PanelsManifest.model_validate(panels_data)
    sb = StoryboardDoc.model_validate(sb_data)

    tl_data = None
    tl = None
    if args.timeline is not None:
        tl_data = json.loads(args.timeline.read_text(encoding="utf-8-sig"))
        tl = TimelineDoc.model_validate(tl_data)
        if len(sb.beats) != len(tl.beats):
            print(f"ERROR: storyboard beats ({len(sb.beats)}) != timeline beats ({len(tl.beats)})", file=sys.stderr)
            return 1

    panels_root = args.panels_manifest.parent
    referenced_pids = {pid for b in sb.beats for pid in b.panel_ids}
    panel_tasks: list[tuple[str, Path, str]] = []
    for p in pm.panels:
        if p.panel_id in referenced_pids:
            img = panels_root / p.image_path
            if not img.is_file():
                print(f"ERROR: missing panel image {img}", file=sys.stderr)
                return 1
            panel_tasks.append((p.image_path, img, args.panel_codec))

    shared_ds = _auto_detect_shared_dataset(
        args.kaggle_user,
        args.shared_assets_dataset,
        args.no_shared_assets_dataset,
        args.token,
    )

    audio_files: dict[str, Path] = {}
    if not shared_ds:
        if tl is not None:
            for seg in tl.bgm_segments:
                audio_files[seg.file_path] = _resolve_asset(seg.file_path, args.assets_dir)
            for b in tl.beats:
                for sfx in b.sfx_triggers:
                    audio_files[sfx.file_path] = _resolve_asset(sfx.file_path, args.assets_dir)
        else:
            # Fallback: bundle catalog entries when timeline is resolved cloud-to-cloud and shared DS not attached
            for b in cat_data.get("bgm", []):
                audio_files[b["path"]] = _resolve_asset(b["path"], args.assets_dir)
            for s in cat_data.get("sfx", []):
                audio_files[s["path"]] = _resolve_asset(s["path"], args.assets_dir)

    # Encode referenced panels in parallel (lossless WebP or raw PNG)
    max_workers = min(os.cpu_count() or 4, max(1, len(panel_tasks)))
    if len(panel_tasks) >= 4:
        with ProcessPoolExecutor(max_workers=max_workers) as pool:
            encoded_panels = list(pool.map(_encode_panel_lossless, panel_tasks))
    else:
        encoded_panels = [_encode_panel_lossless(t) for t in panel_tasks]

    raw_panels_bytes = sum(raw_sz for _, _, raw_sz in encoded_panels)
    comp_panels_bytes = sum(len(data) for _, data, _ in encoded_panels)

    # Update packaged panels.json paths if WebP extension swapped (local panels.json stays untouched)
    pkg_panels_data = json.loads(json.dumps(panels_data))
    path_remap = {orig.replace("\\", "/"): new_rel for (orig, _, _), (new_rel, _, _) in zip(panel_tasks, encoded_panels)}
    for p_entry in pkg_panels_data.get("panels", []):
        cur = str(p_entry.get("image_path", "")).replace("\\", "/")
        if cur in path_remap:
            p_entry["image_path"] = path_remap[cur]

    voice_sz = args.voice_wav.stat().st_size if (args.voice_wav and not voice_kernel) else 0
    tl_dur = tl.total_duration_ms if tl is not None else 0
    stamp_src = f"{sb.chapter_id}:{tl_dur}:{len(sb.beats)}:{comp_panels_bytes}:{voice_sz}:{voice_kernel}:{shared_ds}"
    stamp = args.stamp.strip() if args.stamp else hashlib.sha1(stamp_src.encode("utf-8")).hexdigest()[:12]

    out_dir: Path = args.out_dir
    ds_dir = out_dir / "dataset"
    scripts_dir = out_dir / "scripts"
    ds_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir.mkdir(parents=True, exist_ok=True)

    tar_path = ds_dir / "job.tar"
    with tarfile.open(tar_path, "w") as tar:
        _add_bytes(tar, "STAMP", (stamp + "\n").encode("utf-8"))
        _add_bytes(tar, "panels.json", json.dumps(pkg_panels_data, ensure_ascii=False, indent=2).encode("utf-8"))
        _add_bytes(tar, "storyboard.json", json.dumps(sb_data, ensure_ascii=False, indent=2).encode("utf-8"))
        _add_bytes(tar, "audio-catalog.json", json.dumps(cat_data, ensure_ascii=False, indent=2).encode("utf-8"))
        if tl_data is not None and not voice_kernel:
            _add_bytes(tar, "timeline.json", json.dumps(tl_data, ensure_ascii=False, indent=2).encode("utf-8"))
        elif tl_data is not None and args.include_timeline:
            _add_bytes(tar, "timeline.json", json.dumps(tl_data, ensure_ascii=False, indent=2).encode("utf-8"))
        if args.voice_wav is not None and not voice_kernel:
            from prepare_kaggle_voice_job import verify_wav_byte_integrity  # noqa: E402

            try:
                verify_wav_byte_integrity(args.voice_wav)
            except Exception as exc:
                print(f"ERROR: invalid --voice-wav ({exc})", file=sys.stderr)
                return 1
            tar.add(args.voice_wav, arcname="voice.wav")
        for arcname, p_bytes, _ in encoded_panels:
            _add_bytes(tar, arcname, p_bytes)
        if not shared_ds:
            for rel, src_path in sorted(audio_files.items()):
                tar.add(src_path, arcname=rel.replace("\\", "/"))
            if WATERMARK_ASSET.is_file():
                tar.add(WATERMARK_ASSET, arcname="assets/watermark_e.png")

    ds_slug = normalize_kaggle_slug(args.dataset_slug)
    k_prefix = normalize_kaggle_slug(args.kernel_prefix, max_len=44)
    owner = (args.kaggle_user or "").strip()
    ds_ref = f"{owner}/{ds_slug}" if owner else ds_slug
    (ds_dir / "dataset-metadata.json").write_text(
        json.dumps({"title": ds_slug, "id": ds_ref, "licenses": [{"name": "CC0-1.0"}], "isPrivate": True}, indent=2),
        encoding="utf-8",
    )

    chunk_datasets = [ds_ref] + ([shared_ds] if shared_ds else [])
    chunk_kernels = [voice_kernel] if voice_kernel else []
    tpl_src = args.template.read_text(encoding="utf-8")
    emitted_scripts: list[str] = []
    if args.num_chunks > 1:
        chunk_slugs: list[str] = []
        for idx in range(1, args.num_chunks + 1):
            p = scripts_dir / f"chunk_{idx}_of_{args.num_chunks}.py"
            p.write_text(_patch_template(tpl_src, "chunk", idx, args.num_chunks, stamp), encoding="utf-8")
            emitted_scripts.append(str(p))
            c_only = normalize_kaggle_slug(f"{k_prefix}-c{idx}")
            c_slug = f"{owner}/{c_only}" if owner else c_only
            chunk_slugs.append(c_slug)
            (scripts_dir / f"chunk_{idx}_of_{args.num_chunks}_meta.json").write_text(
                json.dumps(
                    {
                        "id": c_slug,
                        "title": c_only,
                        "enable_gpu": False,
                        "dataset_sources": chunk_datasets,
                        "kernel_sources": chunk_kernels,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
        join_p = scripts_dir / "join_job.py"
        join_p.write_text(_patch_template(tpl_src, "join", 1, args.num_chunks, stamp), encoding="utf-8")
        emitted_scripts.append(str(join_p))
        j_only = normalize_kaggle_slug(f"{k_prefix}-join")
        j_slug = f"{owner}/{j_only}" if owner else j_only
        (scripts_dir / "join_job_meta.json").write_text(
            json.dumps(
                {
                    "id": j_slug,
                    "title": j_only,
                    "enable_gpu": False,
                    "dataset_sources": chunk_datasets,
                    "kernel_sources": chunk_kernels + chunk_slugs,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    else:
        all_p = scripts_dir / "all_in_one.py"
        all_p.write_text(_patch_template(tpl_src, "all", 1, 1, stamp), encoding="utf-8")
        emitted_scripts.append(str(all_p))
        a_only = normalize_kaggle_slug(f"{k_prefix}-all")
        a_slug = f"{owner}/{a_only}" if owner else a_only
        (scripts_dir / "all_in_one_meta.json").write_text(
            json.dumps(
                {
                    "id": a_slug,
                    "title": a_only,
                    "enable_gpu": False,
                    "dataset_sources": chunk_datasets,
                    "kernel_sources": chunk_kernels,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

    print(
        json.dumps(
            {
                "status": "packaged",
                "chapter_id": sb.chapter_id,
                "beats": len(sb.beats),
                "panels": len(encoded_panels),
                "panel_codec": args.panel_codec,
                "raw_panels_mb": round(raw_panels_bytes / (1024 * 1024), 2),
                "compressed_panels_mb": round(comp_panels_bytes / (1024 * 1024), 2),
                "voice_kernel": voice_kernel or None,
                "shared_assets_dataset": shared_ds or None,
                "audio_assets_bundled": len(audio_files),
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


def push_render_dataset(
    tar_path: Path,
    dataset_ref: str,
    notes: str = "Phase 5B render job.tar",
    token: str | None = None,
) -> dict:
    """Stream job.tar to a private Kaggle Dataset via curl.exe -T (avoiding urllib RAM buffering)."""
    if not tar_path.is_file():
        raise FileNotFoundError(f"job.tar not found: {tar_path}")
    if "/" not in dataset_ref:
        raise ValueError(f"Expected <owner>/<slug> dataset ref, got {dataset_ref!r}")
    norm_ref = normalize_kaggle_ref(dataset_ref)
    owner, slug = norm_ref.split("/", 1)
    tok = _resolve_kaggle_token(token)
    res = _kaggle_push_dataset_files(owner, slug, {tar_path.name: tar_path}, tok, notes)
    return {
        "status": "uploaded",
        "dataset_ref": norm_ref,
        "tar_path": str(tar_path),
        "tar_size_mb": round(tar_path.stat().st_size / (1024 * 1024), 2),
        "upload_result": res,
    }


def cmd_push_dataset(args: argparse.Namespace) -> int:
    tar_path = args.job_tar
    ds_ref = normalize_kaggle_ref(args.dataset, default_owner=args.kaggle_user)
    res = push_render_dataset(tar_path=tar_path, dataset_ref=ds_ref, notes=args.notes, token=args.token)
    print(json.dumps(res, indent=2))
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
        description="Package Phase 5B Kaggle CPU render jobs, sync shared assets, and verify final.mp4 outputs.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sa = sub.add_parser("sync-assets", help="Upload shared_assets/{bgm,sfx} + watermark_e.png to private Kaggle Dataset once.")
    sa.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS)
    sa.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    sa.add_argument("--kaggle-user", default="oceanhave")
    sa.add_argument("--dataset-slug", default=SHARED_ASSETS_SLUG)
    sa.add_argument("--out-dir", type=Path, default=None, help="Optional local staging directory.")
    sa.add_argument("--token", default=None, help="Optional Kaggle Bearer token.")
    sa.add_argument("--stage-only", action="store_true", help="Stage shared_assets.tar without uploading.")
    sa.set_defaults(func=cmd_sync_assets)

    pkg = sub.add_parser("package", help="Bundle lossless panels + storyboard into job.tar with cloud audio/voice handoff.")
    pkg.add_argument("--panels-manifest", required=True, type=Path)
    pkg.add_argument("--storyboard", required=True, type=Path)
    pkg.add_argument("--timeline", default=None, type=Path, help="Optional when --voice-kernel is set.")
    pkg.add_argument("--voice-wav", default=None, type=Path, help="Optional/omitted from tar when --voice-kernel is set.")
    pkg.add_argument("--out-dir", required=True, type=Path)
    pkg.add_argument("--assets-dir", type=Path, default=DEFAULT_ASSETS)
    pkg.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    pkg.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE)
    pkg.add_argument("--kaggle-user", default="oceanhave")
    pkg.add_argument("--dataset-slug", default="manga-editor-render-job")
    pkg.add_argument("--kernel-prefix", default="manga-editor-render")
    pkg.add_argument("--voice-kernel", default="", help="Phase 5A notebook slug (<owner>/<slug>) for cloud-to-cloud voice.wav/timeline.json.")
    pkg.add_argument("--shared-assets-dataset", default="", help="Cached shared audio dataset (<owner>/manga-editor-shared-assets).")
    pkg.add_argument("--no-shared-assets-dataset", action="store_true", help="Always bundle BGM/SFX inside job.tar instead of shared dataset.")
    pkg.add_argument("--panel-codec", choices=("webp", "png"), default="webp", help="Lossless panel encoding inside job.tar (default: webp).")
    pkg.add_argument("--include-timeline", action="store_true", help="Keep local timeline.json in job.tar even with --voice-kernel.")
    pkg.add_argument("--num-chunks", type=int, default=5)
    pkg.add_argument("--stamp", default="", help="Optional explicit job STAMP override")
    pkg.add_argument("--token", default=None, help="Optional Kaggle API token (auto-resolves from env, ~/.kaggle/access_token, or mcp_config.json).")
    pkg.set_defaults(func=cmd_package)

    up = sub.add_parser("push-dataset", help="Stream job.tar to a private Kaggle Dataset using curl.exe -T.")
    up.add_argument("--job-tar", required=True, type=Path, help="Path to packaged job.tar.")
    up.add_argument("--kaggle-user", default="oceanhave")
    up.add_argument("--dataset", default="manga-editor-render-job", help="Dataset slug or <owner>/<slug>.")
    up.add_argument("--notes", default="Phase 5B job.tar upload")
    up.add_argument("--token", default=None)
    up.set_defaults(func=cmd_push_dataset)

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
