"""Package a chapter's storyboard.json for Phase 5A Kaggle Dual T4 voiceover and verify outputs."""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import wave
import zlib
from pathlib import Path

KAGGLE_API = "https://api.kaggle.com/v1"
ACTIVE_SESSION_STATES = frozenset({"QUEUED", "RUNNING", "CANCEL_REQUESTED"})


def normalize_session_status(raw: dict | None) -> str:
    """Normalize Kaggle GetKernelSessionStatus payloads; {} means proto3 enum 0 (QUEUED)."""
    if not raw or not raw.get("status"):
        return "QUEUED"
    return str(raw["status"])


def _resolve_kaggle_token(cli_token: str | None = None) -> str:
    if cli_token:
        return cli_token.strip()
    if os.environ.get("KAGGLE_API_TOKEN"):
        return os.environ["KAGGLE_API_TOKEN"].strip()
    tok_file = Path.home() / ".kaggle" / "access_token"
    if tok_file.is_file():
        return tok_file.read_text(encoding="utf-8").strip()
    raise RuntimeError("Kaggle API token missing; pass --token or set KAGGLE_API_TOKEN")


def _kaggle_post(service: str, method: str, body: dict, token: str) -> dict:
    req = urllib.request.Request(
        f"{KAGGLE_API}/{service}/{method}",
        data=json.dumps(body).encode("utf-8"),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8") or "{}")


def get_kernel_session_status(user: str, kernel_slug: str, token: str) -> tuple[str, dict]:
    """Return (normalized_status, raw_payload); HTTP 404 yields ('NONE', {})."""
    try:
        raw = _kaggle_post(
            "kernels.KernelsApiService",
            "GetKernelSessionStatus",
            {"userName": user, "kernelSlug": kernel_slug},
            token,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return "NONE", {}
        raise
    return normalize_session_status(raw), raw


def cmd_guard(args: argparse.Namespace) -> int:
    token = _resolve_kaggle_token(args.token)
    slug_only = args.kernel_slug.split("/", 1)[-1]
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
    user, slug_only = full_slug.split("/", 1)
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

    payload = {
        "slug": full_slug,
        "newTitle": meta.get("title", slug_only),
        "text": script_path.read_text(encoding="utf-8"),
        "language": "python",
        "kernelType": "script",
        "isPrivate": bool(meta.get("is_private", True)),
        "enableGpu": bool(meta.get("enable_gpu", True)),
        "enableTpu": bool(meta.get("enable_tpu", False)),
        "dockerImagePinningType": None,
        "enableInternet": bool(meta.get("enable_internet", True)),
        "datasetDataSources": list(meta.get("dataset_sources", [])),
        "kernelDataSources": [],
        "competitionDataSources": [],
        "modelDataSources": [],
        "categoryIds": [],
        "machineShape": meta.get("machine_shape", "NvidiaTeslaT4"),
    }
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


def cmd_package(args: argparse.Namespace) -> int:
    storyboard_path: Path = args.storyboard
    if not storyboard_path.is_file():
        print(f"ERROR: storyboard not found: {storyboard_path}", file=sys.stderr)
        return 1

    raw_sb = storyboard_path.read_text(encoding="utf-8-sig")
    sb_data = json.loads(raw_sb)
    sb_model = StoryboardDoc.model_validate(sb_data)

    if not args.template.is_file():
        print(f"ERROR: template not found: {args.template}", file=sys.stderr)
        return 1
    if not args.catalog.is_file():
        print(f"ERROR: catalog not found: {args.catalog}", file=sys.stderr)
        return 1

    sb_b64 = "z:" + base64.b64encode(zlib.compress(json.dumps(sb_data, ensure_ascii=False).encode("utf-8"), 9)).decode("ascii")
    catalog_data = json.loads(args.catalog.read_text(encoding="utf-8-sig"))
    cat_b64 = "z:" + base64.b64encode(zlib.compress(json.dumps(catalog_data, ensure_ascii=False).encode("utf-8"), 9)).decode("ascii")

    src = args.template.read_text(encoding="utf-8")
    if "__INLINE_STORYBOARD_B64__" not in src or "__INLINE_CATALOG_B64__" not in src:
        print("ERROR: template missing inline B64 placeholders", file=sys.stderr)
        return 1

    rendered = src.replace("__INLINE_STORYBOARD_B64__", sb_b64).replace("__INLINE_CATALOG_B64__", cat_b64)

    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    job_script = out_dir / "phase5a_voiceover_job.py"
    job_script.write_text(rendered, encoding="utf-8")
    (out_dir / "storyboard.json").write_text(json.dumps(sb_data, ensure_ascii=False, indent=2), encoding="utf-8")

    datasets = list(args.dataset_sources or ["oceanhave/jumbo-speechcpp-cuda75"])
    metadata = {
        "id": f"{args.kaggle_user}/{args.kernel_slug}" if args.kaggle_user else args.kernel_slug,
        "title": args.kernel_slug,
        "code_file": "phase5a_voiceover_job.py",
        "language": "python",
        "kernel_type": "script",
        "is_private": True,
        "enable_gpu": True,
        "enable_tpu": False,
        "enable_internet": True,
        "machine_shape": "NvidiaTeslaT4",
        "dataset_sources": datasets,
    }
    (out_dir / "kernel-metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    print(
        json.dumps(
            {
                "status": "packaged",
                "chapter_id": sb_model.chapter_id,
                "beats": len(sb_model.beats),
                "job_script": str(job_script),
                "kernel_metadata": str(out_dir / "kernel-metadata.json"),
                "dataset_sources": datasets,
            },
            indent=2,
        )
    )
    return 0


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

    with wave.open(str(out_dir / "voice.wav"), "rb") as wf:
        wav_duration_s = wf.getnframes() / wf.getframerate()
        wav_rate = wf.getframerate()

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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prepare_kaggle_voice_job.py",
        description="Package Phase 5A Kaggle Dual T4 voiceover jobs and verify downloaded outputs.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    pkg = sub.add_parser("package", help="Embed storyboard.json + audio catalog into a ready-to-push Kaggle script.")
    pkg.add_argument("--storyboard", required=True, type=Path, help="Path to validated storyboard.json.")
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
    pkg.set_defaults(func=cmd_package)

    ver = sub.add_parser("verify", help="Verify downloaded Kaggle Phase 5A outputs and run validate_stage.py --stage timeline.")
    ver.add_argument("--out-dir", required=True, type=Path, help="Directory containing downloaded Kaggle outputs.")
    ver.add_argument("--storyboard", type=Path, default=None, help="Optional storyboard.json to verify 1:1 beat IDs.")
    ver.set_defaults(func=cmd_verify)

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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
