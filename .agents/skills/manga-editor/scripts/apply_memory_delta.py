#!/usr/bin/env python3
"""Apply a validated MemoryDelta to a series' 3-tier memory ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from schemas import MemoryDelta  # noqa: E402

DEFAULT_SERIES_ROOT = Path(__file__).resolve().parents[4] / "series"
RECENT_CHAPTER_WINDOW = 10


def atomic_write_text(path: Path, content: str) -> None:
    """Write text atomically via temp file + fsync + replace."""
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


def _dedupe_preserve(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = item.strip()
        key = clean.lower()
        if clean and key not in seen:
            seen.add(key)
            out.append(clean)
    return out


def _resolve_character_key(bible: dict[str, Any], name: str) -> str | None:
    """Find the canonical key in bible['characters'] matching name, alias, or merged_aliases."""
    target_lower = name.strip().lower()
    chars: dict[str, dict[str, Any]] = bible.setdefault("characters", {})
    merged_map: dict[str, str] = bible.setdefault("merged_aliases", {})

    for key in chars:
        if key.lower() == target_lower:
            return key
    for m_src, m_dst in merged_map.items():
        if m_src.lower() == target_lower and m_dst in chars:
            return m_dst
    for key, rec in chars.items():
        for alias in rec.get("aliases", []):
            if alias.lower() == target_lower:
                return key
    return None


def _append_note(existing: str, addition: str, chapter_number: int) -> str:
    clean_add = addition.strip()
    if not clean_add:
        return existing
    tagged = f"[Ch.{chapter_number}] {clean_add}"
    return f"{existing}\n{tagged}".strip() if existing.strip() else tagged


def _render_chapter_summary_md(delta: MemoryDelta) -> str:
    ch_id = f"ch_{delta.chapter_number:04d}"
    title_suffix = f" — {delta.chapter_title}" if delta.chapter_title else ""
    lines = [f"# Chapter {delta.chapter_number} (`{ch_id}`){title_suffix}", ""]
    lines.append("## Summary")
    for bullet in delta.summary_bullets:
        lines.append(f"- {bullet}")
    lines.extend(["", "## Ending Cliffhanger", delta.ending_cliffhanger, ""])

    if delta.add_characters:
        lines.append("## Characters Introduced")
        for c in delta.add_characters:
            lines.append(f"- **{c.canonical_name}** (`{c.hindi_spelling}`): {c.role or c.status}")
        lines.append("")
    if delta.update_characters:
        lines.append("## Character Updates")
        for u in delta.update_characters:
            lines.append(f"- **{u.target_name}**: {u.notes_append or u.status or u.role or 'updated'}")
        lines.append("")
    if delta.merge_entities:
        lines.append("## Entity Merges")
        for m in delta.merge_entities:
            reason = f" ({m.reason})" if m.reason else ""
            lines.append(f"- `{m.source_name}` -> **{m.target_name}**{reason}")
        lines.append("")
    return "\n".join(lines)


def _render_story_memory_md(bible: dict[str, Any], index: dict[str, Any]) -> str:
    title = bible.get("title") or bible.get("series_slug")
    slug = bible.get("series_slug", "")
    lines = [f"# Story Memory — {title} (`{slug}`)", ""]

    # Tier 3: Arc Recaps
    lines.append("## Tier 3: Arc Recaps")
    arcs = bible.get("arcs", [])
    if not arcs:
        lines.append("_No compressed arcs yet._")
    else:
        for arc in arcs:
            lines.append(
                f"- **{arc['arc_id']} — {arc['arc_title']}** "
                f"(Ch. {arc['from_chapter']}–{arc['to_chapter']}): {arc['recap_summary']}"
            )
    lines.append("")

    # Tier 2: Chapter Summaries (recent window in full, older one-liners)
    lines.append("## Tier 2: Chapter Summaries")
    chapters = sorted(index.get("chapters", {}).values(), key=lambda c: c["chapter_number"])
    if not chapters:
        lines.append("_No chapters processed yet._")
    else:
        older = chapters[:-RECENT_CHAPTER_WINDOW]
        recent = chapters[-RECENT_CHAPTER_WINDOW:]
        if older:
            lines.append("### Earlier Chapters (Condensed)")
            for ch in older:
                lead = ch["summary_bullets"][0] if ch.get("summary_bullets") else ""
                lines.append(f"- Ch. {ch['chapter_number']}: {lead}")
            lines.append("")
        for ch in recent:
            ch_title = f" — {ch['title']}" if ch.get("title") else ""
            lines.append(f"### Chapter {ch['chapter_number']}{ch_title}")
            for b in ch.get("summary_bullets", []):
                lines.append(f"- {b}")
            lines.append(f"- **Cliffhanger:** {ch.get('ending_cliffhanger', '')}")
            lines.append("")

    # Tier 1: Active Cast & Glossary
    lines.append("## Tier 1: Active Characters & Glossary")
    chars = bible.get("characters", {})
    if not chars:
        lines.append("_No characters recorded yet._")
    else:
        lines.append("### Characters")
        for name in sorted(chars.keys()):
            rec = chars[name]
            aliases = f" | aliases: {', '.join(rec['aliases'])}" if rec.get("aliases") else ""
            role = f" | {rec['role']}" if rec.get("role") else ""
            lines.append(
                f"- **{name}** (`{rec['hindi_spelling']}`){role} — status: `{rec['status']}`{aliases}"
            )
            if rec.get("notes"):
                for note_line in rec["notes"].splitlines():
                    lines.append(f"  - {note_line}")
        lines.append("")

    terms = bible.get("terms", {})
    if terms:
        lines.append("### World Terms & Powers")
        for term in sorted(terms.keys()):
            t = terms[term]
            hi = f" (`{t['hindi_spelling']}`)" if t.get("hindi_spelling") else ""
            lines.append(f"- **{term}**{hi} [{t.get('category', 'lore')}]: {t['definition']}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def apply_memory_delta(
    slug: str,
    delta_path: Path,
    series_root: Path = DEFAULT_SERIES_ROOT,
    allow_reapply: bool = False,
) -> dict[str, Any]:
    """Validate and apply a MemoryDelta JSON file to series/<slug>/."""
    series_dir = series_root / slug
    bible_path = series_dir / "series_bible.json"
    index_path = series_dir / "chapter_index.json"
    log_path = series_dir / "memory_log.jsonl"
    memory_md_path = series_dir / "story_memory.md"

    if not bible_path.is_file() or not index_path.is_file():
        raise FileNotFoundError(
            f"Series '{slug}' is not initialized under {series_root}. Run init_series.py first."
        )
    if not delta_path.is_file():
        raise FileNotFoundError(f"Delta file not found: {delta_path}")

    raw_text = delta_path.read_text(encoding="utf-8")
    raw_json = json.loads(raw_text)
    delta = MemoryDelta.model_validate(raw_json)

    bible: dict[str, Any] = json.loads(bible_path.read_text(encoding="utf-8"))
    index: dict[str, Any] = json.loads(index_path.read_text(encoding="utf-8"))

    ch_key = str(delta.chapter_number)
    if ch_key in index.get("chapters", {}) and not allow_reapply:
        raise ValueError(
            f"Chapter {delta.chapter_number} already exists in {index_path}. "
            "Pass --allow-reapply to re-apply."
        )

    chars: dict[str, dict[str, Any]] = bible.setdefault("characters", {})
    merged_aliases: dict[str, str] = bible.setdefault("merged_aliases", {})
    terms: dict[str, dict[str, Any]] = bible.setdefault("terms", {})
    arcs: list[dict[str, Any]] = bible.setdefault("arcs", [])

    # 1. Add characters
    for entry in delta.add_characters:
        existing_key = _resolve_character_key(bible, entry.canonical_name)
        if existing_key is not None:
            rec = chars[existing_key]
            rec["aliases"] = _dedupe_preserve(rec.get("aliases", []) + entry.aliases)
            if entry.role and not rec.get("role"):
                rec["role"] = entry.role
            if entry.notes:
                rec["notes"] = _append_note(rec.get("notes", ""), entry.notes, delta.chapter_number)
            rec["last_updated_chapter"] = delta.chapter_number
        else:
            chars[entry.canonical_name] = {
                "canonical_name": entry.canonical_name,
                "hindi_spelling": entry.hindi_spelling,
                "aliases": _dedupe_preserve(entry.aliases),
                "role": entry.role,
                "status": entry.status,
                "first_seen_chapter": delta.chapter_number,
                "last_updated_chapter": delta.chapter_number,
                "notes": _append_note("", entry.notes, delta.chapter_number) if entry.notes else "",
                "merged_from": [],
            }

    # 2. Update existing characters
    for upd in delta.update_characters:
        key = _resolve_character_key(bible, upd.target_name)
        if key is None:
            raise ValueError(f"update_characters references unknown character {upd.target_name!r}")
        rec = chars[key]
        if upd.hindi_spelling:
            rec["hindi_spelling"] = upd.hindi_spelling
        if upd.add_aliases:
            rec["aliases"] = _dedupe_preserve(
                rec.get("aliases", []) + [a for a in upd.add_aliases if a.lower() != key.lower()]
            )
        if upd.role is not None:
            rec["role"] = upd.role
        if upd.status is not None:
            rec["status"] = upd.status
        if upd.notes_append:
            rec["notes"] = _append_note(rec.get("notes", ""), upd.notes_append, delta.chapter_number)
        rec["last_updated_chapter"] = delta.chapter_number

    # 3. Merge entities (fold mystery/alias record into canonical character)
    for merge in delta.merge_entities:
        src_key = _resolve_character_key(bible, merge.source_name)
        dst_key = _resolve_character_key(bible, merge.target_name)

        if src_key is None and dst_key is None:
            raise ValueError(
                f"merge_entities failed: neither source {merge.source_name!r} nor target {merge.target_name!r} exists"
            )

        if dst_key is None:
            # Target wasn't created separately yet; promote/create target record cleanly.
            dst_key = merge.target_name
            src_rec = chars[src_key]  # type: ignore[index]
            chars[dst_key] = {
                "canonical_name": dst_key,
                "hindi_spelling": src_rec["hindi_spelling"],
                "aliases": _dedupe_preserve([src_key] + src_rec.get("aliases", [])),
                "role": src_rec.get("role", ""),
                "status": src_rec.get("status", "active"),
                "first_seen_chapter": src_rec.get("first_seen_chapter", delta.chapter_number),
                "last_updated_chapter": delta.chapter_number,
                "notes": src_rec.get("notes", ""),
                "merged_from": src_rec.get("merged_from", []) + [
                    {
                        "source_name": src_key,
                        "chapter_number": delta.chapter_number,
                        "reason": merge.reason,
                    }
                ],
            }
            if src_key != dst_key:
                chars.pop(src_key, None)  # type: ignore[arg-type]
        else:
            dst_rec = chars[dst_key]
            extra_aliases = [merge.source_name]
            if src_key is not None and src_key != dst_key:
                src_rec = chars.pop(src_key)
                extra_aliases.extend([src_key] + src_rec.get("aliases", []))
                if src_rec.get("first_seen_chapter"):
                    dst_rec["first_seen_chapter"] = min(
                        dst_rec.get("first_seen_chapter") or src_rec["first_seen_chapter"],
                        src_rec["first_seen_chapter"],
                    )
                if not dst_rec.get("role") and src_rec.get("role"):
                    dst_rec["role"] = src_rec["role"]
                if src_rec.get("notes"):
                    dst_rec["notes"] = "\n".join(
                        part for part in (dst_rec.get("notes", ""), src_rec["notes"]) if part.strip()
                    )
                dst_rec.setdefault("merged_from", []).extend(src_rec.get("merged_from", []))
            dst_rec["aliases"] = _dedupe_preserve(
                [a for a in dst_rec.get("aliases", []) + extra_aliases if a.lower() != dst_key.lower()]
            )
            dst_rec.setdefault("merged_from", []).append(
                {
                    "source_name": src_key or merge.source_name,
                    "chapter_number": delta.chapter_number,
                    "reason": merge.reason,
                }
            )
            if merge.reason:
                dst_rec["notes"] = _append_note(
                    dst_rec.get("notes", ""),
                    f"Merged identity '{merge.source_name}' -> '{dst_key}': {merge.reason}",
                    delta.chapter_number,
                )
            dst_rec["last_updated_chapter"] = delta.chapter_number

        # Re-point any previously merged aliases pointing to src_key
        if src_key is not None:
            for prev_alias, prev_target in list(merged_aliases.items()):
                if prev_target == src_key:
                    merged_aliases[prev_alias] = dst_key
            merged_aliases[src_key] = dst_key
        merged_aliases[merge.source_name] = dst_key

    # 4. New terms
    for term in delta.new_terms:
        terms[term.term] = {
            "term": term.term,
            "hindi_spelling": term.hindi_spelling,
            "category": term.category,
            "definition": term.definition,
            "introduced_chapter": terms.get(term.term, {}).get("introduced_chapter", delta.chapter_number),
            "last_updated_chapter": delta.chapter_number,
        }

    # 5. Arc compression (Tier 3)
    if delta.arc_compression is not None:
        arc_dict = delta.arc_compression.model_dump()
        arcs = [a for a in arcs if a.get("arc_id") != arc_dict["arc_id"]]
        arcs.append(arc_dict)
        arcs.sort(key=lambda a: a["from_chapter"])
        bible["arcs"] = arcs

    now = datetime.now(timezone.utc).isoformat()
    bible["updated_at"] = now

    ch_id = f"ch_{delta.chapter_number:04d}"
    index.setdefault("chapters", {})[ch_key] = {
        "chapter_number": delta.chapter_number,
        "chapter_id": ch_id,
        "title": delta.chapter_title,
        "status": "done",
        "summary_bullets": delta.summary_bullets,
        "ending_cliffhanger": delta.ending_cliffhanger,
        "applied_at": now,
    }
    index["updated_at"] = now

    # Write chapter summary, updated bible, index, story_memory, and append-only log
    ch_summary_path = series_dir / "chapters" / ch_id / "summary.md"
    atomic_write_text(ch_summary_path, _render_chapter_summary_md(delta))
    atomic_write_text(bible_path, json.dumps(bible, indent=2, ensure_ascii=False) + "\n")
    atomic_write_text(index_path, json.dumps(index, indent=2, ensure_ascii=False) + "\n")
    atomic_write_text(memory_md_path, _render_story_memory_md(bible, index))

    log_entry = {
        "timestamp": now,
        "chapter_number": delta.chapter_number,
        "chapter_id": ch_id,
        "delta_sha256": hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
        "delta": delta.model_dump(),
    }
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())

    return {
        "series_slug": slug,
        "chapter_id": ch_id,
        "characters_count": len(chars),
        "terms_count": len(terms),
        "summary_path": str(ch_summary_path),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="apply_memory_delta.py",
        description="Validate and apply a memory_delta.json file to a series' 3-tier memory ledger.",
    )
    parser.add_argument("--series", required=True, help="Target series slug under series/.")
    parser.add_argument("--delta", required=True, type=Path, help="Path to validated memory_delta.json.")
    parser.add_argument(
        "--series-root",
        type=Path,
        default=DEFAULT_SERIES_ROOT,
        help="Root directory holding series folders (default: <workspace>/series).",
    )
    parser.add_argument(
        "--allow-reapply",
        action="store_true",
        help="Allow re-applying a delta for a chapter_number already recorded in chapter_index.json.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = apply_memory_delta(
            args.series,
            args.delta,
            series_root=args.series_root,
            allow_reapply=args.allow_reapply,
        )
    except ValidationError as exc:
        print(f"VALIDATION FAILED for delta ({args.delta}):", file=sys.stderr)
        for err in exc.errors():
            loc = ".".join(str(part) for part in err.get("loc", ())) or "<root>"
            print(f"  - {loc}: {err.get('msg')}", file=sys.stderr)
        return 1
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(
        f"OK: Applied {result['chapter_id']} to series '{result['series_slug']}' "
        f"({result['characters_count']} characters, {result['terms_count']} terms)."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
