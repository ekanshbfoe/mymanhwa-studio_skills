#!/usr/bin/env python3
"""Non-blocking Antigravity PreInvocation hook reminding the user to /compact every 2-3 chapters."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path


def _count_logged_chapters(workspace_roots: list[Path]) -> int:
    total = 0
    for ws in workspace_roots:
        for base in (ws / "series", ws / "series_memory"):
            if not base.is_dir():
                continue
            for log_file in base.glob("*/memory_log.jsonl"):
                try:
                    total += sum(1 for line in log_file.read_text(encoding="utf-8-sig").splitlines() if line.strip())
                except OSError:
                    pass
    return total


def main() -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        payload = {}

    conv_id = str(payload.get("conversationId") or "default").replace("/", "_")
    roots = [Path(p) for p in payload.get("workspacePaths", []) if p]
    if not roots:
        roots = [Path.cwd()]

    chapters = _count_logged_chapters(roots)
    if chapters < 2:
        print("{}")
        return 0

    state_file = Path(tempfile.gettempdir()) / f"agy_compact_nudge_{conv_id}.json"
    last_nudged = 0
    if state_file.is_file():
        try:
            last_nudged = int(json.loads(state_file.read_text(encoding="utf-8")).get("last_nudged", 0))
        except Exception:
            last_nudged = 0

    if chapters >= last_nudged + 2:
        try:
            state_file.write_text(json.dumps({"last_nudged": chapters}), encoding="utf-8")
        except OSError:
            pass
        msg = (
            f"Context Hygiene: {chapters} completed chapters are persisted in 3-tier memory "
            "(series_bible.json, story_memory.md, memory_log.jsonl). Consider running `/compact` "
            "so the context window stays lean across 100-200 chapters—all disk memory remains intact."
        )
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg, "metadata": {"user_markdown": f"> **Context Hygiene:** {msg}"}}}]}))
        return 0

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
