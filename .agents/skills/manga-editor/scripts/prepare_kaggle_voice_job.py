#!/usr/bin/env python3
"""Package a chapter's storyboard.json for Phase 5A Kaggle Dual T4 voiceover and verify outputs."""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
import zlib
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from kaggle_io import download_file_resilient, normalize_kaggle_ref, normalize_kaggle_slug  # noqa: E402

KAGGLE_API = "https://api.kaggle.com/v1"
ACTIVE_SESSION_STATES = frozenset({"QUEUED", "RUNNING", "CANCEL_REQUESTED"})
AUTH_DATASET_SLUG = "manga-editor-kaggle-auth"
CACHE_DATASET_SLUG = "manga-editor-drama3-cache"
WHISPER_CACHE_DATASET_SLUG = "manga-editor-whisper-cache"


def normalize_session_status(raw: dict | None) -> str:
    """Normalize Kaggle GetKernelSessionStatus payloads; {} means proto3 enum 0 (QUEUED)."""
    if not raw or not raw.get("status"):
        return "QUEUED"
    return str(raw["status"])


def _default_mcp_config_paths() -> list[Path]:
    """Return standard Antigravity mcp_config.json locations across platforms."""
    paths: list[Path] = []
    env_cfg = os.environ.get("ANTIGRAVITY_MCP_CONFIG", "").strip()
    if env_cfg:
        paths.append(Path(env_cfg))
    paths.extend([
        Path.home() / ".gemini" / "antigravity" / "mcp_config.json",
        Path.home() / ".gemini" / "mcp_config.json",
    ])
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
        paths.append(Path(appdata) / "Antigravity" / "User" / "mcp.json")
    return paths


def _extract_token_from_mcp_config(cfg_path: Path) -> str | None:
    """Safely extract Kaggle Bearer KGAT_... token from an Antigravity mcp_config.json."""
    if not cfg_path.is_file():
        return None
    try:
        raw = cfg_path.read_text(encoding="utf-8-sig").strip()
        if not raw:
            return None
        data = json.loads(raw)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    for container_key in ("mcpServers", "servers"):
        servers = data.get(container_key)
        if not isinstance(servers, dict):
            continue
        # Check explicit 'kaggle' server entries first, then any entry carrying a KGAT_ Bearer header
        ordered = sorted(servers.items(), key=lambda kv: (0 if "kaggle" in kv[0].lower() else 1))
        for srv_name, srv_cfg in ordered:
            if not isinstance(srv_cfg, dict):
                continue
            hdrs = srv_cfg.get("headers")
            if not isinstance(hdrs, dict):
                continue
            for hk, hv in hdrs.items():
                if hk.lower() != "authorization" or not isinstance(hv, str):
                    continue
                val = hv.strip()
                if val.lower().startswith("bearer "):
                    tok = val[7:].strip()
                    if tok and ("kaggle" in srv_name.lower() or tok.startswith("KGAT_")):
                        return tok
    return None


def resolve_kaggle_token(
    cli_token: str | None = None,
    access_token_path: Path | None = None,
    mcp_config_paths: list[Path] | None = None,
) -> str:
    """Resolve Kaggle token: --token > KAGGLE_API_TOKEN > ~/.kaggle/access_token > mcp_config.json."""
    if cli_token and cli_token.strip():
        return cli_token.strip()
    env_tok = os.environ.get("KAGGLE_API_TOKEN", "").strip()
    if env_tok:
        return env_tok
    tok_file = access_token_path or (Path.home() / ".kaggle" / "access_token")
    if tok_file.is_file():
        file_tok = tok_file.read_text(encoding="utf-8-sig").strip()
        if file_tok:
            return file_tok
    for cfg_path in (mcp_config_paths if mcp_config_paths is not None else _default_mcp_config_paths()):
        mcp_tok = _extract_token_from_mcp_config(cfg_path)
        if mcp_tok:
            return mcp_tok
    raise RuntimeError(
        "Kaggle API token missing; pass --token, set KAGGLE_API_TOKEN, "
        "create ~/.kaggle/access_token, or configure Kaggle MCP Bearer auth in mcp_config.json."
    )


_resolve_kaggle_token = resolve_kaggle_token


def _kaggle_post(service: str, method: str, body: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"{KAGGLE_API}/{service}/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def dataset_exists(dataset_ref: str, token: str) -> bool:
    """Return True if `<owner>/<slug>` dataset is accessible via Kaggle API."""
    norm_ref = normalize_kaggle_ref(dataset_ref) if dataset_ref and "/" in dataset_ref else ""
    if not norm_ref or "/" not in norm_ref:
        return False
    owner, slug = norm_ref.split("/", 1)
    try:
        res = _kaggle_post(
            "datasets.DatasetApiService",
            "GetDataset",
            {"ownerSlug": owner, "datasetSlug": slug},
            token,
        )
        return bool(res) and not res.get("error")
    except Exception:
        return False


def get_kernel_session_status(user: str, kernel_slug: str, token: str) -> tuple[str, dict]:
    """Return (normalized_status, raw_payload); HTTP 404 yields ('NONE', {})."""
    norm_slug = normalize_kaggle_slug(kernel_slug)
    try:
        raw = _kaggle_post(
            "kernels.KernelsApiService",
            "GetKernelSessionStatus",
            {"userName": user, "kernelSlug": norm_slug},
            token,
        )
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return "NONE", {}
        raise
    return normalize_session_status(raw), raw


def cmd_guard(args: argparse.Namespace) -> int:
    token = _resolve_kaggle_token(args.token)
    slug_only = normalize_kaggle_slug(args.kernel_slug.split("/", 1)[-1])
    user = args.kaggle_user or (args.kernel_slug.split("/", 1)[0] if "/" in args.kernel_slug else "")
    if not user:
        print("ERROR: --kaggle-user is required (or pass owner/slug)", file=sys.stderr)
        return 1
    status, _ = get_kernel_session_status(user, slug_only, token)
    active = status in ACTIVE_SESSION_STATES
    print(json.dumps({"slug": f"{user}/{slug_only}", "status": status, "active": active}, indent=2))
    return 2 if active else 0


def cmd_push(args: argparse.Namespace) -> int:
    job_dir: Path = args.job_dir
    meta_path = job_dir / "kernel-metadata.json"
    script_path = job_dir / "phase5a_voiceover_job.py"
    if not meta_path.is_file() or not script_path.is_file():
        print(f"ERROR: missing kernel-metadata.json or phase5a_voiceover_job.py in {job_dir}", file=sys.stderr)
        return 1

    meta = json.loads(meta_path.read_text(encoding="utf-8-sig"))
    full_slug = meta["id"]
    if "/" not in full_slug:
        print("ERROR: kernel-metadata.json 'id' must be '<kaggle_user>/<kernel_slug>' for push", file=sys.stderr)
        return 1
    user, raw_slug_only = full_slug.split("/", 1)
    slug_only = normalize_kaggle_slug(raw_slug_only)
    full_slug = f"{user}/{slug_only}"
    token = _resolve_kaggle_token(args.token)

    status, _ = get_kernel_session_status(user, slug_only, token)
    if status in ACTIVE_SESSION_STATES:
        if not args.cancel_existing:
            print(
                f"REFUSED: {full_slug} already has an active batch session (status={status}; "
                f"empty '{{}}' from Kaggle means QUEUED). Wait for completion or re-run with --cancel-existing.",
                file=sys.stderr,
            )
            return 2
        _kaggle_post("kernels.KernelsApiService", "DeleteKernel", {"userName": user, "kernelSlug": slug_only}, token)
        time.sleep(2)

    ds_sources = [normalize_kaggle_ref(ds) for ds in meta.get("dataset_sources", []) if str(ds).strip()]
    for meta_key in ("cache_dataset", "whisper_cache_dataset", "auth_dataset"):
        raw_extra = (meta.get(meta_key) or "").strip()
        extra_ds = normalize_kaggle_ref(raw_extra) if raw_extra else ""
        if extra_ds and extra_ds not in ds_sources and dataset_exists(extra_ds, token):
            ds_sources.append(extra_ds)

    enable_gpu = bool(meta.get("enable_gpu", True))
    k_sources = [normalize_kaggle_ref(ks) for ks in meta.get("kernel_sources", []) if str(ks).strip()]
    payload = {
        "slug": full_slug,
        "newTitle": meta.get("title", slug_only),
        "text": script_path.read_text(encoding="utf-8"),
        "language": "python",
        "kernelType": "script",
        "isPrivate": bool(meta.get("is_private", True)),
        "enableGpu": enable_gpu,
        "enableTpu": bool(meta.get("enable_tpu", False)),
        "dockerImagePinningType": None,
        "enableInternet": bool(meta.get("enable_internet", True)),
        "datasetDataSources": ds_sources,
        "kernelDataSources": k_sources,
        "competitionDataSources": [],
        "modelDataSources": [],
        "categoryIds": [],
    }
    if enable_gpu:
        payload["machineShape"] = meta.get("machine_shape", "NvidiaTeslaT4")
    res = _kaggle_post("kernels.KernelsApiService", "SaveKernel", payload, token)
    if res.get("error"):
        print(f"ERROR: Kaggle SaveKernel rejected push: {res['error']}", file=sys.stderr)
        return 1
    new_status, _ = get_kernel_session_status(user, slug_only, token)
    print(json.dumps({"status": "pushed", "push_result": res, "session_status": new_status}, indent=2))
    return 0

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
DEFAULT_TEMPLATE = SKILL_DIR / "resources" / "kaggle_templates" / "phase5a_voiceover.py"
DEFAULT_CATALOG = SKILL_DIR / "resources" / "audio-catalog.json"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import StoryboardDoc, TimelineDoc  # noqa: E402
from validate_stage import audit_storyboard_sync, compute_storyboard_sha256  # noqa: E402


def _enforce_pre_voiceover_sync_audit(
    sb_path: Path,
    sb_data: dict,
    skip_sync_audit: bool = False,
) -> str | None:
    """Block Phase 5A packaging/enqueue if structural sync fails or sync_audit_report.json is missing/stale."""
    panels_path = sb_path.parent / "panels.json"
    panels_data = json.loads(panels_path.read_text(encoding="utf-8-sig")) if panels_path.is_file() else None
    audit = audit_storyboard_sync(sb_data, panels_data=panels_data)
    if audit["errors"]:
        return "Pre-Voiceover Sync Audit structural failure: " + "; ".join(audit["errors"])

    if panels_data is not None and not skip_sync_audit:
        report_path = sb_path.parent / "sync_audit" / "sync_audit_report.json"
        if not report_path.is_file():
            return (
                f"Pre-Voiceover Sync Audit gate blocked {sb_path.name}: missing {report_path}. "
                f"Run `validate_stage.py --stage storyboard --file \"{sb_path}\" --sync-audit` "
                "and inspect sync_audit/sync_audit_*.jpg first."
            )
        try:
            rep = json.loads(report_path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            return f"Pre-Voiceover Sync Audit gate blocked {sb_path.name}: unreadable {report_path} ({exc})."
        expected_sha = compute_storyboard_sha256(sb_data)
        if rep.get("status") != "PASS" or rep.get("vision_sync_approved") is not True:
            return (
                f"Pre-Voiceover Sync Audit gate blocked {sb_path.name}: "
                f"status={rep.get('status')!r}, vision_sync_approved={rep.get('vision_sync_approved')!r}. "
                "Inspect sync_audit/sync_audit_*.jpg via read_file and run "
                f"`validate_stage.py --stage storyboard --file \"{sb_path}\" --approve-sync-audit` first."
            )
        if rep.get("storyboard_sha256") != expected_sha:
            return (
                f"Pre-Voiceover Sync Audit is stale ({sb_path.name} changed since last approval). "
                f"Re-run `--sync-audit`, inspect refreshed sheets, and run `--approve-sync-audit`."
            )
        sheets = rep.get("sheets") or []
        if not sheets or not any(Path(s).is_file() for s in sheets):
            return f"Pre-Voiceover Sync Audit gate blocked {sb_path.name}: no sync_audit_*.jpg sheet found."
    return None


def _compress_inline_b64(payload: object) -> str:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return "z:" + base64.b64encode(zlib.compress(raw, 9)).decode("ascii")


def cmd_package(args: argparse.Namespace) -> int:
    sb_paths: list[Path] = []
    if args.storyboard is not None:
        sb_paths.append(args.storyboard)
    for p in getattr(args, "storyboards", None) or []:
        if p not in sb_paths:
            sb_paths.append(p)
    if not sb_paths:
        print("ERROR: pass --storyboard PATH or --storyboards PATH [PATH ...]", file=sys.stderr)
        return 1

    sb_list: list[dict] = []
    seen_ch_ids: set[str] = set()
    primary_model: StoryboardDoc | None = None
    total_beats = 0
    for sb_path in sb_paths:
        if not sb_path.is_file():
            print(f"ERROR: storyboard not found: {sb_path}", file=sys.stderr)
            return 1
        sb_data = json.loads(sb_path.read_text(encoding="utf-8-sig"))
        sb_model = StoryboardDoc.model_validate(sb_data)
        gate_err = _enforce_pre_voiceover_sync_audit(
            sb_path, sb_data, skip_sync_audit=getattr(args, "skip_sync_audit", False)
        )
        if gate_err:
            print(f"ERROR: {gate_err}", file=sys.stderr)
            return 1
        if sb_model.chapter_id in seen_ch_ids:
            print(f"ERROR: duplicate chapter_id {sb_model.chapter_id!r} in --storyboards", file=sys.stderr)
            return 1
        seen_ch_ids.add(sb_model.chapter_id)
        if primary_model is None:
            primary_model = sb_model
        total_beats += len(sb_model.beats)
        sb_list.append(sb_data)

    assert primary_model is not None
    if not args.template.is_file():
        print(f"ERROR: template not found: {args.template}", file=sys.stderr)
        return 1
    if not args.catalog.is_file():
        print(f"ERROR: catalog not found: {args.catalog}", file=sys.stderr)
        return 1

    sb_b64 = _compress_inline_b64(sb_list[0])
    sbs_b64 = _compress_inline_b64(sb_list)
    catalog_data = json.loads(args.catalog.read_text(encoding="utf-8-sig"))
    cat_b64 = _compress_inline_b64(catalog_data)

    src = args.template.read_text(encoding="utf-8")
    if "__INLINE_STORYBOARD_B64__" not in src or "__INLINE_CATALOG_B64__" not in src:
        print("ERROR: template missing inline B64 placeholders", file=sys.stderr)
        return 1

    rendered = (
        src.replace("__INLINE_STORYBOARD_B64__", sb_b64)
        .replace("__INLINE_STORYBOARDS_B64__", sbs_b64)
        .replace("__INLINE_CATALOG_B64__", cat_b64)
    )
    if args.hold_seconds is not None:
        rendered = rendered.replace(
            'HOLD_IDLE_SECONDS = int(os.environ.get("HOLD_IDLE_SECONDS", "0"))',
            f'HOLD_IDLE_SECONDS = int(os.environ.get("HOLD_IDLE_SECONDS", "{args.hold_seconds}"))',
        )
    if args.poll_seconds is not None:
        rendered = rendered.replace(
            'POLL_INTERVAL_SECONDS = max(1, int(os.environ.get("POLL_INTERVAL_SECONDS", "30")))',
            f'POLL_INTERVAL_SECONDS = max(1, int(os.environ.get("POLL_INTERVAL_SECONDS", "{args.poll_seconds}")))',
        )
    queue_ds_norm = normalize_kaggle_ref(args.queue_dataset) if args.queue_dataset else ""
    status_ds_norm = normalize_kaggle_ref(args.status_dataset) if args.status_dataset else ""
    if queue_ds_norm:
        rendered = rendered.replace(
            'QUEUE_DATASET_REF = os.environ.get("QUEUE_DATASET_REF", "").strip()',
            f'QUEUE_DATASET_REF = os.environ.get("QUEUE_DATASET_REF", "{queue_ds_norm}").strip()',
        )
    if status_ds_norm:
        rendered = rendered.replace(
            'STATUS_DATASET_REF = os.environ.get("STATUS_DATASET_REF", "").strip()',
            f'STATUS_DATASET_REF = os.environ.get("STATUS_DATASET_REF", "{status_ds_norm}").strip()',
        )
    if getattr(args, "dry_synth", False):
        rendered = rendered.replace(
            'DRY_SYNTH = os.environ.get("MANGA_DRY_SYNTH", "0").strip().lower() in ("1", "true", "yes")',
            'DRY_SYNTH = os.environ.get("MANGA_DRY_SYNTH", "1").strip().lower() in ("1", "true", "yes")',
        )

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    job_script = out_dir / "phase5a_voiceover_job.py"
    job_script.write_text(rendered, encoding="utf-8")
    (out_dir / "storyboard.json").write_text(json.dumps(sb_list[0], ensure_ascii=False, indent=2), encoding="utf-8")
    sb_dir = out_dir / "storyboards"
    sb_dir.mkdir(parents=True, exist_ok=True)
    for sb_item in sb_list:
        (sb_dir / f"{sb_item['chapter_id']}_storyboard.json").write_text(
            json.dumps(sb_item, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    owner_slug = (args.kaggle_user or "oceanhave").strip()
    raw_datasets = list(args.dataset_sources or [f"{owner_slug}/jumbo-speechcpp-cuda75"])
    datasets = [normalize_kaggle_ref(d, default_owner=owner_slug) for d in raw_datasets if str(d).strip()]
    tok_for_lookup: str | None = None
    try:
        tok_for_lookup = _resolve_kaggle_token(args.token)
    except Exception:
        tok_for_lookup = None

    cache_ds = ""
    whisper_cache_ds = ""
    if not args.no_cache:
        raw_cache = (args.cache_dataset or f"{owner_slug}/{CACHE_DATASET_SLUG}").strip()
        cache_ds = normalize_kaggle_ref(raw_cache, default_owner=owner_slug)
        if args.cache_dataset:
            if cache_ds not in datasets:
                datasets.append(cache_ds)
        elif tok_for_lookup and dataset_exists(cache_ds, tok_for_lookup) and cache_ds not in datasets:
            datasets.append(cache_ds)

        whisper_cache_arg = getattr(args, "whisper_cache_dataset", "")
        raw_whisper = (whisper_cache_arg or f"{owner_slug}/{WHISPER_CACHE_DATASET_SLUG}").strip()
        whisper_cache_ds = normalize_kaggle_ref(raw_whisper, default_owner=owner_slug)
        if whisper_cache_arg:
            if whisper_cache_ds not in datasets:
                datasets.append(whisper_cache_ds)
        elif tok_for_lookup and dataset_exists(whisper_cache_ds, tok_for_lookup) and whisper_cache_ds not in datasets:
            datasets.append(whisper_cache_ds)

    auth_ds = ""
    if not getattr(args, "no_auth", False):
        raw_auth = (getattr(args, "auth_dataset", "") or f"{owner_slug}/{AUTH_DATASET_SLUG}").strip()
        auth_ds = normalize_kaggle_ref(raw_auth, default_owner=owner_slug)
        if getattr(args, "auth_dataset", ""):
            if auth_ds not in datasets:
                datasets.append(auth_ds)
        elif tok_for_lookup and dataset_exists(auth_ds, tok_for_lookup) and auth_ds not in datasets:
            datasets.append(auth_ds)

    kernel_slug = normalize_kaggle_slug(args.kernel_slug)
    enable_gpu = not getattr(args, "no_gpu", False)
    metadata = {
        "id": f"{args.kaggle_user.strip()}/{kernel_slug}" if args.kaggle_user else kernel_slug,
        "title": kernel_slug,
        "code_file": "phase5a_voiceover_job.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": enable_gpu,
        "enable_tpu": False,
        "enable_internet": True,
        "dataset_sources": datasets,
        "cache_dataset": cache_ds,
        "whisper_cache_dataset": whisper_cache_ds,
        "auth_dataset": auth_ds,
    }
    if enable_gpu:
        metadata["machine_shape"] = "NvidiaTeslaT4"
    (out_dir / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "packaged",
                "chapter_id": primary_model.chapter_id,
                "chapter_ids": [s["chapter_id"] for s in sb_list],
                "chapters_count": len(sb_list),
                "beats": len(primary_model.beats),
                "total_beats": total_beats,
                "enable_gpu": enable_gpu,
                "job_script": str(job_script),
                "kernel_metadata": str(out_dir / "kernel-metadata.json"),
                "dataset_sources": datasets,
            },
            indent=2,
        )
    )
    return 0


def verify_wav_byte_integrity(wav_path: Path) -> tuple[float, int]:
    """Verify RIFF data chunk headers match actual bytes on disk (rejects truncated WAV downloads)."""
    if not wav_path.is_file():
        raise FileNotFoundError(f"WAV file not found: {wav_path}")
    actual_bytes = wav_path.stat().st_size
    if actual_bytes < 44:
        raise ValueError(f"Truncated WAV header ({actual_bytes} bytes < 44): {wav_path}")

    data_offset: int | None = None
    data_chunk_size = 0
    with wav_path.open("rb") as fh:
        riff_hdr = fh.read(12)
        if len(riff_hdr) < 12:
            raise ValueError(f"Incomplete RIFF header in {wav_path}")
        riff_id, _, wave_id = struct.unpack("<4sI4s", riff_hdr)
        if riff_id != b"RIFF" or wave_id != b"WAVE":
            raise ValueError(f"Invalid WAV RIFF/WAVE signature in {wav_path}: {riff_id!r}/{wave_id!r}")
        while True:
            ch_hdr = fh.read(8)
            if len(ch_hdr) < 8:
                break
            chunk_id, chunk_size = struct.unpack("<4sI", ch_hdr)
            if chunk_id == b"data":
                data_offset = fh.tell()
                data_chunk_size = int(chunk_size)
                break
            fh.seek(chunk_size + (chunk_size & 1), 1)

    if data_offset is None:
        raise ValueError(f"WAV missing RIFF data chunk: {wav_path}")

    with wave.open(str(wav_path), "rb") as wf:
        nchannels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        wav_rate = wf.getframerate()
        nframes = wf.getnframes()

    if nframes <= 0 or wav_rate <= 0 or nchannels <= 0 or sampwidth <= 0:
        raise ValueError(f"Empty or invalid WAV stream geometry in {wav_path}")

    expected_pcm_bytes = nframes * nchannels * sampwidth
    required_bytes = data_offset + expected_pcm_bytes
    if data_chunk_size < expected_pcm_bytes:
        raise ValueError(
            f"Corrupt WAV data chunk in {wav_path.name}: chunk_size={data_chunk_size:,} < expected={expected_pcm_bytes:,}"
        )
    if actual_bytes < required_bytes:
        raise ValueError(
            f"Truncated WAV file {wav_path.name}: actual {actual_bytes:,} bytes < required {required_bytes:,} bytes "
            f"(missing {required_bytes - actual_bytes:,} bytes for {nframes / wav_rate:.3f}s audio)"
        )
    return nframes / wav_rate, wav_rate


def cmd_verify(args: argparse.Namespace) -> int:
    out_dir: Path = args.out_dir
    required = ("voice.wav", "timeline.json", "narrator_female.voice.gguf", "report.json")
    missing = [name for name in required if not (out_dir / name).is_file()]
    if missing:
        print(f"ERROR: missing Kaggle output files in {out_dir}: {missing}", file=sys.stderr)
        return 1

    empty = [name for name in required if (out_dir / name).stat().st_size == 0]
    if empty:
        print(f"ERROR: empty Kaggle output files in {out_dir}: {empty}", file=sys.stderr)
        return 1

    tl_path = out_dir / "timeline.json"
    res = subprocess.run(
        [sys.executable, str(SCRIPT_DIR / "validate_stage.py"), "--stage", "timeline", "--file", str(tl_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    print(res.stdout.strip())
    if res.returncode != 0:
        print(res.stderr.strip(), file=sys.stderr)
        return res.returncode

    tl_data = json.loads(tl_path.read_text(encoding="utf-8-sig"))
    tl_model = TimelineDoc.model_validate(tl_data)

    try:
        wav_duration_s, wav_rate = verify_wav_byte_integrity(out_dir / "voice.wav")
    except (OSError, ValueError, wave.Error, struct.error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    tl_duration_s = tl_model.total_duration_ms / 1000.0
    if abs(wav_duration_s - tl_duration_s) > 0.15:
        print(
            f"ERROR: voice.wav duration ({wav_duration_s:.3f}s) diverges from timeline total_duration_ms ({tl_duration_s:.3f}s)",
            file=sys.stderr,
        )
        return 1

    if args.storyboard:
        sb = StoryboardDoc.model_validate(json.loads(args.storyboard.read_text(encoding="utf-8-sig")))
        expected_ids = [b.beat_id for b in sb.beats]
        actual_ids = [b.beat_id for b in tl_model.beats]
        if expected_ids != actual_ids:
            print(
                f"ERROR: timeline beat_ids ({len(actual_ids)}) do not match storyboard ({len(expected_ids)})",
                file=sys.stderr,
            )
            return 1

    report = json.loads((out_dir / "report.json").read_text(encoding="utf-8-sig"))
    print(
        json.dumps(
            {
                "status": "verified",
                "voice_wav": str(out_dir / "voice.wav"),
                "voice_duration_s": round(wav_duration_s, 3),
                "sample_rate": wav_rate,
                "beats": len(tl_model.beats),
                "retry_count": report.get("retry_count", 0),
                "plain_fallbacks": report.get("plain_fallbacks", 0),
                "warnings": report.get("warnings", []),
            },
            indent=2,
        )
    )
    return 0


def _kaggle_download_file(owner: str, slug: str, file_name: str, token: str) -> bytes | None:
    slug = normalize_kaggle_slug(slug)
    req = urllib.request.Request(
        f"{KAGGLE_API}/datasets.DatasetApiService/DownloadDataset",
        data=json.dumps({"ownerSlug": owner, "datasetSlug": slug, "fileName": file_name, "raw": True}).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 403, 404):
            return None
        raise


def download_kernel_outputs(
    user: str,
    kernel_slug: str,
    out_dir: Path,
    token: str | None = None,
    file_names: list[str] | None = None,
    threads: int = 4,
) -> dict:
    """List and download outputs from `<user>/<kernel_slug>` using download_file_resilient."""
    tok = _resolve_kaggle_token(token)
    norm_slug = normalize_kaggle_slug(kernel_slug)
    all_files: list[dict] = []
    page_token: str | None = None
    while True:
        body: dict[str, object] = {"userName": user, "kernelSlug": norm_slug, "pageSize": 100}
        if page_token:
            body["pageToken"] = page_token
        res = _kaggle_post("kernels.KernelsApiService", "ListKernelSessionOutput", body, tok)
        all_files.extend(res.get("files") or [])
        page_token = res.get("nextPageToken") or None
        if not page_token:
            break

    wanted = {f.replace("\\", "/").lstrip("/") for f in file_names} if file_names else None
    out_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[dict] = []
    for item in all_files:
        fname = str(item.get("fileName") or "").replace("\\", "/").lstrip("/")
        url = str(item.get("url") or "")
        if not fname or not url:
            continue
        if wanted is not None and fname not in wanted and Path(fname).name not in wanted:
            continue
        dest = (out_dir / fname).resolve()
        out_root = out_dir.resolve()
        if out_root not in dest.parents:
            raise RuntimeError(f"Refusing path traversal in Kaggle output file: {fname!r}")
        stats = download_file_resilient(url, dest, threads=threads, chunk_mb=4, retries=4)
        downloaded.append({"file": fname, **stats})

    return {"kernel": f"{user}/{norm_slug}", "downloaded_count": len(downloaded), "files": downloaded}


def cmd_download(args: argparse.Namespace) -> int:
    slug_only = normalize_kaggle_slug(args.kernel_slug.split("/", 1)[-1])
    user = args.kaggle_user or (args.kernel_slug.split("/", 1)[0] if "/" in args.kernel_slug else "oceanhave")
    res = download_kernel_outputs(
        user=user,
        kernel_slug=slug_only,
        out_dir=args.out_dir,
        token=args.token,
        file_names=args.files,
        threads=args.threads,
    )
    print(json.dumps(res, indent=2))
    return 0


def _upload_blob_curl(curl_bin: str, url: str, file_path: Path, fname: str) -> None:
    """Stream a file to Kaggle's signed blob upload URL via curl -T."""
    proc = subprocess.run(
        [
            curl_bin,
            "-sS",
            "-X",
            "PUT",
            "-T",
            str(file_path),
            "--max-time",
            "600",
            "--retry",
            "3",
            "--retry-delay",
            "2",
            "-w",
            "\n%{http_code}",
            url,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    out = (proc.stdout or "").strip()
    body, _, code_str = out.rpartition("\n") if "\n" in out else ("", "", out)
    try:
        http_code = int(code_str.strip()) if code_str.strip().isdigit() else 0
    except ValueError:
        http_code = 0
    if proc.returncode != 0 or http_code not in (200, 201):
        err_detail = (proc.stderr or body or out).strip()[-400:]
        raise RuntimeError(
            f"Blob PUT via curl failed for {fname} (exit={proc.returncode}, http={http_code}): {err_detail}"
        )


def _upload_blob_urllib(url: str, data: bytes, fname: str) -> None:
    """Fallback blob PUT using Python urllib when curl is unavailable."""
    put_req = urllib.request.Request(url, data=data, method="PUT")
    with urllib.request.urlopen(put_req, timeout=600) as resp:
        if resp.status not in (200, 201):
            raise RuntimeError(f"Blob PUT failed for {fname}: HTTP {resp.status}")


def _kaggle_push_dataset_files(
    owner: str,
    slug: str,
    file_map: dict[str, bytes | Path],
    token: str,
    notes: str,
) -> dict:
    slug = normalize_kaggle_slug(slug)
    tokens = []
    curl_bin = shutil.which("curl.exe") or shutil.which("curl")
    with tempfile.TemporaryDirectory(prefix="kaggle_blob_") as td:
        tmp_dir = Path(td)
        for idx, (fname, payload) in enumerate(file_map.items()):
            if isinstance(payload, Path):
                if not payload.is_file():
                    raise FileNotFoundError(f"Dataset upload file not found: {payload}")
                content_len = payload.stat().st_size
                upload_path = payload
            else:
                content_len = len(payload)
                upload_path = tmp_dir / f"blob_{idx}_{Path(fname).name}"
                upload_path.write_bytes(payload)

            start = _kaggle_post(
                "blobs.BlobApiService",
                "StartBlobUpload",
                {"type": "DATASET", "name": fname, "contentLength": content_len},
                token,
            )
            if curl_bin:
                _upload_blob_curl(curl_bin, start["createUrl"], upload_path, fname)
            else:
                raw_bytes = payload.read_bytes() if isinstance(payload, Path) else payload
                _upload_blob_urllib(start["createUrl"], raw_bytes, fname)
            tokens.append({"token": start["token"]})
    try:
        return _kaggle_post(
            "datasets.DatasetApiService",
            "CreateDatasetVersion",
            {"ownerSlug": owner, "datasetSlug": slug, "body": {"versionNotes": notes, "deleteOldVersions": True, "files": tokens}},
            token,
        )
    except urllib.error.HTTPError:
        return _kaggle_post(
            "datasets.DatasetApiService",
            "CreateDataset",
            {"ownerSlug": owner, "slug": slug, "title": slug, "licenseName": "CC0-1.0", "isPrivate": True, "files": tokens},
            token,
        )


def enqueue_storyboard(
    sb_data: dict,
    queue_dataset: str = "",
    transport_dir: Path | None = None,
    token: str | None = None,
) -> dict:
    """Validate and enqueue `sb_data` into either local transport_dir or Kaggle QUEUE_DATASET_REF."""
    sb = StoryboardDoc.model_validate(sb_data)
    ch_id = sb.chapter_id
    sb_filename = f"{ch_id}_storyboard.json"
    sb_bytes = json.dumps(sb_data, ensure_ascii=False, indent=2).encode("utf-8")

    if transport_dir is not None:
        q_dir = transport_dir / "queue"
        q_dir.mkdir(parents=True, exist_ok=True)
        q_file = q_dir / "queue.json"
        q_data = json.loads(q_file.read_text(encoding="utf-8-sig")) if q_file.is_file() else {"schema_version": 1, "chapters": []}
        chapters = [c for c in q_data.get("chapters", []) if c.get("chapter_id") != ch_id]
        chapters.append({
            "chapter_id": ch_id,
            "chapter_number": sb.chapter_number,
            "storyboard_file": sb_filename,
            "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        q_data["chapters"] = chapters
        (q_dir / sb_filename).write_bytes(sb_bytes)
        tmp_q = q_dir / "queue.json.tmp"
        tmp_q.write_text(json.dumps(q_data, ensure_ascii=False, indent=2), encoding="utf-8")
        for _ in range(8):
            try:
                tmp_q.replace(q_file)
                break
            except PermissionError:
                time.sleep(0.05)
        else:
            q_file.write_text(json.dumps(q_data, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"status": "enqueued", "mode": "transport_dir", "chapter_id": ch_id, "queue_size": len(chapters)}

    if not queue_dataset or "/" not in queue_dataset:
        raise RuntimeError("Pass --transport-dir or --queue-dataset <owner>/<slug>")
    tok = _resolve_kaggle_token(token)
    norm_q_ds = normalize_kaggle_ref(queue_dataset)
    owner, slug = norm_q_ds.split("/", 1)
    raw_q = _kaggle_download_file(owner, slug, "queue.json", tok)
    q_data = json.loads(raw_q.decode("utf-8-sig")) if raw_q else {"schema_version": 1, "chapters": []}
    file_map: dict[str, bytes] = {}
    for item in q_data.get("chapters", []):
        prev_id = item.get("chapter_id")
        fname = item.get("storyboard_file", f"{prev_id}_storyboard.json")
        if prev_id and prev_id != ch_id:
            prev_raw = _kaggle_download_file(owner, slug, fname, tok)
            if prev_raw:
                file_map[fname] = prev_raw
    chapters = [c for c in q_data.get("chapters", []) if c.get("chapter_id") != ch_id]
    chapters.append({
        "chapter_id": ch_id,
        "chapter_number": sb.chapter_number,
        "storyboard_file": sb_filename,
        "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    q_data["chapters"] = chapters
    file_map["queue.json"] = json.dumps(q_data, ensure_ascii=False, indent=2).encode("utf-8")
    file_map[sb_filename] = sb_bytes
    _kaggle_push_dataset_files(owner, slug, file_map, tok, f"enqueue:{ch_id}")
    return {"status": "enqueued", "mode": "kaggle_dataset", "dataset": queue_dataset, "chapter_id": ch_id, "queue_size": len(chapters)}


def cmd_enqueue(args: argparse.Namespace) -> int:
    if not args.storyboard.is_file():
        print(f"ERROR: storyboard not found: {args.storyboard}", file=sys.stderr)
        return 1
    sb_data = json.loads(args.storyboard.read_text(encoding="utf-8-sig"))
    StoryboardDoc.model_validate(sb_data)
    gate_err = _enforce_pre_voiceover_sync_audit(
        args.storyboard, sb_data, skip_sync_audit=getattr(args, "skip_sync_audit", False)
    )
    if gate_err:
        print(f"ERROR: {gate_err}", file=sys.stderr)
        return 1
    res = enqueue_storyboard(sb_data, queue_dataset=args.queue_dataset, transport_dir=args.transport_dir, token=args.token)
    print(json.dumps(res, indent=2))
    return 0


def read_two_way_status(
    status_dataset: str = "",
    transport_dir: Path | None = None,
    pull_dir: Path | None = None,
    token: str | None = None,
) -> dict:
    """Read two-way status.json and optionally pull completed chapter voice/timeline artifacts."""
    pulled: list[str] = []
    if transport_dir is not None:
        st_dir = transport_dir / "status"
        st_file = st_dir / "status.json"
        if not st_file.is_file():
            return {"session_state": "unknown", "event": "not_ready", "chapters": {}, "pulled": []}
        st_data = None
        for _ in range(5):
            try:
                st_data = json.loads(st_file.read_text(encoding="utf-8-sig"))
                break
            except (PermissionError, json.JSONDecodeError):
                time.sleep(0.05)
        if st_data is None:
            return {"session_state": "unknown", "event": "busy", "chapters": {}, "pulled": []}
        if pull_dir is not None:
            for ch_id, ch_info in st_data.get("chapters", {}).items():
                if ch_info.get("state") == "completed":
                    dst_ch = pull_dir / ch_id
                    dst_ch.mkdir(parents=True, exist_ok=True)
                    for src_key, dst_name in (("voice_file", "voice.wav"), ("timeline_file", "timeline.json"), ("report_file", "report.json")):
                        fname = ch_info.get(src_key)
                        if fname and (st_dir / fname).is_file():
                            (dst_ch / dst_name).write_bytes((st_dir / fname).read_bytes())
                    if (st_dir / "narrator_female.voice.gguf").is_file():
                        (dst_ch / "narrator_female.voice.gguf").write_bytes((st_dir / "narrator_female.voice.gguf").read_bytes())
                    pulled.append(ch_id)
        return {**st_data, "pulled": pulled}

    if not status_dataset or "/" not in status_dataset:
        raise RuntimeError("Pass --transport-dir or --status-dataset <owner>/<slug>")
    tok = _resolve_kaggle_token(token)
    norm_st_ds = normalize_kaggle_ref(status_dataset)
    owner, slug = norm_st_ds.split("/", 1)
    raw = _kaggle_download_file(owner, slug, "status.json", tok)
    if not raw:
        return {"session_state": "unknown", "event": "not_ready", "chapters": {}, "pulled": []}
    st_data = json.loads(raw.decode("utf-8-sig"))
    if pull_dir is not None:
        for ch_id, ch_info in st_data.get("chapters", {}).items():
            if ch_info.get("state") == "completed":
                dst_ch = pull_dir / ch_id
                dst_ch.mkdir(parents=True, exist_ok=True)
                for src_key, dst_name in (("voice_file", "voice.wav"), ("timeline_file", "timeline.json"), ("report_file", "report.json")):
                    fname = ch_info.get(src_key)
                    if fname:
                        data = _kaggle_download_file(owner, slug, fname, tok)
                        if data:
                            (dst_ch / dst_name).write_bytes(data)
                pulled.append(ch_id)
    return {**st_data, "pulled": pulled}


def sync_auth_dataset(
    kaggle_user: str = "oceanhave",
    dataset_slug: str = AUTH_DATASET_SLUG,
    access_token_path: Path | None = None,
    token: str | None = None,
) -> dict:
    """Upload local Kaggle access_token once to a strictly private Kaggle Dataset."""
    tok = _resolve_kaggle_token(token, access_token_path=access_token_path)
    owner = (kaggle_user or "oceanhave").strip()
    slug = normalize_kaggle_slug(dataset_slug or AUTH_DATASET_SLUG)
    res = _kaggle_push_dataset_files(
        owner,
        slug,
        {"access_token": (tok.strip() + "\n").encode("utf-8")},
        tok,
        "sync-auth: private access_token",
    )
    return {
        "status": "synced",
        "dataset": f"{owner}/{slug}",
        "is_private": True,
        "files": ["access_token"],
        "upload_result": res,
    }


def cmd_sync_auth(args: argparse.Namespace) -> int:
    res = sync_auth_dataset(
        kaggle_user=args.kaggle_user,
        dataset_slug=args.dataset_slug,
        access_token_path=args.access_token,
        token=args.token,
    )
    print(json.dumps(res, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    res = read_two_way_status(
        status_dataset=args.status_dataset,
        transport_dir=args.transport_dir,
        pull_dir=args.pull_dir,
        token=args.token,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_hold_test(args: argparse.Namespace) -> int:
    """Run deterministic CPU-only two-way hold-mode handshake dry-run test."""
    if not args.storyboard.is_file():
        print(f"ERROR: storyboard not found: {args.storyboard}", file=sys.stderr)
        return 1

    import shutil

    test_root = args.out_dir.resolve()
    shutil.rmtree(test_root, ignore_errors=True)
    transport_dir = test_root / "transport"
    work_dir = test_root / "worker"
    pull_dir = test_root / "pulled"
    work_dir.mkdir(parents=True, exist_ok=True)

    ch1_sb = json.loads(args.storyboard.read_text(encoding="utf-8-sig"))
    StoryboardDoc.model_validate(ch1_sb)
    ch1_id = ch1_sb["chapter_id"]
    (work_dir / "storyboard.json").write_text(json.dumps(ch1_sb, ensure_ascii=False, indent=2), encoding="utf-8")

    # Build valid Chapter 2 storyboard from first 2 beats of Chapter 1
    ch2_sb = json.loads(json.dumps(ch1_sb))
    ch2_sb["chapter_number"] = int(ch1_sb["chapter_number"]) + 1
    ch2_sb["chapter_id"] = f"ch_{ch2_sb['chapter_number']:04d}"
    ch2_sb["beats"] = ch1_sb["beats"][:2]
    ch2_id = ch2_sb["chapter_id"]
    StoryboardDoc.model_validate(ch2_sb)

    env = dict(os.environ)
    env["MANGA_DRY_SYNTH"] = "1"
    env["MAX_BEATS"] = str(args.max_beats)
    env["HOLD_IDLE_SECONDS"] = str(args.hold_seconds)
    env["POLL_INTERVAL_SECONDS"] = str(args.poll_seconds)
    env["MANGA_TRANSPORT_DIR"] = str(transport_dir)

    proc = subprocess.Popen(
        [sys.executable, str(DEFAULT_TEMPLATE)],
        cwd=str(work_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
    )

    events_seen: list[str] = []
    enqueued_ch2 = False
    deadline = time.time() + max(60, args.hold_seconds * 4 + 30)
    last_snapshot = None

    while time.time() < deadline:
        st = read_two_way_status(transport_dir=transport_dir)
        sig = (st.get("event"), st.get("session_state"), st.get("chapters", {}).get(ch1_id, {}).get("state"), st.get("chapters", {}).get(ch2_id, {}).get("state"))
        if sig != last_snapshot:
            last_snapshot = sig
            events_seen.append(f"{st.get('event')}|{st.get('session_state')}|{ch1_id}={sig[2]}|{ch2_id}={sig[3]}")
        if not enqueued_ch2 and st.get("chapters", {}).get(ch1_id, {}).get("state") == "completed" and st.get("session_state") == "idle_hold":
            read_two_way_status(transport_dir=transport_dir, pull_dir=pull_dir)
            enqueue_storyboard(ch2_sb, transport_dir=transport_dir)
            events_seen.append(f"agent_enqueued|{ch2_id}")
            enqueued_ch2 = True
        if st.get("session_state") == "exited" and proc.poll() is not None:
            break
        time.sleep(0.5)

    stdout_txt, _ = proc.communicate(timeout=15)
    if proc.returncode != 0:
        print(stdout_txt, file=sys.stderr)
        print(f"ERROR: hold-test worker exited with code {proc.returncode}", file=sys.stderr)
        return proc.returncode

    final_status = read_two_way_status(transport_dir=transport_dir, pull_dir=pull_dir)
    if not enqueued_ch2:
        print(stdout_txt, file=sys.stderr)
        print("ERROR: never observed ch1 completed + idle_hold before exit", file=sys.stderr)
        return 1
    if final_status.get("session_state") != "exited":
        print(f"ERROR: expected session_state='exited', got {final_status.get('session_state')}", file=sys.stderr)
        return 1
    if final_status.get("chapters", {}).get(ch2_id, {}).get("state") != "completed":
        print(f"ERROR: expected {ch2_id} state='completed', got {final_status.get('chapters')}", file=sys.stderr)
        return 1

    # Verify both pulled timelines pass validate_stage.py --stage timeline
    for cid in (ch1_id, ch2_id):
        res = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "validate_stage.py"), "--stage", "timeline", "--file", str(pull_dir / cid / "timeline.json")],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        events_seen.append(res.stdout.strip())

    print(
        json.dumps(
            {
                "status": "hold_test_passed",
                "events_seen": events_seen,
                "exit_reason": final_status.get("exit_reason"),
                "pulled_chapters": final_status.get("pulled"),
                "chapters": final_status.get("chapters"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prepare_kaggle_voice_job.py",
        description="Package Phase 5A Kaggle Dual T4 voiceover jobs and verify downloaded outputs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pkg = sub.add_parser("package", help="Embed 1+ storyboards + audio catalog into a ready-to-push Kaggle script.")
    pkg.add_argument("--storyboard", type=Path, default=None, help="Path to validated primary storyboard.json.")
    pkg.add_argument("--storyboards", nargs="+", type=Path, default=None, help="Batch 2+ validated storyboards into one GPU job.")
    pkg.add_argument("--out-dir", required=True, type=Path, help="Output directory for generated Kaggle job files.")
    pkg.add_argument("--template", type=Path, default=DEFAULT_TEMPLATE, help="Path to phase5a_voiceover.py template.")
    pkg.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG, help="Path to audio-catalog.json.")
    pkg.add_argument("--kaggle-user", default="", help="Kaggle username for kernel-metadata.json id.")
    pkg.add_argument("--kernel-slug", default="manga-editor-phase5a-voice", help="Kaggle notebook slug.")
    pkg.add_argument(
        "--dataset-sources",
        nargs="*",
        default=None,
        help="Kaggle dataset refs to attach (default: oceanhave/jumbo-speechcpp-cuda75).",
    )
    pkg.add_argument("--hold-seconds", type=int, default=None, help="Optional default HOLD_IDLE_SECONDS (e.g. 300 for 5-min hold).")
    pkg.add_argument("--poll-seconds", type=int, default=None, help="Optional default POLL_INTERVAL_SECONDS (default: 30).")
    pkg.add_argument("--queue-dataset", default="", help="Optional default QUEUE_DATASET_REF (<owner>/<slug>).")
    pkg.add_argument("--status-dataset", default="", help="Optional default STATUS_DATASET_REF (<owner>/<slug>).")
    pkg.add_argument("--cache-dataset", default="", help="Optional Drama 3 + voice cache dataset (<owner>/manga-editor-drama3-cache).")
    pkg.add_argument("--whisper-cache-dataset", default="", help="Optional Whisper large-v3 + wheels cache dataset (<owner>/manga-editor-whisper-cache).")
    pkg.add_argument("--no-cache", action="store_true", help="Do not auto-attach Drama 3 or Whisper cache datasets.")
    pkg.add_argument("--auth-dataset", default="", help="Optional private Kaggle auth dataset (<owner>/manga-editor-kaggle-auth).")
    pkg.add_argument("--no-auth", action="store_true", help="Do not auto-attach private Kaggle auth dataset.")
    pkg.add_argument("--no-gpu", action="store_true", help="Package as CPU-only notebook (0 GPU quota, e.g. for dry-synth verification).")
    pkg.add_argument("--dry-synth", action="store_true", help="Bake MANGA_DRY_SYNTH=1 default into packaged script.")
    pkg.add_argument("--skip-sync-audit", action="store_true", help="Bypass Pre-Voiceover Sync Audit sheet gate (debug only).")
    pkg.add_argument("--token", default=None, help="Optional Kaggle Bearer token for cache/auth dataset lookup.")
    pkg.set_defaults(func=cmd_package)

    sa = sub.add_parser("sync-auth", help="Upload local ~/.kaggle/access_token once into private <owner>/manga-editor-kaggle-auth.")
    sa.add_argument("--kaggle-user", default="oceanhave", help="Kaggle owner username.")
    sa.add_argument("--dataset-slug", default=AUTH_DATASET_SLUG, help="Private auth dataset slug.")
    sa.add_argument("--access-token", type=Path, default=None, help="Optional local access_token path (defaults to ~/.kaggle/access_token).")
    sa.add_argument("--token", default=None, help="Optional Kaggle Bearer API token.")
    sa.set_defaults(func=cmd_sync_auth)

    ver = sub.add_parser("verify", help="Verify downloaded Kaggle Phase 5A outputs and run validate_stage.py --stage timeline.")
    ver.add_argument("--out-dir", required=True, type=Path, help="Directory containing downloaded Kaggle outputs.")
    ver.add_argument("--storyboard", type=Path, default=None, help="Optional storyboard.json to verify 1:1 beat IDs.")
    ver.set_defaults(func=cmd_verify)

    dl = sub.add_parser("download", help="Download completed Kaggle kernel outputs using 4-thread HTTP 206 Range.")
    dl.add_argument("--kaggle-user", default="", help="Kaggle username (or pass owner/slug via --kernel-slug).")
    dl.add_argument("--kernel-slug", required=True, help="Kaggle notebook slug.")
    dl.add_argument("--out-dir", required=True, type=Path, help="Local output directory.")
    dl.add_argument("--files", nargs="*", default=None, help="Optional list of filenames/basenames to download.")
    dl.add_argument("--threads", type=int, default=4, help="Parallel HTTP 206 download threads (default: 4).")
    dl.add_argument("--token", default=None, help="Optional Kaggle Bearer API token.")
    dl.set_defaults(func=cmd_download)

    grd = sub.add_parser("guard", help="Check if a Kaggle GPU session is already QUEUED ({} response) or RUNNING; exits 2 if active.")
    grd.add_argument("--kaggle-user", default="", help="Kaggle username (or pass owner/slug via --kernel-slug).")
    grd.add_argument("--kernel-slug", required=True, help="Kaggle notebook slug.")
    grd.add_argument("--token", default=None, help="Optional Kaggle Bearer API token (defaults to KAGGLE_API_TOKEN env).")
    grd.set_defaults(func=cmd_guard)

    psh = sub.add_parser("push", help="Guarded SaveKernel GPU push: refuses duplicate push if QUEUED or RUNNING unless --cancel-existing.")
    psh.add_argument("--job-dir", required=True, type=Path, help="Packaged directory from 'package'.")
    psh.add_argument("--token", default=None, help="Optional Kaggle Bearer API token (defaults to KAGGLE_API_TOKEN env).")
    psh.add_argument("--cancel-existing", action="store_true", help="Explicitly delete/cancel active kernel before pushing.")
    psh.set_defaults(func=cmd_push)

    enq = sub.add_parser("enqueue", help="Push next chapter storyboard.json into QUEUE_DATASET_REF (or --transport-dir) for hold mode.")
    enq.add_argument("--storyboard", required=True, type=Path, help="Path to validated chapter storyboard.json.")
    enq.add_argument("--queue-dataset", default="", help="Kaggle queue dataset (<owner>/<slug>).")
    enq.add_argument("--transport-dir", type=Path, default=None, help="Local transport directory for dry-run tests.")
    enq.add_argument("--skip-sync-audit", action="store_true", help="Bypass Pre-Voiceover Sync Audit sheet gate (debug only).")
    enq.add_argument("--token", default=None, help="Optional Kaggle Bearer API token.")
    enq.set_defaults(func=cmd_enqueue)

    sts = sub.add_parser("status", help="Read two-way status.json from STATUS_DATASET_REF (or --transport-dir) and optionally pull completed chapters.")
    sts.add_argument("--status-dataset", default="", help="Kaggle status dataset (<owner>/<slug>).")
    sts.add_argument("--transport-dir", type=Path, default=None, help="Local transport directory for dry-run tests.")
    sts.add_argument("--pull-dir", type=Path, default=None, help="Optional local folder to download completed chapter voice.wav + timeline.json.")
    sts.add_argument("--token", default=None, help="Optional Kaggle Bearer API token.")
    sts.set_defaults(func=cmd_status)

    ht = sub.add_parser("hold-test", help="Run fast CPU-only dry-run verifying two-way Ch1 -> enqueue Ch2 -> picked_up -> completed -> idle_hold -> exited.")
    ht.add_argument("--storyboard", required=True, type=Path, help="Seed storyboard.json to simulate Ch1 & Ch2.")
    ht.add_argument("--out-dir", type=Path, default=Path("./tmp/hold_test_run"), help="Workspace for dry-run artifacts.")
    ht.add_argument("--hold-seconds", type=int, default=15, help="Hold idle timeout seconds for test (default: 15).")
    ht.add_argument("--poll-seconds", type=int, default=3, help="Queue poll interval seconds for test (default: 3).")
    ht.add_argument("--max-beats", type=int, default=2, help="Beats per chapter in dry-run (default: 2).")
    ht.set_defaults(func=cmd_hold_test)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
