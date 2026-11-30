#!/usr/bin/env python3
"""Validate a pipeline stage JSON file against its Pydantic schema."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pydantic import ValidationError

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import STAGE_MODELS  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="validate_stage.py",
        description="Validate a manga-editor pipeline JSON artifact against schemas.py.",
    )
    parser.add_argument(
        "--stage",
        required=True,
        choices=sorted(STAGE_MODELS.keys()),
        help="Pipeline stage contract to validate against.",
    )
    parser.add_argument(
        "--file",
        required=True,
        type=Path,
        help="Path to the JSON file to validate.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    file_path: Path = args.file
    if not file_path.is_file():
        print(f"ERROR: File not found: {file_path}", file=sys.stderr)
        return 1

    try:
        raw = json.loads(file_path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        print(f"ERROR: Invalid JSON in {file_path}: {exc}", file=sys.stderr)
        return 1

    model_cls = STAGE_MODELS[args.stage]
    try:
        model_cls.model_validate(raw)
    except ValidationError as exc:
        print(f"VALIDATION FAILED for stage '{args.stage}' ({file_path}):", file=sys.stderr)
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            print(f"  - {loc}: {err.get('msg')}", file=sys.stderr)
        return 1

    print(f"OK: {file_path} passed '{args.stage}' validation ({model_cls.__name__}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
