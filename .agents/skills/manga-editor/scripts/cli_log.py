#!/usr/bin/env python3
"""Shared compact stdout + atomic full-JSON disk logging helper for manga-editor CLIs."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Sequence


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def emit_cli_result(
    work_dir: Path | str,
    script_name: str,
    payload: Any,
    summary_lines: Sequence[str],
    verbose: bool = False,
) -> Path:
    """Save full JSON `payload` to `<work_dir>/logs/<script_name>.json` and emit compact stdout (or full JSON if verbose)."""
    clean_name = Path(script_name).stem or "cli"
    log_path = Path(work_dir) / "logs" / f"{clean_name}.json"
    _atomic_write_json(log_path, payload)

    if verbose:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return log_path

    lines = [str(line).strip() for line in summary_lines if str(line).strip()][:3]
    if not any(ln.startswith("LOG:") for ln in lines):
        lines.append(f"LOG: {log_path}")
    if len(lines) < 2:
        lines.insert(0, f"OK: {clean_name} completed")
    for line in lines[:4]:
        print(line)
    return log_path
