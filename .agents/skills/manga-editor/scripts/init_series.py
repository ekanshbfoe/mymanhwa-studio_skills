#!/usr/bin/env python3
"""Initialize a 3-tier series memory directory under series/<slug>/."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+|_[a-z0-9]+)*$")
DEFAULT_SERIES_ROOT = Path(__file__).resolve().parents[4] / "series"


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically using a temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def render_initial_story_memory(slug: str, title: str) -> str:
    return (
        f"# Story Memory — {title} (`{slug}`)\n\n"
        "## Tier 3: Arc Recaps\n"
        "_No compressed arcs yet._\n\n"
        "## Tier 2: Chapter Summaries\n"
        "_No chapters processed yet._\n\n"
        "## Tier 1: Active Characters & Glossary\n"
        "_No characters or terms recorded yet._\n"
    )


def init_series(slug: str, title: str, series_root: Path = DEFAULT_SERIES_ROOT, force: bool = False) -> Path:
    """Create starter files for a new series under `series_root / slug`."""
    if not SLUG_RE.match(slug):
        raise ValueError(f"Invalid series slug {slug!r}; use lowercase alphanumeric with '-' or '_'.")
    series_dir = series_root / slug
    bible_path = series_dir / "series_bible.json"
    if bible_path.exists() and not force:
        raise FileExistsError(f"Series already initialized at {series_dir} (pass --force to overwrite).")

    now = datetime.now(timezone.utc).isoformat()
    (series_dir / "chapters").mkdir(parents=True, exist_ok=True)

    bible = {
        "schema_version": 1,
        "series_slug": slug,
        "title": title,
        "created_at": now,
        "updated_at": now,
        "characters": {},
        "merged_aliases": {},
        "terms": {},
        "arcs": [],
    }
    chapter_index = {
        "schema_version": 1,
        "series_slug": slug,
        "title": title,
        "updated_at": now,
        "chapters": {},
    }

    atomic_write_text(bible_path, json.dumps(bible, indent=2, ensure_ascii=False) + "\n")
    atomic_write_text(
        series_dir / "chapter_index.json",
        json.dumps(chapter_index, indent=2, ensure_ascii=False) + "\n",
    )
    atomic_write_text(series_dir / "story_memory.md", render_initial_story_memory(slug, title))
    log_path = series_dir / "memory_log.jsonl"
    if not log_path.exists() or force:
        atomic_write_text(log_path, "")

    return series_dir


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="init_series.py",
        description="Initialize starter files and 3-tier memory ledger for a manga/manhwa series.",
    )
    parser.add_argument("--slug", required=True, help="URL-safe series folder slug (e.g. solo-leveling).")
    parser.add_argument("--title", required=True, help="Human-readable series title.")
    parser.add_argument(
        "--series-root",
        type=Path,
        default=DEFAULT_SERIES_ROOT,
        help="Root directory holding series folders (default: <workspace>/series).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite starter files if the series folder already exists.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        series_dir = init_series(args.slug, args.title, series_root=args.series_root, force=args.force)
    except (ValueError, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"OK: Initialized series '{args.title}' at {series_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
