"""Package a chapter's storyboard.json for Phase 5A Kaggle Dual T4 voiceover and verify outputs."""

from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
import wave
import zlib
from pathlib import Path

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

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
